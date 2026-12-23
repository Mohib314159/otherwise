"""The static copy (scripts/export_static.py) and the address redaction it relies on."""
from __future__ import annotations

import io
import json
import re
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from scripts import export_static as ex
from src.app import server
from src.app.redact import redact_urls

# a made-up signature, only ever used to prove it is removed
FAKE = "https://store.example/a/B04.tif?st=2026-01-01&se=2026-01-02&sig=NOTAREALSIGNATURE0000"
SITE = "https://someone.example/otherwise/"


@pytest.fixture(scope="module")
def site(tmp_path_factory):
    out = tmp_path_factory.mktemp("export") / "site"
    ex.export(out, SITE)
    return out


@pytest.fixture(scope="module")
def api():
    return TestClient(server.app)


@pytest.fixture(scope="module")
def ids(api):
    listed = [e["id"] for e in api.get("/api/showcase").json()]
    assert len(listed) == 10
    return listed


def _json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def test_every_listed_run_has_its_page_data_and_images(site, ids):
    for rid in ids:
        assert (site / "v" / rid / "index.html").is_file()
        run = _json(site / "api" / "runs" / f"{rid}.json")
        frames = _json(site / "api" / "runs" / rid / "frames.json")
        wanted = set(re.findall(r'"(/api/runs/[^"]+\.webp)"', json.dumps([run, frames])))
        assert wanted, rid
        for url in wanted:
            assert (site / url.lstrip("/")).is_file(), url
        assert (site / "api" / "runs" / rid / "thumb.webp").is_file()


def test_saved_data_is_what_the_app_answers(site, api, ids):
    for path in ("/api/showcase", "/api/track-record", "/api/review/results"):
        assert _json(site / f"{path.lstrip('/')}.json") == ex.as_webp(api.get(path).json()), path
    for rid in ids:
        expected = ex.as_webp(ex.strip_receipts(api.get(f"/api/runs/{rid}").json()))
        assert _json(site / "api" / "runs" / f"{rid}.json") == expected, rid


def test_webp_copies_hold_the_same_pixels(site, api, ids):
    for rid in ids:
        for tag in ("before", "after"):
            with Image.open(io.BytesIO(api.get(f"/api/runs/{rid}/{tag}.png").content)) as a, \
                    Image.open(site / "api" / "runs" / rid / f"{tag}.webp") as b:
                assert a.convert("RGBA").tobytes() == b.convert("RGBA").tobytes()


def _pages(site):
    return sorted(site.rglob("index.html"))


def test_every_page_says_it_is_saved_and_dated_and_offers_the_live_app(site):
    assert len(_pages(site)) == 12
    for page in _pages(site):
        doc = page.read_text(encoding="utf-8")
        assert "Saved example, not live." in doc, page
        assert re.search(r"Computed [\w ]*\d{4}", doc), page
        assert ex.LIVE_URL in doc
        assert "window.STATIC_DEMO=true" in doc
        assert "pwa.js" not in doc and "manifest" not in doc


def test_pages_work_from_a_sub_folder(site):
    """No address in a page starts at the domain root, and every local one exists."""
    for page in _pages(site):
        doc = page.read_text(encoding="utf-8")
        for url in re.findall(r'\b(?:href|src)="([^"]*)"', doc):
            if re.match(r"(https?:)?//|#|\$\{|data:", url):
                continue
            assert not url.startswith("/"), (page, url)
            target = (page.parent / url.split("#")[0].split("?")[0]).resolve()
            assert target.exists(), (page, url)


def test_link_previews_use_the_given_site_address(site, ids):
    doc = (site / "v" / ids[0] / "index.html").read_text(encoding="utf-8")
    assert f'content="{SITE}v/{ids[0]}/"' in doc
    assert f'content="{SITE}api/runs/{ids[0]}/after.png"' in doc
    assert "testserver" not in doc


def test_front_page_opens_on_a_clear_case_with_before_and_after(site, api):
    doc = (site / "index.html").read_text(encoding="utf-8")
    first_real = next(e for e in api.get("/api/showcase").json() if e["status"] == "REAL")
    assert f'href="v/{first_real["id"]}/"' in doc
    assert f'api/runs/{first_real["id"]}/before.webp' in doc
    assert f'api/runs/{first_real["id"]}/after.webp' in doc
    assert doc.count('<li><a href="v/') == 10
    assert "WorldDEM-30" in doc


def test_no_signature_is_left(site):
    ex.check_no_signatures(site)
    for p in site.rglob("*.json"):
        assert "sig=" not in p.read_text(encoding="utf-8"), p


def test_a_left_over_signature_fails_the_build_without_printing_it(tmp_path):
    (tmp_path / "x.json").write_text(json.dumps({"detail": FAKE}))
    with pytest.raises(ex.ExportError) as err:
        ex.check_no_signatures(tmp_path)
    assert "x.json" in str(err.value) and "NOTAREAL" not in str(err.value)


def test_export_will_not_empty_an_unrelated_folder(tmp_path):
    (tmp_path / "keep.txt").write_text("mine")
    with pytest.raises(ex.ExportError):
        ex.export(tmp_path)
    assert (tmp_path / "keep.txt").read_text() == "mine"


@pytest.mark.parametrize("text", [
    f"Read failed: '{FAKE}' not recognized",
    f"/vsicurl/{FAKE}",
    "/vsicurl?url=https%3A%2F%2Fstore.example%2Fa.tif%3Fsig%3DNOTAREALSIGNATURE0000",
])
def test_redact_urls_removes_signatures(text):
    out = redact_urls(text)
    assert "NOTAREAL" not in out and "store.example" in out


def test_redact_urls_leaves_ordinary_text_alone():
    text = "Band B08 window did not match; see https://example.org/docs/page"
    assert redact_urls(text) == text


def test_a_failed_scene_read_is_recorded_without_the_signature(monkeypatch):
    from src.app import fetch
    from src.app.providers import Scene

    monkeypatch.setattr(fetch.Zones, "build", classmethod(lambda cls, *a: None))
    scene = Scene(id="s", sensor="S2", datetime=datetime(2024, 1, 1, tzinfo=timezone.utc),
                  hrefs={}, props={}, geometry=None)

    def process(*args, **kwargs):
        raise OSError(f"'{FAKE}' does not exist")

    _, receipts = fetch._run({32633: [scene]}, [], 4326, None, process, lambda *a: None, "stage", workers=1)
    detail = receipts[0].detail
    assert detail.startswith("Read failed:") and "B04.tif" in detail
    assert "sig=" not in detail and "NOTAREAL" not in detail
