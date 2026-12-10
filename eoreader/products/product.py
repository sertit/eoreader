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
"""Product, superclass of all EOReader satellite products"""

# pylint: disable=W0107
from __future__ import annotations

import contextlib
import datetime as dt
import functools
import gc
import logging
import os
import tempfile
from abc import abstractmethod
from enum import unique

import geopandas as gpd
import numpy as np
import validators
import xarray as xr
from affine import Affine
from lxml import etree, html
from rasterio.crs import CRS
from rasterio.enums import Resampling
from sertit import (
    AnyPath,
    files,
    path,
    rasters,
    strings,
    types,
)
from sertit.misc import ListEnum
from sertit.types import AnyPathStrType, AnyPathType, AnyXrDataStructure

from eoreader import EOREADER_NAME, cache, utils
from eoreader.bands import (
    HILLSHADE,
    SLOPE,
    BandNames,
    indices,
    is_clouds,
    is_dem,
    is_index,
    is_mask,
    is_s2_l2a_specific_band,
    to_band,
    to_str,
)
from eoreader.env_vars import (
    DEM_PATH,
)
from eoreader.exceptions import (
    InvalidProductError,
    InvalidTypeError,
    UnhandledArchiveError,
)
from eoreader.keywords import DEM_KW
from eoreader.products._core.files import ProductFileAccess
from eoreader.products._core.geometry import ProductGeometry
from eoreader.products._core.metadata import ProductMetadata
from eoreader.products._core.paths import ProductPaths
from eoreader.products._core.pipeline import LoadPipeline
from eoreader.products._core.sensors import SensorType
from eoreader.reader import Constellation, Reader
from eoreader.stac import StacItem
from eoreader.utils import qck_wrapper, simplify

LOGGER = logging.getLogger(EOREADER_NAME)
PRODUCT_FACTORY = Reader()


@unique
class OrbitDirection(ListEnum):
    """
    Orbit Direction
    """

    ASCENDING = "ASCENDING"
    """Ascending sensing orbit direction"""

    DESCENDING = "DESCENDING"
    """Descending sensing orbit direction"""

    UNKNOWN = "UNKNOWN"
    """Unknown orbit direction"""


class Product:
    """Super class of EOReader Products"""

    def __init__(
        self,
        product_path: AnyPathStrType,
        archive_path: AnyPathStrType = None,
        output_path: AnyPathStrType = None,
        remove_tmp: bool = False,
        **kwargs,
    ) -> None:
        self.needs_extraction = True
        """Does this product need to be extracted to be processed? (:code:`True` by default)."""

        self.path = AnyPath(product_path)
        if (
            not validators.url(str(self.path))
            and "item" not in kwargs
            and not self.path.exists()
        ):
            raise FileNotFoundError(f"{product_path} doesn't exist!")
        """Usable path to the product, either extracted or archived path, according to the satellite."""

        self.filename = path.get_filename(self.path)
        """Product filename"""

        self._use_filename = False
        self.name = None
        """Product true name (as specified in the metadata)"""

        self.split_name = None
        """
        Split name, to retrieve every information from its true name (dates, tile, product type...).
        """

        self.archive_path = AnyPath(archive_path) if archive_path else self.path
        """
        Archive path, same as the product path if not specified.
        Useful when you want to know where both the extracted and archived version of your product are stored.
        """

        self.is_archived = self.path.is_file()
        """
        Is the current product archived?
        (a product is considered as archived if its path is a file).
        """

        # The output will be given later
        self._tmp_output = None
        self._output = None
        self._remove_tmp_process = remove_tmp

        # Get the product date and datetime
        self.date = None
        """Acquisition date."""

        self.datetime = None
        """Acquisition datetime."""

        self.tile_name = None
        """Tile if possible (for data that can be stacked, for example S2 and Landsat)."""

        self.sensor_type = None
        """Sensor type, SAR or optical."""

        self.product_type = None
        """Product type, satellite-related field, such as L1C or L2A for Sentinel-2 data."""

        self.instrument = None
        """Product instrument, such as MSI for Sentinel-2 data."""

        self.bands = None
        """
        Band mapping between band names such as
        :code:`GREEN` and real band numbers such as :code:`03` for Sentinel-2.
        """

        self.is_reference = False
        """If the product is a reference, used for algorithms that need pre and post data, such as fire detection."""

        self.corresponding_ref = []
        """The corresponding reference products to the current one
         (if the product is not a reference but has reference data corresponding to it).
         A list to handle multiple references in case of non-stackable products (S3, S1...)"""

        self.nodata = -9999
        """ Product nodata, set to -9999 by default """

        self._raw_nodata = 0
        """
        Nodata of raw bands. 
        Not useful except for products with non usable default bands, 
        such as non-ortho optical VHR data or GEC SAR data (they will override this value if needed)
        """

        # Mask values
        self._mask_true = 1
        self._mask_false = 0
        self._mask_nodata = 255

        self.constellation = kwargs.get(
            "constellation", self._get_constellation_dummy()
        )
        """Product constellation, such as Sentinel-2"""

        # Set the resolution, needs to be done when knowing the product type
        self.resolution = None
        """
        Default resolution in meters of the current product.
        For SAR product, we use Ground Range resolution as we will automatically orthorectify the tiles.
        """

        self.pixel_size = None
        """
        For SAR data, it is important to distinguish (square) pixel spacing from actual resolution.
        (see `this <https://natural-resources.canada.ca/maps-tools-publications/satellite-elevation-air-photos/spatial-resolution-pixel-size-scale>` for more information).
        For optical data, those two terms have usually the same meaning (for a fully zoomed raster).
        """

        self.condensed_name = None
        """
        Condensed name, the filename with only useful data to keep the name unique
        (ie. :code:`20191215T110441_S2_30TXP_L2A_122756`).
        Used to shorten names and paths.
        """

        self.constellation_id = None
        """Constellation ID, i.e. :code:`S2` for :code:`Sentinel-2`"""

        self.is_ortho = True
        """True if the images are orthorectified and the footprint is retrieved easily."""

        self.is_stacked = False
        """True if the bands are stacked (like for VHR data)."""

        self.band_resampling = utils.get_band_resampling()
        """Band resampling (default: bilinear). Overridden by the env variable "EOREADER_BAND_RESAMPLING", if existing and valid."""

        self._stac = None
        self._footprint_dezoom = 10

        # Manage output
        if output_path:
            self._tmp_output = None
            self._output = AnyPath(output_path)
        else:
            self._tmp_output = tempfile.TemporaryDirectory()
            self._output = AnyPath(self._tmp_output.name)

        # Temporary file path (private)
        self._tmp_process = self._output.joinpath("tmp")
        os.makedirs(self._tmp_process, exist_ok=True)

        self._files = ProductFileAccess(self)
        self._metadata = ProductMetadata(self)
        self._paths = ProductPaths(self)
        self._geometry = ProductGeometry(self)
        self._pipeline = LoadPipeline(self)

        # Pre initialization
        self._pre_init(**kwargs)

        # Only compute data if OK (for now OK is extracted if needed)
        if self.is_archived and self.needs_extraction:
            raise UnhandledArchiveError(
                f"{self.filename} needs to be extracted to be used!"
            )
        else:
            # Get the product real name
            self.name = self._get_name()
            self.split_name = self._get_split_name()

            # Get the products date and datetime
            self.datetime = self.get_datetime(as_datetime=True)
            self.date = self.get_date(as_date=True)

            # Constellation and satellite ID
            if not self.constellation:
                self.constellation = self._get_constellation()
                if self.constellation is None:
                    raise InvalidProductError(
                        f"Impossible to set a constellation to the given product! {self.name}"
                    )

            self.constellation_id = (
                self.constellation
                if isinstance(self.constellation, str)
                else self.constellation.name
            )
            self._set_instrument()

            # Post initialization
            self._post_init(**kwargs)

            # Set product type, needs to be done after the post-initialization
            self._set_product_type()

            # Set the pixel size, needs to be done when knowing the product type
            self._set_pixel_size()

            self._map_bands()

            # Condensed name
            self.condensed_name = self._get_condensed_name()

            # Once we get the condensed name, move the temporary folder in order to have its correct name
            # This is to avoid a meaningless tmp folder (tmp_None) if the output is given directly in the init of the product
            self._move_tmp_process(f"tmp_{self.condensed_name}")

    def __enter__(self):
        return self

    def __exit__(self, *args, **kwargs):
        self.close()

    def __del__(self):
        """Cleaning up _tmp directory"""
        self.close()

    def close(self):
        """Clean everything when a product is closed."""
        self.clear()

        # -- Remove temp folders
        with contextlib.suppress(AttributeError):
            if self._tmp_output:
                self._tmp_output.cleanup()

            elif (
                self._remove_tmp_process
                and self._tmp_process is not None
                and self._tmp_process.exists()
            ):
                files.remove(self._tmp_process)

    @abstractmethod
    def _pre_init(self, **kwargs) -> None:
        """
        Function used to pre_init the products
        (setting needs_extraction and so on)
        """
        raise NotImplementedError

    @abstractmethod
    def _post_init(self, **kwargs) -> None:
        """
        Function used to post_init the products
        (setting sensor type, band names and so on)
        """
        raise NotImplementedError

    @cache
    @simplify
    def footprint(self) -> gpd.GeoDataFrame:
        """
        Get real UTM footprint of the products (without nodata, i.e. the useful area)

        .. code-block:: python

            >>> from eoreader.reader import Reader
            >>> path = r"S2A_MSIL1C_20200824T110631_N0209_R137_T30TTK_20200824T150432.SAFE.zip"
            >>> prod = Reader().open(path)
            >>> prod.footprint()
               index                                           geometry
            0      0  POLYGON ((199980.000 4500000.000, 199980.000 4...

        Returns:
            gpd.GeoDataFrame: Footprint as a GeoDataFrame
        """
        raise NotImplementedError

    @cache
    @abstractmethod
    def extent(self) -> gpd.GeoDataFrame:
        """
        Get UTM extent of the tile

        .. code-block:: python

            >>> from eoreader.reader import Reader
            >>> path = r"S2A_MSIL1C_20200824T110631_N0209_R137_T30TTK_20200824T150432.SAFE.zip"
            >>> prod = Reader().open(path)
            >>> prod.extent()
                                                        geometry
            0  POLYGON ((309780.000 4390200.000, 309780.000 4...

        Returns:
            gpd.GeoDataFrame: Extent in UTM
        """
        return self._geometry.extent()

    @cache
    def centroid(self, in_wgs84=False) -> gpd.GeoDataFrame:
        """
        Get centroid of the product (based on the extent and not the footprint, for speed)

        .. code-block:: python

            >>> from eoreader.reader import Reader
            >>> path = r"S2A_MSIL1C_20200824T110631_N0209_R137_T30TTK_20200824T150432.SAFE.zip"
            >>> prod = Reader().open(path)
            >>> prod.centroid()
            0  POINT (309780.000 4390200.000)
            dtype: geometry
        Returns:
            gpd.GeoDataFrame: Centroid in UTM
        """
        return self._geometry.centroid(in_wgs84)

    @cache
    @abstractmethod
    def crs(self) -> CRS:
        """
        Get UTM projection of the tile

        .. code-block:: python

            >>> from eoreader.reader import Reader
            >>> path = r"S2A_MSIL1C_20200824T110631_N0209_R137_T30TTK_20200824T150432.SAFE.zip"
            >>> prod = Reader().open(path)
            >>> prod.crs()
            CRS.from_epsg(32630)

        Returns:
            crs.CRS: CRS object
        """
        raise NotImplementedError

    @abstractmethod
    def _map_bands(self):
        """
        Map bands
        """
        raise NotImplementedError

    def _get_band_folder(self, writable: bool = False) -> AnyPathType:
        """See `ProductPaths.band_folder`."""
        return self._paths.band_folder(writable)

    @abstractmethod
    def _set_pixel_size(self) -> None:
        """
        Set product default pixel size (in meters)
        """
        raise NotImplementedError

    @abstractmethod
    def _set_product_type(self) -> None:
        """
        Set product type
        """
        raise NotImplementedError

    @abstractmethod
    def _set_instrument(self) -> None:
        """
        Set product type
        """
        raise NotImplementedError

    @classmethod
    def _get_constellation(cls) -> Constellation:
        return cls._get_constellation_dummy(raise_ex=True)

    @classmethod
    def _get_constellation_dummy(cls, raise_ex: bool = False) -> Constellation:
        try:
            class_module = cls.__module__.split(".")[-1]
            constellation_id = class_module.replace("_product", "").upper()
            const = getattr(Constellation, constellation_id)
        except AttributeError as ex:
            if raise_ex:
                raise ex
            else:
                const = None

        # In Dummy, don't set generic constellations!
        if const not in Constellation.get_real_constellations():
            const = None

        return const

    def _get_name(self) -> str:
        """
        Set product real name from metadata

        Returns:
            str: True name of the product (from metadata)
        """
        if (
            self._use_filename
            and self.constellation
            and Reader().valid_name(self.path, self.constellation)
        ):
            name = self.filename
        else:
            name = self._get_name_constellation_specific()

        return name

    @abstractmethod
    def _get_name_constellation_specific(self) -> str:
        """
        Set product real name from metadata

        Returns:
            str: True name of the product (from metadata)
        """
        raise NotImplementedError

    @abstractmethod
    def _get_condensed_name(self) -> str:
        """
        Set product condensed name.

        Returns:
            str: Condensed name
        """
        raise NotImplementedError

    def _get_split_name(self) -> list:
        """
        Get split name (removing empty strings by precaution, especially for S1 and S3 data)

        Returns:
            list: Split product name
        """
        return utils.get_split_name(self.name)

    @abstractmethod
    def get_datetime(self, as_datetime: bool = False) -> str | dt.datetime:
        """
        Get the product's acquisition datetime, with format :code:`YYYYMMDDTHHMMSS` <-> :code:`%Y%m%dT%H%M%S`

        .. code-block:: python

            >>> from eoreader.reader import Reader
            >>> path = r"S2A_MSIL1C_20200824T110631_N0209_R137_T30TTK_20200824T150432.SAFE.zip"
            >>> prod = Reader().open(path)
            >>> prod.get_datetime(as_datetime=True)
            datetime.datetime(2020, 8, 24, 11, 6, 31)
            >>> prod.get_datetime(as_datetime=False)
            '20200824T110631'

        Args:
            as_datetime (bool): Return the date as a datetime.datetime. If false, returns a string.

        Returns:
             str | dt.datetime: Its acquisition datetime
        """
        raise NotImplementedError

    def get_date(self, as_date: bool = False) -> str | dt.date:
        """
        Get the product's acquisition date.

        .. code-block:: python

            >>> from eoreader.reader import Reader
            >>> path = r"S2A_MSIL1C_20200824T110631_N0209_R137_T30TTK_20200824T150432.SAFE.zip"
            >>> prod = Reader().open(path)
            >>> prod.get_date(as_date=True)
            datetime.datetime(2020, 8, 24, 0, 0)
            >>> prod.get_date(as_date=False)
            '20200824'

        Args:
            as_date (bool): Return the date as a datetime.date. If false, returns a string.

        Returns:
            str: Its acquisition date
        """
        date = self.get_datetime().split("T")[0]

        if as_date:
            date = strings.str_to_date(date, date_format="%Y%m%d")

        return date

    @abstractmethod
    def get_default_band_path(self, **kwargs) -> AnyPathType:
        """
        Get the default band path (among the existing ones).

        Usually :code:`GREEN` band for optical data and the first existing one between :code:`VV` and :code:`HH` for SAR data.

        .. code-block:: python

            >>> from eoreader.reader import Reader
            >>> path = r"S2A_MSIL1C_20200824T110631_N0209_R137_T30TTK_20200824T150432.SAFE.zip"
            >>> prod = Reader().open(path)
            >>> prod.get_default_band_path()
            'zip+file://S2A_MSIL1C_20200824T110631_N0209_R137_T30TTK_20200824T150432.SAFE.zip!/S2A_MSIL1C_20200824T110631_N0209_R137_T30TTK_20200824T150432.SAFE/GRANULE/L1C_T30TTK_A027018_20200824T111345/IMG_DATA/T30TTK_20200824T110631_B03.jp2'

        Args:
            kwargs: Additional arguments

        Returns:
            AnyPathType: Default band path
        """
        raise NotImplementedError

    @abstractmethod
    def get_default_band(self) -> BandNames:
        """
        Get default band:
        Usually :code:`GREEN` band for optical data and the first existing one between :code:`VV` and :code:`HH` for SAR data.

        .. code-block:: python

            >>> from eoreader.reader import Reader
            >>> path = r"S2A_MSIL1C_20200824T110631_N0209_R137_T30TTK_20200824T150432.SAFE.zip"
            >>> prod = Reader().open(path)
            >>> prod.get_default_band()
            <SpectralBandNames.GREEN: 'GREEN'>


        Returns:
            BandNames: Default band
        """
        raise NotImplementedError

    @abstractmethod
    def get_existing_bands(self) -> list:
        """
        Return the existing bands.

        .. code-block:: python

            >>> from eoreader.reader import Reader
            >>> path = r"S2A_MSIL1C_20200824T110631_N0209_R137_T30TTK_20200824T150432.SAFE.zip"
            >>> prod = Reader().open(path)
            >>> prod.get_existing_bands()
            [<SpectralBandNames.CA: 'COASTAL_AEROSOL'>,
            <SpectralBandNames.BLUE: 'BLUE'>,
            <SpectralBandNames.GREEN: 'GREEN'>,
            <SpectralBandNames.RED: 'RED'>,
            <SpectralBandNames.VRE_1: 'VEGETATION_RED_EDGE_1'>,
            <SpectralBandNames.VRE_2: 'VEGETATION_RED_EDGE_2'>,
            <SpectralBandNames.VRE_3: 'VEGETATION_RED_EDGE_3'>,
            <SpectralBandNames.NIR: 'NIR'>,
            <SpectralBandNames.NNIR: 'NARROW_NIR'>,
            <SpectralBandNames.WV: 'WATER_VAPOUR'>,
            <SpectralBandNames.CIRRUS: 'CIRRUS'>,
            <SpectralBandNames.SWIR_1: 'SWIR_1'>,
            <SpectralBandNames.SWIR_2: 'SWIR_2'>]

        Returns:
            list: List of existing bands in the products
        """
        raise NotImplementedError

    @abstractmethod
    def get_existing_band_paths(self) -> dict:
        """
        Return the existing band paths (orthorectified if needed).

        .. code-block:: python

            >>> from eoreader.reader import Reader
            >>> path = r"S2A_MSIL1C_20200824T110631_N0209_R137_T30TTK_20200824T150432.SAFE.zip"
            >>> prod = Reader().open(path)
            >>> prod.get_existing_band_paths()
            {
                <SpectralBandNames.CA: 'COASTAL_AEROSOL'>: 'zip+file://S2A_MSIL1C_20200824T110631_N0209_R137_T30TTK_20200824T150432.SAFE.zip!/S2A_MSIL1C_20200824T110631_N0209_R137_T30TTK_20200824T150432.SAFE/GRANULE/L1C_T30TTK_A027018_20200824T111345/IMG_DATA/T30TTK_20200824T110631_B01.jp2',
                ...,
                <SpectralBandNames.SWIR_2: 'SWIR_2'>: 'zip+file://S2A_MSIL1C_20200824T110631_N0209_R137_T30TTK_20200824T150432.SAFE.zip!/S2A_MSIL1C_20200824T110631_N0209_R137_T30TTK_20200824T150432.SAFE/GRANULE/L1C_T30TTK_A027018_20200824T111345/IMG_DATA/T30TTK_20200824T110631_B12.jp2'
            }

        Returns:
            dict: Dictionary containing the path of each queried band
        """
        raise NotImplementedError

    def get_raw_band_paths(self, **kwargs) -> dict:
        """
        Return the raw band paths.

        Args:
            kwargs: Additional arguments

        Returns:
            dict: Dictionary containing the path of each queried band
        """
        return self.get_existing_band_paths()

    @abstractmethod
    def get_band_paths(
        self, band_list: list, pixel_size: float = None, **kwargs
    ) -> dict:
        """
        Return the paths of required bands.

        .. code-block:: python

            >>> from eoreader.reader import Reader
            >>> from eoreader.bands import *
            >>> path = r"S2A_MSIL1C_20200824T110631_N0209_R137_T30TTK_20200824T150432.SAFE.zip"
            >>> prod = Reader().open(path)
            >>> prod.get_band_paths([GREEN, RED])
            {
                <SpectralBandNames.GREEN: 'GREEN'>: 'zip+file://S2A_MSIL1C_20200824T110631_N0209_R137_T30TTK_20200824T150432.SAFE.zip!/S2A_MSIL1C_20200824T110631_N0209_R137_T30TTK_20200824T150432.SAFE/GRANULE/L1C_T30TTK_A027018_20200824T111345/IMG_DATA/T30TTK_20200824T110631_B03.jp2',
                <SpectralBandNames.RED: 'RED'>: 'zip+file://S2A_MSIL1C_20200824T110631_N0209_R137_T30TTK_20200824T150432.SAFE.zip!/S2A_MSIL1C_20200824T110631_N0209_R137_T30TTK_20200824T150432.SAFE/GRANULE/L1C_T30TTK_A027018_20200824T111345/IMG_DATA/T30TTK_20200824T110631_B04.jp2'
            }

        Args:
            band_list (list): List of the wanted bands
            pixel_size (float): Band pixel size (in meters)
            kwargs: Other arguments used to load bands

        Returns:
            dict: Dictionary containing the path of each queried band
        """
        raise NotImplementedError

    def _get_out_path(self, filename: str) -> tuple[AnyPathType, bool]:
        """See `ProductPaths.out_path`."""
        return self._paths.out_path(filename)

    def _is_existing(self, filename: str) -> tuple[AnyPathType, bool]:
        """See `ProductPaths.is_existing`."""
        return self._paths.is_existing(filename)

    def get_band_file_name(
        self,
        band: BandNames,
        pixel_size: float = None,
        size: list | tuple = None,
        dem_name: str = "",
        suffix: str = "tif",
        **kwargs,
    ) -> str:
        """
        Get the filename of any band, managing windows and other args.

        Args:
            band (BandNames): Wanted band
            pixel_size (float): Band pixel size in meters
            size (tuple | list): Size of the array (width, height). Not used if pixel_size is provided.
            kwargs: Additional arguments

        Returns:
            str: Band file name
        """
        return self._paths.band_file_name(
            band,
            pixel_size=pixel_size,
            size=size,
            dem_name=dem_name,
            suffix=suffix,
            **kwargs,
        )

    def _get_band_file_name_sensor_specific_suffix(
        self, band: BandNames, **kwargs
    ) -> str:
        """
        Get the sensor-specific suffix of a band filename.

        Args:
            band (BandNames): Wanted band
            **kwargs: Other args

        Returns:
            str: Band filename sensor-specific suffix
        """
        return ""

    def get_band_path(
        self,
        band: BandNames,
        pixel_size: float = None,
        size: list | tuple = None,
        writable: bool = False,
        **kwargs,
    ) -> AnyPathType:
        """
        Get clean band path.

        The clean band is the opened band where invalid pixels have been managed.

        Args:
            band (BandNames): Wanted band
            pixel_size (float): Band pixel size in meters
            size (tuple | list): Size of the array (width, height). Not used if pixel_size is provided.
            writable (bool): True if we want the band folder to be writeable
            kwargs: Additional arguments

        Returns:
            AnyPathType: Clean band path
        """
        return self._paths.band_path(
            band, pixel_size=pixel_size, size=size, writable=writable, **kwargs
        )

    @abstractmethod
    def _read_mtd(self) -> (etree._Element, dict):
        """
        Read metadata and output the metadata XML root and its namespaces as a dict

        Returns:
            (etree._Element, dict): Metadata XML root and its namespace
        """
        raise NotImplementedError

    def _read_vector(self, glob_str: str, **kwargs) -> gpd.GeoDataFrame:
        """See `ProductFileAccess.read_vector`."""
        return self._files.read_vector(glob_str, **kwargs)

    def _glob(
        self, glob_str: str, as_rio_path: bool = False, base_path: AnyPathStrType = None
    ) -> AnyPathStrType:
        """See `ProductFileAccess.glob`."""
        return self._files.glob(glob_str, as_rio_path=as_rio_path, base_path=base_path)

    def _read_mtd_xml(
        self, mtd_from_path: str, mtd_archived: str = None
    ) -> (etree._Element, dict):
        """See `ProductFileAccess.read_xml`."""
        return self._files.read_xml(mtd_from_path, mtd_archived)

    def _read_mtd_html(
        self, mtd_from_path: str, mtd_archived: str = None
    ) -> html.HtmlElement:
        """See `ProductFileAccess.read_html`."""
        return self._files.read_html(mtd_from_path, mtd_archived)

    @cache
    def read_mtd(self) -> (etree._Element, dict):
        """
        Read metadata and output the metadata XML root and its namespaces as a dict

        .. code-block:: python

            >>> from eoreader.reader import Reader
            >>> path = r"S1A_IW_GRDH_1SDV_20191215T060906_20191215T060931_030355_0378F7_3696.zip"
            >>> prod = Reader().open(path)
            >>> prod.read_mtd()
            (<Element product at 0x1832895d788>, '')

        Returns:
            (etree._Element, dict): Metadata XML root and its namespace
        """
        return self._read_mtd()

    # pylint: disable=W0613
    @abstractmethod
    def _read_band(
        self,
        band_path: AnyPathType,
        band: BandNames = None,
        pixel_size: tuple | list | float = None,
        size: list | tuple = None,
        **kwargs,
    ) -> xr.DataArray:
        """
        Read band from disk.

        .. WARNING::
            For optical data, invalid pixels are not managed here

        Args:
            band_path (AnyPathType): Band path
            band (BandNames): Band to read
            pixel_size (tuple | list | float): Size of the pixels of the wanted band, in dataset unit (X, Y)
            size (tuple | list): Size of the array (width, height). Not used if pixel_size is provided.
            kwargs: Other arguments used to load bands
        Returns:
            xr.DataArray: Band xarray

        """
        raise NotImplementedError

    def load(
        self,
        bands: list | BandNames | str,
        pixel_size: float = None,
        size: list | tuple = None,
        **kwargs,
    ) -> xr.Dataset:
        """
        Open the bands and compute the wanted index.

        - For Optical data:
            The bands will be purged of nodata and invalid pixels (if specified with the CLEAN_OPTICAL keyword),
            the nodata will be set to -9999 and the bands will be DataArrays in float32.

        - For SAR data:
            The bands will be purged of nodata (not over the sea),
            the nodata will be set to 0 to respect SNAP's behavior and the bands will be DataArray in float32.

        Bands that come out of this function at the same time are collocated and therefore have the same shapes.
        This can be broken if you load data separately. It is best to always load DEM data with some real bands.

        .. code-block:: python

            >>> from eoreader.reader import Reader
            >>> from eoreader.bands import *
            >>> path = r"S2A_MSIL1C_20200824T110631_N0209_R137_T30TTK_20200824T150432.SAFE.zip"
            >>> prod = Reader().open(path)
            >>> bands = prod.load([GREEN, NDVI], pixel_size=20)

        Args:
            bands (list | BandNames | str): Band list
            pixel_size (float): Pixel size of the band, in meters
            size (tuple | list): Size of the array (width, height). Not used if pixel_size is provided.
            kwargs: Other arguments used to load bands

        Returns:
            xr.Dataset: Dataset with a variable per band
        """
        return self._pipeline.load(bands, pixel_size, size, **kwargs)

    def _load(
        self,
        bands: list,
        pixel_size: float = None,
        size: list | tuple = None,
        **kwargs,
    ) -> xr.Dataset:
        """See `LoadPipeline._load`."""
        return self._pipeline._load(bands, pixel_size, size, **kwargs)

    def _load_clouds(
        self,
        bands: list,
        pixel_size: float = None,
        size: list | tuple = None,
        **kwargs,
    ) -> dict:
        """
        Load cloud files as xarrays.

        Args:
            bands (list): List of the wanted bands
            pixel_size (int): Band pixel size in meters
            size (tuple | list): Size of the array (width, height). Not used if pixel_size is provided.
            kwargs: Additional arguments
        Returns:
            dict: Dictionary {band_name, band_xarray}
        """
        raise NotImplementedError

    def _get_band_key(
        self,
        band: BandNames,
        associated_band: BandNames = None,
        as_str: bool = False,
        **kwargs,
    ) -> BandNames | str:
        """
        Get the band key, either with the band alone or with the band and its associated band

        Args:
            band (BandNames): Band name
            associated_band (BandNames): Band associated with the mask
            **kwargs: Other args

        Returns:
            BandNames | str: Key for the output dataset
        """
        if associated_band is not None:
            key = f"{to_str(band, as_list=False)}_{to_str(associated_band, as_list=False)}"
        elif as_str:
            key = to_str(band, as_list=False)
        else:
            key = band

        return key

    def _reorder_loaded_bands_like_input(
        self, bands: list, bands_dict: dict, **kwargs
    ) -> dict:
        """
        Get the band key, either with the band alone or with the band and its associated band

        Args:
            bands (list): Bands that needed to be loaded
            bands_dict (dict): Dict with loaded bands
            **kwargs: Other args

        Returns:
            dict: Loaded bands in the right order
        """
        return {key: bands_dict[key] for key in bands}

    def _load_masks(
        self,
        bands: list,
        ref_arr: xr.DataArray | None = None,
        pixel_size: float = None,
        size: list | tuple = None,
        **kwargs,
    ) -> dict:
        """
        Load mask files as xarrays.

        Args:
            bands (list): List of the wanted bands
            ref_arr (xr.DataArray): Reference array, on which the mask will be applied
            pixel_size (int): Band pixel size in meters
            size (tuple | list): Size of the array (width, height). Not used if pixel_size is provided.
            kwargs: Additional arguments
        Returns:
            dict: Dictionary {band_name, band_xarray}
        """
        raise NotImplementedError

    def _load_s2_l2a_bands(
        self,
        bands: list,
        pixel_size: float = None,
        size: list | tuple = None,
        **kwargs,
    ) -> dict:
        """
        Load Sentinel-2 L2A band files as xarrays.

        Args:
            bands (list): List of the wanted bands
            pixel_size (int): Band pixel size in meters
            size (tuple | list): Size of the array (width, height). Not used if pixel_size is provided.
            kwargs: Additional arguments
        Returns:
            dict: Dictionary {band_name, band_xarray}
        """
        raise NotImplementedError

    @abstractmethod
    def _load_bands(
        self,
        bands: list,
        pixel_size: float = None,
        size: list | tuple = None,
        **kwargs,
    ) -> dict:
        """
        Load bands as numpy arrays with the same pixel size (and same metadata).

        Args:
            bands (list): List of the wanted bands
            pixel_size (int): Band pixel size in meters
            size (tuple | list): Size of the array (width, height). Not used if pixel_size is provided.
            kwargs: Other arguments used to load bands
        Returns:
            dict: Dictionary {band_name, band_xarray}
        """
        raise NotImplementedError

    def _load_spectral_indices(
        self,
        index_list: list,
        loaded_bands: dict,
        pixel_size: float | tuple = None,
        size: list | tuple = None,
        **kwargs,
    ) -> dict:
        """See `LoadPipeline.load_spectral_indices`."""
        return self._pipeline.load_spectral_indices(
            index_list, loaded_bands, pixel_size, size, **kwargs
        )

    def _load_dem(
        self,
        band_list: list,
        pixel_size: float = None,
        size: list | tuple = None,
        **kwargs,
    ) -> dict:
        """See `LoadPipeline.load_dem`."""
        return self._pipeline.load_dem(band_list, pixel_size, size, **kwargs)

    def _load_exo(
        self,
        exo_dict: dict,
        pixel_size: float = None,
        size: list | tuple = None,
        **kwargs,
    ) -> dict:
        """See `LoadPipeline.load_exo`."""
        return self._pipeline.load_exo(exo_dict, pixel_size, size, **kwargs)

    def has_band(self, band: BandNames | str) -> bool:
        """
        Does this product have the specified band?

        By band, we mean:

        - satellite band
        - index
        - DEM band
        - cloud band

        .. code-block:: python

            >>> from eoreader.reader import Reader
            >>> from eoreader.bands import *
            >>> path = r"S2A_MSIL1C_20200824T110631_N0209_R137_T30TTK_20200824T150432.SAFE.zip"
            >>> prod = Reader().open(path)
            >>> prod.has_band(GREEN)
            True
            >>> prod.has_band(TIR_2)
            False
            >>> prod.has_band(NDVI)
            True
            >>> prod.has_band(SHADOWS)
            False
            >>> prod.has_band(HILLSHADE)
            True

        Args:
            band (BandNames | str): EOReader band (optical, SAR, clouds, DEM)

        Returns:
            bool: True if the product has the specified band
        """
        band = self.to_band(band)[0]

        if is_dem(band):
            # Only limitation: no hillshade for SAR data
            has_band = not (self.sensor_type == SensorType.SAR and band == HILLSHADE)
        elif is_clouds(band):
            has_band = self._has_cloud_band(band)
        elif is_index(band):
            has_band = self._has_index(band)
        elif is_mask(band):
            has_band = self._has_mask(band)
        elif is_s2_l2a_specific_band(band):
            has_band = self._has_s2_l2a_bands(band)
        else:
            has_band = band in self.get_existing_bands()

        return has_band

    def has_bands(self, bands: list | BandNames | str) -> bool:
        """
        Does this product have the specified bands?

        By band, we mean:

        - satellite band
        - index
        - DEM band
        - cloud band

        See :code:`has_band` for a code example.

        Args:
            bands (list | BandNames | str): EOReader bands (optical, SAR, clouds, DEM)

        Returns:
            bool: True if the product has the specified band
        """
        bands = types.make_iterable(bands)
        return all([self.has_band(band) for band in set(bands)])

    @abstractmethod
    def _has_cloud_band(self, band: BandNames) -> bool:
        """
        Does this product have the specified cloud band?

        .. code-block:: python

            >>> from eoreader.reader import Reader
            >>> from eoreader.bands import *
            >>> path = r"S2A_MSIL1C_20200824T110631_N0209_R137_T30TTK_20200824T150432.SAFE.zip"
            >>> prod = Reader().open(path)
            >>> prod._has_cloud_band(CLOUDS)
            True
        """
        raise NotImplementedError

    def _has_index(self, idx: str) -> bool:
        """
        Can the specified index be computed from this product?

        .. code-block:: python

            >>> from eoreader.reader import Reader
            >>> from eoreader.bands import *
            >>> path = r"S2A_MSIL1C_20200824T110631_N0209_R137_T30TTK_20200824T150432.SAFE.zip"
            >>> prod = Reader().open(path)
            >>> prod._has_index(NDVI)
            True

        Args:
            idx (str): Index

        Returns:
            bool: True if the specified index can be computed with this product's bands
        """
        index_bands = to_band(indices.get_needed_bands(idx))
        return all(np.isin(index_bands, self.get_existing_bands()))

    def _has_mask(self, mask: BandNames) -> bool:
        """
        Can the specified mask be loaded from this product?

        .. code-block:: python

            >>> from eoreader.reader import Reader
            >>> from eoreader.bands import *
            >>> path = r"S2A_MSIL1C_20200824T110631_N0209_R137_T30TTK_20200824T150432.SAFE.zip"
            >>> prod = Reader().open(path)
            >>> prod._has_mask(S2MaskBandNames.DETFOO)
            True

        Args:
            mask (BandNames): Mask

        Returns:
            bool: True if the specified mask is provided by the current product
        """
        raise NotImplementedError

    def _has_s2_l2a_bands(self, band: BandNames) -> bool:
        """
        Can the specified mask be loaded from this product?

        .. code-block:: python

            >>> from eoreader.reader import Reader
            >>> from eoreader.bands import *
            >>> path = r"S2A_MSIL2A_20200824T110631_N0209_R137_T30TTK_20200824T150432.SAFE.zip"
            >>> prod = Reader().open(path)
            >>> prod._has_s2_l2a_bands(SCL)
            True

        Args:
            mask (BandNames): Mask

        Returns:
            bool: True if the specified mask is provided by the current product
        """
        return False

    def __gt__(self, other: Product) -> bool:
        """
        Overload greater than for eoreader -> compare the dates:
        The greater product is the one acquired last.

        Args:
            other (Product): Other products to be compared with this one

        Returns:
            bool: True if this product has been acquired after the other

        """
        return self.date > other.date

    def __ge__(self, other: Product) -> bool:
        """
        Overload greater than for eoreader -> compare the dates:
        The greater product is the one acquired last.

        Args:
            other (Product): Other products to be compared with this one

        Returns:
            bool: True if this product has been acquired after or at the same time as the other

        """
        return self.date >= other.date

    def __eq__(self, other: Product) -> bool:
        """
        Overload greater than for eoreader -> compare the dates:
        The greater product is the one acquired last.

        Args:
            other (Product): Other products to be compared with this one

        Returns:
            bool: True if this product has been acquired at the same time as the other

        """
        return self.date == other.date

    def __ne__(self, other: Product) -> bool:
        """
        Overload greater than for eoreader -> compare the dates:
        The greater product is the one acquired last.

        Args:
            other (Product): Other products to be compared with this one

        Returns:
            bool: True if this product has been acquired not at the same time as the other

        """
        return self.date != other.date

    def __le__(self, other: Product) -> bool:
        """
        Overload greater than for eoreader -> compare the dates:
        The greater product is the one acquired last.

        Args:
            other (Product): Other products to be compared with this one

        Returns:
            bool: True if this product has been acquired before or at the same time as the other

        """
        return self.date <= other.date

    def __lt__(self, other: Product) -> bool:
        """
        Overload greater than for eoreader -> compare the dates:
        The greater product is the one acquired last.

        Args:
            other (Product): Other products to be compared with this one

        Returns:
            bool: True if this product has been acquired before the other

        """
        return self.date < other.date

    def __hash__(self):
        return hash(self.condensed_name)

    @property
    def output(self) -> AnyPathType:
        """Output directory of the product, to write orthorectified data for example."""
        return self._paths.output

    @output.setter
    def output(self, value: str):
        """Output directory of the product, to write orthorectified data for example."""
        self._paths.output = value

    def _move_tmp_process(self, new_tmp_name: str):
        """See `ProductPaths.move_tmp_process`."""
        return self._paths.move_tmp_process(new_tmp_name)

    @property
    def stac(self) -> StacItem:
        """Get stac item object"""
        if not self._stac:
            self._stac = StacItem(self)

        return self._stac

    def _warp_dem(
        self,
        dem_path: str = "",
        pixel_size: float | tuple = None,
        size: list | tuple = None,
        resampling: Resampling = Resampling.bilinear,
        **kwargs,
    ) -> AnyPathType:
        """See `ProductGeometry._warp_to_product`."""
        return self._geometry._warp_to_product(
            "DEM", dem_path, pixel_size, size, resampling, **kwargs
        )

    def _warp_exo(
        self,
        exo_path: str = "",
        pixel_size: float | tuple = None,
        size: list | tuple = None,
        resampling: Resampling = Resampling.nearest,
        **kwargs,
    ) -> AnyPathType:
        """See `ProductGeometry._warp_to_product`."""
        return self._geometry._warp_to_product(
            "EXO", exo_path, pixel_size, size, resampling, **kwargs
        )

    @abstractmethod
    def _compute_hillshade(
        self,
        dem_path: str = "",
        pixel_size: float | tuple = None,
        size: list | tuple = None,
        resampling: Resampling = Resampling.bilinear,
        **kwargs,
    ) -> AnyPathType:
        """
        Compute Hillshade mask

        Args:
            dem_path (str): DEM path, using EUDEM/MERIT DEM if none
            pixel_size (float | tuple): Pixel size in meters. If not specified, use the product pixel size.
            size (tuple | list): Size of the array (width, height). Not used if pixel_size is provided.
            resampling (Resampling): Resampling method

        Returns:
            AnyPathType: Hillshade mask path

        """
        raise NotImplementedError

    def _compute_slope(
        self,
        dem_path: str = "",
        pixel_size: float | tuple = None,
        size: list | tuple = None,
        resampling: Resampling = Resampling.bilinear,
        **kwargs,
    ) -> AnyPathType:
        """
        Compute slope mask

        Args:
            dem_path (str): DEM path, using EUDEM/MERIT DEM if none
            pixel_size (float | tuple): Pixel size in meters. If not specified, use the product pixel size.
            size (tuple | list): Size of the array (width, height). Not used if pixel_size is provided.
            resampling (Resampling): Resampling method

        Returns:
            AnyPathType: Slope mask path

        """
        # Warp DEM
        warped_dem_path = self._warp_dem(
            dem_path, pixel_size, size, resampling, **kwargs
        )

        # Get slope path
        slope_name = self.get_band_file_name(
            SLOPE,
            dem_name=path.get_filename(dem_path),
            pixel_size=pixel_size,
            size=size,
            **kwargs,
        )

        slope_path, slope_exists = self._get_out_path(slope_name)
        if slope_exists:
            LOGGER.debug(
                "Already existing slope DEM for %s. Skipping process.",
                self.condensed_name,
            )
        else:
            LOGGER.debug("Computing slope for %s", self.condensed_name)

            # Compute slope
            slope = rasters.slope(warped_dem_path)
            slope = utils.write_path_in_attrs(slope, warped_dem_path)
            utils.write(slope, slope_path)

        return slope_path

    @staticmethod
    def _collocate_bands(bands: dict, reference: xr.DataArray = None) -> dict:
        """See `ProductGeometry.collocate_bands`."""
        return ProductGeometry.collocate_bands(bands, reference)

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
        Stack bands and index of a product.

        .. code-block:: python

            >>> from eoreader.reader import Reader
            >>> from eoreader.bands import *
            >>> path = r"S2A_MSIL1C_20200824T110631_N0209_R137_T30TTK_20200824T150432.SAFE.zip"
            >>> prod = Reader().open(path)
            >>> stack = prod.stack([NDVI, MNDWI, GREEN], pixel_size=20)  # In meters

        Args:
            bands (list): Bands and index combination
            pixel_size (float): Stack pixel size. If not specified, use the product pixel size.
            size (tuple | list): Size of the array (width, height). Not used if pixel_size is provided.
            stack_path (AnyPathStrType): Stack path
            save_as_int (bool): Convert stack to uint16 to save disk space (and therefore multiply the values by 10.000)
            **kwargs: Other arguments passed to :code:`load` or when saving the stack (such as :code:`compress`)

        Returns:
            xr.DataArray: Stack as a DataArray
        """
        return self._pipeline.stack(
            bands, pixel_size, size, stack_path, save_as_int, **kwargs
        )

    @abstractmethod
    def _update_attrs_constellation_specific(
        self, xarr: xr.DataArray, bands: list, **kwargs
    ) -> xr.DataArray:
        """
        Update attributes of the given array (constellation specific)

        Args:
            xarr (xr.DataArray): Array whose attributes need an update
            bands (list): Array name (as a str or a list)

        Returns:
            xr.DataArray: Updated array/dataset
        """
        raise NotImplementedError

    def _update_attrs(
        self, xarr: AnyXrDataStructure, bands: list, **kwargs
    ) -> xr.DataArray:
        """See `LoadPipeline.update_attrs`."""
        return self._pipeline.update_attrs(xarr, bands, **kwargs)

    @staticmethod
    def _check_dem_path(bands: list, **kwargs) -> None:
        """See `LoadPipeline.check_dem_path`."""
        return LoadPipeline.check_dem_path(bands, **kwargs)

    def default_transform(self, **kwargs) -> (Affine, int, int, CRS):
        """
        Returns default transform data of the default band (UTM),
        as the :code:`rasterio.warp.calculate_default_transform` does:
        - transform
        - width
        - height
        - crs

        Args:
            kwargs: Additional arguments
        Returns:
            Affine, int, int, CRS: transform, width, height, CRS

        """
        return self._geometry.default_transform(**kwargs)

    def _pixel_size_from_img_size(self, size: list | tuple = None, **kwargs) -> tuple:
        """See `ProductGeometry.pixel_size_from_img_size`."""
        return self._geometry.pixel_size_from_img_size(size, **kwargs)

    def clean_tmp(self):
        """
        Clean the temporary directory of the current product
        """
        return self._paths.clean_tmp()

    def clear(self):
        """
        Clear this product's cache
        """
        # -- Delete all cached properties and functions
        gc.collect()

        # All objects collected
        objects = []
        for obj in gc.get_objects():
            try:
                if isinstance(obj, functools._lru_cache_wrapper):
                    objects.append(obj)
            except (ReferenceError, ValueError):
                pass

        # All objects cleared
        for obj in objects:
            obj.cache_clear()

    def _pixel_size_to_str(self, pixel_size: float | tuple | list = None):
        """See `ProductPaths.pixel_size_to_str`."""
        return self._paths.pixel_size_to_str(pixel_size)

    def _to_repr(self) -> list:
        """
        Returns a representation of the product as a list

        Returns:
            list: Representation of the product
        """
        band_repr = "\n".join(
            [
                f"\t\t{band.value}: {val.id}"
                for band, val in self.bands.items()
                if val is not None
            ]
        )
        repr_str = [
            f"eoreader.{self.__class__.__name__} '{self.name}'",
            "Attributes:",
            f"\tcondensed_name: {self.condensed_name}",
            f"\tpath: {self.path}",
            f"\tconstellation: {self.constellation if isinstance(self.constellation, str) else self.constellation.value}",
            f"\tsensor type: {self.sensor_type if isinstance(self.sensor_type, str) else self.sensor_type.value}",
            f"\tproduct type: {self.product_type if isinstance(self.product_type, str) else self.product_type.value}",
            f"\tdefault pixel size: {self.pixel_size}",
            f"\tdefault resolution: {self.resolution}",
            f"\tacquisition datetime: {self.get_datetime(as_datetime=True).isoformat()}",
            f"\tband mapping:\n{band_repr}",
            f"\tneeds extraction: {self.needs_extraction}",
        ]

        return repr_str + self._to_repr_constellation_specific()

    @abstractmethod
    def _to_repr_constellation_specific(self) -> list:
        """
        Representation specific to the constellation

        Returns:
            list: Representation list (constellation specific)
        """
        raise NotImplementedError

    def __repr__(self):
        return "\n".join(self._to_repr())

    @qck_wrapper
    def get_quicklook_path(self) -> str:
        """
        Get quicklook path if existing (no such thing for Sentinel-2)

        Returns:
            str: Quicklook path
        """
        LOGGER.debug(f"No quicklook available for {self.constellation.value} data!")
        return None

    def plot(self, nodata: float = None, **kwargs) -> None:
        """
        Plot the quicklook if existing.

        - Using :code:`xarray.plot.imshow` for RGB quicklooks
        - Using :code:`xarray.plot` for single band quicklooks (default colormap is :code:`mako`)

        :code:`robust` is set to True by default.

        Args:
            nodata (float): Nodata value
            **kwargs: Other arguments that can be passed to :code:`xarray.plot.plot` or :code:`xarray.plot.imshow`
        """
        robust = kwargs.pop("robust", True)

        try:
            import matplotlib.pyplot as plt

            default_cmap = "mako" if "mako" in plt.colormaps else "cividis"
            cmap = kwargs.pop("cmap", default_cmap)
        except ModuleNotFoundError as exc:
            raise ModuleNotFoundError(
                "You need to install 'matplotlib' to plot the product."
            ) from exc

        quicklook_path = self.get_quicklook_path()

        if quicklook_path is not None:
            is_image = utils.get_ext(quicklook_path).lower() in [
                "png",
                "jpg",
                "jpeg",
            ]
            if is_image:
                if self.is_archived:
                    quicklook_path = self._get_archived_rio_path(
                        f".*{os.path.basename(quicklook_path)}"
                    )
                else:
                    if path.is_cloud_path(quicklook_path):
                        quicklook_path = AnyPath(quicklook_path).fspath

            # Read quicklook
            qck = utils.read(quicklook_path)

            # Sanitize quicklook (nodata, correct orientation)
            if nodata is not None:
                qck = qck.where(qck != nodata)

            if is_image:
                # Make the y negative coordinates positive for images (rasters are fine like that).
                qck = qck.assign_coords({"y": qck.y * -1})

            # Plot quicklook according to the number of bands
            plt.figure(figsize=(6, 6))
            if qck.rst.count == 3:
                qck.plot.imshow(robust=robust)
            elif qck.rst.count == 1:
                qck.plot(cmap=cmap, robust=robust)
            else:
                LOGGER.warning(
                    f"Your quicklook has an invalid number of bands (accepted number is 1 or 3): {qck.rst.count}"
                )
                pass

            plt.title(f"Quicklook of {self.condensed_name}")

    @cache
    def get_orbit_direction(self) -> OrbitDirection:
        """
        Get orbit direction as given in the metadata

        .. code-block:: python

            >>> from eoreader.reader import Reader
            >>> path = r"S2A_MSIL1C_20200824T110631_N0209_R137_T30TTK_20200824T150432.SAFE.zip"
            >>> prod = Reader().open(path)
            >>> prod.get_orbit_direction().value
            "DESCENDING"

        Returns:
            OrbitDirection: Orbit direction (ASCENDING/DESCENDING)
        """
        raise NotImplementedError

    def to_band(self, raw_bands: list | BandNames | str | int) -> list:
        """
        Convert any raw band identifier to a usable band.

        Bands can be called with their name, ID or mapped name.
        For example, for Sentinel-3 OLCI you can use `7`, `Oa07` or `YELLOW`. For Landsat-8, you can use `BLUE` or `2`.

        Args:
            raw_bands (list | BandNames | str | int): Raw bands

        Returns:
            list: Mapped bands
        """
        raw_bands = types.make_iterable(raw_bands)

        bands = []
        for raw_band in raw_bands:
            try:
                bands += to_band(raw_band)
            except InvalidTypeError as exc:
                found = False
                for band_name, band in self.bands.items():
                    if band is not None and str(raw_band) in [
                        str(band.id),
                        band.name,
                        band.common_name,
                        band.eoreader_name,
                    ]:
                        bands.append(band_name)
                        found = True
                        break

                if not found:
                    raise InvalidTypeError(
                        f"Couldn't find any band in {self.condensed_name} that corresponds to {raw_band}."
                    ) from exc

        return bands

    def _get_archived_file_list(self, archive_path=None):
        """See `ProductFileAccess.list_archived`."""
        return self._files.list_archived(archive_path)

    def _read_archived_file(self, regex, archive_path=None):
        """See `ProductFileAccess.read_archived_file`."""
        return self._files.read_archived_file(regex, archive_path)

    def _read_archived_xml(self, regex, archive_path=None):
        """See `ProductFileAccess.read_archived_xml`."""
        return self._files.read_archived_xml(regex, archive_path)

    def _read_archived_html(self, regex, archive_path=None):
        """See `ProductFileAccess.read_archived_html`."""
        return self._files.read_archived_html(regex, archive_path)

    def _get_archived_path(
        self, regex, as_list=False, case_sensitive=False, archive_path=None
    ):
        """See `ProductFileAccess.get_archived_path`."""
        return self._files.get_archived_path(
            regex, as_list, case_sensitive, archive_path
        )

    def _get_archived_rio_path(self, regex, as_list=False, archive_path=None):
        """See `ProductFileAccess.get_archived_rio_path`."""
        return self._files.get_archived_rio_path(regex, as_list, archive_path)

    def _read_archived_vector(
        self,
        archive_path: AnyPathStrType = None,
        crs=None,
        archive_regex: str = None,
        window=None,
        **kwargs,
    ):
        """See `ProductFileAccess.read_archived_vector`."""
        return self._files.read_archived_vector(
            archive_path, crs, archive_regex, window, **kwargs
        )

    def get_bands_names(self) -> list:
        """
        Get the name of the bands composing the product, ordered by ID.
        For example, for SPOT7: ['RED', 'GREEN', 'BLUE', 'NIR']

        Returns:
            list: Ordered bands names
        """
        stack_bands = {
            band.id: band.name for band in self.bands.values() if band is not None
        }
        return [id_name[1] for id_name in sorted(stack_bands.items())]

    @abstractmethod
    def _get_raw_crs(self) -> CRS:
        """
        Get raw CRS of the tile (subclass this if you want to use _reproject!)

        Returns:
            rasterio.crs.CRS: CRS object
        """
        raise NotImplementedError

    def _get_dem_path(self, **kwargs) -> str:
        """
        Get DEM path

        Returns:
            str: DEM path

        """
        # Get DEM path
        dem_path = os.environ.get(DEM_PATH, kwargs.get(DEM_KW))
        if not dem_path:
            raise ValueError(
                f"As you are using a non orthorectified product ({self.path}), "
                f"you must provide a valid DEM through the {DEM_PATH} environment variable"
            )

        return dem_path

    def _orthorectify(
        self,
        src_xda: xr.DataArray,
        dem_path: str,
        ortho_path: AnyPathStrType,
        pixel_size: float = None,
        **kwargs,
    ) -> xr.DataArray:
        """See `ProductGeometry.orthorectify`."""
        return self._geometry.orthorectify(
            src_xda, dem_path, ortho_path, pixel_size, **kwargs
        )

    def _warp_band(
        self,
        band_path: AnyPathStrType,
        reproj_path: AnyPathStrType,
        pixel_size: float = None,
    ) -> None:
        """See `ProductGeometry.warp_band`."""
        return self._geometry.warp_band(band_path, reproj_path, pixel_size)
