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
"""Archive-aware file access for a product: glob and file readers"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import geopandas as gpd
from lxml import etree, html
from rasterio.crs import CRS
from sertit import path, vectors, xml
from sertit.types import AnyPathStrType, AnyPathType

from eoreader import utils
from eoreader.exceptions import InvalidProductError

if TYPE_CHECKING:
    from eoreader.products.product import Product


class ProductFileAccess:
    """Archive-aware file access for a product (glob and file readers)."""

    def __init__(self, product: Product) -> None:
        self._p = product

    def read_vector(self, glob_str: str, **kwargs) -> gpd.GeoDataFrame:
        """"""
        if self._p.is_archived:
            regex = utils.convert_glob_to_regex(glob_str)
            vec = self.read_archived_vector(archive_regex=regex, **kwargs)
        else:
            try:
                vec = vectors.read(next(self._p.path.glob(glob_str)), **kwargs)
            except StopIteration as exc:
                raise FileNotFoundError(
                    f"Non-existing file '{glob_str}' in {self._p.path}"
                ) from exc

        return vec

    def glob(
        self, glob_str: str, as_rio_path: bool = False, base_path: AnyPathStrType = None
    ) -> AnyPathStrType:
        if base_path is None:
            base_path = self._p.path

        if self._p.is_archived:
            regex = utils.convert_glob_to_regex(glob_str)

            if as_rio_path:
                found_path = self.get_archived_rio_path(
                    regex=regex, archive_path=base_path
                )
            else:
                found_path = self.get_archived_path(regex=regex, archive_path=base_path)
        else:
            try:
                found_path = next(base_path.glob(glob_str))
            except StopIteration as exc:
                raise FileNotFoundError(
                    f"Non-existing file '{glob_str}' in {base_path}"
                ) from exc

        return found_path

    def read_xml(
        self, mtd_from_path: str, mtd_archived: str = None
    ) -> (etree._Element, dict):
        """
        Read metadata and output the metadata XML root and its namespaces as a dict

        Args:
            mtd_from_path (str): Metadata regex (glob style) to find from extracted product
            mtd_archived (str): Metadata regex (re style) to find from archived product

        Returns:
            (etree._Element, dict): Metadata XML root and its namespaces

        """
        try:
            if self._p.is_archived:
                root = self.read_archived_xml(regex=f".*{mtd_archived}")
            else:
                try:
                    try:
                        mtd_file = next(self._p.path.glob(f"**/*{mtd_from_path}"))
                    except ValueError:
                        mtd_file = next(self._p.path.glob(f"*{mtd_from_path}"))

                    try:
                        root = xml.read(mtd_file)
                    except ValueError as ex:
                        raise InvalidProductError from ex
                except StopIteration as ex:
                    raise InvalidProductError(
                        f"Metadata file ({mtd_from_path}) not found in {self._p.path}"
                    ) from ex
        except etree.XMLSyntaxError as exc:
            raise InvalidProductError(
                f"Invalid metadata XML for {self._p.path}!"
            ) from exc

        # Get namespaces map (only useful ones)
        nsmap = {key: f"{{{ns}}}" for key, ns in root.nsmap.items()}
        pop_list = ["xsi", "xs", "xlink"]
        for ns in pop_list:
            if ns in nsmap:
                nsmap.pop(ns)

        return root, nsmap

    def read_html(
        self, mtd_from_path: str, mtd_archived: str = None
    ) -> html.HtmlElement:
        """
        Read metadata and output the metadata HTML root

        Args:
            mtd_from_path (str): Metadata regex (glob style) to find from extracted product
            mtd_archived (str): Metadata regex (re style) to find from archived product

        Returns:
            (html.HtmlElement, dict): Metadata HTML root and its namespaces

        """
        if self._p.is_archived:
            root = self.read_archived_html(f".*{mtd_archived}")
        else:
            try:
                mtd_file = next(self._p.path.glob(f"**/*{mtd_from_path}"))
                if path.is_cloud_path(mtd_file):
                    try:
                        # Try using read_text (faster)
                        root = html.fromstring(mtd_file.read_text())
                    except ValueError:
                        # Try using read_bytes
                        # Slower but works with:
                        # {ValueError}Unicode strings with encoding declaration are not supported.
                        # Please use bytes input or XML fragments without declaration.
                        root = html.fromstring(mtd_file.read_bytes())
                else:
                    # pylint: disable=I1101:
                    # Module 'lxml.etree' has no 'parse' member, but source is unavailable.
                    html_tree = html.parse(str(mtd_file))
                    root = html_tree.getroot()
            except StopIteration as ex:
                raise InvalidProductError(
                    f"Metadata file ({mtd_from_path}) not found in {self._p.path}"
                ) from ex

        return root

    # Thin overloads of the eoreader.utils archive helpers: they default the
    # archive path to the product's and feed the cached file list. The helpers
    # stay in eoreader.utils for external callers.
    def list_archived(self, archive_path: AnyPathStrType = None) -> tuple:
        """
        Overload of utils.get_archived_file_list to use the product's path as archive.
        Return a tuple to make it hashable and therefore digestible by lru_cache.
        See https://stackoverflow.com/questions/49210801/python3-pass-lists-to-function-with-functools-lru-cache
        """

        if archive_path is None:
            archive_path = self._p.path

        return tuple(utils.get_archived_file_list(archive_path))

    def read_archived_file(
        self, regex: str, archive_path: AnyPathStrType = None
    ) -> bytes:
        """Overload of utils.read_archived_file to handle the cached 'get_archived_file_list'"""

        if archive_path is None:
            archive_path = self._p.path

        return utils.read_archived_file(
            archive_path,
            regex=regex,
            file_list=self.list_archived(archive_path),
        )

    def read_archived_xml(
        self, regex: str, archive_path: AnyPathStrType = None
    ) -> etree._Element:
        """Overload of utils.read_archived_xml to handle the cached 'get_archived_file_list'"""

        if archive_path is None:
            archive_path = self._p.path

        return utils.read_archived_xml(
            archive_path,
            regex=regex,
            file_list=self.list_archived(archive_path),
        )

    def read_archived_html(
        self, regex: str, archive_path: AnyPathStrType = None
    ) -> html.HtmlElement:
        """Overload of utils.read_archived_html to handle the cached 'get_archived_file_list'"""

        if archive_path is None:
            archive_path = self._p.path

        return utils.read_archived_html(
            archive_path,
            regex=regex,
            file_list=self.list_archived(archive_path),
        )

    def get_archived_path(
        self,
        regex: str,
        as_list: bool = False,
        case_sensitive: bool = False,
        archive_path: AnyPathStrType = None,
    ) -> list | AnyPathType:
        """Overload of utils.get_archived_path to handle the cached 'get_archived_file_list'"""

        if archive_path is None:
            archive_path = self._p.path

        return archive_path / utils.get_archived_path(
            archive_path=archive_path,
            regex=regex,
            as_list=as_list,
            case_sensitive=case_sensitive,
            file_list=self.list_archived(archive_path),
        )

    def get_archived_rio_path(
        self, regex: str, as_list: bool = False, archive_path: AnyPathStrType = None
    ) -> list | AnyPathType:
        """Overload of utils.get_archived_rio_path to handle the cached 'get_archived_file_list'"""

        if archive_path is None:
            archive_path = self._p.path

        return utils.get_archived_rio_path(
            archive_path=archive_path,
            regex=regex,
            as_list=as_list,
            file_list=self.list_archived(archive_path),
        )

    def read_archived_vector(
        self,
        archive_path: AnyPathStrType = None,
        crs: CRS | str | int | None = None,
        archive_regex: str = None,
        window: Any = None,
        **kwargs,
    ) -> gpd.GeoDataFrame:
        """Overload of sertit.vectors.read to handle the cached 'get_archived_file_list'"""
        if archive_path is None:
            archive_path = self._p.path

        return vectors.read(
            archive_path,
            crs=crs,
            archive_regex=archive_regex,
            window=window,
            file_list=self.list_archived(archive_path),
            **kwargs,
        )
