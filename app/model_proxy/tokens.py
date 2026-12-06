"""Per-job token issuance, hashing, and first-use TTL (no revocation)."""

from __future__ import annotations

import hashlib
import logging
import secrets
import threading
import time
from dataclasses import dataclass, field

from app.model_proxy.settings import ProxySettings

logger = logging.getLogger(__name__)

TOKEN_PREFIX = "opr_job_"
_JOB_ID_RE_MIN = 1
_JOB_ID_RE_MAX = 128
# Provider outcomes a local byte cap must not hide, in either order.
_PROVIDER_DIAGNOSTICS = frozenset(
    {
        "upstream_5xx",
        "upstream_auth",
        "upstream_quota",
        "upstream_rate_limit",
        "upstream_timeout",
        "upstream_connect_timeout",
        "upstream_read_timeout",
        "upstream_write_timeout",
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


class TokenStore:
    """In-memory hashed job tokens (process-local; lost on restart -> 401)."""

    def __init__(self, settings: ProxySettings) -> None:
        self._settings = settings
        self._lock = threading.RLock()
        self._by_hash: dict[str, JobTokenRecord] = {}
        self._by_job: dict[str, str] = {}  # job_id -> token_hash

    def _drop_record(self, rec: JobTokenRecord) -> None:
        """Remove ``rec`` and signal waiters. Caller holds ``_lock``."""
        rec.invalidated.set()
        self._by_hash.pop(rec.token_hash, None)
        self._by_job.pop(rec.job_id, None)

    def _purge_expired(self, now: float) -> None:
        expired = [h for h, rec in self._by_hash.items() if rec.expires_at <= now]
        for h in expired:
            rec = self._by_hash.get(h)
            if rec is not None:
                self._drop_record(rec)

    def _mark_first_use_locked(self, rec: JobTokenRecord, now: float) -> None:
        """Fix first_used_at once and extend expiry. Caller holds ``_lock``."""
        if rec.first_used_at is not None:
            return
        rec.first_used_at = now
        # Post-first-use lifetime: max review timeout + grace (ARB34-017).
        rec.expires_at = now + float(self._settings.max_token_ttl_seconds)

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
        now = time.time()
        with self._lock:
            self._purge_expired(now)
            old_hash = self._by_job.get(jid)
            if old_hash:
                old = self._by_hash.get(old_hash)
                if old is not None:
                    self._drop_record(old)
            rec = JobTokenRecord(
                token_hash=token_hash,
                job_id=jid,
                owner_id=(owner_id or "").strip(),
                issued_at=now,
                expires_at=now + float(unused_ttl),
                first_used_at=None,
            )
            self._by_hash[token_hash] = rec
            self._by_job[jid] = token_hash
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
            self._purge_expired(now)
            rec = self._by_hash.get(h)
            if rec is None:
                return None
            if rec.expires_at <= now or rec.invalidated.is_set():
                self._drop_record(rec)
                return None
            # First authenticated use: atomically fix first_used_at and extend TTL.
            self._mark_first_use_locked(rec, now)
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
        with self._lock:
            live = self._by_hash.get(rec.token_hash)
            if live is None or live.expires_at <= time.time() or live.invalidated.is_set():
                return "expired"
            if live.req_count >= self._settings.max_requests_per_job:
                return "request_limit"
            if live.active_streams >= self._settings.max_concurrent_per_job:
                return "concurrency_limit"
            if inbound and live.bytes_in + live.bytes_out + inbound > self._settings.max_bytes_per_job:
                return "byte_limit"
            live.req_count += 1
            live.bytes_in += inbound
            live.active_streams += 1
            return None

    def record_bytes_in(self, rec: JobTokenRecord, body_len: int) -> str | None:
        """Account inbound bytes after the body was read under a held slot."""
        inbound = max(0, int(body_len))
        if inbound == 0:
            return None
        with self._lock:
            live = self._by_hash.get(rec.token_hash)
            if live is None or live.expires_at <= time.time() or live.invalidated.is_set():
                return "expired"
            if live.bytes_in + live.bytes_out + inbound > self._settings.max_bytes_per_job:
                return "byte_limit"
            live.bytes_in += inbound
            return None

    def consume_bytes_out(self, rec: JobTokenRecord, n: int) -> int:
        """Atomically account for up to ``n`` outbound bytes.

        Returns how many bytes were accepted (0..n). Concurrent callers for the
        same job cannot jointly exceed ``max_bytes_per_job``.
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

    def note_result(self, rec: JobTokenRecord, result: str) -> None:
        """Remember the latest terminal result for this job (AR51-046 / AR51-041).

        ``byte_limit`` sticks against ``ok`` and ``cancelled`` on the same
        attempt. It does not hide a provider diagnostic, and a later local cap
        does not erase one either (tokens.py sticky-limit finding).
        """
        label = (result or "").strip()
        if not label:
            return
        with self._lock:
            live = self._by_hash.get(rec.token_hash)
            if live is None:
                return
            if live.last_result == "byte_limit" and label in {"ok", "cancelled", "stream_disconnect"}:
                return
            if label == "byte_limit" and live.last_result in _PROVIDER_DIAGNOSTICS:
                return
            live.last_result = label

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
            self._purge_expired(now)
            return len(self._by_job)
