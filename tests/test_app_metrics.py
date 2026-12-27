"""The one log line per finished job that CloudWatch turns into metrics."""
import json
import os

import pytest

from src.app import metrics


def _finish(capsys, **kw):
    metrics.job_finished(**{"ok": True, "seconds": 12.34, "peak_mb": 250.5, "stored": True,
                            "run_id": "abc", **kw})
    return capsys.readouterr().out


@pytest.fixture
def on(monkeypatch):
    monkeypatch.setenv("APP_METRICS_NAMESPACE", "Otherwise")


def test_nothing_is_printed_when_off(monkeypatch, capsys):
    monkeypatch.delenv("APP_METRICS_NAMESPACE", raising=False)
    assert _finish(capsys) == ""


def test_one_embedded_metric_format_line(on, capsys):
    out = _finish(capsys)
    assert len(out.splitlines()) == 1
    line = json.loads(out)
    spec = line["_aws"]["CloudWatchMetrics"][0]
    assert spec["Namespace"] == "Otherwise"
    assert spec["Dimensions"] == [["Service"]]        # run_id is a field, never a dimension
    assert line["Service"] and line["run_id"] == "abc"
    names = {m["Name"] for m in spec["Metrics"]}
    assert names == {"JobSeconds", "JobPeakMemoryMB", "JobsDone", "JobsFailed", "StoreFailures"}
    assert all(type(line[n]) in (int, float) for n in names)


@pytest.mark.parametrize("ok", [True, False])
def test_done_and_failed_counts(on, capsys, ok):
    line = json.loads(_finish(capsys, ok=ok))
    assert (line["JobsDone"], line["JobsFailed"]) == (int(ok), int(not ok))


@pytest.mark.parametrize("stored, failures", [(True, 0), (False, 1), (None, 0)])
def test_only_a_failed_store_counts_as_a_failure(on, capsys, stored, failures):
    assert json.loads(_finish(capsys, stored=stored))["StoreFailures"] == failures


def test_unknown_memory_is_left_out(on, capsys):
    line = json.loads(_finish(capsys, peak_mb=None))
    assert "JobPeakMemoryMB" not in line
    assert "JobPeakMemoryMB" not in [m["Name"] for m in line["_aws"]["CloudWatchMetrics"][0]["Metrics"]]


@pytest.mark.skipif(not os.path.exists("/proc/self/status"), reason="needs Linux /proc")
def test_peak_memory_is_read_from_proc():
    assert metrics.peak_rss_mb(os.getpid()) > 0
    assert metrics.peak_rss_mb(None) is None
