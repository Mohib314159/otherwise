"""Write a static copy of the app holding the saved showcase runs.

    python scripts/export_static.py dist --site-url https://example.github.io/otherwise/

Every page, JSON file and image is the app's own response (FastAPI TestClient).
Nothing is computed, run live or downloaded here. The copy uses relative
addresses, so it works at the root of a domain or in any sub-folder. It differs
from the live app in these ways only:

- pages carry a "Saved example, not live" line, and controls that need the
  server point at the live app instead;
- the front page shows one saved check and the list of all of them, in place of
  the draw-your-own map;
- PNG images are stored as lossless WebP (same pixels, fewer bytes);
- query strings are removed from addresses in receipts, and the build fails if
  a signature parameter is left anywhere.
"""
from __future__ import annotations

import argparse
import html
import io
import json
import os
import re
import shutil
import sys
import tempfile
from datetime import date
from pathlib import Path
from string import Template

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

LIVE_URL = "https://otherwise-r1vd.onrender.com"
ORIGIN = "http://testserver"
PAGE_FILES = ("app.css", "mobile.css", "desktop.css", "evidence.css", "common.js",
              "verdict.js", "track.js", "chart.js", "favicon.svg", "icon-180.png")
TEXT_SUFFIXES = {".html", ".json", ".js", ".css", ".svg", ".md", ".txt"}
_LEFTOVER = re.compile(
    r"(?:\?|&|&amp;|%3F|%26)(?:sig|signature|x-amz-signature)(?:=|%3D)"
    r"|(?<![A-Za-z_])(?:sig|x-amz-signature)(?:=|%3D)[A-Za-z0-9%+/]{12,}", re.IGNORECASE)


class ExportError(RuntimeError):
    pass


# ---- small pieces -----------------------------------------------------------

def day(iso: str) -> date:
    return date.fromisoformat(iso[:10])


def fmt_date(d: date, year: bool = True) -> str:
    return f"{d.day} {d:%b}" + (f" {d.year}" if year else "")


def date_range(days: list[date]) -> str:
    lo, hi = min(days), max(days)
    return fmt_date(lo) if lo == hi else f"{fmt_date(lo, lo.year != hi.year)} to {fmt_date(hi)}"


def saved_note(days: list[date]) -> str:
    return ('<p class="saved-note"><strong>Saved example, not live.</strong> '
            f'Computed {date_range(days)}. '
            f'<a href="{LIVE_URL}/#new">Draw your own area on the live app</a> '
            '(the first load takes about a minute).</p>')


def rel(path: str, depth: int) -> str:
    """A root path as a relative address from a page `depth` folders down."""
    up = "../" * depth
    path = path.split("?")[0] if path.startswith("/static/") else path
    path = re.sub(r"^/(v/[^/?#]+|track-record)(?=$|[?#])", r"/\1/", path)
    return (up + path[1:]) or "./"


def relativise(doc: str, depth: int) -> str:
    doc = doc.replace('href="/#new"', f'href="{LIVE_URL}/#new"')
    doc = re.sub(r'\b(href|src|srcset)="(/(?!/)[^"]*)"',
                 lambda m: f'{m[1]}="{rel(m[2], depth)}"', doc)
    return doc


def finish_page(doc: str, depth: int, note_days: list[date]) -> str:
    """Turn one of the app's pages into its saved form."""
    # the saved copy is not installable: no service worker, manifest or app metadata
    doc = re.sub(r'<script type="module" src="/static/pwa\.js[^"]*"></script>\n?', "", doc)
    doc = re.sub(r'<link rel="manifest"[^>]*>\n?', "", doc)
    doc = re.sub(r'<meta name="apple-mobile-web-app[^>]*>\n?', "", doc)
    doc = doc.replace('href="/#new">New check</a>', f'href="{LIVE_URL}/#new">New area (live app)</a>')
    style = (ROOT / "static_demo" / "saved-note.css").read_text(encoding="utf-8")
    head = f"<script>window.STATIC_DEMO=true</script>\n<style>\n{style}</style>\n</head>"
    doc = doc.replace("</head>", head, 1)
    doc, n = re.subn(r"(<body[^>]*>)", lambda m: m[1] + "\n" + saved_note(note_days), doc, count=1)
    if n != 1:
        raise ExportError("page has no <body>")
    return relativise(doc, depth)


def strip_receipts(run: dict) -> dict:
    from src.app.redact import redact_urls
    for receipt in run.get("receipts") or []:
        if isinstance(receipt.get("detail"), str):
            receipt["detail"] = redact_urls(receipt["detail"])
    return run


def image_paths(value) -> set[str]:
    """Every saved image the JSON points at."""
    if isinstance(value, str):
        return {value} if re.fullmatch(r"/api/runs/[\w-]+/[\w-]+\.png", value) else set()
    items = value.values() if isinstance(value, dict) else value if isinstance(value, list) else ()
    return set().union(*(image_paths(v) for v in items)) if items else set()


def as_webp(value):
    """The same JSON with image addresses naming the WebP copies."""
    if isinstance(value, str):
        return value[:-4] + ".webp" if image_paths(value) else value
    if isinstance(value, list):
        return [as_webp(v) for v in value]
    if isinstance(value, dict):
        return {k: as_webp(v) for k, v in value.items()}
    return value


def webp_bytes(png: bytes, size: int | None = None) -> bytes:
    from PIL import Image
    with Image.open(io.BytesIO(png)) as im:
        out = io.BytesIO()
        if size:        # a small preview: resized, so quality no longer means pixel for pixel
            im.convert("RGB").resize((size, size), Image.LANCZOS).save(out, "WEBP", quality=82, method=6)
        else:
            im.save(out, "WEBP", lossless=True, quality=80, method=4, exact=True)
        return out.getvalue()


def check_no_signatures(out: Path) -> None:
    bad = [str(p.relative_to(out)) for p in sorted(out.rglob("*"))
           if p.is_file() and p.suffix in TEXT_SUFFIXES
           and _LEFTOVER.search(p.read_text(encoding="utf-8", errors="replace"))]
    if bad:     # names only: never print the value
        raise ExportError("a signature parameter is left in: " + ", ".join(bad))


# ---- the front page ---------------------------------------------------------

def signal_value(signal: str, value: float, sign: bool = False) -> str:
    radar = signal in ("VV", "VH", "RATIO")
    text = f"{abs(value):.1f} dB" if radar else f"{abs(value):.2f}"
    return ("\u2212" if value < 0 else "+" if sign else "") + text


def case_text(run: dict) -> tuple[str, str]:
    """The finding and its checks for the front-page case, from the run's own fields."""
    from src.app.report import SIGNAL_LABEL
    lead = run["verdict"]["lead_signal"]
    sig = run["signals"][lead]
    name = SIGNAL_LABEL.get(lead, lead)
    name = name[0].upper() + name[1:]
    direction = "fell" if sig["point"] < 0 else "rose"
    finding = (f"{name} {direction} {signal_value(lead, abs(sig['point']))} further here than in the "
               f"matched control areas, over the {run['post_months']} months after "
               f"{fmt_date(day(run['event_date']))}.")
    checks = [f"90% interval {signal_value(lead, sig['lo'], True)} to {signal_value(lead, sig['hi'], True)}"]
    n = sig.get("placebo_n")
    if n:
        k = max(0, round(sig["placebo_p_effect"] * (n + 1)) - 1)
        checks.append(f"{k} of {n} comparable untouched places moved this much")
    flags = sig.get("time_placebo_flags") or []
    if flags:
        checks.append(f"{sum(map(bool, flags))} of {len(flags)} fake earlier dates fired")
    return finding, " · ".join(checks)


VERDICT_TEXT = {"REAL": "Real change", "NOT_REAL": "Not real", "CANT_TELL": "Can\u2019t tell"}


def ledger_row(entry: dict) -> str:
    esc = html.escape
    label = entry["label"]
    place, _, event = label.partition(":")
    documented = entry.get("expected") == "REAL"
    status = entry["status"]
    if documented:
        note = "documented event" + ("" if status == "REAL" else ", not confirmed by the test")
    else:
        note = "nothing documented here"
    return (f'      <li><a href="v/{entry["id"]}/">'
            f'<img src="api/runs/{entry["id"]}/thumb.webp" width="88" height="88" alt="" loading="lazy" decoding="async">'
            f'<span><strong>{esc(place.strip())}</strong><small>{esc(event.strip())}</small></span>'
            f'<span><b class="v-{status}">{VERDICT_TEXT[status]}</b><small class="note">{note}</small></span>'
            '</a></li>')


def front_page(showcase: list[dict], runs: dict[str, dict], site_url: str, days: list[date]) -> str:
    from src.app.report import DATA_ATTRIBUTION
    real = [e for e in showcase if e["status"] == "REAL" and e.get("expected") == "REAL"]
    if not real:
        raise ExportError("no clear saved example to open with")
    # the first listed REAL check is the one the index leads with
    case = real[0]
    run = runs[case["id"]]
    before, after = run["imagery"]["before"], run["imagery"]["after"]
    finding, checks = case_text(run)
    counts: dict[str, int] = {}
    for e in showcase:
        counts[e["status"]] = counts.get(e["status"], 0) + 1
    count_line = f"{len(showcase)} saved checks: " + ", ".join(
        f"{counts[s]} {VERDICT_TEXT[s].lower()}" for s in ("REAL", "NOT_REAL", "CANT_TELL") if counts.get(s))
    share = ""
    if site_url:
        image = f"{site_url}api/runs/{case['id']}/after.png"
        share = "\n".join(f'<meta property="{k}" content="{html.escape(v)}">' for k, v in (
            ("og:title", "Otherwise: did it really change?"), ("og:url", site_url), ("og:image", image)))
    src = lambda url: url.lstrip("/")[:-4] + ".webp"
    doc = Template((ROOT / "static_demo" / "home.html").read_text(encoding="utf-8")).substitute(
        share=share, case_id=case["id"], case_place=html.escape(case["label"]),
        case_status=case["status"], case_verdict=VERDICT_TEXT[case["status"]],
        case_finding=html.escape(finding), case_checks=html.escape(checks), count_line=count_line,
        before=src(before["url"]), after=src(after["url"]),
        overlay=src(run["pixels"]["overlay_url"]),
        before_date=fmt_date(day(before["date"])), after_date=fmt_date(day(after["date"])),
        rows="\n".join(ledger_row(e) for e in showcase),
        attribution=html.escape(DATA_ATTRIBUTION), live=LIVE_URL)
    return finish_page(doc, 0, days)


# ---- the export -------------------------------------------------------------

def export(out: Path, site_url: str = "") -> dict:
    out = Path(out).resolve()
    if out in (ROOT, *ROOT.parents) or (out.exists() and any(out.iterdir())
                                         and not (out / ".static-export").exists()):
        raise ExportError(f"refusing to write into {out}: not an empty or earlier export folder")
    if site_url and not site_url.endswith("/"):
        site_url += "/"

    from fastapi.testclient import TestClient
    from src.app import server

    shutil.rmtree(out, ignore_errors=True)
    out.mkdir(parents=True)
    (out / ".static-export").write_text("written by scripts/export_static.py\n")
    (out / ".nojekyll").write_text("")

    def write(path: str, data: bytes | str) -> None:
        target = out / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data.encode() if isinstance(data, str) else data)

    # saved showcase files only: never a developer's local runs or air settings
    saved = (server.RUNS_DIR, server.AIR_ENABLED)
    with tempfile.TemporaryDirectory() as empty:
        server.RUNS_DIR, server.AIR_ENABLED = empty, False
        try:
            client = TestClient(server.app, base_url=ORIGIN)

            def get(path: str):
                res = client.get(path)
                if res.status_code != 200:
                    raise ExportError(f"{path} answered {res.status_code}")
                return res

            def write_json(path: str, value) -> None:
                write(path.lstrip("/") + ".json", json.dumps(as_webp(value), ensure_ascii=False,
                                                             separators=(",", ":")))

            showcase = get("/api/showcase").json()
            track = get("/api/track-record").json()
            results = get("/api/review/results").json()
            write_json("/api/showcase", showcase)
            write_json("/api/track-record", track)
            write_json("/api/review/results", results)

            ids = list(dict.fromkeys([e["id"] for e in showcase] + [r["id"] for r in track.get("runs", [])]))
            runs, images, days = {}, set(), []
            for rid in ids:
                run = strip_receipts(get(f"/api/runs/{rid}").json())
                frames = get(f"/api/runs/{rid}/frames").json()
                runs[rid] = run
                days.append(day(run["created"]))
                images |= image_paths(run) | image_paths(frames)
                write_json(f"/api/runs/{rid}", run)
                write_json(f"/api/runs/{rid}/frames", frames)

            for path in sorted(images):
                write(path.lstrip("/")[:-4] + ".webp", webp_bytes(get(path).content))
            for rid in ids:
                after = get(f"/api/runs/{rid}/after.png").content
                write(f"api/runs/{rid}/thumb.webp", webp_bytes(after, size=176))
                write(f"api/runs/{rid}/after.png", after)     # link previews want a PNG

            for name in PAGE_FILES:
                write(f"static/{name}", get(f"/static/{name}").content)
            for name in ("demo-home.css", "demo-home.js"):
                write(f"static/{name}", (ROOT / "static_demo" / name).read_bytes())

            write("index.html", front_page(showcase, runs, site_url, days))
            write("track-record/index.html", finish_page(get("/track-record").text, 1, days))
            for rid in ids:
                doc = get(f"/v/{rid}").text
                if site_url:
                    doc = doc.replace(f"{ORIGIN}/v/{rid}", f"{site_url}v/{rid}/")
                    doc = doc.replace(f"{ORIGIN}/", site_url)
                else:       # a preview address has to be absolute: leave it out
                    doc = re.sub(rf'<meta [^>]*content="{re.escape(ORIGIN)}[^"]*">\n?', "", doc)
                write(f"v/{rid}/index.html", finish_page(doc, 2, [day(runs[rid]["created"])]))
        finally:
            server.RUNS_DIR, server.AIR_ENABLED = saved

    check_no_signatures(out)
    files = [p for p in out.rglob("*") if p.is_file()]
    return {"runs": len(ids), "images": len(images), "files": len(files),
            "bytes": sum(p.stat().st_size for p in files)}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("out", type=Path, help="folder to write (empty, or an earlier export)")
    ap.add_argument("--site-url", default="", help="where the copy will be served, for link previews")
    args = ap.parse_args(argv)
    try:
        report = export(args.out, args.site_url)
    except ExportError as e:
        print(f"export failed: {e}", file=sys.stderr)
        return 1
    print(f"{report['runs']} saved runs, {report['images']} images, {report['files']} files, "
          f"{report['bytes'] / 1e6:.1f} MB in {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
