"""Server-side control reads (src/app/remote_s2.py): the index arithmetic, offset
handling, window/grid rules and the zonal reduction. No network.

Until 2026-12 the arithmetic ran on the server as a titiler (numexpr) expression. That
expression is kept here as the reference: numexpr parses with Python's own grammar, so
evaluating it with numpy bound to the same names gives what the server returned.
"""
import numpy as np
import pytest
from rasterio import Affine
from shapely.geometry import box

from src.app import remote_s2 as R
from src.app.extract import Zones, labels_for, zone_means
from src.app.s2 import CLEAR_MIN, DN_OFFSET, SCL_CLEAR, _nd, needs_offset, reflectance

API_EXPRESSION_LIMIT = 384        # characters; HTTP 400 above it (seen 2026-12-27)


# --- the retired server expression -------------------------------------------

def _old_expression(baseline, indices) -> str:
    def dn(asset):
        v, off = f"{asset}_b1", f"{DN_OFFSET:.1f}"
        return f"where({v}>{off},{v}-{off},0.0)" if needs_offset(baseline) else f"({v}*1.0)"
    clear = "(" + "|".join(f"(SCL_b1=={c})" for c in SCL_CLEAR) + ")"
    parts = []
    for i in indices:
        a, b = (dn(x) for x in R.INDEX_BANDS[i])
        val = f"floor((({a}-{b})/({a}+{b})+1.0)*{R.SCALE:.1f}+1.5)"
        q = f"where({clear},where(({a}+{b})>0,{val},65534.0),65535.0)"
        parts += [f"floor({q}/256.0)", f"{q}-floor({q}/256.0)*256.0"]
    return ";".join(parts)


def _old_server(bands, baseline, indices):
    """Index values and clear flag as decoded from the old server's PNG."""
    used = {k: bands[k] for k in R.assets_for(indices)}
    masked = np.any([v == 0 for v in used.values()], axis=0)      # its nodata rule: 0 in every band
    parts = [np.where(masked, 0, p) for p in _eval(_old_expression(baseline, indices), used)]
    vals, clear = [], None
    for hi, lo in zip(parts[::2], parts[1::2]):
        q = hi.astype("uint8").astype(int) * 256 + lo.astype("uint8").astype(int)
        clear = (q != 65535) & (q != 0)
        vals.append(np.where((q >= 1) & (q <= 2 * R.SCALE + 1), (q - 1) / R.SCALE - 1.0, np.nan))
    return vals, clear


def _eval(expr: str, bands: dict) -> list[np.ndarray]:
    env = {f"{k}_b1": v for k, v in bands.items()}
    env.update(where=np.where, floor=np.floor)
    with np.errstate(invalid="ignore", divide="ignore"):
        return [np.asarray(eval(part, {"__builtins__": {}}, env), dtype="float64")
                for part in expr.split(";")]


def _bands(seed=0, n=4000):
    rng = np.random.default_rng(seed)
    b = {k: rng.integers(0, 6000, n).astype("uint16") for k in ("B03", "B04", "B08", "B12")}
    b["B04"][:50] = 0; b["B08"][:50] = 0            # undefined index (a + b = 0)
    b["B04"][50:100] = 900; b["B08"][50:100] = 950  # both below the offset
    b["SCL"] = rng.integers(0, 12, n).astype("uint8")
    return b


def _local(bands, index, baseline):
    r = {k: reflectance(bands[k], baseline) for k in ("B03", "B04", "B08", "B12")}
    a, b = R.INDEX_BANDS[index]
    return _nd(r[a], r[b]), np.isin(bands["SCL"], SCL_CLEAR)


@pytest.mark.parametrize("baseline", ["05.10", "04.00", "03.01", "02.14", None, "junk"])
@pytest.mark.parametrize("indices", [("NDVI", "NDWI"), ("NBR",), ("NDWI", "NBR")])
def test_values_are_the_ones_the_server_expression_gave(baseline, indices):
    bands = _bands()
    new, clear = R.index_from_dn({k: bands[k] for k in R.assets_for(indices)}, baseline, indices)
    old, old_clear = _old_server(bands, baseline, indices)
    assert np.array_equal(clear, old_clear)
    for a, b in zip(new, old):
        assert np.array_equal(a, b, equal_nan=True)


@pytest.mark.parametrize("baseline", ["05.10", "03.01"])
@pytest.mark.parametrize("index", ["NDVI", "NDWI", "NBR"])
def test_values_match_the_local_read(baseline, index):
    bands = {k: np.maximum(v, 1) for k, v in _bands().items()}       # DN 0 is the one agreed difference
    (v,), clear = R.index_from_dn({k: bands[k] for k in R.assets_for((index,))}, baseline, (index,))
    ref, ref_clear = _local(bands, index, baseline)
    assert np.array_equal(clear, ref_clear)
    usable = ref_clear & np.isfinite(ref)
    assert np.array_equal(np.isfinite(v), usable)
    assert np.max(np.abs(v[usable] - ref[usable])) <= 0.5 / R.SCALE + 1e-6    # local path is float32


def _one(b04, b08, scl, baseline):
    bands = {"B08": np.array([b08], "uint16"), "B04": np.array([b04], "uint16"), "SCL": np.array([scl], "uint16")}
    (v,), clear = R.index_from_dn(bands, baseline, ("NDVI",))
    return v[0], bool(clear[0])


def test_offset_only_from_baseline_04_and_clipped_at_zero():
    assert _one(1500, 3000, 4, "05.00")[0] == pytest.approx((2000 - 500) / 2500, abs=1e-4)
    assert _one(1500, 3000, 4, "03.00")[0] == pytest.approx((3000 - 1500) / 4500, abs=1e-4)
    assert _one(500, 3000, 4, "05.00")[0] == 1.0                     # 500 is below the offset: 0, not -500


def test_cloud_undefined_and_no_data_pixels():
    v, clear = _one(1500, 3000, 9, "05.00")
    assert np.isnan(v) and not clear                                 # cloud
    v, clear = _one(900, 950, 4, "05.00")
    assert np.isnan(v) and clear                                     # both below the offset: clear, no index
    v, clear = _one(0, 3000, 4, "03.00")
    assert np.isnan(v) and not clear                                 # DN 0 in any band is no data


def test_requests_ask_for_raw_bands_and_never_send_an_expression():
    assert R.assets_for(("NDVI", "NDWI")) == ["B08", "B04", "B03", "SCL"]
    assert R.assets_for(("NBR",)) == ["B08", "B12", "SCL"]
    with pytest.raises(ValueError):
        R.assets_for(("NDVI", "NDWI", "NBR"))                        # five bands do not fit in a PNG
    p = R.request_params(R.COLLECTION, "X", 32630, R.assets_for(("NBR",)))
    assert [v for k, v in p if k == "assets"] == ["B08", "B12", "SCL"]
    assert ("dst_crs", "epsg:32630") in p and ("coord_crs", "epsg:32630") in p
    assert ("resampling", "nearest") in p and ("asset_as_band", "true") in p
    assert not any(k == "expression" for k, _ in p)
    assert len(_old_expression("03.00", ("NBR",))) > API_EXPRESSION_LIMIT       # why it was retired


def _png(stack):
    from rasterio.io import MemoryFile
    with MemoryFile() as mf:
        with mf.open(driver="PNG", count=stack.shape[0], height=stack.shape[1], width=stack.shape[2],
                     dtype=stack.dtype) as ds:
            ds.write(stack)
        return mf.read()


def test_fetch_scene_cells_reads_the_bands_in_the_order_it_asked_for(monkeypatch):
    zones = Zones([box(0, 0, 800, 800)], 32630, (0.0, 0.0, 800.0, 800.0))
    dn = {"B08": 3000, "B04": 1500, "B03": 2500, "SCL": 4}
    seen = {}

    def fake(url, params, timeout, retries):
        seen["assets"] = [v for k, v in params if k == "assets"]
        return _png(np.stack([np.full((20, 20), dn[a], "uint16") for a in seen["assets"]])), 1, [200]
    monkeypatch.setattr(R, "get_bytes", fake)
    item = {"id": "X", "properties": {"s2:processing_baseline": "05.00", "proj:epsg": 32630}, "assets": {}}
    sc = R.fetch_scene_cells(item, 32630, zones.polygons, 40.0, index=("NDVI", "NDWI"), zones=zones)
    assert sc.values["NDVI"][0] == pytest.approx(1500 / 2500, abs=1e-4)
    assert sc.values["NDWI"][0] == pytest.approx((1500 - 2000) / 3500, abs=1e-4)
    assert sc.clear_frac.tolist() == [1.0]
    monkeypatch.setattr(R, "get_bytes", lambda *a, **k: (_png(np.zeros((4, 20, 20), "uint8")), 1, [200]))
    with pytest.raises(R.RemoteError):                               # 8-bit data would be wrong, not just coarse
        R.fetch_scene_cells(item, 32630, zones.polygons, 40.0, index=("NDVI", "NDWI"), zones=zones)


def test_output_grid_matches_local_decimated_read_rounding():
    # 24 600 m x 25 260 m window at 10 m = 2460 x 2526 px -> 615 x 631.5 -> 632
    assert R.output_grid((677400.0, 5689980.0, 702000.0, 5715240.0), 40.0) == (615, 632)
    # same answer from the 20 m SCL (1230 x 1263 px, x0.5)
    assert R.output_grid((677400.0, 5689980.0, 702000.0, 5715240.0), 40.0, 20.0) == (615, 632)


def test_clip_bounds_to_tile():
    tile = (600000.0, 5690220.0, 709800.0, 5800020.0)
    assert R.clip_bounds((677400.0, 5689980.0, 702000.0, 5715240.0), tile) == \
        (677400.0, 5690220.0, 702000.0, 5715240.0)
    assert R.clip_bounds((0, 0, 1, 1), tile) is None
    assert R.clip_bounds((1, 2, 3, 4), None) == (1, 2, 3, 4)


def test_label_transform_is_the_local_convention():
    t = R.label_transform((100.0, 200.0, 500.0, 900.0), 40.0)
    assert t == Affine(40.0, 0.0, 100.0, 0.0, -40.0, 900.0)


def test_reduce_cells_matches_extract_zone_means_and_clear_rule():
    cells = [box(0, 0, 400, 400), box(400, 0, 800, 400), box(0, 400, 400, 800)]
    zones = Zones(cells, 32630, (0.0, 0.0, 800.0, 800.0))
    tr = R.label_transform(zones.bounds, 40.0)
    labels = labels_for(zones, tr, (20, 20))
    rng = np.random.default_rng(1)
    vals = rng.uniform(-1, 1, (20, 20))
    clear = rng.uniform(0, 1, (20, 20)) < 0.9
    clear[:10, :10] = False                           # cell 3 (top-left) cloudy
    vals_masked = np.where(clear, vals, np.nan)
    vals_masked[15, 15] = np.nan                      # clear but undefined
    means, cf, n_px = R.reduce_cells([vals_masked], clear, labels, 3)
    ref, _, n_tot = zone_means(np.nan_to_num(vals_masked), np.isfinite(vals_masked), labels, 3)
    assert np.allclose(means[0], ref, equal_nan=True)
    assert n_px.tolist() == n_tot.tolist() == [100, 100, 100]
    assert cf[2] == 0.0 and cf[0] > CLEAR_MIN - 0.2


def test_item_fields_from_stac_dict_and_scene():
    it = {"id": "S2X", "properties": {"s2:processing_baseline": "05.10", "proj:code": "EPSG:32630"},
          "assets": {"SCL": {"proj:bbox": [1, 2, 3, 4]}}}
    assert R.item_fields(it) == ("S2X", "05.10", 32630, (1, 2, 3, 4))
    from datetime import datetime, timezone
    from src.app.providers import Scene
    sc = Scene("S2Y", "S2", datetime(2020, 1, 1, tzinfo=timezone.utc), {}, {"baseline": "02.14"}, epsg=32631)
    assert R.item_fields(sc) == ("S2Y", "02.14", 32631, None)


def test_process_scene_remote_keeps_the_process_scene_contract(monkeypatch):
    from datetime import datetime, timezone
    from src.app.providers import Scene
    zones = Zones([box(0, 0, 400, 400), box(400, 0, 800, 400)], 32630, (0.0, 0.0, 800.0, 800.0))
    sc = Scene("S2Z", "S2", datetime(2021, 5, 1, 10, 30, tzinfo=timezone.utc), {}, {"baseline": "05.00"},
               epsg=32630)

    def fake(scene, epsg, polys, res, index, zones):
        return R.SceneCells(scene.id, {"NDVI": np.array([0.5, np.nan])}, np.array([0.9, 0.2]), np.array([100, 100]))
    monkeypatch.setattr(R, "fetch_scene_cells", fake)
    obs, rec = R.process_scene_remote(sc, zones)
    assert rec is None and obs.values["NDVI"][0] == 0.5
    assert set(obs.values) == {"NDVI", "NDWI", "NBR"} and np.all(np.isnan(obs.values["NBR"]))
    assert obs.minute_key == "2021-05-01T10:30"

    def cloudy(scene, epsg, polys, res, index, zones):
        return R.SceneCells(scene.id, {"NDVI": np.array([np.nan, np.nan])}, np.array([0.5, 0.1]), np.array([100, 100]))
    monkeypatch.setattr(R, "fetch_scene_cells", cloudy)
    obs, rec = R.process_scene_remote(sc, zones)
    assert obs is None and rec.reason == "cloud"
    with pytest.raises(ValueError):
        R.process_scene_remote(sc, zones, require_zone0=True)
