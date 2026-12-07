"""Per-job token issuance, hashing, and first-use TTL (no revocation)."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import secrets
import sqlite3
import threading
import time
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path

from app.model_proxy import metrics
from app.model_proxy.settings import ProxySettings

logger = logging.getLogger(__name__)

TOKEN_PREFIX = "opr_job_"
_JOB_ID_RE_MIN = 1
_JOB_ID_RE_MAX = 128
# A sibling cancellation must not erase the failure that ended the review.
_TERMINAL_REJECTIONS = frozenset({"upstream_quota", "upstream_auth"})
_ACTIONABLE_RESULTS = _TERMINAL_REJECTIONS | {"upstream_rate_limit"}
_PROVIDER_RESULTS = frozenset(
    {
        "upstream_5xx",
        "upstream_auth",
        "upstream_quota",
        "upstream_rate_limit",
        "upstream_timeout",
        "upstream_connect_timeout",
        "upstream_read_timeout",
        "upstream_write_timeout",
        "upstream_pool_timeout",
        "upstream_dns",
        "upstream_tls",
        "upstream_connect",
        "upstream_reset",
        "upstream_protocol",
        "upstream_error",
        "idle_timeout",
        "stream_disconnect",
    }
)
_OUTAGE_RESULTS = _PROVIDER_RESULTS - _ACTIONABLE_RESULTS
_GENERIC_TERMINAL_RESULTS = frozenset(
    {"upstream_status", "upstream_redirect", "response_failed", "response_incomplete"}
)

LOCAL_FAILURE_RESULTS = frozenset(
    {
        "request_limit",
        "concurrency_limit",
        "byte_limit",
        "persist_failed",
        "body_too_large",
        "upload_timeout",
        "upload_idle_timeout",
        "expired",
    }
)
_ATTEMPT_RESULTS = _PROVIDER_RESULTS | LOCAL_FAILURE_RESULTS | _GENERIC_TERMINAL_RESULTS
_MAX_ATTEMPT_RESULTS = 32


def load_attempt_results(value: object) -> dict[str, str]:
    if not isinstance(value, dict):
        return {}
    return {
        key: label
        for key, label in list(value.items())[-_MAX_ATTEMPT_RESULTS:]
        if isinstance(key, str)
        and key.isascii()
        and key.isdecimal()
        and isinstance(label, str)
        and label in _ATTEMPT_RESULTS
    }


_REQUEST_ID_RE = re.compile(r"[A-Za-z0-9_.:-]{1,128}")


def valid_proxy_request_id(value: object) -> bool:
    return isinstance(value, str) and _REQUEST_ID_RE.fullmatch(value) is not None


def load_attempt_request_ids(value: object, failures: dict[str, str]) -> dict[str, str]:
    if not isinstance(value, dict):
        return {}
    return {key: value[key] for key in failures if valid_proxy_request_id(value.get(key))}


def _nonneg(value: object) -> int:
    try:
        parsed = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0
    return max(0, parsed)


def _optional_int(value: object) -> int | None:
    if value is None:
        return None
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


@dataclass
class JobTokenRecord:
    token_hash: str
    job_id: str
    owner_id: str
    issued_at: float
    expires_at: float
    first_used_at: float | None = None
    req_count: int = 0
    bytes_in: int = 0
    bytes_out: int = 0
    active_streams: int = 0
    # Last terminal proxy result for this job (launcher metadata, AR51-046).
    last_result: str = ""
    attempt_seq: int = 0
    # Attempt that published an unrecovered provider outage. None after recovery.
    outage_attempt: int | None = None
    # The failure visible when each attempt began.
    failure_at_start: dict[int, int | None] = field(default_factory=dict)
    # Attempt that published the current last_result. Older cleanups must not
    # restore a label a newer attempt already replaced (AR51-046).
    result_attempt: int | None = None
    # First outcome already published by each attempt. A later note from that
    # attempt is cleanup. Bounded so a long job cannot grow it without limit.
    published: dict[int, str] = field(default_factory=dict)
    recent_failures: dict[str, str] = field(default_factory=dict)
    request_ids: dict[str, str] = field(default_factory=dict)
    # The provider confirmed quota, but a typed SSE error exceeded the byte cap.
    quota_retry_stopped: bool = False
    quota_stop_request_id: str = ""
    # Thread-safe signal: set on expiry so async waiters wake immediately
    # even when upstream is silent (ARB32-006).
    invalidated: threading.Event = field(default_factory=threading.Event, repr=False, compare=False)


@dataclass
class IssuedToken:
    job_id: str
    token: str
    expires_in: int
    expires_at: float
    owner_id: str


class TokenPersistError(RuntimeError):
    """The job-state file was not replaced. Do not hand out the new bearer."""


def _rollback_path(snapshot: Path) -> Path:
    return snapshot.with_name(snapshot.name + ".rollback")


_LEGACY_SNAPSHOT_ROLLBACK = "job-snapshot-v1\n"
_SNAPSHOT_ROLLBACK_VERSION = "job-snapshot-v2\n"


def _snapshot_commit_path(snapshot: Path) -> Path:
    return snapshot.with_name(snapshot.name + ".commit.sqlite3")


def _snapshot_committed(snapshot: Path, digest: str, *, recover: bool) -> bool:
    path = _snapshot_commit_path(snapshot).resolve()
    # Only the proxy can recover SQLite's rollback journal after a crash.
    mode = "rw" if recover else "ro"
    with closing(sqlite3.connect(f"{path.as_uri()}?mode={mode}", uri=True)) as conn:
        row = conn.execute("SELECT digest FROM snapshot_commit WHERE id = 1").fetchone()
    if recover:
        _sync_parent(path)
    return row == (digest,)


def read_job_snapshot(snapshot: Path, *, recover: bool = False) -> str:
    """Read the last committed snapshot, including an interrupted replacement."""
    rollback_path = _rollback_path(snapshot)
    # Read rollback first so a change to it can distinguish a concurrent
    # checkpoint from a damaged committed snapshot.
    for _ in range(3):
        try:
            rollback = rollback_path.read_text(encoding="utf-8")
        except FileNotFoundError:
            candidate = snapshot.read_text(encoding="utf-8")
            if not rollback_path.exists():
                return candidate
            continue
        version, _, contents = rollback.partition("\n")
        version += "\n"
        if version not in (_SNAPSHOT_ROLLBACK_VERSION, _LEGACY_SNAPSHOT_ROLLBACK):
            return rollback  # Legacy rollback files contain only the previous snapshot.
        prepared, _, marker = contents.partition("\n")
        record = json.loads(prepared)
        if not isinstance(record, list) or len(record) != 2 or not all(isinstance(value, str) for value in record):
            raise ValueError("invalid job snapshot rollback record")
        digest, previous = record
        try:
            committed = (
                _snapshot_committed(snapshot, digest, recover=recover)
                if version == _SNAPSHOT_ROLLBACK_VERSION
                else marker == "committed\n"
            )
        except sqlite3.Error as exc:
            raise OSError("cannot read job snapshot commit") from exc
        if not committed:
            if rollback_path.read_text(encoding="utf-8") == rollback:
                return previous
            continue
        try:
            candidate = snapshot.read_text(encoding="utf-8")
        except FileNotFoundError:
            candidate = None
        if candidate is not None and hashlib.sha256(candidate.encode()).hexdigest() == digest:
            return candidate
        if rollback_path.read_text(encoding="utf-8") == rollback:
            raise ValueError("committed job snapshot does not match its rollback record")
    raise ValueError("job snapshot changed during read")


def _commit_snapshot(conn: sqlite3.Connection, digest: str) -> None:
    # The prepared snapshot and its previous image remain untouched during
    # the receipt transaction.
    with conn:
        conn.execute("INSERT OR REPLACE INTO snapshot_commit(id, digest) VALUES (1, ?)", (digest,))


def _sync_parent(path: Path) -> None:
    """Commit directory entry changes on POSIX filesystems."""
    if os.name != "nt":
        fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _replace_synced(path: Path, contents: str) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8") as handle:
        handle.write(contents)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)


@contextmanager
def open_job_store(settings: ProxySettings) -> Iterator[TokenStore]:
    """Hold exclusive ownership for the proxy's entire service lifetime."""
    if not settings.job_state_path:
        yield TokenStore(settings)
        return

    path = Path(settings.job_state_path).resolve()
    lock_path = path.with_name(path.name + ".lock")
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        lock = lock_path.open("a+b")
    except OSError as exc:
        raise TokenPersistError(f"cannot open model-proxy job state lock: {lock_path}") from exc

    with lock:
        try:
            if os.name == "nt":
                import msvcrt

                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise TokenPersistError(f"cannot acquire exclusive model-proxy job state lock: {lock_path}") from exc
        store = TokenStore(replace(settings, job_state_path=str(path)))
        try:
            yield store
        finally:
            store.stop_writes()


class TokenStore:
    """Hashed job tokens. A configured state file reloads them after a process restart."""

    def __init__(self, settings: ProxySettings) -> None:
        self._settings = settings
        self._lock = threading.RLock()
        # Serializes the state file and the journal. Never acquired while
        # holding ``_lock`` (the chunk path releases ``_lock`` first).
        self._io_lock = threading.Lock()
        self._closed = False
        # Serialize snapshot capture with durable token replacement. Accounting
        # and validity checks only need _lock, even during filesystem writes.
        self._checkpoint_gate = threading.Lock()
        # Bound submitted admissions without holding the filesystem gate
        # while their worker is waiting in the shared executor.
        self._admission_slot = threading.Lock()
        self._local_checkpoint_dirty = False
        self._local_checkpoint_running = False
        self._journal_seq = 0
        self._snapshot_seq = 0
        self._durable_snapshot_seq = 0
        self._committed_snapshot: str | None = None
        self._journal_entry_synced = False
        self._journal_repair_offset: int | None = None
        self._uncertain_snapshot = threading.Event()
        # None until a snapshot file supplies ``_seq``. A sidecar alone is stale
        # if the jobs file was replaced and the process died before the sidecar.
        self._embedded_seq: int | None = None
        self._by_hash: dict[str, JobTokenRecord] = {}
        self._by_job: dict[str, str] = {}  # job_id -> token_hash
        self._load_state()
        self._replay_journal()
        self._probe_state_dir()

    def stop_writes(self) -> None:
        """Fence outstanding disk work before the lifetime lock is released."""
        with self._io_lock:
            self._closed = True

    def _state_path(self) -> str:
        return (getattr(self._settings, "job_state_path", "") or "").strip()

    def _load_state(self) -> None:
        """Reload unexpired jobs written by a previous process (AR51-001)."""
        path = self._state_path()
        if not path:
            return
        try:
            raw = read_job_snapshot(Path(path), recover=True)
            data = json.loads(raw)
        except FileNotFoundError:
            return
        except (OSError, ValueError) as exc:
            raise TokenPersistError(f"cannot load model-proxy job snapshot: {path}") from exc
        if not isinstance(data, dict):
            raise TokenPersistError(f"invalid model-proxy job snapshot: {path}")
        if "_seq" in data:
            embedded = data["_seq"]
            if type(embedded) is not int or embedded < 0:
                raise TokenPersistError(f"invalid model-proxy job snapshot watermark: {path}")
            self._embedded_seq = embedded
        now = time.time()
        for token_hash, item in data.items():
            if token_hash == "_seq" or not isinstance(token_hash, str) or not isinstance(item, dict):
                continue
            try:
                job_id = str(item["job_id"])
                expires_at = float(item["expires_at"])
                issued_at = float(item["issued_at"])
            except (KeyError, TypeError, ValueError):
                continue
            if not job_id or expires_at <= now:
                continue
            first_used = item.get("first_used_at")
            try:
                first_used_at = float(first_used) if first_used is not None else None
            except (TypeError, ValueError):
                first_used_at = None
            try:
                req_count = int(item["req_count"])
                bytes_in = int(item["bytes_in"])
                bytes_out = int(item["bytes_out"])
            except (KeyError, TypeError, ValueError):
                # A row without its spent allowance must not authorize again.
                continue
            if req_count < 0 or bytes_in < 0 or bytes_out < 0:
                continue
            failures = load_attempt_results(item.get("recent_failures"))
            quota_stop_id = item.get("quota_stop_request_id")
            rec = JobTokenRecord(
                token_hash=token_hash,
                job_id=job_id,
                owner_id=str(item.get("owner_id") or ""),
                issued_at=issued_at,
                expires_at=expires_at,
                first_used_at=first_used_at,
                req_count=req_count,
                bytes_in=bytes_in,
                bytes_out=bytes_out,
                last_result=str(item.get("last_result") or ""),
                attempt_seq=_nonneg(item.get("attempt_seq")),
                outage_attempt=_optional_int(item.get("outage_attempt")),
                result_attempt=_optional_int(item.get("result_attempt") or item.get("outage_attempt")),
                recent_failures=failures,
                request_ids=load_attempt_request_ids(item.get("request_ids"), failures),
                quota_retry_stopped=valid_proxy_request_id(quota_stop_id) or item.get("quota_retry_stopped") is True,
                quota_stop_request_id=str(quota_stop_id) if valid_proxy_request_id(quota_stop_id) else "",
            )
            self._by_hash[token_hash] = rec
            self._by_job[job_id] = token_hash
        self._committed_snapshot = raw

    def _journal_paths(self) -> tuple[Path, Path] | None:
        path = self._state_path()
        if not path:
            return None
        dest = Path(path)
        return Path(str(dest) + ".journal"), Path(str(dest) + ".seq")

    def _replay_journal(self) -> None:
        """Apply chunk deltas that were appended after the last snapshot."""
        paths = self._journal_paths()
        if paths is None:
            return
        journal, seq_file = paths
        if self._embedded_seq is not None:
            base = self._embedded_seq
        else:
            base = 0
            try:
                base = int(seq_file.read_text(encoding="utf-8").strip() or "0")
            except FileNotFoundError:
                base = 0
            except (OSError, ValueError) as exc:
                raise TokenPersistError(f"cannot read model-proxy journal watermark: {seq_file}") from exc
        self._snapshot_seq = self._durable_snapshot_seq = max(0, base)
        high = self._snapshot_seq
        try:
            records = self._read_journal(journal)
        except FileNotFoundError as exc:
            if self._journal_repair_offset is not None:
                raise TokenPersistError(f"cannot repair model-proxy job journal: {journal}") from exc
            self._journal_seq = high
            return
        except (OSError, ValueError) as exc:
            raise TokenPersistError(f"cannot replay model-proxy job journal: {journal}") from exc
        for line_seq, token_hash, delta in records:
            high = max(high, line_seq)
            if line_seq <= self._snapshot_seq:
                continue
            rec = self._by_hash.get(token_hash)
            if rec is None:
                continue
            rec.bytes_out += delta
        for rec in self._by_hash.values():
            rec.bytes_out = max(0, rec.bytes_out)
        self._journal_seq = high

    def _payload_locked(self) -> dict[str, dict[str, object]]:
        """Snapshot live jobs. Caller holds ``_lock``."""
        payload: dict[str, dict[str, object]] = {}
        for token_hash, rec in self._by_hash.items():
            if rec.invalidated.is_set():
                continue
            payload[token_hash] = self._record_payload(rec)
        return payload

    @staticmethod
    def _record_payload(rec: JobTokenRecord) -> dict[str, object]:
        return {
            "job_id": rec.job_id,
            "owner_id": rec.owner_id,
            "issued_at": rec.issued_at,
            "expires_at": rec.expires_at,
            "first_used_at": rec.first_used_at,
            "last_result": rec.last_result,
            "req_count": rec.req_count,
            "bytes_in": rec.bytes_in,
            "bytes_out": rec.bytes_out,
            "attempt_seq": rec.attempt_seq,
            "outage_attempt": rec.outage_attempt,
            "result_attempt": rec.result_attempt,
            "recent_failures": dict(rec.recent_failures),
            "request_ids": load_attempt_request_ids(rec.request_ids, rec.recent_failures),
            "quota_retry_stopped": rec.quota_retry_stopped,
            "quota_stop_request_id": rec.quota_stop_request_id,
        }

    def _repair_journal(self, journal: Path) -> None:
        if self._journal_repair_offset is not None:
            with journal.open("r+b", buffering=0) as handle:
                if handle.seek(0, os.SEEK_END) < self._journal_repair_offset:
                    raise OSError("journal is shorter than its last valid offset")
                handle.truncate(self._journal_repair_offset)
                os.fsync(handle.fileno())
            self._journal_repair_offset = None

    def _read_journal(self, journal: Path) -> list[tuple[int, str, int]]:
        self._repair_journal(journal)
        data = journal.read_bytes()
        if data and not data.endswith(b"\n"):
            # A crash can leave an unacknowledged record at the end. Reclaim
            # only that tail, after validating every complete record.
            end = data.rfind(b"\n") + 1
        else:
            end = len(data)
        records = []
        for line in data[:end].split(b"\n")[:-1]:
            seq, token_hash, delta = line.decode("ascii").split()
            if not token_hash.isalnum():
                raise ValueError("invalid journal record")
            records.append((int(seq), token_hash, int(delta)))
        if end < len(data):
            self._journal_repair_offset = end
            self._repair_journal(journal)
        return records

    def _filter_journal(self, journal: Path, seq: int) -> None:
        """Drop journal lines already included in snapshot ``seq``. Caller holds ``_io_lock``."""
        try:
            records = self._read_journal(journal)
        except FileNotFoundError:
            if self._journal_repair_offset is not None:
                raise
            return
        data = "".join(
            f"{entry_seq} {token_hash} {delta}\n" for entry_seq, token_hash, delta in records if entry_seq > seq
        )
        self._journal_entry_synced = False
        _replace_synced(journal, data)
        _sync_parent(journal)
        self._journal_entry_synced = True

    def _confirm_snapshot_commit(self, conn: sqlite3.Connection, snapshot: Path, digest: str) -> None:
        try:
            _commit_snapshot(conn, digest)
        except sqlite3.Error:
            # DELETE + EXTRA can report a directory sync failure after deleting
            # the rollback journal. Reopen to settle the decision, then sync the
            # directory before treating the result as durable.
            self._uncertain_snapshot.set()
            try:
                conn.close()
                if _snapshot_committed(snapshot, digest, recover=True):
                    return
            except (OSError, sqlite3.Error):
                # The result is indeterminate. Keep both images and fence writes
                # until a new store can recover SQLite and sync the directory.
                self._closed = True
                logger.error("model_proxy snapshot commit could not be confirmed path=%s", snapshot)
                raise
            raise

    def _write_snapshot(self, path: str, payload: dict[str, dict[str, object]], seq: int) -> bool:
        """Replace the state file. Does not take ``_lock``.

        An older snapshot must not overwrite a newer one. ``_seq`` is stored in
        the same file as the jobs, so a restart cannot replay a refund the
        snapshot already includes (security / resource-limits).
        """
        dest = Path(path)
        rollback = _rollback_path(dest)
        paths = self._journal_paths()
        if paths is None:
            return True
        journal, seq_file = paths
        committed = False
        document = dict(payload)
        document["_seq"] = seq
        serialized = json.dumps(document)
        try:
            with self._io_lock:
                if self._closed:
                    return False
                if seq < self._snapshot_seq:
                    return seq <= self._durable_snapshot_seq
                dest.parent.mkdir(parents=True, exist_ok=True)
                previous = self._committed_snapshot if self._committed_snapshot is not None else "{}"
                digest = hashlib.sha256(serialized.encode()).hexdigest()
                with closing(sqlite3.connect(_snapshot_commit_path(dest))) as conn:
                    if conn.execute("PRAGMA journal_mode = DELETE").fetchone() != ("delete",):
                        raise sqlite3.OperationalError("could not enable SQLite DELETE journaling")
                    conn.execute("PRAGMA synchronous = EXTRA")
                    conn.execute(
                        "CREATE TABLE IF NOT EXISTS snapshot_commit(id INTEGER PRIMARY KEY, digest TEXT NOT NULL)"
                    )
                    _replace_synced(rollback, _SNAPSHOT_ROLLBACK_VERSION + json.dumps([digest, previous]))
                    _sync_parent(rollback)
                    _replace_synced(dest, serialized)
                    self._snapshot_seq = seq
                    try:
                        _sync_parent(dest)
                        self._confirm_snapshot_commit(conn, dest, digest)
                    except (OSError, sqlite3.Error):
                        self._uncertain_snapshot.set()
                        if self._closed:
                            raise
                        # The previous image stays recoverable if restoration
                        # fails, and journal entries have not been compacted.
                        if self._committed_snapshot is None:
                            dest.unlink()
                        else:
                            _replace_synced(dest, self._committed_snapshot)
                        _sync_parent(dest)
                        raise
                    self._committed_snapshot = serialized
                    self._durable_snapshot_seq = seq
                    committed = True
                _replace_synced(seq_file, str(seq))
                self._filter_journal(journal, seq)
            return True
        except (OSError, ValueError, sqlite3.Error):
            metrics.JOB_STATE_WRITE_FAILURES.inc()
            logger.error("model_proxy job state write failed path=%s", path)
            return committed

    def _snapshot_locked(self) -> tuple[dict[str, dict[str, object]], int]:
        self._journal_seq += 1
        return self._payload_locked(), self._journal_seq

    def _commit_checkpoint_locked(self) -> bool:
        """Write the current snapshot with the checkpoint gate held."""
        path = self._state_path()
        if not path:
            return True
        payload, seq = self._snapshot_locked()
        self._lock.release()
        try:
            committed = self._write_snapshot(path, payload, seq)
        finally:
            self._lock.acquire()
        if committed:
            self._uncertain_snapshot.clear()
        return committed

    def _persist_locked(self) -> bool:
        """Checkpoint live jobs without holding the state lock while waiting."""
        if not self._state_path():
            return True
        self._lock.release()
        try:
            with self._checkpoint_gate, self._lock:
                return self._commit_checkpoint_locked()
        finally:
            self._lock.acquire()

    def checkpoint(self) -> bool:
        with self._lock:
            return self._persist_locked()

    def request_local_checkpoint(self) -> bool:
        """Mark local outcome metadata dirty and reserve at most one background writer."""
        if not self._state_path():
            return False
        with self._lock:
            self._local_checkpoint_dirty = True
            if self._local_checkpoint_running:
                return False
            self._local_checkpoint_running = True
            return True

    def try_local_checkpoint(self) -> bool:
        """Write pending metadata if the gate is free. Return whether to try again."""
        if not self._checkpoint_gate.acquire(blocking=False):
            return True
        try:
            with self._lock:
                self._local_checkpoint_dirty = False
                self._commit_checkpoint_locked()
                self._local_checkpoint_running = self._local_checkpoint_dirty
                return self._local_checkpoint_running
        finally:
            self._checkpoint_gate.release()

    def stage_out(self, rec: JobTokenRecord, n: int, *, exact: bool = False) -> tuple[int, int]:
        """Reserve outbound bytes and return the charge with its journal sequence.

        With exact=True, a partial reservation would leave an unusable frame,
        so the counter stays unchanged.
        """
        want = max(0, int(n))
        if want == 0:
            return 0, 0
        with self._lock:
            live = self._by_hash.get(rec.token_hash)
            if live is None or self._uncertain_snapshot.is_set():
                return 0, 0
            remaining = max(0, int(self._settings.max_bytes_per_job) - (live.bytes_in + live.bytes_out))
            take = min(want, remaining)
            if take == 0 or (exact and take != want):
                return 0, 0
            live.bytes_out += take
            if not self._state_path():
                return take, 0
            self._journal_seq += 1
            return take, self._journal_seq

    def stage_refund(self, rec: JobTokenRecord, n: int) -> tuple[int, int]:
        """Give back up to ``n`` outbound bytes. Returns ``(refunded, journal_seq)``."""
        give = max(0, int(n))
        if give == 0:
            return 0, 0
        with self._lock:
            live = self._by_hash.get(rec.token_hash)
            if live is None:
                return 0, 0
            take = min(give, max(0, int(live.bytes_out)))
            if take == 0:
                return 0, 0
            live.bytes_out -= take
            if not self._state_path():
                return take, 0
            self._journal_seq += 1
            return take, self._journal_seq

    def rollback_out(self, rec: JobTokenRecord, n: int) -> None:
        """Undo a reservation whose journal append failed."""
        give = max(0, int(n))
        if give == 0:
            return
        with self._lock:
            live = self._by_hash.get(rec.token_hash)
            if live is None:
                return
            live.bytes_out = max(0, int(live.bytes_out) - give)

    def append_journal_line(self, seq: int, token_hash: str, delta: int) -> bool:
        """Append one outbound delta. Does not take ``_lock`` or rewrite the snapshot."""
        paths = self._journal_paths()
        if paths is None or seq <= 0 or delta == 0:
            return True
        if not (token_hash.isascii() and token_hash.isalnum()):
            return False
        journal, _seq_file = paths
        line = f"{seq} {token_hash} {int(delta)}\n".encode("ascii")
        try:
            with self._io_lock:
                if self._closed:
                    return False
                self._repair_journal(journal)
                if seq <= self._durable_snapshot_seq:
                    return True
                journal.parent.mkdir(parents=True, exist_ok=True)
                with journal.open("ab", buffering=0) as handle:
                    offset = handle.seek(0, os.SEEK_END)
                    try:
                        if handle.write(line) != len(line):
                            raise OSError("short journal write")
                        os.fsync(handle.fileno())
                        if not self._journal_entry_synced:
                            _sync_parent(journal)
                            self._journal_entry_synced = True
                    except OSError:
                        self._journal_repair_offset = offset
                        # Keep the I/O lock through rollback. If it fails,
                        # another writer must repair the tail before appending.
                        handle.truncate(offset)
                        os.fsync(handle.fileno())
                        self._journal_repair_offset = None
                        raise
            return True
        except OSError:
            metrics.JOB_STATE_WRITE_FAILURES.inc()
            logger.error("model_proxy job journal append failed path=%s", journal)
            return False

    def _probe_state_dir(self) -> None:
        """Report a configured directory the process cannot write (AR51-001)."""
        path = self._state_path()
        if not path:
            return
        parent = Path(path).parent
        try:
            parent.mkdir(parents=True, exist_ok=True)
            if not os.access(parent, os.W_OK):
                raise OSError("job state directory is not writable")
        except OSError:
            metrics.JOB_STATE_WRITE_FAILURES.inc()
            logger.error("model_proxy job state directory is not writable path=%s", path)

    def _drop_record(self, rec: JobTokenRecord, *, persist: bool = True) -> None:
        """Remove ``rec`` and signal waiters. Caller holds ``_lock``."""
        rec.invalidated.set()
        self._by_hash.pop(rec.token_hash, None)
        if self._by_job.get(rec.job_id) == rec.token_hash:
            self._by_job.pop(rec.job_id, None)
        if persist:
            self._persist_locked()

    def _purge_expired(self, now: float) -> None:
        """Drop expired rows in memory. The caller's checkpoint writes the file."""
        expired = [h for h, rec in self._by_hash.items() if rec.expires_at <= now]
        for h in expired:
            rec = self._by_hash.get(h)
            if rec is not None:
                self._drop_record(rec, persist=False)

    def _mark_first_use_locked(self, rec: JobTokenRecord, now: float) -> None:
        """Fix first_used_at once and extend expiry. Caller holds ``_lock``."""
        if rec.first_used_at is not None:
            return
        rec.first_used_at = now
        # Post-first-use lifetime: max review timeout + grace (ARB34-017).
        rec.expires_at = now + float(self._settings.max_token_ttl_seconds)
        self._persist_locked()

    @staticmethod
    def hash_token(token: str) -> str:
        return hashlib.sha256(token.encode("utf-8")).hexdigest()

    def issue(
        self,
        *,
        job_id: str,
        timeout_seconds: int,
        owner_id: str = "",
    ) -> IssuedToken:
        jid = (job_id or "").strip()
        if not jid or not (_JOB_ID_RE_MIN <= len(jid) <= _JOB_ID_RE_MAX):
            raise ValueError("invalid job_id")
        timeout = max(1, int(timeout_seconds))
        if timeout > self._settings.max_review_timeout_seconds:
            raise ValueError(
                f"timeout_seconds ({timeout}) exceeds OPR_MAX_REVIEW_TIMEOUT_SECONDS "
                f"({self._settings.max_review_timeout_seconds})"
            )
        # Unused lifetime: issued_at + first-use TTL (ARB34-017).
        unused_ttl = max(1, int(self._settings.token_first_use_ttl_seconds))
        token = TOKEN_PREFIX + secrets.token_urlsafe(32)
        token_hash = self.hash_token(token)
        with self._checkpoint_gate:
            now = time.time()
            rec = JobTokenRecord(
                token_hash=token_hash,
                job_id=jid,
                owner_id=(owner_id or "").strip(),
                issued_at=now,
                expires_at=now + float(unused_ttl),
            )
            path = self._state_path()
            with self._lock:
                self._purge_expired(now)
                old_hash = self._by_job.get(jid)
                if path:
                    payload, seq = self._snapshot_locked()
                    if old_hash is not None:
                        payload.pop(old_hash, None)
                    payload[token_hash] = self._record_payload(rec)
            # Other checkpoints wait for this replacement to finish. The
            # previous bearer remains live until the new bearer is durable.
            if path and not self._write_snapshot(path, payload, seq):
                raise TokenPersistError("job state write failed")
            with self._lock:
                old = self._by_hash.get(old_hash) if old_hash is not None else None
                if old is not None:
                    self._drop_record(old, persist=False)
                self._by_hash[token_hash] = rec
                self._by_job[jid] = token_hash
                self._uncertain_snapshot.clear()
        logger.info(
            "model_proxy token issued job_id=%s owner_id=%s first_use_ttl=%s",
            jid,
            (owner_id or "").strip() or "-",
            unused_ttl,
        )
        return IssuedToken(
            job_id=jid,
            token=token,
            expires_in=unused_ttl,
            expires_at=float(rec.expires_at),
            owner_id=rec.owner_id,
        )

    def resolve(self, token: str) -> JobTokenRecord | None:
        raw = (token or "").strip()
        if not raw.startswith(TOKEN_PREFIX):
            return None
        h = self.hash_token(raw)
        now = time.time()
        with self._lock:
            if self._uncertain_snapshot.is_set():
                return None
            self._purge_expired(now)
            rec = self._by_hash.get(h)
            if rec is None:
                return None
            if rec.expires_at <= now or rec.invalidated.is_set():
                self._drop_record(rec)
                return None
            # First authenticated use: atomically fix first_used_at and extend TTL.
            self._mark_first_use_locked(rec, now)
            if self._uncertain_snapshot.is_set():
                return None
            # Re-check after extension (clock / concurrent edge).
            if rec.expires_at <= now or rec.invalidated.is_set():
                self._drop_record(rec)
                return None
            return rec

    def still_valid(self, rec: JobTokenRecord) -> bool:
        """True if the job token is still present and unexpired."""
        if rec.invalidated.is_set():
            return False
        now = time.time()
        with self._lock:
            live = self._by_hash.get(rec.token_hash)
            if self._uncertain_snapshot.is_set():
                return False
            if live is None or live.expires_at <= now or live.invalidated.is_set():
                return False
            return True

    def begin_request(self, rec: JobTokenRecord, *, body_len: int = 0) -> str | None:
        """Reserve concurrency + request count before body upload / upstream work.

        ``body_len`` may be 0 when the body is not yet read; call
        ``record_bytes_in`` after a successful upload. Returns an error code or
        None on success.
        """
        inbound = max(0, int(body_len))
        with self._checkpoint_gate, self._lock:
            live = self._by_hash.get(rec.token_hash)
            error = self._admission_error(live, inbound)
            if error:
                return error
            assert live is not None
            live.req_count += 1
            live.bytes_in += inbound
            live.active_streams += 1
            if self._commit_checkpoint_locked():
                return None
            live.req_count = max(0, live.req_count - 1)
            live.bytes_in -= inbound
            live.active_streams = max(0, live.active_streams - 1)
            return "persist_failed"

    def _admission_error(self, live: JobTokenRecord | None, inbound: int) -> str | None:
        if self._uncertain_snapshot.is_set():
            return "persist_failed"
        if live is None or live.expires_at <= time.time() or live.invalidated.is_set():
            return "expired"
        if live.req_count >= self._settings.max_requests_per_job:
            return "request_limit"
        if live.active_streams >= self._settings.max_concurrent_per_job:
            return "concurrency_limit"
        if inbound and live.bytes_in + live.bytes_out + inbound > self._settings.max_bytes_per_job:
            return "byte_limit"
        return None

    def prepare_admission(self, rec: JobTokenRecord) -> tuple[bool, str | None]:
        """Check limits in memory and reserve the single pending admission slot."""
        with self._lock:
            error = self._admission_error(self._by_hash.get(rec.token_hash), 0)
        if error:
            return False, error
        if self._checkpoint_gate.locked():
            return False, None
        return self._admission_slot.acquire(blocking=False), None

    def commit_admission(self, rec: JobTokenRecord, *, body_len: int = 0) -> str | None:
        """Acquire the filesystem gate from a running worker and finish admission."""
        try:
            return self.begin_request(rec, body_len=body_len)
        finally:
            self._admission_slot.release()

    def record_bytes_in(self, rec: JobTokenRecord, body_len: int) -> str | None:
        """Commit an upload charge before it can appear in another snapshot."""
        inbound = max(0, int(body_len))
        if inbound == 0:
            return None
        with self._checkpoint_gate, self._lock:
            if self._uncertain_snapshot.is_set():
                return "persist_failed"
            live = self._by_hash.get(rec.token_hash)
            if live is None or live.expires_at <= time.time() or live.invalidated.is_set():
                return "expired"
            if live.bytes_in + live.bytes_out + inbound > self._settings.max_bytes_per_job:
                return "byte_limit"
            live.bytes_in += inbound
            if self._commit_checkpoint_locked():
                return None
            live.bytes_in -= inbound
            return "persist_failed"

    def consume_bytes_out(self, rec: JobTokenRecord, n: int) -> int:
        """Atomically account for up to ``n`` outbound bytes.

        Returns how many bytes were accepted (0..n). Concurrent callers for the
        same job cannot jointly exceed ``max_bytes_per_job``.

        This updates memory only. Callers that forward the bytes journal them
        with ``stage_out`` so a slow volume is not rewritten under this lock.
        """
        want = max(0, int(n))
        if want == 0:
            return 0
        with self._lock:
            live = self._by_hash.get(rec.token_hash)
            if live is None:
                return 0
            used = live.bytes_in + live.bytes_out
            remaining = max(0, int(self._settings.max_bytes_per_job) - used)
            take = min(want, remaining)
            live.bytes_out += take
            return take

    def refund_bytes_out(self, rec: JobTokenRecord, n: int) -> int:
        """Give back up to ``n`` previously consumed outbound bytes (AR51-051)."""
        give = max(0, int(n))
        if give == 0:
            return 0
        with self._lock:
            live = self._by_hash.get(rec.token_hash)
            if live is None:
                return 0
            take = min(give, max(0, int(live.bytes_out)))
            live.bytes_out -= take
            return take

    def try_consume_bytes_out(self, rec: JobTokenRecord, n: int) -> bool:
        """Consume exactly ``n`` outbound bytes, or leave the counter unchanged."""
        want = max(0, int(n))
        if want == 0:
            return True
        with self._lock:
            live = self._by_hash.get(rec.token_hash)
            if live is None:
                return False
            used = live.bytes_in + live.bytes_out
            remaining = max(0, int(self._settings.max_bytes_per_job) - used)
            if want > remaining:
                return False
            live.bytes_out += want
            return True

    def refund_and_try_consume_out(self, rec: JobTokenRecord, refund_n: int, want_n: int) -> bool:
        """Atomically refund then take ``want_n`` outbound bytes (AR51-051 / security).

        Returns True only when the full ``want_n`` was charged after the refund.
        On failure the outbound counter is left unchanged (refund is rolled back).
        """
        give = max(0, int(refund_n))
        want = max(0, int(want_n))
        with self._lock:
            live = self._by_hash.get(rec.token_hash)
            if live is None:
                return False
            before = int(live.bytes_out)
            if give:
                live.bytes_out = max(0, before - min(give, max(0, before)))
            if want == 0:
                return True
            used = live.bytes_in + live.bytes_out
            remaining = max(0, int(self._settings.max_bytes_per_job) - used)
            if want > remaining:
                live.bytes_out = before
                return False
            live.bytes_out += want
            return True

    def open_attempt(self, rec: JobTokenRecord) -> int:
        """Reserve an attempt id before the upstream result is known (AR51-046)."""
        with self._lock:
            live = self._by_hash.get(rec.token_hash)
            if live is None:
                return 0
            live.attempt_seq += 1
            live.failure_at_start[live.attempt_seq] = (
                live.result_attempt if live.last_result in _PROVIDER_RESULTS else None
            )
            if len(live.failure_at_start) > _MAX_ATTEMPT_RESULTS:
                del live.failure_at_start[next(iter(live.failure_at_start))]
            return live.attempt_seq

    def note_result(self, rec: JobTokenRecord, result: str, *, attempt: int | None = None) -> bool:
        """Record an outcome and report whether any required checkpoint succeeded."""
        return not self.record_result(rec, result, attempt=attempt) or self.checkpoint()

    def record_result(
        self, rec: JobTokenRecord, result: str, *, attempt: int | None = None, stop_quota_retries: bool = False
    ) -> bool:
        """Remember an outcome in memory and return whether to checkpoint it.

        Keep the aggregate for clients that lack a terminal diagnostic.
        Preserve competing failures for the launcher to match to Codex's
        terminating event. An accepted retry success clears earlier failures.
        """
        label = (result or "").strip()
        if not label:
            return False
        with self._lock:
            live = self._by_hash.get(rec.token_hash)
            if live is None:
                return False
            if stop_quota_retries and label == "upstream_quota" and not live.quota_stop_request_id:
                live.quota_stop_request_id = f"opr-quota-{secrets.token_hex(12)}"
            if attempt is None:
                live.attempt_seq += 1
                attempt = live.attempt_seq
                previous_failure = live.result_attempt
            else:
                previous_failure = live.failure_at_start.get(attempt)
            after = live.result_attempt is not None and previous_failure == live.result_attempt
            local_result = live.last_result in LOCAL_FAILURE_RESULTS
            if live.result_attempt is not None and attempt < live.result_attempt:
                if attempt in live.published:
                    return live.recent_failures.get(str(attempt)) == label
                # Keep an older terminal failure available by request ID even
                # when it cannot replace the newer aggregate.
                if local_result or label not in _PROVIDER_RESULTS | LOCAL_FAILURE_RESULTS:
                    self._remember_published(live, attempt, label)
                    return label in _ATTEMPT_RESULTS
            if local_result and label in {"ok", "cancelled"}:
                return False
            if not after and (
                (live.last_result in _TERMINAL_REJECTIONS and label == "upstream_rate_limit")
                or (live.last_result in _ACTIONABLE_RESULTS and label in _OUTAGE_RESULTS)
            ):
                self._remember_published(live, attempt, label)
                return True
            if label in _OUTAGE_RESULTS:
                live.outage_attempt = attempt
                live.last_result = label
                live.result_attempt = attempt
                self._remember_published(live, attempt, label)
                return True
            if label in LOCAL_FAILURE_RESULTS:
                live.outage_attempt = None
                live.last_result = label
                live.result_attempt = attempt
                self._remember_published(live, attempt, label)
                return True
            concurrent_outage = live.outage_attempt is not None and not after
            concurrent_rejection = live.last_result in _ACTIONABLE_RESULTS and not after
            if (concurrent_outage and label in {"ok", "cancelled"}) or (
                concurrent_rejection and label in {"ok", "cancelled"}
            ):
                self._remember_published(live, attempt, label)
                return False
            if label == "cancelled" and live.last_result in _PROVIDER_RESULTS:
                self._remember_published(live, attempt, label)
                return False
            if label in _ACTIONABLE_RESULTS or (after and label == "ok"):
                live.outage_attempt = None
            if label == "ok":
                live.recent_failures.clear()
            live.last_result = label
            live.result_attempt = attempt
            self._remember_published(live, attempt, label)
            return True

    def register_request_id(self, rec: JobTokenRecord, attempt: int, preferred: str = "") -> str:
        request_id = preferred if valid_proxy_request_id(preferred) else f"opr-{secrets.token_hex(12)}"
        with self._lock:
            key = str(attempt)
            rec.request_ids.pop(key, None)
            rec.request_ids[key] = request_id
            if len(rec.request_ids) > _MAX_ATTEMPT_RESULTS:
                del rec.request_ids[next(iter(rec.request_ids))]
        return request_id

    def job_results(self, rec: JobTokenRecord) -> tuple[str, dict[str, str], dict[str, str]]:
        with self._lock:
            failures = dict(rec.recent_failures)
            return rec.last_result, failures, load_attempt_request_ids(rec.request_ids, failures)

    def confirm_quota_stop(self, rec: JobTokenRecord) -> None:
        """Enable the live retry stop after its correlation ID has committed."""
        with self._lock:
            rec.quota_retry_stopped = bool(rec.quota_stop_request_id)

    def quota_stop_id(self, rec: JobTokenRecord) -> str | None:
        with self._lock:
            if not rec.quota_retry_stopped:
                return None
            if rec.quota_stop_request_id:
                return rec.quota_stop_request_id
            # Older snapshots have the stop flag and only the provider's ID.
            outcomes, ids = rec.recent_failures, load_attempt_request_ids(rec.request_ids, rec.recent_failures)
            for attempt, request_id in reversed(ids.items()):
                if outcomes[attempt] == "upstream_quota" and list(ids.values()).count(request_id) == 1:
                    return request_id
            return ""

    @staticmethod
    def _remember_published(live: JobTokenRecord, attempt: int, label: str) -> None:
        """Keep a bounded map of the first label each attempt published."""
        live.published[attempt] = label
        if label in _ATTEMPT_RESULTS:
            key = str(attempt)
            live.recent_failures.pop(key, None)
            live.recent_failures[key] = label
            if len(live.recent_failures) > _MAX_ATTEMPT_RESULTS:
                del live.recent_failures[next(iter(live.recent_failures))]
        else:
            live.recent_failures.pop(str(attempt), None)
        overflow = len(live.published) - _MAX_ATTEMPT_RESULTS
        if overflow <= 0:
            return
        for old in sorted(live.published)[:overflow]:
            del live.published[old]

    def end_request(self, rec: JobTokenRecord, *, refund_request: bool = False) -> None:
        """Release one concurrent slot; optionally refund request count (upload abort).

        Safe to call when the record was already dropped (expiry): no-op.
        Double-release floors ``active_streams`` at 0.
        """
        with self._lock:
            live = self._by_hash.get(rec.token_hash)
            if live is None:
                return
            live.active_streams = max(0, live.active_streams - 1)
            if refund_request:
                live.req_count = max(0, live.req_count - 1)
                self._persist_locked()

    def active_stream_count(self, rec: JobTokenRecord) -> int:
        with self._lock:
            live = self._by_hash.get(rec.token_hash)
            if live is None:
                return 0
            return int(live.active_streams)

    def bytes_used(self, rec: JobTokenRecord) -> int:
        with self._lock:
            live = self._by_hash.get(rec.token_hash)
            if live is None:
                return 0
            return int(live.bytes_in + live.bytes_out)

    def active_job_count(self) -> int:
        now = time.time()
        with self._lock:
            return sum(rec.expires_at > now for rec in self._by_hash.values())
