"""The optional S3 copy of live-run results, against an in-memory S3. No network."""
import io
import json
import os
import subprocess
import sys
import threading
import time

import pytest
from fastapi.testclient import TestClient

from src.app import runstore, server
from src.app.ids import run_id
from src.app.runstore import MISS_TTL_S, S3RunStore, StoreUnavailable

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RID = "abc123"
POLYGON = {"type": "Polygon",
           "coordinates": [[[0, 51], [0.01, 51], [0.01, 51.01], [0, 51.01], [0, 51]]]}


class S3Error(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.response = {"Error": {"Code": code}}

PNG, PNG_END = b"\x89PNG ", b"IEND\xaeB`\x82"


class FakeS3:
    def __init__(self, page_size=1000):
        self.objects, self.types, self.calls = {}, {}, []
        self.page_size = page_size
        self.down = False           # every call fails
        self.broken = None          # calls whose key contains this fail
        self.list_delay = 0.0

    def _call(self, op, key):
        self.calls.append((op, key))
        if self.down or (self.broken and self.broken in key):
            raise S3Error("ServiceUnavailable")

    def put_object(self, Bucket, Key, Body, ContentType=None, IfNoneMatch=None):
        self._call("put", Key)
        if IfNoneMatch == "*" and Key in self.objects:
            raise S3Error("PreconditionFailed")
        self.objects[Key], self.types[Key] = bytes(Body), ContentType

    def get_object(self, Bucket, Key):
        self._call("get", Key)
        if Key not in self.objects:
            raise S3Error("NoSuchKey")
        return {"Body": io.BytesIO(self.objects[Key])}

    def list_objects_v2(self, Bucket, Prefix, ContinuationToken=None):
        self._call("list", Prefix)
        time.sleep(self.list_delay)
        keys = sorted(k for k in self.objects if k.startswith(Prefix))
        start = int(ContinuationToken or 0)
        end = start + self.page_size
        page = {"Contents": [{"Key": k} for k in keys[start:end]], "IsTruncated": end < len(keys)}
        if page["IsTruncated"]:
            page["NextContinuationToken"] = str(end)
        return page

    def keys(self, op):
        return [k for o, k in self.calls if o == op]


class Clock:
    now = 1000.0

    def __call__(self):
        return self.now


@pytest.fixture(autouse=True)
def _no_background_retries(monkeypatch):
    monkeypatch.setattr(runstore, "RETRY_S", 1e9)


@pytest.fixture
def s3():
    return FakeS3()


@pytest.fixture
def store(s3):
    return S3RunStore(s3, "bucket")


@pytest.fixture
def runs(tmp_path):
    d = tmp_path / "runs"
    d.mkdir()
    return d


def _run_files(rid=RID):
    return {f"{rid}.json": json.dumps({"id": rid}).encode(), f"{rid}_before.png": PNG + b"before" + PNG_END,
            f"{rid}_before.json": b'{"date": "2020-01-01"}', f"{rid}_t0.png": PNG + b"t0" + PNG_END,
            f"{rid}_frames.json": b'[{"i": 0}]'}


def _write(d, files):
    for name, body in files.items():
        (d / name).write_bytes(body)
    return files


def _wipe(d):
    for p in d.iterdir():
        p.unlink()


def _read(d):
    return {p.name: p.read_bytes() for p in d.iterdir()}


# ---- publish ----------------------------------------------------------------

def test_publish_uploads_the_whole_run_with_the_result_last(s3, store, runs):
    files = _write(runs, _run_files("abc"))
    _write(runs, {"abcd.json": b"{}", "abcd_before.png": b"x", "review.sqlite": b"x"})
    assert store.publish("abc", str(runs)) is True
    assert s3.objects == {f"runs/abc/{n}": b for n, b in files.items()}
    assert s3.keys("put")[-1] == "runs/abc/abc.json"
    assert all(s3.types[k] == ("image/png" if k.endswith(".png") else "application/json")
               for k in s3.objects)


def test_publish_without_a_result_json_uploads_nothing(s3, store, runs):
    _write(runs, {f"{RID}_before.png": b"x"})
    assert store.publish(RID, str(runs)) is False
    assert s3.calls == []


def test_a_failed_sidecar_holds_back_the_result_until_retried(s3, store, runs):
    files = _write(runs, _run_files())
    s3.broken = "_t0.png"
    assert store.publish(RID, str(runs)) is False
    assert f"runs/{RID}/{RID}.json" not in s3.objects
    assert store.pending() == 1
    s3.broken = None
    assert store.retry_pending(str(runs)) == 0
    assert s3.objects == {f"runs/{RID}/{n}": b for n, b in files.items()}


def test_a_stored_result_is_never_replaced(s3, store, runs):
    _write(runs, {f"{RID}.json": b'"first"'})
    assert store.publish(RID, str(runs))
    _write(runs, {f"{RID}.json": b'"second"'})
    assert store.publish(RID, str(runs)) is True
    assert s3.objects[f"runs/{RID}/{RID}.json"] == b'"first"'
    assert store.pending() == 0


# ---- restore ----------------------------------------------------------------

def test_restore_is_byte_identical_and_puts_the_result_in_place_last(s3, store, runs):
    files = _write(runs, _run_files())
    store.publish(RID, str(runs))
    _wipe(runs)
    assert store.restore(RID, str(runs)) is True
    assert _read(runs) == files                        # also: no .restore- temp files
    assert len(s3.keys("get")) == len(files)
    assert s3.keys("get")[-1] == f"runs/{RID}/{RID}.json"


def test_a_failed_download_leaves_no_result_on_disk(s3, store, runs):
    _write(runs, _run_files())
    store.publish(RID, str(runs))
    _wipe(runs)
    s3.broken = "_t0.png"
    with pytest.raises(StoreUnavailable):
        store.restore(RID, str(runs))
    assert not (runs / f"{RID}.json").exists()
    assert not [p for p in runs.iterdir() if p.name.startswith(".restore-")]


def test_an_unknown_id_is_remembered_for_a_while(s3, runs):
    clock = Clock()
    store = S3RunStore(s3, "bucket", clock=clock)
    assert store.restore(RID, str(runs)) is False
    n = len(s3.calls)
    clock.now += MISS_TTL_S - 1
    assert store.restore(RID, str(runs)) is False
    assert len(s3.calls) == n
    clock.now += 2
    assert store.restore(RID, str(runs)) is False
    assert len(s3.calls) == n + 1


def test_publishing_a_run_forgets_that_it_was_missing(s3, store, runs):
    assert store.restore(RID, str(runs)) is False
    _write(runs, _run_files())
    assert store.publish(RID, str(runs))
    _wipe(runs)
    assert store.restore(RID, str(runs)) is True


def test_a_half_finished_upload_reads_as_not_found(s3, store, runs):
    s3.objects = {f"runs/{RID}/{n}": b for n, b in _run_files().items() if n != f"{RID}.json"}
    assert store.restore(RID, str(runs)) is False
    assert list(runs.iterdir()) == [] and s3.keys("get") == []


@pytest.mark.parametrize("rid", ["../x", "a/b", "", "a_b", "a" * 65])
def test_bad_ids_never_reach_s3(s3, store, runs, rid):
    assert store.publish(rid, str(runs)) is False
    assert store.restore(rid, str(runs)) is False
    assert s3.calls == []


def test_names_a_run_cannot_own_are_not_written(s3, store, runs):
    s3.objects = {f"runs/{RID}/{n}": b"{}" for n in
                  (f"{RID}.json", "../evil.json", "other.json", f"{RID}_a/b.png", f"{RID}_x.sqlite")}
    assert store.restore(RID, str(runs)) is True
    assert [p.name for p in runs.iterdir()] == [f"{RID}.json"]
    assert not (runs.parent / "evil.json").exists()
    assert s3.keys("get") == [f"runs/{RID}/{RID}.json"]


def test_restore_follows_list_pagination(runs):
    s3 = FakeS3(page_size=2)
    store = S3RunStore(s3, "bucket")
    files = _write(runs, _run_files())
    store.publish(RID, str(runs))
    _wipe(runs)
    s3.calls.clear()                # publishing also lists once
    assert store.restore(RID, str(runs))
    assert _read(runs) == files
    assert len(s3.keys("list")) == 3


def test_concurrent_restores_list_once(s3, store, runs):
    _write(runs, _run_files())
    store.publish(RID, str(runs))
    _wipe(runs)
    s3.calls.clear()
    s3.list_delay = 0.2
    start, results = threading.Barrier(8), []

    def go():
        start.wait()
        results.append(store.restore(RID, str(runs)))

    threads = [threading.Thread(target=go) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert results == [True] * 8
    assert len(s3.keys("list")) == 1


def test_backfill_stores_only_the_missing_runs(s3, store, runs):
    _write(runs, _run_files("stored"))
    store.publish("stored", str(runs))
    _write(runs, _run_files("new1"))
    _write(runs, {"new2.json": b"{}", "orphan_before.json": b"{}", "review.sqlite": b"x",
                  "notes.txt": b"x"})
    s3.calls.clear()
    assert store.backfill(str(runs)) == 2
    assert sorted(s3.keys("put")) == sorted(
        [f"runs/new1/{n}" for n in _run_files("new1")] + ["runs/new2/new2.json"])


# ---- configuration ----------------------------------------------------------

@pytest.mark.parametrize("value", [None, "", "   "])
def test_no_bucket_means_no_store(monkeypatch, value):
    if value is None:
        monkeypatch.delenv("APP_RUNS_S3_BUCKET", raising=False)
    else:
        monkeypatch.setenv("APP_RUNS_S3_BUCKET", value)
    assert runstore.get_store() is None


def test_without_a_bucket_boto3_is_never_imported():
    code = """
import json, sys
from fastapi.testclient import TestClient
import src.app.server as server
assert TestClient(server.app).get("/api/health").status_code == 200
print(json.dumps([m for m in ("boto3", "botocore") if m in sys.modules]))
"""
    env = {**os.environ, "PYTHONPATH": ROOT, "OPENBLAS_NUM_THREADS": "1"}
    env.pop("APP_RUNS_S3_BUCKET", None)
    out = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=env,
                         capture_output=True, text=True, timeout=120, check=True)
    assert json.loads(out.stdout.strip().splitlines()[-1]) == []


# ---- server -----------------------------------------------------------------

def _fake_run(rid):
    return {"id": rid, "created": "2026-01-01T00:00:00+00:00", "label": "t", "change_type": "clearing",
            "event_date": "2023-01-01", "post_months": 12,
            "area": {"geojson": POLYGON, "ha": 10, "lon": 0, "lat": 51},
            "verdict": {"status": "NOT_REAL", "headline": "No real change", "lead_signal": None},
            "signals": {}}


@pytest.fixture
def client(tmp_path, monkeypatch, store, runs):
    show = tmp_path / "showcase"
    show.mkdir()
    (show / f"{'f' * 16}.json").write_text(json.dumps(_fake_run("f" * 16)))
    (show / "index.json").write_text(json.dumps([{"id": "f" * 16, "label": "Fake"}]))
    monkeypatch.setattr(server, "RUNS_DIR", str(runs))
    monkeypatch.setattr(server, "SHOWCASE_DIR", str(show))
    monkeypatch.setattr(server, "get_store", lambda: store)
    return TestClient(server.app)


def _only_in_s3(store, runs, rid=RID):
    files = _write(runs, {**_run_files(rid), f"{rid}.json": json.dumps(_fake_run(rid)).encode()})
    assert store.publish(rid, str(runs))
    _wipe(runs)
    return files


@pytest.mark.parametrize("path, name", [("/before.png", "_before.png"), ("/frames", "_frames.json"),
                                        ("/run.json", ".json"), ("", None)])
def test_a_run_only_in_s3_is_served_on_an_empty_disk(client, store, runs, path, name):
    files = _only_in_s3(store, runs)
    r = client.get(f"/api/runs/{RID}{path}")          # the first request this disk sees
    assert r.status_code == 200
    if name == "_frames.json":
        assert r.json() == json.loads(files[RID + name])
    elif name:
        assert r.content == files[RID + name]
    else:
        assert r.json()["id"] == RID and "before" in r.json()["imagery"]


def test_an_unknown_id_is_404(client):
    assert client.get("/api/runs/nope").status_code == 404


def test_an_outage_is_503_and_pages_still_load(client, s3):
    s3.down = True
    assert client.get(f"/api/runs/{RID}").status_code == 503
    assert client.get(f"/v/{RID}").status_code == 200
    r = client.get("/api/showcase")
    assert r.status_code == 200 and [e["id"] for e in r.json()] == ["f" * 16]


def test_submitting_a_run_held_only_in_s3_starts_no_job(client, store, runs, monkeypatch):
    rid = run_id(POLYGON, "2023-01-01", "clearing", 12)
    _only_in_s3(store, runs, rid)
    started = []
    monkeypatch.setattr(server, "_worker", lambda *a: started.append(a))
    before = dict(server._jobs)
    r = client.post("/api/run", json={"geojson": POLYGON, "event_date": "2023-01-01",
                                      "change_type": "clearing", "post_months": 12})
    assert r.status_code == 200 and r.json() == {"run_id": rid, "done": True}
    assert started == [] and dict(server._jobs) == before


@pytest.mark.parametrize("down", [False, True])
def test_a_finished_job_is_stored_and_an_outage_does_not_fail_it(client, s3, runs, monkeypatch, down):
    monkeypatch.setattr(server, "JOB_POLL_S", 0.05)
    monkeypatch.setattr(server, "JOB_RUNNER", "tests.fake_job_runners:store_run")
    s3.down = down
    job_id = os.urandom(6).hex()
    server._jobs[job_id] = {"status": "queued", "stage": "queued", "done": 0, "total": 1,
                            "rid": "fake-stored", "created": time.time()}
    server._worker(job_id, server.RunRequest(geojson={"type": "Polygon"}, event_date="2020-01-01"))
    job = server._jobs.pop(job_id)
    assert job["status"] == "done" and job["run_id"] == "fake-stored"
    assert set(s3.objects) == (set() if down else {"runs/fake-stored/fake-stored.json",
                                                   "runs/fake-stored/fake-stored_before.png"})
    assert client.get("/api/health").json()["run_storage"] == {"kind": "s3",
                                                               "pending_uploads": int(down)}


def test_health_says_nothing_about_storage_when_it_is_off(client, monkeypatch):
    monkeypatch.setattr(server, "get_store", lambda: None)
    assert "run_storage" not in client.get("/api/health").json()


def test_a_second_publish_leaves_every_stored_file_alone(s3, store, runs):
    first = _write(runs, _run_files())
    assert store.publish(RID, str(runs)) is True
    _write(runs, {f"{RID}.json": b'{"id": "second"}', f"{RID}_t0.png": PNG + b"second" + PNG_END})
    assert store.publish(RID, str(runs)) is True
    assert s3.objects == {f"runs/{RID}/{n}": b for n, b in first.items()}


# ---- faults found in review, 2026-12-27 -------------------------------------

def test_a_half_written_result_is_never_stored(s3, store, runs):
    """It could not be replaced afterwards: a stored result is immutable."""
    _write(runs, {**_run_files(), f"{RID}.json": b'{"id": "abc1'})
    assert store.backfill(str(runs)) == 0
    assert s3.objects == {} and store.pending() == 0


def test_a_half_written_image_is_left_out(s3, store, runs):
    _write(runs, {**_run_files(), f"{RID}_t0.png": PNG + b"cut of"})
    assert store.publish(RID, str(runs)) is True
    assert f"runs/{RID}/{RID}_t0.png" not in s3.objects and f"runs/{RID}/{RID}.json" in s3.objects


def test_after_a_failed_read_the_next_ones_fail_at_once(s3, runs):
    clock = Clock()
    store = S3RunStore(s3, "bucket", clock=clock)
    s3.down = True
    for rid in ("aaa", "bbb", "ccc"):
        with pytest.raises(StoreUnavailable):
            store.restore(rid, str(runs))
    assert len(s3.calls) == 1
    s3.down, clock.now = False, clock.now + runstore.DOWN_TTL_S + 1
    assert store.restore("bbb", str(runs)) is False           # asked again, and answered


def test_requests_waiting_on_s3_cannot_fill_the_thread_pool(s3, store, runs, monkeypatch):
    monkeypatch.setattr(runstore, "READER_WAIT_S", 0.05)
    s3.list_delay = 1.0
    out = []

    def go(i):
        t0 = time.monotonic()
        try:
            store.restore(f"id{i}", str(runs))
        except StoreUnavailable:
            out.append(time.monotonic() - t0)

    threads = [threading.Thread(target=go, args=(i,)) for i in range(runstore.MAX_READERS + 5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(20)
    assert len(out) == 5 and max(out) < 0.9


def test_an_outage_on_submit_does_not_start_a_second_run_of_a_stored_id(client, s3, store, runs, monkeypatch):
    rid = run_id(POLYGON, "2023-01-01", "clearing", 12)
    _only_in_s3(store, runs, rid)
    started = []
    monkeypatch.setattr(server, "_worker", lambda *a: started.append(a))
    s3.down = True
    r = client.post("/api/run", json={"geojson": POLYGON, "event_date": "2023-01-01",
                                      "change_type": "clearing", "post_months": 12})
    assert r.status_code == 503 and started == []


@pytest.mark.parametrize("path", ["/frames", "/before.png"])
def test_images_say_so_when_storage_is_down(client, s3, path):
    s3.down = True
    assert client.get(f"/api/runs/{RID}{path}").status_code == 503


def test_a_job_that_fails_after_its_verdict_is_still_stored(client, s3, runs, monkeypatch):
    monkeypatch.setattr(server, "JOB_POLL_S", 0.05)
    monkeypatch.setattr(server, "JOB_RUNNER", "tests.fake_job_runners:store_run_then_fail")
    job_id = os.urandom(6).hex()
    server._jobs[job_id] = {"status": "queued", "stage": "queued", "done": 0, "total": 1,
                            "rid": "fake-stored", "created": time.time()}
    server._worker(job_id, server.RunRequest(geojson={"type": "Polygon"}, event_date="2020-01-01"))
    assert server._jobs.pop(job_id)["status"] == "error"
    assert "runs/fake-stored/fake-stored.json" in s3.objects


def test_no_credentials_at_startup_is_an_error_not_a_dead_store(monkeypatch):
    boto3 = pytest.importorskip("boto3")
    monkeypatch.setenv("APP_RUNS_S3_BUCKET", "b")
    monkeypatch.setattr(runstore, "CREDENTIALS_WAIT_S", 0.0)
    monkeypatch.setattr(runstore, "_store", None)
    monkeypatch.setattr(boto3.Session, "get_credentials", lambda self: None)
    with pytest.raises(RuntimeError, match="no AWS credentials"):
        runstore.get_store()
