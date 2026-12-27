"""Does a result survive losing the server's copy of it?

    python infra/aws/check_recovery.py snapshot BASE RUN_ID FILE    everything the site serves for a run
    python infra/aws/check_recovery.py verify   BASE RUN_ID FILE    the same requests again, byte for byte

Take a snapshot, delete the run's files on the server (or replace the server), then
verify. BASE is the site's address, e.g. http://127.0.0.1:8800 through a tunnel.
"""
import hashlib
import json
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor


def get(url):
    try:
        with urllib.request.urlopen(url, timeout=120) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def served(base, rid):
    status, body = get(f"{base}/api/runs/{rid}")
    if status != 200:
        sys.exit(f"the run is not served: HTTP {status} {body[:200]!r}")
    run = json.loads(body)
    status, frames = get(f"{base}/api/runs/{rid}/frames")
    paths = [f"/api/runs/{rid}", f"/api/runs/{rid}/frames"]
    paths += [f"/api/runs/{rid}/{tag}.png" for tag in ("before", "after", "change", "changeoverlay")]
    paths += [f"/api/runs/{rid}/t{i}.png" for i in range(len(json.loads(frames)))]
    with ThreadPoolExecutor(6) as pool:                   # as a browser would ask
        got = pool.map(lambda p: get(base + p), paths)
        out = {p: [status, len(body), hashlib.sha256(body).hexdigest()] for p, (status, body) in zip(paths, got)}
    return run["verdict"]["status"], out


mode, base, rid, path = sys.argv[1:]
t0 = time.time()
verdict, now = served(base.rstrip("/"), rid)
print(f"{verdict}: {len(now)} addresses in {time.time() - t0:.1f} s, "
      f"{sum(v[0] == 200 for v in now.values())} found, {sum(v[1] for v in now.values()) / 1e6:.2f} MB")
if mode == "snapshot":
    json.dump(now, open(path, "w"), indent=1)
else:
    before = json.load(open(path))
    changed = [p for p in sorted(set(before) | set(now)) if before.get(p) != now.get(p)]
    print("identical, byte for byte" if not changed else f"CHANGED: {changed}")
    sys.exit(bool(changed))
