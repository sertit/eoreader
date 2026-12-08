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
"""Band naming and output/tmp lifecycle for a product.

Band file naming (``band_file_name`` and ``pixel_size_to_str``), band folder
resolution incl. ``CI_EOREADER_BAND_FOLDER`` (``band_folder``, ``out_path``,
``is_existing``), and the output/tmp lifecycle (``output``,
``move_tmp_process``, ``clean_tmp``).
"""

from __future__ import annotations

import contextlib
import os
import shutil
from typing import TYPE_CHECKING, Any

import geopandas as gpd
from sertit import AnyPath, files, path, types, vectors
from sertit.types import AnyPathType

from eoreader.bands import BandNames, to_str
from eoreader.env_vars import CI_EOREADER_BAND_FOLDER, LEGACY_BAND_NAME_RESOLUTION

if TYPE_CHECKING:
    from eoreader.products.product import Product


class ProductPaths:
    """Band naming and output/tmp lifecycle for a product."""

    def __init__(self, product: Product) -> None:
        self._p = product

    def band_folder(self, writable: bool = False) -> AnyPathType:
        """
        Manage the case of CI SNAP Bands

        Args:
            writable (bool): Do we need to write the pre-processed band?

        Returns:
            AnyPathType: Band folder
        """
        band_folder = self._p._tmp_process

        # Manage CI bands (when we do not write anything, read-only)
        if not writable:
            ci_band_folder = os.environ.get(CI_EOREADER_BAND_FOLDER)
            if ci_band_folder:
                ci_band_folder = AnyPath(ci_band_folder)
                if ci_band_folder.is_dir():
                    # If we need a writable directory, check it
                    band_folder = ci_band_folder

        return band_folder

    def out_path(self, filename: str) -> tuple[AnyPathType, bool]:
        """
        Returns the output path of a file to be written, depending on if it already exists or not (manages CI folders)

        Args:
            filename (str): Filename

        Returns:
            tuple[AnyPathType, bool]: Output path and if the file already exists or not
        """
        out = self.band_folder() / filename
        exists = True
        if not out.exists():
            exists = False
            out = self.band_folder(writable=True) / filename

        return out, exists

    def is_existing(self, filename: str) -> tuple[AnyPathType, bool]:
        """
        Returns the output path of a filename (looking in the non-writable folder first), and if it exists or not

        Args:
            filename (str): Filename

        Returns:
            tuple[AnyPathType, bool]: Output path and if the file already exists or not
        """
        out = self.band_folder() / filename
        exists = out.exists()
        if not exists:
            out = self.band_folder(writable=True) / filename
            exists = out.exists()

        return out, exists

    @staticmethod
    def window_suffix(window: Any, max_extent: gpd.GeoDataFrame = None) -> str:
        """Get the window suffix to add it into band filenames"""
        win_suffix = ""
        if window is not None:
            equals = False

            # Only add a window suffix in case the window doesn't correspond to the product extent
            if max_extent is not None:
                if path.is_path(window):
                    win = vectors.read(window).dissolve().geometry
                elif isinstance(window, gpd.GeoDataFrame):
                    win = window.dissolve().geometry
                else:
                    win = window

                with contextlib.suppress(Exception):
                    ext = max_extent.dissolve().geometry
                    equals = ext.crs == win.crs and (
                        win.geom_equals_exact(ext, tolerance=0.1).any()
                        or ext.geometry.within(win).any()
                    )

            if not equals:
                if path.is_path(window):
                    win_suffix = path.get_filename(window)
                elif isinstance(window, gpd.GeoDataFrame):
                    win_suffix = window.attrs.get("name")

                # Fallback
                if not win_suffix:
                    win_suffix = f"win{files.hash_file_content(str(window))}"

        return win_suffix

    def band_file_name(
        self,
        band: BandNames,
        pixel_size: float = None,
        size: list | tuple = None,
        dem_name: str = "",
        suffix: str = "tif",
        **kwargs,
    ) -> str:
        """
        Get the filename of any band, managing windows and other args
        (see :meth:`Product.get_band_file_name`).
        """
        if pixel_size is None:
            if size is not None:
                pixel_size = self._p._pixel_size_from_img_size(size, **kwargs)
            else:
                pixel_size = self._p.pixel_size

        # Pixel size
        res_str = self.pixel_size_to_str(pixel_size)

        # Window
        window = kwargs.get("window")
        max_extent = None
        if window is not None:
            # This way we can avoid RecursionError when computing extents (which doesn't have a window)
            max_extent = self._p.extent()

        win_suffix = self.window_suffix(window, max_extent=max_extent)
        if win_suffix:
            win_suffix = f"_{win_suffix}"

        # Specific if needed
        if dem_name:
            dem_name = f"_{dem_name}"

        return f"{self._p.condensed_name}_{to_str(band, as_list=False)}{dem_name}_{res_str.replace('.', '-')}{win_suffix}{self._p._get_band_file_name_sensor_specific_suffix(band, **kwargs)}.{suffix}"

    def band_path(
        self,
        band: BandNames,
        pixel_size: float = None,
        size: list | tuple = None,
        writable: bool = False,
        **kwargs,
    ) -> AnyPathType:
        """
        Get clean band path (see :meth:`Product.get_band_path`).

        The clean band is the opened band where invalid pixels have been managed.
        """
        return self.band_folder(writable) / self.band_file_name(
            band, pixel_size=pixel_size, size=size, **kwargs
        )

    @property
    def output(self) -> AnyPathType:
        """Output directory of the product, to write orthorectified data for example."""
        return self._p._output

    @output.setter
    def output(self, value: str) -> None:
        """Output directory of the product, to write orthorectified data for example."""
        # Set the new output
        new_output = AnyPath(value)
        if self._p._output != new_output:
            self._p._output = new_output
            if not path.is_cloud_path(self._p._output):
                self._p._output = self._p._output.resolve()

            # Move temporary process folder
            self.move_tmp_process(f"tmp_{self._p.condensed_name}")

            # Remove old temporary output, if existing
            if self._p._tmp_output:
                self._p._tmp_output.cleanup()
                self._p._tmp_output = None

    def move_tmp_process(self, new_tmp_name: str) -> None:
        """Move temporary process folder"""
        # Create temporary process folder
        old_tmp_process = self._p._tmp_process
        self._p._tmp_process = self._p._output.joinpath(new_tmp_name)
        os.makedirs(self._p._tmp_process, exist_ok=True)

        # Move all files from old process folder into the new one
        for file in path.listdir_abspath(old_tmp_process):
            with contextlib.suppress(shutil.Error):
                shutil.move(str(file), self._p._tmp_process)

        # Remove old temp process
        if old_tmp_process is not None:
            files.remove(old_tmp_process)

    def clean_tmp(self) -> None:
        """
        Clean the temporary directory of the current product
        """
        if self._p._tmp_process.exists():
            for tmp_file in self._p._tmp_process.glob("*"):
                files.remove(tmp_file)

    def pixel_size_to_str(self, pixel_size: float | tuple | list = None) -> str:
        """
        Convert a pixel_size to a normalized string

        Args:
            pixel_size (float | tuple | list): Pixel size

        Returns:
            str: Pixel size as a string
        """

        def _res_to_str(res: float) -> str:
            res_str_raw = f"{abs(res):.2f}".replace(".", "-")

            if os.getenv(LEGACY_BAND_NAME_RESOLUTION) != "1":
                # Remove trailing zeros and trailing '-'
                res_str_raw = res_str_raw.rstrip("0").rstrip("-")

            return f"{res_str_raw}m"

        if pixel_size:
            if types.is_iterable(pixel_size):
                res_x = _res_to_str(pixel_size[0])
                res_y = _res_to_str(pixel_size[1])
                res_str = res_x if res_x == res_y else f"{res_x}_{res_y}"
            else:
                res_str = _res_to_str(pixel_size)
        else:
            res_str = _res_to_str(self._p.pixel_size)

        return res_str
