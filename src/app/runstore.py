"""Optional durable copy of live-run results in S3.

Off unless APP_RUNS_S3_BUCKET is set. When it is off, `get_store()` returns None,
boto3 is never imported, and the app behaves exactly as it does on a laptop or on
Render: results live in RUNS_DIR and die with that disk.

When it is on, the local disk stays the working copy and S3 is the durable one:

    after a run    publish(rid): upload every file of the run
    on a miss      restore(rid): a permalink whose files are not on this disk is
                   fetched back into RUNS_DIR, then served from there as usual

One run is several files (the result JSON, thumbnails, their metadata), all named
`<rid>.json` or `<rid>_*`. S3 has no multi-file transaction, so the result JSON is
the commit marker: it is uploaded last, and a run without it does not exist to
readers. Restores mirror that: the JSON is put in place last, so a half-finished
restore is never served.

A stored run is immutable: publishing one that S3 already holds uploads nothing, and
the JSON itself is written with `If-None-Match: *`, so a second writer cannot replace
a permalink somebody has already shared.

Credentials come from boto3's default chain (on EC2, the instance role). There are
no keys to configure here, and none should be added.
"""
from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import threading
import time

# Ids are 16 hex characters today. They arrive from URLs and become S3 prefixes and
# file names, so anything outside this alphabet never reaches either.
_RID = re.compile(r"[A-Za-z0-9-]{1,64}")
_CONTENT_TYPES = {".json": "application/json", ".png": "image/png"}
MISS_TTL_S = 30.0          # how long "S3 does not have it" is remembered
MAX_MISSES = 2048
RETRY_S = 60.0
# Requests share one 40-thread pool, so waiting on S3 must never be able to fill it.
DOWN_TTL_S = 15.0          # after a failed read, how long to answer "unavailable" at once
MAX_READERS = 16           # requests inside restore() at a time, working or waiting
READER_WAIT_S = 2.0
CREDENTIALS_WAIT_S = 10.0
_PNG_END = b"IEND\xaeB`\x82"


class StoreUnavailable(RuntimeError):
    """S3 could not be asked. Not the same as "no such run", and never reported as it."""


def _log(msg: str) -> None:
    print(f"runstore: {msg}", file=sys.stderr, flush=True)


def _code(e: Exception) -> str:
    """The S3 error code of a botocore ClientError, or the exception's type name."""
    resp = getattr(e, "response", None) or {}
    return str((resp.get("Error") or {}).get("Code") or type(e).__name__)


def _complete(name: str, body: bytes) -> bool:
    """Was this file fully written? A process can be killed halfway through one, and
    what is stored can never be replaced."""
    if name.endswith(".png"):
        return body.endswith(_PNG_END)
    try:
        json.loads(body)
        return True
    except ValueError:
        return False


def run_files(runs_dir: str, rid: str) -> list[str]:
    """Names of a run's files on disk, the result JSON last. [] without a result JSON."""
    main = f"{rid}.json"
    if not os.path.exists(os.path.join(runs_dir, main)):
        return []
    side = sorted(n for n in os.listdir(runs_dir)
                  if n.startswith(f"{rid}_") and os.path.splitext(n)[1] in _CONTENT_TYPES)
    return side + [main]


class S3RunStore:
    kind = "s3"

    def __init__(self, client, bucket: str, prefix: str = "runs/", clock=time.monotonic):
        self._s3 = client
        self.bucket = bucket
        self.prefix = prefix.strip("/") + "/" if prefix.strip("/") else ""
        self._clock = clock
        self._lock = threading.Lock()
        self._stripes = [threading.Lock() for _ in range(32)]     # fixed: ids come from URLs
        self._misses: dict[str, float] = {}
        self._pending: set[str] = set()
        self._retrier: threading.Thread | None = None
        self._readers = threading.BoundedSemaphore(MAX_READERS)
        self._down_at: float | None = None

    # ---- keys ----
    def _dir(self, rid: str) -> str:
        return f"{self.prefix}{rid}/"

    def _rid_lock(self, rid: str) -> threading.Lock:
        return self._stripes[hash(rid) % len(self._stripes)]

    # ---- write ----
    def publish(self, rid: str, runs_dir: str) -> bool:
        """Upload a finished run. True once its result JSON is in S3.

        Never raises: the result already exists on this disk and must still be
        served. A failure is remembered and retried in the background.
        """
        if not _RID.fullmatch(rid or ""):
            return False
        try:
            names = run_files(runs_dir, rid)
            if not names:
                return False
            files = {}
            for name in names:
                with open(os.path.join(runs_dir, name), "rb") as f:
                    files[name] = f.read()
            broken = [n for n in names if not _complete(n, files[n])]
            if names[-1] in broken:
                _log(f"{rid} was not fully written; not stored")
                with self._lock:
                    self._pending.discard(rid)
                return False
            if broken:
                _log(f"{rid}: storing without unfinished files {broken}")
                names = [n for n in names if n not in broken]
            if names[-1] in self._list(rid):
                _log(f"{rid} was already stored; the stored files are kept")
            else:
                for name in names[:-1]:
                    self._put(rid, name, files[name])
                try:
                    self._put(rid, names[-1], files[names[-1]], IfNoneMatch="*")
                except Exception as e:
                    if _code(e) not in ("PreconditionFailed", "412"):
                        raise
                    _log(f"{rid} was stored by another writer; its result is kept")
        except Exception as e:
            _log(f"could not store {rid} ({_code(e)}); will retry")
            with self._lock:
                self._pending.add(rid)
            self._start_retrier(runs_dir)
            return False
        with self._lock:
            self._pending.discard(rid)
            self._misses.pop(rid, None)
        return True

    def _put(self, rid: str, name: str, body: bytes, **extra) -> None:
        self._s3.put_object(Bucket=self.bucket, Key=self._dir(rid) + name, Body=body,
                            ContentType=_CONTENT_TYPES[os.path.splitext(name)[1]], **extra)

    # ---- read ----
    def restore(self, rid: str, runs_dir: str) -> bool:
        """Bring a stored run back to this disk. False if S3 does not have it.

        Raises StoreUnavailable if S3 could not be asked.
        """
        if not _RID.fullmatch(rid or ""):
            return False
        if self._recent_miss(rid):
            return False
        self._fail_fast()
        if not self._readers.acquire(timeout=READER_WAIT_S):
            raise StoreUnavailable("too many requests are waiting on S3")
        try:
            return self._restore(rid, runs_dir)
        finally:
            self._readers.release()

    def _fail_fast(self) -> None:
        with self._lock:
            if self._down_at is not None and self._clock() - self._down_at < DOWN_TTL_S:
                raise StoreUnavailable("S3 did not answer a moment ago")

    def _restore(self, rid: str, runs_dir: str) -> bool:
        with self._rid_lock(rid):
            main = f"{rid}.json"
            if os.path.exists(os.path.join(runs_dir, main)):       # another request got here first
                return True
            if self._recent_miss(rid):
                return False
            self._fail_fast()                                      # it failed while this one waited
            try:
                names = self._list(rid)
                if main not in names:
                    self._remember_miss(rid)
                    return False
                os.makedirs(runs_dir, exist_ok=True)
                for name in [n for n in names if n != main] + [main]:
                    self._get(rid, runs_dir, name)
            except Exception as e:
                _log(f"could not read {rid} ({_code(e)})")
                with self._lock:
                    self._down_at = self._clock()
                raise StoreUnavailable(_code(e)) from e
        _log(f"restored {rid} ({len(names)} files)")
        return True

    def _list(self, rid: str) -> list[str]:
        base, names, token = self._dir(rid), [], {}
        while True:
            page = self._s3.list_objects_v2(Bucket=self.bucket, Prefix=base, **token)
            for obj in page.get("Contents") or []:
                name = obj["Key"][len(base):]
                # only names a run can own: nothing that could leave runs_dir
                if name == f"{rid}.json" or re.fullmatch(re.escape(rid) + r"_[A-Za-z0-9_]+\.(json|png)", name):
                    names.append(name)
            if not page.get("IsTruncated"):
                return names
            token = {"ContinuationToken": page["NextContinuationToken"]}

    def _get(self, rid: str, runs_dir: str, name: str) -> None:
        body = self._s3.get_object(Bucket=self.bucket, Key=self._dir(rid) + name)["Body"].read()
        fd, tmp = tempfile.mkstemp(dir=runs_dir, prefix=".restore-")
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(body)
            os.chmod(tmp, 0o644)
            os.replace(tmp, os.path.join(runs_dir, name))
        except BaseException:
            if os.path.exists(tmp):
                os.unlink(tmp)
            raise

    # A page waiting for a queued run asks for it every couple of seconds. Without
    # this, each of those polls would be a billable S3 request.
    def _recent_miss(self, rid: str) -> bool:
        with self._lock:
            at = self._misses.get(rid)
            return at is not None and self._clock() - at < MISS_TTL_S

    def _remember_miss(self, rid: str) -> None:
        with self._lock:
            if len(self._misses) >= MAX_MISSES:
                self._misses.clear()
            self._misses[rid] = self._clock()

    # ---- retry ----
    def pending(self) -> int:
        with self._lock:
            return len(self._pending)

    def retry_pending(self, runs_dir: str) -> int:
        """Try every failed upload once more. Returns how many are still pending."""
        with self._lock:
            todo = sorted(self._pending)
        for rid in todo:
            self.publish(rid, runs_dir)
        return self.pending()

    def _start_retrier(self, runs_dir: str) -> None:
        with self._lock:
            if self._retrier is not None and self._retrier.is_alive():
                return
            self._retrier = threading.Thread(target=self._retry_loop, args=(runs_dir,), daemon=True,
                                             name="runstore-retry")
            self._retrier.start()

    def _retry_loop(self, runs_dir: str) -> None:
        while True:
            time.sleep(RETRY_S)
            if self.retry_pending(runs_dir) == 0:
                with self._lock:
                    if not self._pending:
                        self._retrier = None
                        return

    def backfill(self, runs_dir: str) -> int:
        """Upload finished local runs S3 does not have, e.g. after the process died
        between finishing a run and storing it. Returns how many were stored."""
        try:
            names = os.listdir(runs_dir)
        except OSError:
            return 0
        n = 0
        for name in sorted(names):
            rid, ext = os.path.splitext(name)
            if ext != ".json" or not _RID.fullmatch(rid):       # sidecars contain "_"
                continue
            try:
                if name in self._list(rid):
                    continue
            except Exception as e:
                _log(f"backfill could not check {rid} ({_code(e)})")
                with self._lock:
                    self._pending.add(rid)
                self._start_retrier(runs_dir)
                continue
            n += self.publish(rid, runs_dir)
        if n:
            _log(f"backfill stored {n} run(s)")
        return n


_store: S3RunStore | None = None
_store_lock = threading.Lock()


def get_store() -> S3RunStore | None:
    """The configured store, or None when results are local only."""
    global _store
    bucket = os.environ.get("APP_RUNS_S3_BUCKET", "").strip()
    if not bucket:
        return None
    with _store_lock:
        if _store is None or _store.bucket != bucket:
            import boto3                                   # only ever imported when S3 is on
            from botocore.config import Config
            session = boto3.Session()
            # A client made before the credentials are readable stays without them for
            # good. Better to fail at startup, where the container is restarted.
            deadline = time.monotonic() + CREDENTIALS_WAIT_S
            while session.get_credentials() is None:
                if time.monotonic() > deadline:
                    raise RuntimeError("APP_RUNS_S3_BUCKET is set but no AWS credentials were found")
                time.sleep(0.5)
            client = session.client("s3", config=Config(
                connect_timeout=2, read_timeout=5, retries={"total_max_attempts": 2, "mode": "standard"}))
            _store = S3RunStore(client, bucket, os.environ.get("APP_RUNS_S3_PREFIX", "runs/"))
        return _store
