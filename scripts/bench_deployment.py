"""Benchmark one deployment of the app over its public API, and compare two.

    python -m scripts.bench_deployment run --base https://host --name render --case richmond --out docs/bench/aws
    python -m scripts.bench_deployment compare docs/bench/aws/render-richmond.json docs/bench/aws/ec2-richmond.json

`run` submits one case, polls the job until it ends, and writes what happened:
wall time seen by the client, the server's own timing, time spent in each stage,
and the complete result JSON. It refuses to call a stored result a benchmark: if
the server already had the run, it says so and exits 2.

`compare` checks that two results are the same science. It drops only fields that
describe when and how fast a run happened (created, timing, per-group seconds),
then compares everything else exactly and lists every difference it finds.

Stdlib only, so it runs anywhere, including on the server being measured.
"""
from __future__ import annotations

import argparse
import copy
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# Areas come from committed showcase runs. The window is one month shorter than the
# committed one, so the run id is new and neither server can answer from the image.
CASES = {
    "richmond": dict(site="richmond", post_months=11),
    "grunheide": dict(site="grunheide", post_months=11),
    "austin": dict(site="austin", post_months=11),
}
# when and how fast, never what was found
VOLATILE_TOP = ("created", "timing", "label", "imagery", "pixels", "control_imagery", "showcase")


def case_request(name: str) -> dict:
    c = CASES[name]
    with open(os.path.join(ROOT, "showcase", "index.json")) as f:
        rid = next(e["id"] for e in json.load(f) if e.get("key") == c["site"])
    with open(os.path.join(ROOT, "showcase", f"{rid}.json")) as f:
        r = json.load(f)
    return {"geojson": r["area"]["geojson"],
            "event_date": c.get("event_date", r["event_date"]),
            "change_type": c.get("change_type", r["change_type"]),
            "post_months": c["post_months"], "label": f"benchmark: {name}"}


def call(url: str, body: dict | None = None, timeout: float = 120):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def run(base: str, name: str, case: str, out_dir: str, poll_s: float = 5.0, limit_s: float = 3000.0) -> int:
    base = base.rstrip("/")
    req = case_request(case)
    rec = {"name": name, "case": case, "request": {k: v for k, v in req.items() if k != "geojson"},
           "health": call(base + "/api/health")}
    t0 = time.time()
    rec["submitted_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t0))
    sub = call(base + "/api/run", req)
    rec["run_id"] = sub["run_id"]
    if sub.get("done"):
        print(f"{name}/{case}: the server already holds {sub['run_id']}; not a cold run")
        return 2
    stages, last, job, misses = [], None, {}, 0
    while time.time() - t0 < limit_s:
        try:
            job = call(f"{base}/api/jobs/{sub['job_id']}")
            misses = 0
        except urllib.error.HTTPError as e:
            if e.code == 404:                       # job state is in memory: the server restarted
                job = {"status": "lost", "error": "job unknown to the server (it restarted)"}
                break
            misses += 1
        except OSError:
            misses += 1
        if misses > 30:
            job = {"status": "unreachable", "error": "30 failed polls in a row"}
            break
        if job.get("stage") != last:
            last = job.get("stage")
            stages.append({"stage": last, "at_s": round(time.time() - t0, 1)})
            print(f"{name}/{case} {stages[-1]['at_s']:7.1f}s  {last}", flush=True)
        if job.get("status") in ("done", "error"):
            break
        time.sleep(poll_s)
    else:
        job = {**job, "status": "client_limit"}
    rec.update(status=job.get("status"), error=job.get("error"), wall_s=round(time.time() - t0, 1),
               stages=stages, last_progress=[job.get("stage"), job.get("done"), job.get("total")],
               poll_s=poll_s)
    if job.get("status") == "done":
        rec["result"] = call(f"{base}/api/runs/{sub['run_id']}")
        rec["server_run_s"] = (rec["result"].get("timing") or {}).get("run_s")
    os.makedirs(out_dir, exist_ok=True)
    path = os.path.join(out_dir, f"{name}-{case}.json")
    with open(path, "w") as f:
        json.dump(rec, f, indent=1)
    print(f"{name}/{case}: {rec['status']} in {rec['wall_s']} s -> {path}  {rec.get('error') or ''}")
    return 0 if rec["status"] == "done" else 1


def science(result: dict) -> dict:
    r = copy.deepcopy(result)
    for k in VOLATILE_TOP:
        r.pop(k, None)
    for g in (r.get("donors") or {}).get("groups") or []:
        g.pop("seconds", None)
    # Two copies of one satellite pass are averaged, and the audit log names the one that
    # finished downloading first as the original. Compare the pair, not who came first.
    for rc in r.get("receipts") or []:
        other = re.match(r"Same acquisition as (\S+) \(tile overlap\)", str(rc.get("detail")))
        if rc.get("reason") == "duplicate" and other:
            rc["scene_id"], rc["detail"] = sorted([rc["scene_id"], other.group(1)]), "merged pair"
    return r


def differences(a, b, path: str = "") -> list[tuple[str, object, object]]:
    """Every leaf at which a and b differ. Exact: no tolerance."""
    if isinstance(a, dict) and isinstance(b, dict):
        out = []
        for k in sorted(set(a) | set(b)):
            out += differences(a.get(k, "<absent>"), b.get(k, "<absent>"), f"{path}.{k}" if path else str(k))
        return out
    if isinstance(a, list) and isinstance(b, list):
        if len(a) != len(b):
            return [(f"{path}[len]", len(a), len(b))]
        return [d for i, (x, y) in enumerate(zip(a, b)) for d in differences(x, y, f"{path}[{i}]")]
    return [] if a == b or (a != a and b != b) else [(path, a, b)]


def compare(pa: str, pb: str) -> int:
    a, b = json.load(open(pa)), json.load(open(pb))
    if "result" not in a or "result" not in b:
        print("cannot compare: at least one side has no result")
        return 2
    d = differences(science(a["result"]), science(b["result"]))
    va, vb = a["result"]["verdict"], b["result"]["verdict"]
    print(f"verdict: {va['status']} vs {vb['status']}   lead: {va['lead_signal']} vs {vb['lead_signal']}")
    print(f"wall: {a['wall_s']} s vs {b['wall_s']} s")
    if not d:
        print("results identical apart from timestamps and timings")
        return 0
    num = [abs(x - y) for _, x, y in d if isinstance(x, (int, float)) and isinstance(y, (int, float))]
    print(f"{len(d)} differing values" + (f"; largest numeric difference {max(num):.3g}" if num else ""))
    for p, x, y in d[:25]:
        print(f"  {p}: {str(x)[:90]} | {str(y)[:90]}")
    return 1


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sp = ap.add_subparsers(dest="cmd", required=True)
    r = sp.add_parser("run")
    r.add_argument("--base", required=True)
    r.add_argument("--name", required=True)
    r.add_argument("--case", choices=sorted(CASES), required=True)
    r.add_argument("--out", default="docs/bench/aws")
    c = sp.add_parser("compare")
    c.add_argument("a")
    c.add_argument("b")
    a = ap.parse_args()
    return run(a.base, a.name, a.case, a.out) if a.cmd == "run" else compare(a.a, a.b)


if __name__ == "__main__":
    sys.exit(main())
