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
"""Metadata reading for a product: STAC XML and NetCDF global attributes.

Metadata synthesized from product attributes stays in ``CustomProduct._read_mtd``.
"""

from __future__ import annotations

import io
import re
import zipfile
from typing import TYPE_CHECKING

import xarray as xr
from lxml import etree
from sertit import path, xml

from eoreader.exceptions import InvalidProductError

if TYPE_CHECKING:
    from eoreader.products.product import Product


class ProductMetadata:
    """Metadata reading for a product: STAC XML and NetCDF global attributes."""

    def __init__(self, product: Product) -> None:
        self._p = product

    def read_xml_stac(self, mtd_url: str, **kwargs) -> (etree._Element, dict):
        """
        Read metadata and output the metadata XML root and its namespaces as a dict

        Args:
            mtd_url (str): STAC metadata file to read
            kwargs: Additional arguments

        Returns:
            (etree._Element, dict): Metadata XML root and its namespaces

        """
        mtd_str = self._p.read_href(mtd_url, clients=self._p.clients)
        root = etree.fromstring(mtd_str)

        # Get namespaces map (only useful ones)
        nsmap = {key: f"{{{ns}}}" for key, ns in root.nsmap.items()}
        pop_list = ["xsi", "xs", "xlink"]
        for ns in pop_list:
            if ns in nsmap:
                nsmap.pop(ns)

        return root, nsmap

    def read_netcdf(self, global_attr_names: list) -> (etree._Element, dict):
        """
        Read the NetCDF global attributes of the product's geometry file and
        convert them to an XML root element.

        Returns:
            (etree._Element, dict): Metadata XML root and an empty namespace dict
        """
        # Open first nc file as every file should have the global attributes
        # Here in read_mtd we don't know which type of product we have (before determining the correct constellation)
        # Manage archives
        if self._p.is_archived:
            if path.is_cloud_path(self._p.path):
                # Download the whole product (sadly)
                on_disk = io.BytesIO(self._p.path.read_bytes())
            else:
                on_disk = self._p.path

            # Cannot read zipped+netcdf files -> we are forced to dezip them
            with zipfile.ZipFile(on_disk, "r") as zip_ds:
                filenames = [f.filename for f in zip_ds.filelist]
                regex = re.compile(f".*{self._p._tie_geo_file}")
                with io.BytesIO(
                    zip_ds.read(list(filter(regex.match, filenames))[0])
                ) as bf:
                    netcdf_ds = xr.open_dataset(bf)
        else:
            geom_file = self._p.path.joinpath(self._p._tie_geo_file)

            if not geom_file.is_file():
                raise InvalidProductError(
                    "This Sentinel-3 product has no geometry file !"
                )

            # Open DS
            if path.is_cloud_path(geom_file):
                with io.BytesIO(geom_file.read_bytes()) as bf:
                    netcdf_ds = xr.open_dataset(bf)
            else:
                netcdf_ds = xr.open_dataset(geom_file)

        # Parsing global attributes
        mtd_el = xml.convert_to_xml(netcdf_ds, attributes=global_attr_names)

        # Close dataset
        netcdf_ds.close()

        return mtd_el, {}
