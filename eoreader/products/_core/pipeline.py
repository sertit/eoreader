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
"""Load and stack pipeline for a product.

Band classification, spectral indices, DEM loading (slope and hillshade
included), exogenous data, cloud/mask loading, stack writing and attribute
updates. Band reordering stays in ``Product``.
"""

from __future__ import annotations

import logging
import os
from typing import TYPE_CHECKING

import numpy as np
import validators
import xarray as xr
from rasterio.enums import Resampling
from sertit import AnyPath, misc, rasters, types
from sertit.types import AnyPathStrType, AnyXrDataStructure

from eoreader import EOREADER_NAME, utils
from eoreader.bands import (
    DEM,
    HILLSHADE,
    NEEDED_BANDS,
    SLOPE,
    BandNames,
    compute_index,
    is_clouds,
    is_dem,
    is_index,
    is_mask,
    is_s2_l2a_specific_band,
    is_sar_band,
    is_spectral_band,
    to_str,
)
from eoreader.env_vars import DEM_PATH
from eoreader.exceptions import InvalidBandError, InvalidIndexError, InvalidTypeError
from eoreader.keywords import DEM_KW, EXO_KW, HILLSHADE_KW, SLOPE_KW
from eoreader.products._core.sensors import SensorType

if TYPE_CHECKING:
    from eoreader.products.product import Product

LOGGER = logging.getLogger(EOREADER_NAME)


class LoadPipeline:
    """Load and stack pipeline for a product."""

    def __init__(self, product: Product) -> None:
        self._p = product

    def load(
        self,
        bands: list | BandNames | str,
        pixel_size: float = None,
        size: list | tuple = None,
        **kwargs,
    ) -> xr.Dataset:
        """
        Open the bands and compute the wanted index
        (see :meth:`Product.load`).
        """
        if not pixel_size and "resolution" in kwargs:
            raise TypeError(
                "'resolution' has been deprecated in favor of 'pixel_size' to avoid confusion. Removed since 0.22.0."
            )

        # Set the default pixel size if nothing is specified
        if pixel_size is None:
            if size is None:
                pixel_size = self._p.pixel_size
            else:
                # Assume square pixel size
                pixel_size = self._p._pixel_size_from_img_size(size, **kwargs)[0]

        # Check if all bands are valid
        bands = self._p.to_band(bands)

        for band in bands:
            assert self._p.has_band(band), (
                f"{self._p.name} has not a {to_str(band)[0]} band."
            )

        # Load bands (only once! and convert the bands to be loaded to correct format)
        unique_bands = misc.unique(bands)
        band_xds = self._load(unique_bands, pixel_size, size, **kwargs)

        # Rename all bands and add attributes
        for key, val in band_xds.items():
            band_xds[key] = self.update_attrs(val, key, **kwargs)

        # Update stack's attributes
        if len(band_xds) > 0:
            band_xds = self.update_attrs(band_xds, band_xds.keys(), **kwargs)

        return band_xds

    def _load(
        self,
        bands: list,
        pixel_size: float = None,
        size: list | tuple = None,
        **kwargs,
    ) -> xr.Dataset:
        """
        Core function loading optical data bands

        Args:
            bands (list): Band list
            pixel_size (float): Pixel size of the band, in meters
            size (tuple | list): Size of the array (width, height). Not used if pixel_size is provided.
            kwargs: Other arguments used to load bands

        Returns:
            xr.Dataset: Dataset with a variable per band
        """
        band_list = []
        index_list = []
        dem_list = []
        clouds_list = []
        mask_list = []
        s2_l2a_list = []

        # We get and remove the dict to avoid interference
        exo_dict = kwargs.pop(EXO_KW, None)

        # Check if everything is valid
        for band in bands:
            if is_index(band):
                if self._p._has_index(band):
                    index_list.append(band)
                else:
                    raise InvalidIndexError(
                        f"{band} cannot be computed from {self._p.condensed_name}."
                    )
            elif is_sar_band(band):
                if self._p.sensor_type == SensorType.SAR:
                    if not self._p.has_band(band):
                        raise InvalidBandError(
                            f"{band} cannot be retrieved from {self._p.condensed_name}"
                        )
                    else:
                        band_list.append(band)
                else:
                    raise TypeError(
                        f"You should ask for Optical bands as {self._p.name} is an optical product."
                    )
            elif is_spectral_band(band):
                if self._p.sensor_type == SensorType.OPTICAL:
                    if self._p.has_band(band):
                        band_list.append(band)
                    else:
                        raise InvalidBandError(
                            f"{band} cannot be retrieved from {self._p.condensed_name}."
                        )
                else:
                    raise TypeError(
                        f"You should ask for SAR bands as {self._p.name} is a SAR product."
                    )
            elif is_dem(band):
                dem_list.append(band)
            elif is_clouds(band):
                if self._p.sensor_type == SensorType.OPTICAL:
                    clouds_list.append(band)
                else:
                    raise TypeError(
                        f"You cannot ask for cloud bands as {self._p.name} is a SAR product."
                    )
            elif is_mask(band):
                if self._p.sensor_type == SensorType.OPTICAL:
                    mask_list.append(band)
                else:
                    raise TypeError(
                        f"You cannot ask for mask bands as {self._p.name} is a SAR product."
                    )
            elif is_s2_l2a_specific_band(band):
                if self._p.product_type.name == "L2A":
                    s2_l2a_list.append(band)
                else:
                    raise TypeError(
                        f"You cannot ask for Sentinel-2-L2A specific bands as {self._p.name} is not a Sentinel-2 L2A product."
                    )

        # Check if DEM is set and exists
        if dem_list:
            self.check_dem_path(bands, **kwargs)

        # Get all bands to be open
        bands_to_load = band_list.copy()
        for idx in index_list:
            bands_to_load += NEEDED_BANDS[idx]

        # Load band arrays (only keep unique bands: open them only one time!)
        unique_bands = misc.unique(bands_to_load)
        bands_dict = {}
        if unique_bands:
            LOGGER.debug(f"Loading bands {to_str(unique_bands)}")
            loaded_bands = self._p._load_bands(
                unique_bands, pixel_size=pixel_size, size=size, **kwargs
            )

            # Compute index (they preserve the nodata)
            if index_list:
                # Collocate bands before indices to ensure the same size to perform operations between bands
                loaded_bands = self._p._collocate_bands(loaded_bands)

                LOGGER.debug(f"Loading indices {to_str(index_list)}")
                bands_dict.update(
                    self.load_spectral_indices(
                        index_list,
                        loaded_bands,
                        pixel_size=pixel_size,
                        size=size,
                        **kwargs,
                    )
                )

            # Add bands
            bands_dict.update({band: loaded_bands[band] for band in band_list})

        # Add DEM
        if dem_list:
            LOGGER.debug(f"Loading DEM bands {to_str(dem_list)}")
            bands_dict.update(
                self.load_dem(dem_list, pixel_size=pixel_size, size=size, **kwargs)
            )

        # Add Clouds
        if clouds_list:
            LOGGER.debug(f"Loading Cloud bands {to_str(clouds_list)}")
            bands_dict.update(
                self._p._load_clouds(
                    clouds_list, pixel_size=pixel_size, size=size, **kwargs
                )
            )

        # Add Masks
        if mask_list:
            LOGGER.debug(f"Loading mask bands {to_str(mask_list)}")
            bands_dict.update(
                self._p._load_masks(
                    mask_list, pixel_size=pixel_size, size=size, **kwargs
                )
            )

        # Add Sentinel-2 L2A specific bands
        if s2_l2a_list:
            LOGGER.debug(f"Loading Sentinel-2 L2A specific bands {to_str(s2_l2a_list)}")
            bands_dict.update(
                self._p._load_s2_l2a_bands(
                    s2_l2a_list, pixel_size=pixel_size, size=size, **kwargs
                )
            )

        # Manage the case of arrays with different sizes -> collocate arrays if needed
        bands_dict = self._p._collocate_bands(bands_dict)

        # Create a dataset (only after collocation)
        coords = None
        if bands_dict:
            # Cannot use the first band because of S2 masks
            # (they have associated bands -> i.e. DEFECT_RED instead of DEFECT)
            first_band = list(bands_dict.keys())[0]
            coords = bands_dict[first_band].coords

        # Make sure the dataset has the bands in the order asked by the user (given by bands and potentially associated_bands)
        # -> re-order the input dict
        bands_dict = self._p._reorder_loaded_bands_like_input(
            bands, bands_dict, **kwargs
        )

        # Load, collocate and add exogenous data layers
        if exo_dict:
            LOGGER.info("Loading exogenous bands")
            exo_band_dict = self.load_exo(
                exo_dict, pixel_size=pixel_size, size=size, **kwargs
            )
            bands_dict.update(exo_band_dict)
            bands_dict = self._p._collocate_bands(bands_dict)

        # Build and return xarray dataset
        return xr.Dataset(
            bands_dict,
            coords=coords,
        )

    def _load_raster_bands(
        self,
        bands: list,
        ref_arr: xr.DataArray | None = None,
        nodata_policy: bool = False,
        pixel_size: float = None,
        size: list | tuple = None,
        **kwargs,
    ) -> dict:
        """
        Load cloud or mask files as xarrays, reading them from the disk cache
        when already written.

        Args:
            bands (list): List of the wanted bands
            ref_arr (xr.DataArray): Reference array, on which the mask will be applied
            nodata_policy (bool): If True (masks), write the arrays on disk with
                their encoding dtype and _FillValue; if False (clouds), write
                them as-is
            pixel_size (int): Band pixel size in meters
            size (tuple | list): Size of the array (width, height). Not used if pixel_size is provided.
            kwargs: Additional arguments
        Returns:
            dict: Dictionary {band_name, band_xarray}
        """
        if ref_arr is not None:
            pixel_size = ref_arr.rst.res
            size = None

        band_dict = {}
        if bands:
            # First, try to open the cloud band written on disk
            bands_to_load = []
            for band in bands:
                raster_path, raster_exists = self._p._is_existing(
                    self._p.get_band_file_name(band, pixel_size, size, **kwargs)
                )
                if raster_exists:
                    raster_arr = utils.read(raster_path)
                    if ref_arr is not None:
                        raster_arr = rasters.collocate(ref_arr, raster_arr)
                    band_dict[band] = raster_arr
                else:
                    bands_to_load.append(band)

            # Then load other bands that haven't been loaded before
            open_bands = self._p._open_masks if nodata_policy else self._p._open_clouds
            loaded_bands = open_bands(bands_to_load, pixel_size, size, **kwargs)

            # Write them on disk
            for band_id, raster_arr in loaded_bands.items():
                if ref_arr is not None:
                    raster_arr = rasters.collocate(ref_arr, raster_arr)

                raster_path = self._p.get_band_path(
                    band_id, pixel_size, size, writable=True, **kwargs
                )
                raster_arr = utils.write_path_in_attrs(raster_arr, raster_path)
                if nodata_policy:
                    utils.write(
                        raster_arr,
                        raster_path,
                        dtype=raster_arr.encoding["dtype"],  # This field is mandatory
                        nodata=raster_arr.encoding.get("_FillValue"),
                    )
                else:
                    utils.write(raster_arr, raster_path)

            # Merge the dict
            band_dict.update(loaded_bands)

        return band_dict

    def load_spectral_indices(
        self,
        index_list: list,
        loaded_bands: dict,
        pixel_size: float | tuple = None,
        size: list | tuple = None,
        **kwargs,
    ) -> dict:
        """
        Load spectral indices as xarrays.

        Args:
            index_list (list): List of the wanted spectral indices
            loaded_bands (dict): Loaded bands, used to compute the indices
            pixel_size (int): Band pixel size in meters
            size (tuple | list): Size of the array (width, height). Not used if pixel_size is provided.
            kwargs: Additional arguments
        Returns:
            dict: Dictionary {band_name, band_xarray}
        """
        band_dict = {}
        for idx in index_list:
            idx_path, idx_exists = self._p._is_existing(
                self._p.get_band_file_name(
                    idx, pixel_size=pixel_size, size=size, **kwargs
                )
            )
            if idx_exists:
                band_dict[idx] = utils.read(idx_path)
            else:
                idx_arr = compute_index(index=idx, bands=loaded_bands, **kwargs).rename(
                    idx
                )
                idx_arr.attrs["long_name"] = idx

                # Write on disk
                idx_arr = utils.write_path_in_attrs(idx_arr, idx_path)
                utils.write(idx_arr, idx_path)
                band_dict[idx] = idx_arr

        return band_dict

    def load_dem(
        self,
        band_list: list,
        pixel_size: float = None,
        size: list | tuple = None,
        **kwargs,
    ) -> dict:
        """
        Load bands as numpy arrays with the same pixel size (and same metadata).

        Args:
            band_list (list): List of the wanted bands
            pixel_size (int): Band pixel size in meters
            size (tuple | list): Size of the array (width, height). Not used if pixel_size is provided.
            kwargs: Other arguments used to load bands
        Returns:
            dict: Dictionary {band_name, band_xarray}
        """
        dem_bands = {}
        if band_list:
            dem_path = os.environ.get(DEM_PATH)  # We already checked if it exists
            for band in band_list:
                assert is_dem(band)
                if band == DEM:
                    band_path = self._p._warp_dem(
                        kwargs.get(DEM_KW, dem_path),
                        pixel_size=pixel_size,
                        size=size,
                        **kwargs,
                    )
                elif band == SLOPE:
                    band_path = self._p._compute_slope(
                        kwargs.get(SLOPE_KW, dem_path),
                        pixel_size=pixel_size,
                        size=size,
                        **kwargs,
                    )
                elif band == HILLSHADE:
                    band_path = self._p._compute_hillshade(
                        kwargs.get(HILLSHADE_KW, dem_path),
                        pixel_size=pixel_size,
                        size=size,
                        **kwargs,
                    )
                else:
                    raise InvalidTypeError(f"Unknown DEM band: {band}")

                dem_name = to_str(band)[0]
                dem_arr = utils.read(
                    band_path, pixel_size=pixel_size, size=size
                ).rename(dem_name)
                dem_arr.attrs["long_name"] = dem_name
                dem_bands[band] = dem_arr

        return dem_bands

    def load_exo(
        self,
        exo_dict: dict,
        pixel_size: float = None,
        size: list | tuple = None,
        **kwargs,
    ) -> dict:
        """
        Load bands as numpy arrays with the same pixel size (and same metadata).

        Args:
            exo_list (list): List of the exogenous data layer to load
            pixel_size (int): Band pixel size in meters
            size (tuple | list): Size of the array (width, height). Not used if pixel_size is provided.
            kwargs: Other arguments used to load bands
        Returns:
            dict: Dictionary {band_name, band_xarray}
        """
        default_resampler = Resampling.bilinear
        exo_bands = {}
        if exo_dict:
            for exo_key in exo_dict:
                exo_data = exo_dict[exo_key]
                LOGGER.debug(f"EXO data info: {exo_key} ; {exo_data}")
                # Resampling method (to adapt data sampling)
                resampling = exo_data.get("resampler", default_resampler)
                if resampling is None:
                    resampling = default_resampler
                else:
                    try:
                        resampling = Resampling(resampling)
                    except ValueError:
                        resampling = getattr(Resampling, resampling)

                # Select band index (to manage multi layer data)
                band_idxs = [1]
                if "bandnumber" in exo_data:
                    band_idxs = [int(exo_data["bandnumber"])]
                # Warp the data as vrt
                exo_path = self._p._warp_exo(
                    exo_data["path"],
                    pixel_size=pixel_size,
                    size=size,
                    resampling=resampling,
                    **kwargs,
                )
                # Actually load the data layer
                exo_name = str(exo_key)
                exo_arr = utils.read(
                    exo_path,
                    pixel_size=pixel_size,
                    size=size,
                    resampling=resampling,
                    indexes=band_idxs,
                ).rename(exo_name)
                exo_arr.attrs["long_name"] = exo_name
                exo_bands[exo_key] = exo_arr
        return exo_bands

    def stack(
        self,
        bands: list,
        pixel_size: float = None,
        size: list | tuple = None,
        stack_path: AnyPathStrType = None,
        save_as_int: bool = False,
        **kwargs,
    ) -> xr.DataArray:
        """
        Stack bands and index of a product (see :meth:`Product.stack`).
        """
        # Manage already existing stack on disk
        if stack_path:
            stack_path = AnyPath(stack_path)
            if stack_path.is_file():
                stack = utils.read(stack_path, pixel_size=pixel_size, size=size)
                stack = self.update_attrs(stack, bands, **kwargs)
                return stack
            else:
                os.makedirs(str(stack_path.parent), exist_ok=True)

        bands = self._p.to_band(bands)

        # Pop driver kwarg (only used for writing)
        driver = kwargs.pop("driver", None)

        # Load bands and create the stack
        band_xds = self.load(bands, pixel_size=pixel_size, size=size, **kwargs)
        stack, dtype = utils.stack(band_xds, **kwargs)

        # Update stack's attributes
        stack = self.update_attrs(stack, band_xds.keys(), **kwargs)

        # Write on disk
        if stack_path:
            LOGGER.debug("Saving stack")
            # Convert to uint16 only for the stack written on disk
            # (sadly we have to restack the dataset a second time...)
            stack_to_save = None
            if save_as_int:
                stack_to_save, dtype = utils.convert_to_uint16(band_xds)
                if dtype == np.uint16:
                    stack_to_save, _ = utils.stack(
                        band_xds, dtype=dtype, nodata=rasters.UINT16_NODATA, **kwargs
                    )
                    stack_to_save = self.update_attrs(
                        stack_to_save, band_xds.keys(), **kwargs
                    )

            if stack_to_save is None:
                stack_to_save = stack

            stack_to_save = utils.write_path_in_attrs(stack_to_save, stack_path)
            utils.write(
                stack_to_save,
                stack_path,
                dtype=dtype,
                nodata=kwargs.pop("nodata", rasters.get_nodata_value_from_dtype(dtype)),
                driver=driver,
                **kwargs,
            )

        return stack

    def update_attrs(
        self, xarr: AnyXrDataStructure, bands: list, **kwargs
    ) -> xr.DataArray:
        """
        Update attributes of the given array
        Args:
            xarr (AnyXrDataStructure): Array whose attributes need an update
            bands (list): Bands
        Returns:
            xr.DataArray: Updated array
        """
        # Clean attributes, we don't want to pollute our attributes by default ones (not deterministic)
        # Are we sure of that?
        path = xarr.attrs.pop("path", None)
        xarr.attrs = {}
        if path is not None:
            xarr.attrs["path"] = path

        long_name = xarr.attrs.get("long_name")
        if not long_name:
            bands = types.make_iterable(bands)
            long_name = to_str(bands)
            xr_name = "_".join(long_name)
            attr_name = " ".join(long_name)
        else:
            attr_name = long_name
            xr_name = "_".join(long_name.split(" "))

        if isinstance(xarr, xr.DataArray):
            xarr = xarr.rename(xr_name)
        xarr.attrs["long_name"] = attr_name
        xarr.attrs["constellation"] = (
            self._p.constellation
            if isinstance(self._p.constellation, str)
            else self._p.constellation.value
        )
        xarr.attrs["constellation_id"] = self._p.constellation_id
        xarr.attrs["product_path"] = str(self._p.path)  # Convert to string
        xarr.attrs["product_name"] = self._p.name
        xarr.attrs["product_filename"] = self._p.filename
        xarr.attrs["instrument"] = (
            self._p.instrument
            if isinstance(self._p.instrument, str)
            else self._p.instrument.value
        )
        xarr.attrs["product_type"] = (
            self._p.product_type
            if isinstance(self._p.product_type, str)
            else self._p.product_type.value
        )
        xarr.attrs["acquisition_date"] = self._p.get_datetime(as_datetime=False)
        xarr.attrs["condensed_name"] = self._p.condensed_name
        od = self._p.get_orbit_direction()
        xarr.attrs["orbit_direction"] = od.value if od is not None else str(od)

        # kwargs attrs
        xarr = self._p._update_attrs_constellation_specific(xarr, bands, **kwargs)

        return xarr

    @staticmethod
    def check_dem_path(bands: list, **kwargs) -> None:
        """
        Check if DEM is set and exists if DEM bands are asked.

        Args:
            bands (list): List of the wanted bands
            kwargs: Other arguments used to load bands
        """
        if DEM_PATH not in os.environ:
            if (
                (DEM in bands and DEM_KW not in kwargs)
                or (SLOPE in bands and SLOPE_KW not in kwargs)
                or (HILLSHADE in bands and HILLSHADE_KW not in kwargs)
            ):
                raise ValueError(
                    f"DEM path not set, unable to compute DEM bands! "
                    f"Please set the environment variable {DEM_PATH} or a DEM keyword."
                )
        else:
            dem_path = os.environ.get(DEM_PATH)
            # URLs and file paths are required
            if not validators.url(dem_path):
                dem_path = AnyPath(dem_path)
                if not dem_path.is_file():
                    raise FileNotFoundError(
                        f"{dem_path} is not a file! "
                        f"Please set the environment variable {DEM_PATH} to an existing file."
                    )
