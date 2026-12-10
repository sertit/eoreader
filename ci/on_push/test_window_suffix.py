"""Script testing the public window-suffix helper"""

import geopandas as gpd
from rasterio.windows import Window
from sertit import files

from eoreader.utils import get_window_suffix


def test_get_window_suffix():
    """Guard the public name (downstream eosets imports it) and its data-free branches"""
    assert get_window_suffix(None) == ""
    # Path-like window: filename-derived suffix
    assert (
        get_window_suffix("HLS.S30.T42RUS.2022241T060629.v2.0.B01.tif")
        == "HLS.S30.T42RUS.2022241T060629.v2.0.B01"
    )
    # GeoDataFrame window: name attr
    aois = gpd.GeoDataFrame(geometry=gpd.points_from_xy([0.0], [0.0], crs="EPSG:2154"))
    aois.attrs["name"] = "AOI_test"
    assert get_window_suffix(aois) == "AOI_test"
    # Pixel window: content-hash fallback
    win = Window(0, 0, 10, 10)
    assert get_window_suffix(win) == f"win{files.hash_file_content(str(win))}"
