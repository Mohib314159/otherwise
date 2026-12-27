"""One structured log line per finished live run, which CloudWatch turns into metrics.

Off unless APP_METRICS_NAMESPACE is set. When on, each run prints one JSON line in
CloudWatch's Embedded Metric Format: the log line carries the numbers, and CloudWatch
Logs extracts them into metrics on arrival. That needs no agent, no SDK and no extra
permission beyond writing logs, and the same line can be searched as a log.

There is a single dimension on purpose: every distinct combination of dimension
values is a separately billed metric, so the run id is a plain field, not a dimension.
"""
from __future__ import annotations

import json
import os
import time

_UNITS = {"JobSeconds": "Seconds", "JobPeakMemoryMB": "Megabytes", "JobsDone": "Count",
          "JobsFailed": "Count", "StoreFailures": "Count"}


def enabled() -> bool:
    return bool(os.environ.get("APP_METRICS_NAMESPACE", "").strip())


def peak_rss_mb(pid: int | None) -> float | None:
    """A process's peak resident memory so far (Linux VmHWM), or None if unreadable."""
    try:
        with open(f"/proc/{pid}/status") as f:
            for line in f:
                if line.startswith("VmHWM:"):
                    return round(int(line.split()[1]) / 1024, 1)
    except (OSError, ValueError, IndexError):
        pass
    return None


def job_line(*, ok: bool, seconds: float, peak_mb: float | None, stored: bool | None, **fields) -> str:
    """`stored`: True/False when S3 storage is on, None when it is off or there was no result."""
    values = {"JobSeconds": round(seconds, 1), "JobsDone": int(ok), "JobsFailed": int(not ok),
              "StoreFailures": int(stored is False)}
    if peak_mb is not None:
        values["JobPeakMemoryMB"] = peak_mb
    return json.dumps({
        "_aws": {"Timestamp": int(time.time() * 1000), "CloudWatchMetrics": [{
            "Namespace": os.environ.get("APP_METRICS_NAMESPACE", "").strip(),
            "Dimensions": [["Service"]],
            "Metrics": [{"Name": k, "Unit": _UNITS[k]} for k in values]}]},
        "Service": "otherwise", "event": "job_finished", "stored": stored, **fields, **values})


def job_finished(**kw) -> None:
    if enabled():
        print(job_line(**kw), flush=True)
