"""FastAPI backend: live runs as background jobs, results as permalinks, showcase list.

    uvicorn src.app.server:app --host 0.0.0.0 --port 8000
"""
from __future__ import annotations

import glob
import html as _html
import json
import multiprocessing
import os
import queue
import signal
import threading
import time
import traceback
import uuid
from collections import OrderedDict

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, ValidationError

from .jobrunner import (DEFAULT_RUNNER, OOM_MESSAGE, JobTimeout,  # noqa: F401 (re-exported)
                        child_main, timeout_message)
from .report import (SIGNAL_LABEL, render_report, fmt_p, fmt_signal,
                     interval_str as report_interval)
from .review import router as review_router
from .ids import RUNS_DIR, run_id
from .runstore import StoreUnavailable, get_store
from . import metrics
from .air.cases import AIR_CASES

# The web process stays import-light: nothing above loads numpy, shapely, pyproj,
# rasterio, scipy or pandas (tests/test_app_server_imports.py holds it to that).
# Live runs execute in a spawned child (jobrunner.py) that imports the pipeline
# itself; here the parent only needs polygon validation (shapely/pyproj, loaded
# on the first submit) and, with air enabled, the air id/boundary helpers. On a
# 512 MB host the parent's resident size is budget the child needs.

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
WEB_DIR = os.path.join(ROOT, "web")
SHOWCASE_DIR = os.path.join(ROOT, "showcase")
MAX_LIVE_JOBS = int(os.environ.get("APP_MAX_LIVE_JOBS", "1"))
# User-drawn runs use the memory-bounded profile; showcase and validation runs
# are produced offline in "full". See DECISIONS.md for the measured difference.
LIVE_PROFILE = os.environ.get("APP_LIVE_PROFILE", "live")
LIVE_RUNS_ENABLED = os.environ.get("APP_LIVE_RUNS", "1") == "1"
# Each live run executes in its own spawned child process (see jobrunner.py), so
# an OOM or crash kills only that job and never the web process serving the
# showcase and permalinks. The time limit is enforced twice: the child stops at
# its next progress checkpoint past JOB_TIMEOUT_S, and the parent kills the
# child outright JOB_KILL_GRACE_S later (the grace also covers child start-up).
JOB_TIMEOUT_S = float(os.environ.get("APP_JOB_TIMEOUT_S", "2400"))
JOB_KILL_GRACE_S = float(os.environ.get("APP_JOB_KILL_GRACE_S", "60"))
JOB_POLL_S = 0.5
# "module:function" the child calls as fn(req_dict, progress, runs_dir=, profile=)
# and which returns the saved run id. Tests point it at fakes; not env-settable.
JOB_RUNNER = DEFAULT_RUNNER
# Air/ULEZ is off unless explicitly enabled. It has no validated known-answer set
# or false-alarm test yet (SPEC-v2 rule 3), so a default deploy must not offer it.
# Off means: /api/air/* return 404, air runs are refused, the landing tab stays
# hidden. Existing air permalinks under /v/<id> still render (immutable evidence).
AIR_ENABLED = os.environ.get("APP_AIR_ENABLED", "0") == "1"

app = FastAPI(title="Otherwise", docs_url=None, redoc_url=None)
# blind review + analyst annotations; self-contained router, own storage
app.include_router(review_router)

_jobs: "OrderedDict[str, dict]" = OrderedDict()
_lock = threading.Lock()
_sem = threading.Semaphore(MAX_LIVE_JOBS)


@app.on_event("startup")
def _store_unsaved_runs():
    """With S3 storage on, upload results an earlier process finished but did not store."""
    store = get_store()
    if store is not None:
        threading.Thread(target=store.backfill, args=(RUNS_DIR,), daemon=True,
                         name="runstore-backfill").start()


class RunRequest(BaseModel):
    # `domain` is additive: old land clients need not send it and keep the exact
    # same request/ID path as before. Air uses a pre-registered case rather than
    # pretending a user-drawn polygon is enough to define a policy exposure.
    domain: str = "land"
    geojson: dict | None = None
    event_date: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$")
    change_type: str = "other"
    post_months: int | None = None
    label: str = ""
    case_id: str | None = None


def _polygon_check():
    """(PolygonError, validate_polygon), imported on first use."""
    from .geometry import PolygonError, validate_polygon
    return PolygonError, validate_polygon


def fetch_case_boundary(case, http=None):
    """The official policy boundary for an air case (air stack imported on first use)."""
    from .air.run import fetch_case_boundary as _fetch
    from .air.providers import CachedHTTP
    return _fetch(case, http if http is not None else CachedHTTP())


def _local_run(rid: str) -> str | None:
    """Path of a run's JSON if it is on this disk."""
    for d in (RUNS_DIR, SHOWCASE_DIR):
        p = os.path.join(d, f"{rid}.json")
        if os.path.exists(p):
            return p
    return None


def _find_run(rid: str) -> str | None:
    """Path of a run's JSON. With S3 storage on, a run missing from this disk is
    brought back first; a storage outage is a 503, never a false "no such run"."""
    p = _local_run(rid)
    if p:
        return p
    store = get_store()
    if store is not None:
        try:
            if store.restore(rid, RUNS_DIR):
                return os.path.join(RUNS_DIR, f"{rid}.json")
        except StoreUnavailable:
            raise HTTPException(503, "Saved results can't be reached right now. Try again shortly.")
    return None


def _showcase_meta(rid: str, run: dict) -> dict:
    """Showcase provenance for a run: its index entry (confirmed / expected), or,
    for a showcase-folder run that is no longer in the index, the id of the
    current entry with the same label."""
    idx = _showcase_index()
    entry = next((e for e in idx if e.get("id") == rid), None)
    if entry is not None:
        return {"showcase": {"key": entry.get("key"), "expected": entry.get("expected"),
                             "confirmed": bool(entry.get("confirmed"))}}
    if os.path.exists(os.path.join(SHOWCASE_DIR, f"{rid}.json")):
        label = run.get("label")
        new = next((e["id"] for e in idx if label and e.get("label") == label), None)
        if new:
            return {"superseded_by": new}
    return {}


def _load_run(rid: str) -> dict:
    p = _find_run(rid)
    if not p:
        raise HTTPException(404, "No such run")
    with open(p) as f:
        out = json.load(f)
    out["imagery"] = {}
    out.update(_showcase_meta(rid, out))
    for d in (RUNS_DIR, SHOWCASE_DIR):
        cj = os.path.join(d, f"{rid}_change.json")
        if os.path.exists(cj) and os.path.exists(os.path.join(d, f"{rid}_change.png")):
            try:
                px = json.load(open(cj))
                px["map"] = f"/api/runs/{rid}/change.png"
                # the overlay is cropped to the before/after thumbnail window; the
                # wider greyscale map is not aligned with them and is never overlaid
                ov = px.get("overlay")
                px["overlay_url"] = (f"/api/runs/{rid}/changeoverlay.png"
                                     if ov and os.path.exists(os.path.join(d, ov)) else None)
                out["pixels"] = px
            except Exception:
                pass
            break
    for d in (RUNS_DIR, SHOWCASE_DIR):
        cj = os.path.join(d, f"{rid}_controls.json")
        if os.path.exists(cj):
            try:
                out["control_imagery"] = json.load(open(cj))
            except Exception:
                pass
            break
    for tag in ("before", "after"):
        for d in (RUNS_DIR, SHOWCASE_DIR):
            png = os.path.join(d, f"{rid}_{tag}.png")
            meta = os.path.join(d, f"{rid}_{tag}.json")
            if os.path.exists(png):
                info = json.load(open(meta)) if os.path.exists(meta) else {}
                out["imagery"][tag] = {"url": f"/api/runs/{rid}/{tag}.png", **{k: v for k, v in info.items() if k != "file"}}
                break
    return out


def _exit_error(exitcode) -> str:
    """User-facing message for a child that died without reporting a result."""
    if exitcode is not None and exitcode == -getattr(signal, "SIGKILL", 9):
        # SIGKILL we did not send ourselves: on Linux that is the OOM killer.
        return OOM_MESSAGE
    if exitcode is not None and exitcode < 0:
        return f"The run process was stopped by signal {-exitcode}. Try again, or try a smaller area."
    return f"The run process exited unexpectedly (exit code {exitcode}). Try again, or try a smaller area."


def _worker(job_id: str, req: RunRequest):
    """Run one live job in a spawned child process and mirror its state into _jobs.

    This thread only supervises: it holds the live-run slot, relays progress, and
    kills the child at the hard deadline. Whatever happens in the child -- an
    exception, an OOM kill, a hang -- the web process keeps serving.
    """
    job = _jobs[job_id]
    with _sem:
        job.update(status="running", stage="starting", done=0, total=1, started=time.time())
        payload = {"req": req.model_dump(), "runner": JOB_RUNNER, "runs_dir": RUNS_DIR,
                   "profile": LIVE_PROFILE, "timeout_s": JOB_TIMEOUT_S}
        q = proc = None
        # The child checks the deadline cooperatively at each progress call and
        # exits cleanly; the grace covers process start-up, and after it the
        # parent kills the child outright.
        hard_deadline = time.monotonic() + JOB_TIMEOUT_S + JOB_KILL_GRACE_S
        result = None
        timed_out = False
        peak_mb = None

        def handle(msg):
            nonlocal result
            kind = msg[0]
            if kind == "progress":
                _, stage, done, total = msg
                job.update(stage=stage, done=done, total=total)
            elif kind in ("done", "error"):
                result = msg

        try:
            ctx = multiprocessing.get_context("spawn")
            q = ctx.Queue()
            proc = ctx.Process(target=child_main, args=(payload, q), daemon=True,
                               name=f"otherwise-job-{job_id}")
            proc.start()
            while result is None:
                if metrics.enabled():
                    peak_mb = metrics.peak_rss_mb(proc.pid) or peak_mb
                try:
                    handle(q.get(timeout=JOB_POLL_S))
                    continue
                except queue.Empty:
                    pass
                if not proc.is_alive():
                    # drain anything the child flushed before it exited
                    while result is None:
                        try:
                            handle(q.get(timeout=0.2))
                        except queue.Empty:
                            break
                    break
                if time.monotonic() >= hard_deadline:
                    timed_out = True
                    proc.kill()
                    break
            proc.join(timeout=10)
            if proc.is_alive():                   # reported a result but will not exit
                proc.kill()
                proc.join(timeout=10)
        except Exception as e:
            # the supervisor itself failed (e.g. could not start a process):
            # never leave the job "running" forever
            traceback.print_exc()
            if proc is not None and proc.is_alive():
                proc.kill()
            result = result or ("error", f"Could not run the job: {str(e)[:250]}")
        finally:
            if q is not None:
                q.close()

        # Store before reporting "done", so a finished job is a durable one. A failed
        # upload does not fail the run: it is on this disk and is retried.
        # A job that failed after its verdict was written (e.g. while making thumbnails)
        # still has a working permalink, so it is stored too.
        stored = None
        finished = result[1] if result is not None and result[0] == "done" else job.get("rid")
        if finished and os.path.exists(os.path.join(RUNS_DIR, f"{finished}.json")):
            try:
                store = get_store()
                if store is not None:
                    stored = store.publish(finished, RUNS_DIR)
            except Exception:                    # never leave a finished job "running"
                traceback.print_exc()
                stored = False

        if timed_out:
            job.update(status="error", error=timeout_message(JOB_TIMEOUT_S), stage="error")
        elif result is None:
            job.update(status="error", error=_exit_error(proc.exitcode), stage="error")
        elif result[0] == "done":
            job.update(status="done", run_id=result[1], stage="done", done=1, total=1)
        else:
            job.update(status="error", error=str(result[1])[:300], stage="error")
        metrics.job_finished(ok=job["status"] == "done", seconds=time.time() - job["started"],
                             peak_mb=peak_mb, stored=stored, job_id=job_id, run_id=job.get("rid"),
                             profile=LIVE_PROFILE, error=job.get("error"))


@app.post("/api/run")
def submit(req: RunRequest):
    domain = (req.domain or "land").lower()
    # The validated route and background worker must use the same domain.
    req.domain = domain
    if domain == "air":
        if not AIR_ENABLED:
            raise HTTPException(404, "Air-pollution analysis is not enabled on this server")
        if not req.case_id or req.case_id not in AIR_CASES:
            raise HTTPException(400, "Unknown air-pollution case")
        months = int(min(max(req.post_months or AIR_CASES[req.case_id].default_post_months, 1), 18))
        from .air.run import air_run_id
        rid = air_run_id(req.case_id, months)
    elif domain == "land":
        from .verdict import SIGNALS
        PolygonError, validate_polygon = _polygon_check()
        if req.change_type not in SIGNALS:
            raise HTTPException(400, "Unknown change type")
        if req.geojson is None or req.event_date is None:
            raise HTTPException(400, "Land runs require geojson and event_date")
        try:
            validate_polygon(req.geojson)
        except PolygonError as e:
            raise HTTPException(400, str(e))
        rid = run_id(req.geojson, req.event_date, req.change_type, int(min(max(req.post_months or 12, 1), 18)))
    else:
        raise HTTPException(400, "Unknown analysis domain")
    if _find_run(rid):                     # a storage outage must not start a second run of a stored id
        return {"run_id": rid, "done": True}
    if not LIVE_RUNS_ENABLED:
        raise HTTPException(503, "Live runs are switched off on this deployment; the showcase examples still work.")
    with _lock:
        for jid, j in _jobs.items():
            if j.get("rid") == rid and j["status"] in ("queued", "running"):
                return {"job_id": jid, "run_id": rid, "done": False}
        job_id = uuid.uuid4().hex[:12]
        _jobs[job_id] = {"status": "queued", "stage": "queued", "done": 0, "total": 1,
                         "rid": rid, "created": time.time()}
        while len(_jobs) > 200:
            _jobs.popitem(last=False)
    threading.Thread(target=_worker, args=(job_id, req), daemon=True).start()
    return {"job_id": job_id, "run_id": rid, "done": False}


@app.get("/api/jobs/{job_id}")
def job_status(job_id: str):
    j = _jobs.get(job_id)
    if not j:
        raise HTTPException(404, "No such job")
    ahead = sum(1 for k, o in _jobs.items() if o["status"] == "queued" and o["created"] < j["created"])
    return {**{k: v for k, v in j.items() if k not in ("rid",)}, "queue_position": ahead if j["status"] == "queued" else 0}


@app.get("/api/runs/{rid}")
def get_run(rid: str):
    return _load_run(rid)


@app.get("/api/runs/{rid}/frames")
def get_frames(rid: str):
    _find_run(rid)                         # brings the run's files back if they are only in S3
    for d in (RUNS_DIR, SHOWCASE_DIR):
        p = os.path.join(d, f"{rid}_frames.json")
        if os.path.exists(p):
            return json.load(open(p))
    return []


@app.get("/api/runs/{rid}/{tag}.png")
def get_thumb(rid: str, tag: str):
    import re as _re
    if tag not in ("before", "after", "change", "changeoverlay") \
            and not _re.fullmatch(r"t\d{1,2}|ctl\d_(before|after)", tag):
        raise HTTPException(404)
    _find_run(rid)                         # brings the run's files back if they are only in S3
    for d in (RUNS_DIR, SHOWCASE_DIR):
        p = os.path.join(d, f"{rid}_{tag}.png")
        if os.path.exists(p):
            return FileResponse(p, media_type="image/png")
    raise HTTPException(404)


def _showcase_index() -> list[dict]:
    p = os.path.join(SHOWCASE_DIR, "index.json")
    if not os.path.exists(p):
        return []
    with open(p) as f:
        return json.load(f)


def _listed_showcase_index() -> list[dict]:
    """Index entries that appear in public listings. `"listed": false` marks an
    unlisted outreach run: still served at /v/<id> and /api/runs/<id>, never listed."""
    return [e for e in _showcase_index() if e.get("listed", True) is not False]


@app.get("/api/showcase")
def showcase():
    out = []
    for entry in _listed_showcase_index():
        p = _local_run(entry["id"])
        if not p:
            continue
        r = json.load(open(p))
        out.append({"id": r["id"], "label": entry.get("label") or r["label"], "blurb": entry.get("blurb", ""),
                    "status": r["verdict"]["status"], "headline": r["verdict"]["headline"],
                    "change_type": r["change_type"], "event_date": r["event_date"],
                    "area": r["area"], "thumb": f"/api/runs/{r['id']}/after.png"
                    if os.path.exists(os.path.join(SHOWCASE_DIR, f"{r['id']}_after.png")) else None,
                    "expected": entry.get("expected"), "source": entry.get("source")})
    return out


@app.get("/api/track-record")
def track_record():
    p = os.path.join(SHOWCASE_DIR, "track_record.json")
    if not os.path.exists(p):
        return {"runs": [], "summary": None}
    out = json.load(open(p))
    unlisted = {e.get("id") for e in _showcase_index() if e.get("listed", True) is False}
    out["runs"] = [r for r in out.get("runs", []) if r.get("id") not in unlisted]
    confirmed = {e.get("id"): bool(e.get("confirmed")) for e in _showcase_index()}
    for r in out.get("runs", []):
        r["confirmed"] = confirmed.get(r.get("id"), bool(r.get("confirmed")))
    return out


def _require_air():
    if not AIR_ENABLED:
        raise HTTPException(404, "Air-pollution analysis is not enabled on this server")


@app.get("/api/air/cases")
def air_cases():
    """Public, pre-registered policy cases. Published answer keys are metadata only."""
    _require_air()
    return [c.public_dict() for c in AIR_CASES.values() if c.supported]


@app.get("/api/air/cases/{case_id}/boundary")
def air_case_boundary(case_id: str):
    _require_air()
    case = AIR_CASES.get(case_id)
    if case is None or not case.supported:
        raise HTTPException(404, "Unknown air-pollution case")
    try:
        boundary = fetch_case_boundary(case, None)
        return boundary or {"type": "FeatureCollection", "features": []}
    except Exception as e:
        raise HTTPException(503, f"Could not read the official policy boundary: {type(e).__name__}")


@app.get("/api/air/validation")
def air_validation():
    """Known-answer table if it has actually been run; never fabricate pending rows."""
    _require_air()
    p = os.path.join(SHOWCASE_DIR, "air_validation.json")
    payload = {"runs": [], "generated_by": None}
    if os.path.exists(p):
        try:
            with open(p) as f:
                payload = json.load(f)
        except Exception:
            payload = {"runs": [], "generated_by": None}
    payload["cases"] = [c.public_dict() for c in AIR_CASES.values() if c.supported]
    return payload


@app.get("/api/health")
def health():
    running = sum(1 for j in _jobs.values() if j["status"] == "running")
    queued = sum(1 for j in _jobs.values() if j["status"] == "queued")
    store = get_store()
    extra = {} if store is None else {"run_storage": {"kind": store.kind, "pending_uploads": store.pending()}}
    return {"ok": True, **extra, "live_runs": LIVE_RUNS_ENABLED, "live_profile": LIVE_PROFILE,
            "air_pollution": AIR_ENABLED, "air_cases": len(AIR_CASES) if AIR_ENABLED else 0,
            "max_live_jobs": MAX_LIVE_JOBS, "job_timeout_s": JOB_TIMEOUT_S,
            "running": running, "queued": queued}


# ---- share preview ----------------------------------------------------------
#
# The verdict page is static HTML filled in by JavaScript, so a crawler that
# does not run JS sees nothing: a pasted permalink used to render as a bare URL.
# The tags below are therefore rendered server-side, from the run JSON, into the
# marked block in web/verdict.html. Every value comes out of the run file --
# label, verdict headline, the lead signal's stored effect and interval -- and
# nothing here computes a number. The label is user-supplied text, so it is
# escaped for the context it lands in before it goes anywhere near the markup.

SHARE_START = "<!--share-preview-->"
SHARE_END = "<!--/share-preview-->"
SHARE_DEFAULT_TITLE = "Otherwise"
SHARE_DEFAULT_DESC = "A verdict: did this area change more than it would have anyway?"


def _esc_text(v) -> str:
    """Element text: &, < and > neutralised."""
    return _html.escape(str(v), quote=False)


def _esc_attr(v) -> str:
    """Attribute value: &, <, > and both quote characters neutralised."""
    return _html.escape(str(v), quote=True).replace("'", "&#x27;")


def _has_after_thumb(rid: str) -> bool:
    return any(os.path.exists(os.path.join(d, f"{rid}_after.png"))
               for d in (RUNS_DIR, SHOWCASE_DIR))


def _base_url(request: Request) -> str:
    """Absolute origin for og:url / og:image, honouring a proxy's scheme."""
    base = str(request.base_url).rstrip("/")
    proto = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip()
    if proto in ("http", "https") and "://" in base:
        base = proto + base[base.index("://"):]
    return base


def _share_text(run: dict) -> tuple[str, str]:
    """(title, description) for one run, read straight out of the run JSON."""
    label = str(run.get("label") or "").strip() or "Drawn area"
    verdict = run.get("verdict") or {}
    headline = str(verdict.get("headline") or verdict.get("status") or "").strip()
    lead = verdict.get("lead_signal")
    sig = (run.get("signals") or {}).get(lead) or {}
    title = f"{label} — {headline} · Otherwise" if headline else f"{label} · Otherwise"
    parts = []
    if headline:
        parts.append(f"{headline}.")
    if lead:
        months = run.get("post_months")
        when = run.get("event_date") or "the event date"
        name = SIGNAL_LABEL.get(lead, lead)
        name = name[:1].upper() + name[1:]          # it opens a sentence
        parts.append(
            f"{name} {fmt_signal(lead, sig.get('point'))} relative to the "
            f"control trajectory, {months} months after {when} "
            f"(90% interval {report_interval(lead, sig.get('lo'), sig.get('hi'))}; "
            + (f"in-space placebo p {fmt_p(sig.get('placebo_p'))})." if sig.get("placebo_n")
               else "no placebo test could be run)."))
    desc = " ".join(parts) or SHARE_DEFAULT_DESC
    return title[:200], desc[:300]


def _share_block(rid: str, run: dict | None, base: str) -> str:
    title, desc = _share_text(run) if run else (SHARE_DEFAULT_TITLE, SHARE_DEFAULT_DESC)
    url = f"{base}/v/{rid}"
    img = f"{base}/api/runs/{rid}/after.png" if run and _has_after_thumb(rid) else None
    tags = [
        f"<title>{_esc_text(title)}</title>",
        f'<meta name="description" content="{_esc_attr(desc)}">',
        '<meta property="og:site_name" content="Otherwise">',
        '<meta property="og:type" content="article">',
        f'<meta property="og:title" content="{_esc_attr(title)}">',
        f'<meta property="og:description" content="{_esc_attr(desc)}">',
        f'<meta property="og:url" content="{_esc_attr(url)}">',
        f'<meta name="twitter:title" content="{_esc_attr(title)}">',
        f'<meta name="twitter:description" content="{_esc_attr(desc)}">',
    ]
    if img:
        tags += [
            f'<meta property="og:image" content="{_esc_attr(img)}">',
            '<meta property="og:image:alt" content="Sentinel-2 view of the area after the event date">',
            f'<meta name="twitter:image" content="{_esc_attr(img)}">',
            '<meta name="twitter:card" content="summary_large_image">',
        ]
    else:
        tags.append('<meta name="twitter:card" content="summary">')
    return "\n".join(tags)


# ---- pages -----------------------------------------------------------------
# Installable app (PWA). Both files are served from the root so the service
# worker's scope can be the whole site; no-cache so a deploy is picked up at once.
@app.get("/manifest.webmanifest")
def pwa_manifest():
    return FileResponse(os.path.join(WEB_DIR, "manifest.webmanifest"),
                        media_type="application/manifest+json",
                        headers={"Cache-Control": "no-cache"})


@app.get("/sw.js")
def service_worker():
    return FileResponse(os.path.join(WEB_DIR, "sw.js"), media_type="application/javascript",
                        headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"})


@app.get("/")
def index():
    return FileResponse(os.path.join(WEB_DIR, "index.html"))


@app.get("/v/{rid}")
def verdict_page(rid: str, request: Request):
    """verdict.html with this run's share-preview tags rendered in.

    An unknown id, an unreadable run file or a missing thumbnail each fall back
    a step rather than failing: the page is always served, and the client shows
    "No verdict with that id." for an id that does not exist.
    """
    path = os.path.join(WEB_DIR, "verdict.html")
    try:
        with open(path, encoding="utf-8") as f:
            doc = f.read()
    except OSError:
        raise HTTPException(404)
    start, end = doc.find(SHARE_START), doc.find(SHARE_END)
    if start == -1 or end < start:
        return FileResponse(path)                 # markers gone: serve as-is
    try:
        run = _run_json(rid)
    except Exception:
        run = None                                # malformed run file: generic tags
    block = _share_block(rid, run, _base_url(request))
    return HTMLResponse(doc[:start] + block + doc[end + len(SHARE_END):])


@app.get("/track-record")
def track_page():
    return FileResponse(os.path.join(WEB_DIR, "track.html"))


# ---- reports, downloads, batch runs ----------------------------------------

_batches: "dict[str, dict]" = {}
MAX_BATCH_FEATURES = 25


def _run_json(rid: str) -> dict | None:
    p = _find_run(rid)
    if not p:
        return None
    with open(p) as f:
        return json.load(f)


@app.get("/api/runs/{rid}/report.md")
def run_report(rid: str):
    run = _run_json(rid)
    if run is None:
        raise HTTPException(404, "No such run")
    md = render_report(run)
    return Response(content=md, media_type="text/markdown",
                    headers={"Content-Disposition": f'attachment; filename="otherwise-{rid}.md"'})


@app.get("/api/runs/{rid}/run.json")
def run_json_download(rid: str):
    p = _find_run(rid)
    if not p:
        raise HTTPException(404, "No such run")
    return FileResponse(p, media_type="application/json", filename=f"otherwise-{rid}.json")


class BatchRequest(BaseModel):
    features: list[dict]
    default_change_type: str = "other"
    default_post_months: int = 12
    default_event_date: str | None = None


def _batch_item_status(item: dict) -> dict:
    """A batch item plus its current status, computed live (never stored)."""
    it = dict(item)
    if it.get("error"):
        it["status"] = "error"
        return it
    if it.get("done") or (it.get("run_id") and _local_run(it["run_id"])):
        it["status"], it["done"] = "done", True
        return it
    job = _jobs.get(it.get("job_id")) if it.get("job_id") else None
    if job:
        it["status"] = job.get("status", "queued")
        it["stage"] = job.get("stage")
        if it["status"] == "done":
            it["done"] = True
    else:
        it["status"] = "unknown"
    return it


@app.post("/api/batch")
def submit_batch(req: BatchRequest):
    if len(req.features) > MAX_BATCH_FEATURES:
        raise HTTPException(413, f"At most {MAX_BATCH_FEATURES} features per batch.")
    PolygonError, _ = _polygon_check()
    items = []
    for i, feat in enumerate(req.features):
        props = (feat.get("properties") or {}) if isinstance(feat, dict) else {}
        label = str(props.get("label", "") or "")[:120]
        item = {"index": i, "label": label, "run_id": None, "job_id": None, "done": False, "error": None}
        try:
            event_date = props.get("event_date") or req.default_event_date
            if not event_date:
                raise ValueError("event_date is required, per feature or as default_event_date")
            change_type = props.get("change_type") or req.default_change_type
            post_months = props.get("post_months", req.default_post_months)
            run_req = RunRequest(geojson=feat, event_date=str(event_date), change_type=str(change_type),
                                 post_months=int(post_months), label=label)
            result = submit(run_req)
            item["run_id"] = result.get("run_id")
            item["job_id"] = result.get("job_id")
            item["done"] = bool(result.get("done", False))
        except HTTPException as e:
            item["error"] = str(e.detail)
        except (ValidationError, PolygonError, ValueError) as e:
            item["error"] = str(e)
        except Exception as e:
            item["error"] = str(e)[:300]
        items.append(item)
    batch_id = uuid.uuid4().hex[:12]
    with _lock:
        _batches[batch_id] = {"items": items, "created": time.time()}
    return {"batch_id": batch_id, "items": items}


@app.get("/api/batch/{batch_id}")
def batch_status(batch_id: str):
    b = _batches.get(batch_id)
    if not b:
        raise HTTPException(404, "No such batch")
    return {"batch_id": batch_id, "items": [_batch_item_status(it) for it in b["items"]]}


@app.get("/api/batch/{batch_id}/report.md")
def batch_report(batch_id: str):
    b = _batches.get(batch_id)
    if not b:
        raise HTTPException(404, "No such batch")
    items = [_batch_item_status(it) for it in b["items"]]
    lines = ["# Otherwise — batch report", "",
             f"Batch `{batch_id}`, {len(items)} feature(s).", "",
             "| Label | Verdict | Lead signal | Effect | 90% interval | Placebo p | Link |",
             "|---|---|---|---|---|---|---|"]
    full_reports = []
    for it in items:
        label = it.get("label") or f"Feature {it['index']}"
        if it.get("error"):
            lines.append(f"| {label} | error | — | — | — | — | {it['error']} |")
            continue
        run = _run_json(it["run_id"]) if it.get("status") == "done" and it.get("run_id") else None
        if run is None:
            lines.append(f"| {label} | pending | — | — | — | — | — |")
            continue
        verdict = run.get("verdict") or {}
        lead = verdict.get("lead_signal")
        sig = (run.get("signals") or {}).get(lead) or {}
        effect = fmt_signal(lead, sig.get("point"))
        interval = report_interval(lead, sig.get("lo"), sig.get("hi"))
        pval = fmt_p(sig.get("placebo_p"))
        permalink = f"/v/{run.get('id')}"
        lines.append(f"| {label} | {verdict.get('status', 'n/a')} | {lead or 'n/a'} | {effect} | "
                     f"{interval} | {pval} | [{permalink}]({permalink}) |")
        full_reports.append(render_report(run))
    md = "\n".join(lines) + "\n"
    if full_reports:
        md += "\n---\n\n" + "\n\n---\n\n".join(full_reports)
    return Response(content=md, media_type="text/markdown",
                    headers={"Content-Disposition": f'attachment; filename="otherwise-batch-{batch_id}.md"'})


@app.get("/batch")
def batch_page():
    return FileResponse(os.path.join(WEB_DIR, "batch.html"))


if os.path.isdir(WEB_DIR):
    app.mount("/static", StaticFiles(directory=WEB_DIR), name="static")
