# Copyright 2026, SERTIT-ICube - France, https://sertit.unistra.fr/
# This file is part of eoreader project
#     https://github.com/sertit/eoreader
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""Geometry computations for a product.

Default band transform, pixel size from image size, DEM/EXO warping to the
product CRS, band collocation, orthorectification and band warping, plus the
default ``extent`` and ``centroid`` bodies.
"""

from __future__ import annotations

import logging
import os
import platform
from typing import TYPE_CHECKING

import geopandas as gpd
import numpy as np
import rasterio
import validators
import xarray as xr
from affine import Affine
from rasterio import shutil as rio_shutil
from rasterio import transform, warp
from rasterio.crs import CRS
from rasterio.enums import Resampling
from rasterio.vrt import WarpedVRT
from sertit import AnyPath, path, perf, rasters
from sertit.types import AnyPathStrType, AnyPathType
from sertit.vectors import WGS84

from eoreader import EOREADER_NAME, utils
from eoreader.bands import DEM, PAN
from eoreader.env_vars import DEM_VCRS, TILE_SIZE
from eoreader.utils import DEFAULT_TILE_SIZE

if TYPE_CHECKING:
    from eoreader.products.product import Product

LOGGER = logging.getLogger(EOREADER_NAME)


class ProductGeometry:
    """Geometry computations for a product."""

    def __init__(self, product: Product) -> None:
        self._p = product

    def extent(self) -> gpd.GeoDataFrame:
        """Get UTM extent of the tile (see :meth:`Product.extent`)."""
        # Get extent
        with rasterio.open(str(self._p.get_default_band_path())) as ds:
            return rasters.get_extent(ds).to_crs(self._p.crs())

    def centroid(self, in_wgs84: bool = False) -> gpd.GeoDataFrame:
        """Get centroid of the product (see :meth:`Product.centroid`)."""
        centroid = self._p.extent().centroid

        if in_wgs84:
            centroid = centroid.to_crs(WGS84)

        return centroid

    def default_transform(self, **kwargs) -> (Affine, int, int, CRS):
        """
        Returns default transform data of the default band (UTM), as
        :code:`rasterio.warp.calculate_default_transform` does: transform,
        width, height and CRS (see :meth:`Product.default_transform`).
        """
        return utils.get_default_transform(
            self._p.get_default_band_path(**kwargs), **kwargs
        )

    def pixel_size_from_img_size(self, size: list | tuple = None, **kwargs) -> tuple:
        """
        Compute the corresponding pixel size to a given image size (positive resolution)

        Args:
            size (list | tuple): Size

        Returns:
            tuple: Pixel size as a tuple (x, y)
        """
        def_tr, def_w, def_h, def_crs = self._p.default_transform(**kwargs)

        # Manage WGS84 case
        if not def_crs.is_projected:
            bounds = transform.array_bounds(def_h, def_w, def_tr)
            utm_tr, utm_w, utm_h = warp.calculate_default_transform(
                def_crs,
                self._p.crs(),
                def_w,
                def_h,
                *bounds,
                resolution=self._p.pixel_size,
            )
            res_x = abs(utm_tr.a * utm_w / size[0])
            res_y = abs(utm_tr.e * utm_h / size[1])
        # Manage UTM case
        else:
            res_x = abs(def_tr.a * def_w / size[0])
            res_y = abs(def_tr.e * def_h / size[1])

        # Round pixel_size to the closest meter (under 1 meter, allow centimetric pixel_size)
        res_x = np.round(res_x, 1) if res_x < 1.0 else np.round(res_x, 0)
        res_y = np.round(res_y, 1) if res_y < 1.0 else np.round(res_y, 0)

        # Fallback in case of very poor resolutions and very small images -> round to the closest hundred (i.e. 994 m means nothing -> round to 1000 m)
        if res_x > 500 and size[0] < 500:
            res_x = np.round(res_x / 100, 0) * 100
        if res_y > 500 and size[1] < 500:
            res_y = np.round(res_y / 100, 0) * 100

        return res_x, res_y

    def _warp_to_product(
        self,
        kind: str,
        raster_path: AnyPathStrType,
        pixel_size: float | tuple = None,
        size: list | tuple = None,
        resampling: Resampling = Resampling.bilinear,
        **kwargs,
    ) -> AnyPathType:
        """
        Warp an exogenous raster (DEM or EXO layer) to this product footprint and CRS.

        Args:
            kind (str): "DEM" or "EXO"
            raster_path (AnyPathStrType): Raster path, using EUDEM/MERIT DEM if none for the DEM
            pixel_size (float | tuple): Pixel size in meters. If not specified, use the product pixel size.
            resampling (Resampling): Resampling method
            size (tuple | list): Size of the array (width, height). Not used if pixel_size is provided.
            kwargs: Other arguments used to load bands

        Returns:
            AnyPathType: Warped raster path (as a VRT)
        """
        if kind == "DEM":
            raster_name = self._p.get_band_file_name(
                DEM,
                dem_name=path.get_filename(raster_path),
                suffix="vrt",
                pixel_size=pixel_size,
                size=size,
                **kwargs,
            )  # VRT here
        else:
            raster_name = (
                f"{self._p.condensed_name}_EXO_{path.get_filename(raster_path)}.vrt"
            )

        out_path, exists = self._p._get_out_path(raster_name)
        if exists:
            if kind == "DEM":
                LOGGER.info(
                    "Already existing %s for %s. Skipping process.", kind, out_path
                )
            else:
                LOGGER.debug(
                    "Already existing %s for %s. Skipping process.",
                    kind,
                    self._p.condensed_name,
                )
        else:
            LOGGER.debug("Warping %s for %s", kind, self._p.condensed_name)

            if kind == "DEM":
                # Allow S3 HTTP Urls only on Linux because of rasterio bugs on Windows
                if validators.url(raster_path) and platform.system() == "Windows":
                    raise OSError(
                        f"URLs to DEM like {raster_path} are not supported on Windows! Use Docker or Linux instead"
                    )

                # Check existence (SRTM)
                if not validators.url(raster_path):
                    raster_path = AnyPath(raster_path)
                    if not raster_path.is_file():
                        raise FileNotFoundError(
                            f"DEM file does not exist here: {raster_path}"
                        )

            # Reproject into products CRS
            LOGGER.debug("Using %s: %s", kind, raster_path)
            def_tr, def_w, def_h, def_crs = self._p.default_transform(**kwargs)
            with rasterio.open(str(raster_path)) as raster_ds:
                # Get adjusted transform and shape (with new pixel_size)
                if size is not None and pixel_size is None:
                    try:
                        # Get destination transform
                        out_h = size[1]
                        out_w = size[0]

                        # Get destination transform
                        coeff_x = def_w / out_w
                        coeff_y = def_h / out_h
                        dst_tr = def_tr
                        dst_tr @= dst_tr.scale(coeff_x, coeff_y)

                    except (TypeError, KeyError) as exc:
                        raise ValueError(
                            f"Size should exist (as pixel_size is None)"
                            f" and castable to a list: {size}"
                        ) from exc

                else:
                    # Refine pixel_size
                    if pixel_size is None:
                        pixel_size = self._p.pixel_size

                    bounds = transform.array_bounds(def_h, def_w, def_tr)
                    dst_tr, out_w, out_h = warp.calculate_default_transform(
                        def_crs,
                        self._p.crs(),
                        def_w,
                        def_h,
                        *bounds,
                        resolution=pixel_size,
                    )

                vrt_options = {
                    "resampling": resampling,
                    "crs": self._p.crs(),
                    "transform": dst_tr,
                    "height": out_h,
                    "width": out_w,
                    "nodata": self._p.nodata,
                }
                if kind == "DEM":
                    vrt_options["dtype"] = "float32"

                with WarpedVRT(raster_ds, **vrt_options) as vrt:
                    # At this point 'vrt' is a full dataset with dimensions,
                    # CRS, and spatial extent matching 'vrt_options'.
                    rio_shutil.copy(vrt, out_path, driver="vrt")

        return out_path

    @staticmethod
    def collocate_bands(bands: dict, reference: xr.DataArray = None) -> dict:
        """
        Collocate all bands from a dict if needed (if a raster shape is different)

        Args:
            bands (dict): Dict of bands to collocate if needed
            reference (xr.DataArray): Reference array

        Returns:
            dict: Collocated bands
        """
        for band_id, band_arr in bands.items():
            if reference is None:
                # If reference is not passed, use the first array
                # Don't collocate if same array
                reference = band_arr
            else:
                # To be sure, always collocate arrays, even if the size is the same
                # Indeed, a small difference in the coordinates will lead to empty arrays
                # So the bands MUST BE exactly aligned
                bands[band_id] = rasters.collocate(reference, band_arr)

        return bands

    def orthorectify(
        self,
        src_xda: xr.DataArray,
        dem_path: str,
        ortho_path: AnyPathStrType,
        pixel_size: float = None,
        **kwargs,
    ) -> xr.DataArray:
        """
        Reproject using RPCs (cannot use another pixel size than src to ensure RPCs are valid)

        Args:
            src_xda (xr.DataArray): Array to reproject
            dem_path (str): DEM path
            ortho_path (AnyPathStrType): Ortho path
            pixel_size (float): Pixel size

        Returns:
            xr.DataArray: Reprojected array
        """
        if pixel_size is None:
            pixel_size = self._p.pixel_size

        kw = utils._prune_keywords(["nodata", "num_threads"], **kwargs)
        resampling = kw.pop("resampling", self._p.band_resampling)
        vcrs = kw.pop("vcrs", os.getenv(DEM_VCRS))

        dst_nodata = kwargs.pop("nodata", self._p._raw_nodata)

        out_xda = rasters.reproject(
            src_xda.compute(),
            dem_path=dem_path,
            pixel_size=pixel_size,
            dst_crs=self._p.crs(),
            resampling=resampling,
            nodata=dst_nodata,
            num_threads=perf.get_max_cores(),
            extent=self._p.extent(),
            vcrs=vcrs,
            **kw,
        ).rename(f"Reprojected stack of {self._p.name}")

        if "long_name" in kw:
            out_xda.attrs["long_name"] = kw["long_name"]
        elif kw.get("band") == PAN:
            out_xda.attrs["long_name"] = "PAN"
        else:
            out_xda.attrs["long_name"] = self._p.get_bands_names()

        utils.write(
            out_xda,
            ortho_path,
            dtype=np.float32,
            nodata=dst_nodata,
            tags=kw.get("tags"),
            predictor=kw.get("predictor"),
        )
        return out_xda

    def warp_band(
        self,
        band_path: AnyPathStrType,
        reproj_path: AnyPathStrType,
        pixel_size: float = None,
    ) -> None:
        """
        Warp band to UTM

        Args:
            band_path (AnyPathStrType): Band path to warp
            reproj_path (AnyPathStrType): Path where to write the reprojected band
            pixel_size (int): Band pixel size in meters

        """
        # Do not warp if existing file
        if reproj_path.is_file():
            return

        if not pixel_size:
            pixel_size = self._p.pixel_size

        LOGGER.info(
            f"Warping {path.get_filename(band_path)} to UTM with a {pixel_size} m pixel size."
        )

        # Read band
        with rasterio.open(str(band_path)) as src:
            # Calculate transform
            utm_tr, utm_w, utm_h = warp.calculate_default_transform(
                src.crs,
                self._p.crs(),
                src.width,
                src.height,
                *src.bounds,
                resolution=pixel_size,
            )

            try:
                tile_size = int(os.getenv(TILE_SIZE, DEFAULT_TILE_SIZE))
            except ValueError:
                tile_size = 2048

            vrt_options = {
                "crs": self._p.crs(),
                "transform": utm_tr,
                "height": utm_h,
                "width": utm_w,
                # TODO: go nearest to speed up results?
                "resampling": Resampling.bilinear,
                "nodata": self._p._raw_nodata,
                # Float32 is the max possible
                "warp_mem_limit": 32 * tile_size**2 / 1e6,
                "dtype": src.meta["dtype"],
                "num_threads": perf.get_max_cores(),
            }
            with (
                rasterio.Env(
                    **{"GDAL_NUM_THREADS": "ALL_CPUS", "NUM_THREADS": "ALL_CPUS"}
                ),
                WarpedVRT(src, **vrt_options) as vrt,
            ):
                LOGGER.debug(f"Writing warped band to {reproj_path}")
                rio_shutil.copy(vrt, reproj_path, driver="vrt")
