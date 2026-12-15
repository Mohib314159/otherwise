"""fetch_covariates survives DEM windows one pixel thick.

Such a window appears where the search area's bounding box clips a neighbouring
DEM tile by a sliver: nl-hansen-036's control ring reaches 52.00028 N, so its
read of the N52 tile is one row tall. np.gradient raised on it, the whole
covariate fetch failed, and the run went on with no land cover for donor
matching. Tile reads are faked here, so no network is needed.
"""
from __future__ import annotations

import math

import numpy as np
import pytest
from rasterio.transform import from_bounds, from_origin
from shapely.geometry import box

from src.app import covariates as covmod
from src.app.extract import Zones

EPSG = 32631                                   # UTM 31N: the box is near 3.58 E, 52.08 N
POLY = box(540_000, 5_770_000, 540_300, 5_770_300)
CROPLAND = 40


def _patch_reads(monkeypatch, dem_for_url):
    """WorldCover reads return cropland everywhere; DEM reads return
    dem_for_url(url, zones) -> (array, transform), or None for no data."""
    def fake_read_window(url, zones, out_res=None):
        if "WorldCover" in url:
            return np.full((6, 6), CROPLAND, dtype=np.uint8), from_bounds(*zones.bounds, 6, 6), 0
        r = dem_for_url(url, zones)
        return None if r is None else (r[0], r[1], None)
    monkeypatch.setattr(covmod, "read_window", fake_read_window)


@pytest.mark.parametrize("shape", [(1, 12), (12, 1)], ids=["1xN", "Nx1"])
def test_one_pixel_thick_dem_window_keeps_elevation_and_landcover(monkeypatch, shape):
    with pytest.raises(ValueError):            # the input really is the case np.gradient rejects
        np.gradient(np.zeros(shape), 1.0, 1.0)
    dem = np.linspace(100.0, 111.0, shape[0] * shape[1], dtype="float32").reshape(shape)
    _patch_reads(monkeypatch, lambda url, zones: (dem, from_bounds(*zones.bounds, shape[1], shape[0])))

    cov = covmod.fetch_covariates([POLY], EPSG, 2021)

    zones = Zones.build([POLY], EPSG, 4326)
    labels = covmod.labels_for(zones, from_bounds(*zones.bounds, shape[1], shape[0]), shape)
    assert (labels == 1).any()
    assert cov.elevation[0] == pytest.approx(float(dem[labels == 1].astype(float).mean()), rel=1e-12)
    assert cov.landcover[0] == CROPLAND and cov.landcover_frac[0] == 1.0
    assert np.isnan(cov.slope[0])              # no gradient across a one-pixel-thick window


def test_tile_edge_sliver_leaves_the_main_window_unchanged(monkeypatch):
    """The nl-hansen-036 layout: one ordinary DEM window plus a one-row sliver of
    the next tile up. With the sliver, every covariate equals what the ordinary
    window gives alone, and the slope is that of the DEM (a tilted plane)."""
    rows, cols, rise = 20, 24, 0.1             # plane rising 0.1 m per metre eastward
    main_url = covmod.dem_url(3.5, 52.5)       # N52 tile; the sliver comes from N53

    def plane(zones):
        tr = from_bounds(*zones.bounds, cols, rows)
        lat = tr.f + tr.e * rows / 2           # metres per pixel as fetch_covariates computes them
        dx = abs(tr.a) * 111_320.0 * math.cos(math.radians(lat))
        return 100.0 + rise * dx * np.tile(np.arange(cols, dtype=float), (rows, 1)), tr

    def sliver(zones):                         # one 1-arcsec row along the top of the padded bounds
        minx, _, maxx, maxy = zones.bounds
        return np.full((1, cols), 500.0), from_origin(minx, maxy, (maxx - minx) / cols, 1 / 3600)

    def run(with_sliver):
        dem_tiles = [(3.5, 52.5), (3.5, 53.5)] if with_sliver else [(3.5, 52.5)]
        monkeypatch.setattr(covmod, "_tiles", lambda bounds, step: [(4.5, 52.5)] if step == 3.0 else dem_tiles)
        _patch_reads(monkeypatch, lambda url, zones: (plane if url == main_url else sliver)(zones))
        return covmod.fetch_covariates([POLY], EPSG, 2021)

    alone = run(with_sliver=False)
    both = run(with_sliver=True)

    assert alone.slope[0] == pytest.approx(math.degrees(math.atan(rise)), rel=1e-9)
    for f in ("landcover", "landcover_frac", "elevation", "slope"):
        assert np.array_equal(getattr(both, f), getattr(alone, f)), f
