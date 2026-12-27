"""Server-side S1 RTC donor reads (src/app/remote_s1.py) and their wiring. No network.

The local path in s1.py is the reference: mean in linear power, then dB; RATIO =
VH_dB - VV_dB; a pixel is valid when finite, > 0 and not nodata in both polarisations.
"""
import types
from datetime import datetime, timezone

import numpy as np
import pytest
from shapely.geometry import box

from src.app import fetch, remote_s1 as R1, remote_s2
from src.app.extract import Zones, labels_for, zone_means
from src.app.providers import Scene
from src.app.s1 import VALID_MIN, to_db


def _gamma0(seed=0, shape=(20, 20)):
    rng = np.random.default_rng(seed)
    vv = (10 ** rng.uniform(-3, 0.5, shape)).astype("float32")      # -30 .. +5 dB
    vh = (10 ** rng.uniform(-4, -0.5, shape)).astype("float32")
    vv[0, :5] = -32768; vh[1, :3] = 0.0; vv[2, :2] = np.nan; vh[3, :4] = -1e-3
    return vv, vh


def _ok(a):
    return np.isfinite(a) & (a > 0) & (a != -32768)


def test_validity_and_values_match_the_local_read():
    vv, vh = _gamma0()
    for raw in (vv, vh):
        lin, ok = R1.power_from_raw(raw)
        assert np.array_equal(ok, _ok(raw)) and np.array_equal(np.isfinite(lin), ok)
        # rounded to the fixed dB scale the server used to send, and no further
        assert np.max(np.abs(to_db(lin[ok]) - to_db(raw[ok].astype(float)))) <= 0.5 / R1.SCALE + 1e-9


def test_out_of_range_db_is_clipped_not_dropped():
    lin, ok = R1.power_from_raw(np.array([1e-12, 1e7]))
    assert ok.all()
    assert to_db(lin)[0] == pytest.approx(R1.DB_MIN) and to_db(lin)[1] == pytest.approx(R1.DB_MAX)


def test_reduce_linear_means_in_linear_then_db_like_s1():
    vv, vh = _gamma0(1)
    zones = Zones([box(0, 0, 400, 800), box(400, 0, 800, 800)], 32630, (0.0, 0.0, 800.0, 800.0))
    labels = labels_for(zones, remote_s2.label_transform(zones.bounds, 40.0), vv.shape)
    (lin_vv, ok_vv), (lin_vh, ok_vh) = R1.power_from_raw(vv), R1.power_from_raw(vh)
    out, vf, n_px = R1.reduce_linear({"VV": lin_vv, "VH": lin_vh}, ok_vv & ok_vh, labels, 2)
    valid = np.isfinite(vv) & (vv > 0) & (vv != -32768) & np.isfinite(vh) & (vh > 0)
    for pol, arr in (("VV", vv), ("VH", vh)):
        m, n_valid, n_total = zone_means(np.where(valid, arr, 0).astype("float32"), valid, labels, 2)
        assert np.allclose(out[pol], to_db(m), atol=2e-3)
    assert np.allclose(vf, n_valid / n_total)
    assert np.allclose(out["RATIO"], out["VH"] - out["VV"])
    assert n_px.tolist() == [200, 200]


def test_valid_min_masks_cells():
    labels = np.array([[1, 1, 2, 2]])
    lin = np.array([[1.0, 1.0, 1.0, np.nan]])
    ok = np.isfinite(lin)
    out, vf, _ = R1.reduce_linear({"VV": lin, "VH": lin}, ok, labels, 2)
    assert vf.tolist() == [1.0, 0.5] and 0.5 < VALID_MIN
    assert out["VV"][0] == 0.0 and np.isnan(out["VV"][1]) and np.isnan(out["RATIO"][1])


def test_fetch_asks_for_both_raw_bands_as_float(monkeypatch):
    from rasterio.io import MemoryFile
    zones = Zones([box(0, 0, 800, 800)], 32630, (0.0, 0.0, 800.0, 800.0))
    seen = {}

    def fake(url, params, timeout, retries):
        seen.update(url=url, params=params)
        with MemoryFile() as mf:
            with mf.open(driver="GTiff", count=2, height=20, width=20, dtype="float32") as ds:
                ds.write(np.stack([np.full((20, 20), 0.1), np.full((20, 20), 0.01)]).astype("float32"))
            return mf.read(), 1, [200]
    monkeypatch.setattr(R1, "get_bytes", fake)
    sc = R1.fetch_scene_cells({"id": "X", "properties": {"proj:epsg": 32630}, "assets": {}}, 32630,
                              zones.polygons, 40.0, zones=zones)
    assert seen["url"].endswith("/20x20.tif") and [v for k, v in seen["params"] if k == "assets"] == ["vv", "vh"]
    assert ("collection", "sentinel-1-rtc") in seen["params"]
    assert not any(k == "expression" for k, _ in seen["params"])
    assert sc.values["VV"][0] == pytest.approx(-10, abs=2e-3) and sc.values["RATIO"][0] == pytest.approx(-10, abs=3e-3)


def test_item_fields():
    it = {"id": "S1X", "properties": {"proj:epsg": 32630, "proj:bbox": [1, 2, 3, 4]}, "assets": {"vv": {}}}
    assert R1.item_fields(it) == ("S1X", 32630, (1, 2, 3, 4))
    sc = Scene("S1Y", "S1", datetime(2022, 5, 1, tzinfo=timezone.utc), {}, {"grid_bounds": [5, 6, 7, 8]}, epsg=32631)
    assert R1.item_fields(sc) == ("S1Y", 32631, (5, 6, 7, 8))


def _scene():
    return Scene("S1Z", "S1", datetime(2022, 5, 1, 17, 49, tzinfo=timezone.utc), {},
                 {"orbit_state": "ascending", "relative_orbit": 132}, epsg=32630)


def test_process_scene_remote_keeps_the_s1_contract(monkeypatch):
    zones = Zones([box(0, 0, 400, 400), box(400, 0, 800, 400)], 32630, (0.0, 0.0, 800.0, 400.0))
    vals = {"VV": np.array([-10.0, np.nan]), "VH": np.array([-17.0, np.nan]), "RATIO": np.array([-7.0, np.nan])}
    monkeypatch.setattr(R1, "fetch_scene_cells",
                        lambda *a, **k: remote_s2.SceneCells("S1Z", vals, np.array([0.95, 0.3]), np.array([100, 100])))
    o, r = R1.process_scene_remote(_scene(), zones)
    assert r is None and o.values["RATIO"][0] == -7.0 and o.orbit == "ascending-132"
    assert o.valid_frac.tolist() == [0.95, 0.3]
    monkeypatch.setattr(R1, "fetch_scene_cells",
                        lambda *a, **k: remote_s2.SceneCells("S1Z", vals, np.array([0.5, 0.3]), np.array([100, 100])))
    o, r = R1.process_scene_remote(_scene(), zones)
    assert o is None and r.reason == "outside"
    with pytest.raises(ValueError):
        R1.process_scene_remote(_scene(), zones, require_zone0=True)


# --- wiring -------------------------------------------------------------------

PC = types.SimpleNamespace(name="planetary-computer")


def test_s1_gate_has_its_own_flag(monkeypatch):
    live = fetch.PROFILES["live"]
    monkeypatch.setattr(fetch, "REMOTE_S1", True)
    monkeypatch.setattr(fetch, "REMOTE_S2", False)
    assert fetch._use_remote(live, PC, False, sensor="S1")
    assert not fetch._use_remote(live, PC, False, sensor="S2")
    assert not fetch._use_remote(live, PC, True, sensor="S1")            # treated area stays local
    assert not fetch._use_remote(fetch.PROFILES["full"], PC, False, sensor="S1")
    monkeypatch.setattr(fetch, "REMOTE_S1", False)
    assert not fetch._use_remote(live, PC, False, sensor="S1")


def test_s1_api_failure_falls_back_to_local_read(monkeypatch):
    def boom(*a, **k):
        raise remote_s2.RemoteError("503")
    calls = []
    monkeypatch.setattr(R1, "process_scene_remote", boom)
    monkeypatch.setattr(fetch.s1mod, "process_scene",
                        lambda sc, zones, sign, res=None, require_zone0=False: calls.append(res) or ("obs", None))
    assert fetch._s1_remote_or_local("scene", "zones", None, res=40.0) == ("obs", None)
    assert calls == [40.0]
