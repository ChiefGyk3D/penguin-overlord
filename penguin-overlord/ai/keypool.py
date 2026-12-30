# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Remote API key pool with Pacific-midnight SQLite quota persistence.

Keys are stored wrapped in `Secret`, identified everywhere outside the HTTP
request header by their deterministic 8-hex-char SHA-256 prefix (`key_id`),
and automatically registered with the logging redaction filter at init.

Usage counters, error counts, exponential 429 cooldowns, and same-day auth
disables persist in SQLite table `ai_key_usage (key_id, day, requests,
errors, cooldown_until, disabled)` keyed by America/Los_Angeles calendar date
so restarts do not reset daily quota and keys roll over at Pacific midnight.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence, Set as AbstractSet
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
import hashlib
import logging
import math
import time
from typing import Optional
from zoneinfo import ZoneInfo

from ai import config as ai_config
from utils import metrics
from utils.config import AiConfig, Secret
from utils.logging_setup import register_redacted_secret
from utils.placeholders import is_placeholder

logger = logging.getLogger(__name__)

PACIFIC_TZ = ZoneInfo('America/Los_Angeles')
DEFAULT_DAILY_QUOTA = 200
BASE_COOLDOWN_SECONDS = 60
MAX_COOLDOWN_SECONDS = 3600
_KEY_ID_SALT = b'penguin-overlord-key-id-v1'
_KEY_ID_ITERATIONS = 100_000


def compute_key_id(raw_key: str) -> str:
    """Deterministic 8-hex-char identifier derived via PBKDF2-HMAC-SHA256."""
    digest = hashlib.pbkdf2_hmac(
        'sha256',
        raw_key.encode('utf-8'),
        _KEY_ID_SALT,
        _KEY_ID_ITERATIONS,
    )
    return digest.hex()[:8]


def parse_retry_after(value, now: datetime) -> Optional[float]:
    """Parse an HTTP Retry-After value (seconds or HTTP-date) to seconds >= 0."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        secs = float(value)
        return secs if math.isfinite(secs) and secs >= 0.0 else None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            secs = float(text)
            return secs if math.isfinite(secs) and secs >= 0.0 else None
        except ValueError:
            pass
        try:
            dt = parsedate_to_datetime(text)
        except (TypeError, ValueError):
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        delta = (dt.astimezone(timezone.utc) - now.astimezone(timezone.utc)).total_seconds()
        return max(0.0, delta)
    return None


@dataclass(frozen=True)
class KeyLease:
    """A leased key from the pool. Never exposes the raw key in repr/str."""

    key_id: str
    _secret: Secret = field(repr=False)
    day: str = ''
    lease_id: int = 0

    def reveal(self) -> str:
        return self._secret.reveal()

    def __repr__(self) -> str:
        return f'KeyLease(key_id={self.key_id!r}, day={self.day!r})'

    __str__ = __repr__


@dataclass(frozen=True)
class _PoolEntry:
    key_id: str
    secret: Secret = field(repr=False)

    def __repr__(self) -> str:
        return f'_PoolEntry(key_id={self.key_id!r})'

    __str__ = __repr__


def _parse_iso_utc(text: Optional[str]) -> Optional[datetime]:
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


class KeyPool:
    """Round-robin API key pool with daily quota and cooldown tracking."""

    def __init__(
        self,
        keys: Sequence[str | Secret] = (),
        *,
        db=None,
        daily_quota: int = DEFAULT_DAILY_QUOTA,
        clock: Optional[Callable[[], datetime]] = None,
    ):
        if daily_quota < 1:
            raise ValueError('daily_quota must be >= 1')
        self._daily_quota = int(daily_quota)
        self._db = db
        self._clock = clock
        self._mem_lock = asyncio.Lock()
        self._memory: dict[tuple[str, str], dict] = {}
        self._rr_index = 0
        self._rate_limit_streaks: dict[tuple[str, str], int] = {}
        self._auth_logged_days: set[tuple[str, str]] = set()
        self._next_lease_id = 0
        self._active_leases: dict[int, tuple[str, str]] = {}
        self._streak_table_ready_dbs: set[int] = set()
        self._last_day: Optional[str] = None

        entries: list[_PoolEntry] = []
        seen_raw: set[str] = set()
        seen_ids: set[str] = set()
        for item in keys:
            raw = item.reveal() if isinstance(item, Secret) else str(item)
            raw = raw.strip()
            if not raw or is_placeholder(raw) or raw in seen_raw:
                continue
            seen_raw.add(raw)
            key_id = compute_key_id(raw)
            if key_id in seen_ids:
                logger.warning('Skipping duplicate key_id %s in key pool', key_id)
                continue
            seen_ids.add(key_id)
            register_redacted_secret(raw, f'[API_KEY:{key_id}]')
            entries.append(_PoolEntry(key_id=key_id, secret=Secret(raw)))

        self._keys: tuple[_PoolEntry, ...] = tuple(entries)
        self._keys_by_id: dict[str, _PoolEntry] = {e.key_id: e for e in self._keys}

    @classmethod
    def from_config(
        cls,
        ai_settings: Optional[AiConfig] = None,
        *,
        db=None,
        clock: Optional[Callable[[], datetime]] = None,
    ) -> KeyPool:
        """Build a KeyPool from AiConfig (or lenient env read when None)."""
        keys = ai_config.gemini_api_keys(ai_settings)
        quota = ai_config.gemini_key_daily_quota(ai_settings)
        return cls(keys, db=db, daily_quota=quota, clock=clock)

    def attach_database(self, db) -> None:
        """Attach a ModerationDatabase so usage persists across restarts."""
        self._db = db

    @property
    def has_database(self) -> bool:
        return self._db is not None

    @property
    def daily_quota(self) -> int:
        return self._daily_quota

    @property
    def has_keys(self) -> bool:
        return bool(self._keys)

    @property
    def key_ids(self) -> tuple[str, ...]:
        return tuple(e.key_id for e in self._keys)

    def __len__(self) -> int:
        return len(self._keys)

    def __repr__(self) -> str:
        return f'KeyPool(keys={len(self._keys)}, daily_quota={self._daily_quota})'

    __str__ = __repr__

    # -- time & day helpers -------------------------------------------------

    def _now_utc(self) -> datetime:
        now = self._clock() if self._clock is not None else datetime.now(timezone.utc)
        if now.tzinfo is None:
            return now.replace(tzinfo=timezone.utc)
        return now.astimezone(timezone.utc)

    def _pacific_day(self, now: datetime) -> str:
        return now.astimezone(PACIFIC_TZ).strftime('%Y-%m-%d')

    def _prune_old_days_unlocked(self, current_day: str, db) -> None:
        if self._last_day == current_day:
            return
        self._last_day = current_day
        self._rate_limit_streaks = {
            k: v for k, v in self._rate_limit_streaks.items() if k[1] == current_day
        }
        self._auth_logged_days = {
            k for k in self._auth_logged_days if k[1] == current_day
        }
        # Note: _active_leases is NOT pruned on day rollover; each lease stays
        # bound to its acquisition day until its own release() or record_*().
        if db is None:
            active_days = {day for _, day in self._active_leases.values()}
            now = self._now_utc()
            prev_day = self._pacific_day(now - timedelta(days=1))
            self._memory = {
                k: v for k, v in self._memory.items()
                if k[1] in (current_day, prev_day) or k[1] in active_days
            }

    # -- storage helpers ----------------------------------------------------

    def _snapshot_db_and_lock(self):
        db = self._db
        lock = db.lock if db is not None else self._mem_lock
        return db, lock

    async def _ensure_db_connected_unlocked(self, db) -> None:
        if db is None:
            return
        if db.conn is None:
            await db.connect()
        conn_id = id(db.conn)
        if conn_id not in self._streak_table_ready_dbs:
            await db.conn.execute(
                """CREATE TABLE IF NOT EXISTS ai_key_rate_limits (
                       key_id TEXT PRIMARY KEY,
                       day TEXT NOT NULL,
                       streak INTEGER NOT NULL DEFAULT 0
                   )"""
            )
            await db.conn.commit()
            self._streak_table_ready_dbs.add(conn_id)

    async def _get_streak_unlocked(self, db, key_id: str, day: str) -> int:
        if db is not None:
            cursor = await db.conn.execute(
                'SELECT day, streak FROM ai_key_rate_limits WHERE key_id = ?',
                (key_id,),
            )
            row = await cursor.fetchone()
            if row is not None and row['day'] == day:
                return int(row['streak'])
            return 0
        return self._rate_limit_streaks.get((key_id, day), 0)

    async def _set_streak_unlocked(self, db, key_id: str, day: str, streak: int) -> None:
        if db is not None:
            if streak <= 0:
                await db.conn.execute(
                    'DELETE FROM ai_key_rate_limits WHERE key_id = ?',
                    (key_id,),
                )
            else:
                await db.conn.execute(
                    """INSERT INTO ai_key_rate_limits (key_id, day, streak)
                       VALUES (?, ?, ?)
                       ON CONFLICT(key_id) DO UPDATE SET
                           day = excluded.day,
                           streak = excluded.streak""",
                    (key_id, day, streak),
                )
            await db.conn.commit()
            return
        if streak <= 0:
            self._rate_limit_streaks.pop((key_id, day), None)
        else:
            self._rate_limit_streaks[(key_id, day)] = streak

    async def _fetch_day_rows_unlocked(self, db, day: str) -> dict[str, dict]:
        if db is not None:
            cursor = await db.conn.execute(
                'SELECT key_id, day, requests, errors, cooldown_until, disabled '
                'FROM ai_key_usage WHERE day = ?',
                (day,),
            )
            return {row['key_id']: dict(row) for row in await cursor.fetchall()}
        return {
            key_id: dict(row)
            for (key_id, row_day), row in self._memory.items()
            if row_day == day
        }

    async def _fetch_active_cooldowns_unlocked(self, db, now: datetime) -> dict[str, datetime]:
        """Return still-active cooldown deadlines across recent Pacific days."""
        prev_day = self._pacific_day(now - timedelta(days=1))
        active: dict[str, datetime] = {}
        if db is not None:
            cursor = await db.conn.execute(
                'SELECT key_id, cooldown_until FROM ai_key_usage '
                'WHERE cooldown_until IS NOT NULL AND day >= ?',
                (prev_day,),
            )
            candidates = [(row['key_id'], row['cooldown_until']) for row in await cursor.fetchall()]
        else:
            candidates = [
                (key_id, row.get('cooldown_until'))
                for (key_id, row_day), row in self._memory.items()
                if row_day >= prev_day and row.get('cooldown_until')
            ]
        for key_id, raw_dt in candidates:
            dt = _parse_iso_utc(raw_dt)
            if dt is not None and dt > now:
                existing = active.get(key_id)
                if existing is None or dt > existing:
                    active[key_id] = dt
        return active

    async def _fetch_one_unlocked(self, db, key_id: str, day: str) -> dict:
        if db is not None:
            cursor = await db.conn.execute(
                'SELECT key_id, day, requests, errors, cooldown_until, disabled '
                'FROM ai_key_usage WHERE key_id = ? AND day = ?',
                (key_id, day),
            )
            row = await cursor.fetchone()
            if row is not None:
                return dict(row)
            return {
                'key_id': key_id,
                'day': day,
                'requests': 0,
                'errors': 0,
                'cooldown_until': None,
                'disabled': 0,
            }
        existing = self._memory.get((key_id, day))
        if existing is not None:
            return dict(existing)
        return {
            'key_id': key_id,
            'day': day,
            'requests': 0,
            'errors': 0,
            'cooldown_until': None,
            'disabled': 0,
        }

    async def _upsert_unlocked(
        self,
        db,
        key_id: str,
        day: str,
        *,
        delta_requests: int = 0,
        add_errors: int = 0,
        cooldown_until: Optional[str] = None,
        disable: bool = False,
    ) -> dict:
        initial_requests = max(0, delta_requests)
        if db is not None:
            await db.conn.execute(
                """INSERT INTO ai_key_usage (key_id, day, requests, errors, cooldown_until, disabled)
                   VALUES (?, ?, ?, ?, ?, ?)
                   ON CONFLICT(key_id, day) DO UPDATE SET
                       requests = MAX(0, requests + ?),
                       errors = errors + excluded.errors,
                       cooldown_until = CASE
                           WHEN excluded.cooldown_until IS NOT NULL THEN excluded.cooldown_until
                           ELSE cooldown_until
                       END,
                       disabled = CASE
                           WHEN excluded.disabled = 1 THEN 1
                           ELSE disabled
                       END""",
                (
                    key_id,
                    day,
                    initial_requests,
                    add_errors,
                    cooldown_until,
                    1 if disable else 0,
                    delta_requests,
                ),
            )
            await db.conn.commit()
            return await self._fetch_one_unlocked(db, key_id, day)

        row = self._memory.setdefault(
            (key_id, day),
            {
                'key_id': key_id,
                'day': day,
                'requests': 0,
                'errors': 0,
                'cooldown_until': None,
                'disabled': 0,
            },
        )
        row['requests'] = max(0, row['requests'] + delta_requests)
        row['errors'] += add_errors
        if cooldown_until is not None:
            row['cooldown_until'] = cooldown_until
        if disable:
            row['disabled'] = 1
        return dict(row)

    def _used_count(self, row: Optional[dict]) -> int:
        if row is None:
            return 0
        return int(row.get('requests', 0)) + int(row.get('errors', 0))

    def _remaining_for(self, row: Optional[dict]) -> int:
        if row is not None and row.get('disabled'):
            return 0
        return max(0, self._daily_quota - self._used_count(row))

    def _is_usable(
        self,
        row: Optional[dict],
        now: datetime,
        active_cooldown: Optional[datetime] = None,
    ) -> bool:
        if row is not None and row.get('disabled'):
            return False
        if self._used_count(row) >= self._daily_quota:
            return False
        cooldown_dt = active_cooldown
        if row is not None:
            row_dt = _parse_iso_utc(row.get('cooldown_until'))
            if row_dt is not None and (cooldown_dt is None or row_dt > cooldown_dt):
                cooldown_dt = row_dt
        if cooldown_dt is not None and cooldown_dt > now:
            return False
        return True

    def _consume_lease_unlocked(
        self,
        key_id: str,
        fallback_day: str,
        lease: Optional[KeyLease],
    ) -> tuple[bool, str]:
        if lease is not None:
            info = self._active_leases.pop(lease.lease_id, None)
            if info is not None and info[0] == key_id:
                return True, info[1]
            return False, lease.day or fallback_day
        for lid, (l_kid, l_day) in list(self._active_leases.items()):
            if l_kid == key_id and l_day == fallback_day:
                del self._active_leases[lid]
                return True, l_day
        return False, fallback_day

    def _update_quota_metric(self, key_id: str, row: Optional[dict]) -> None:
        metrics.GEMINI_QUOTA_REMAINING.labels(key_id=key_id).set(self._remaining_for(row))

    # -- public operations --------------------------------------------------

    async def acquire(
        self,
        *,
        exclude: Optional[AbstractSet[str]] = None,
        timeout: Optional[float] = None,
    ) -> Optional[KeyLease]:
        """Acquire the next usable key via round-robin, persisting the attempt first.

        Persisting the attempt in SQLite before returning ensures a crash or
        restart mid-request cannot cause daily quota overshoot. When *timeout*
        is supplied, lock acquisition and read-only lookups are bounded by that
        deadline and raise asyncio.TimeoutError without persisting a reservation
        if the deadline expires before reservation commit.
        """
        if not self._keys:
            return None
        deadline = (time.monotonic() + max(0.0, float(timeout))) if timeout is not None else None
        db, lock = self._snapshot_db_and_lock()

        if deadline is not None:
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise asyncio.TimeoutError
            await asyncio.wait_for(lock.acquire(), timeout=rem)
        else:
            await lock.acquire()

        try:
            if deadline is not None:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    raise asyncio.TimeoutError
                await asyncio.wait_for(self._ensure_db_connected_unlocked(db), timeout=rem)
            else:
                await self._ensure_db_connected_unlocked(db)

            now = self._now_utc()
            day = self._pacific_day(now)
            self._prune_old_days_unlocked(day, db)

            if deadline is not None:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    raise asyncio.TimeoutError
                rows = await asyncio.wait_for(self._fetch_day_rows_unlocked(db, day), timeout=rem)
                rem = deadline - time.monotonic()
                if rem <= 0:
                    raise asyncio.TimeoutError
                active_cooldowns = await asyncio.wait_for(
                    self._fetch_active_cooldowns_unlocked(db, now),
                    timeout=rem,
                )
            else:
                rows = await self._fetch_day_rows_unlocked(db, day)
                active_cooldowns = await self._fetch_active_cooldowns_unlocked(db, now)

            for entry in self._keys:
                self._update_quota_metric(entry.key_id, rows.get(entry.key_id))

            n = len(self._keys)
            for offset in range(n):
                idx = (self._rr_index + offset) % n
                entry = self._keys[idx]
                if exclude and entry.key_id in exclude:
                    continue
                if self._is_usable(
                    rows.get(entry.key_id),
                    now,
                    active_cooldown=active_cooldowns.get(entry.key_id),
                ):
                    if deadline is not None and time.monotonic() >= deadline:
                        raise asyncio.TimeoutError
                    self._rr_index = (idx + 1) % n
                    updated = await self._upsert_unlocked(db, entry.key_id, day, delta_requests=1)
                    self._next_lease_id += 1
                    lease_id = self._next_lease_id
                    self._active_leases[lease_id] = (entry.key_id, day)
                    self._update_quota_metric(entry.key_id, updated)
                    return KeyLease(
                        key_id=entry.key_id,
                        _secret=entry.secret,
                        day=day,
                        lease_id=lease_id,
                    )
            return None
        finally:
            lock.release()

    async def release(self, key_or_lease: str | KeyLease) -> bool:
        """Release an unused lease that was never sent, refunding its acquisition day.

        When given a KeyLease, release is strictly bound to its lease_id and
        acquisition day so an expired or pre-midnight lease can never release
        a newer lease's quota slot.
        """
        db, lock = self._snapshot_db_and_lock()
        async with lock:
            await self._ensure_db_connected_unlocked(db)
            now = self._now_utc()
            today = self._pacific_day(now)
            self._prune_old_days_unlocked(today, db)

            if isinstance(key_or_lease, KeyLease):
                info = self._active_leases.pop(key_or_lease.lease_id, None)
                if info is None or info[0] != key_or_lease.key_id:
                    return False
                key_id, target_day = info
            else:
                key_id = key_or_lease
                if key_id not in self._keys_by_id:
                    return False
                consumed, target_day = self._consume_lease_unlocked(key_id, today, None)
                if not consumed:
                    return False

            row = await self._upsert_unlocked(db, key_id, target_day, delta_requests=-1)
            if target_day == today:
                self._update_quota_metric(key_id, row)
            return True

    async def record_success(self, key_id: str, *, lease: Optional[KeyLease] = None) -> None:
        """Record a successful request, reset 429 streak, and update metrics."""
        if key_id not in self._keys_by_id:
            logger.warning('Ignoring record_success for unknown key_id %s', key_id)
            return
        db, lock = self._snapshot_db_and_lock()
        async with lock:
            await self._ensure_db_connected_unlocked(db)
            now = self._now_utc()
            today = self._pacific_day(now)
            self._prune_old_days_unlocked(today, db)
            consumed, target_day = self._consume_lease_unlocked(key_id, today, lease)
            self._rate_limit_streaks.pop((key_id, today), None)
            self._rate_limit_streaks.pop((key_id, target_day), None)
            await self._set_streak_unlocked(db, key_id, today, 0)
            if consumed:
                row = await self._fetch_one_unlocked(db, key_id, target_day)
            else:
                row = await self._upsert_unlocked(db, key_id, target_day, delta_requests=1)
            metrics.GEMINI_REQUESTS.labels(key_id=key_id, outcome='ok').inc()
            if target_day == today:
                self._update_quota_metric(key_id, row)

    async def record_rate_limit(
        self,
        key_id: str,
        retry_after=None,
        *,
        lease: Optional[KeyLease] = None,
    ) -> float:
        """Record HTTP 429, apply exponential cooldown (60s..3600s), and update metrics."""
        if key_id not in self._keys_by_id:
            logger.warning('Ignoring record_rate_limit for unknown key_id %s', key_id)
            return 0.0
        db, lock = self._snapshot_db_and_lock()
        async with lock:
            await self._ensure_db_connected_unlocked(db)
            now = self._now_utc()
            today = self._pacific_day(now)
            self._prune_old_days_unlocked(today, db)
            consumed, target_day = self._consume_lease_unlocked(key_id, today, lease)

            prior_streak = await self._get_streak_unlocked(db, key_id, target_day)
            streak = prior_streak + 1
            await self._set_streak_unlocked(db, key_id, target_day, streak)
            exponent = min(streak - 1, 10)
            backoff = min(MAX_COOLDOWN_SECONDS, BASE_COOLDOWN_SECONDS * (2 ** exponent))

            delay = float(backoff)
            parsed_retry = parse_retry_after(retry_after, now)
            if parsed_retry is not None:
                bounded_retry = min(float(MAX_COOLDOWN_SECONDS), max(0.0, parsed_retry))
                delay = max(delay, bounded_retry)
            delay = min(float(MAX_COOLDOWN_SECONDS), delay)

            target_dt = now + timedelta(seconds=delay)
            active_cooldowns = await self._fetch_active_cooldowns_unlocked(db, now)
            existing_dt = active_cooldowns.get(key_id)
            if existing_dt is not None and existing_dt > target_dt:
                target_dt = existing_dt
                delay = max(0.0, (target_dt - now).total_seconds())

            row = await self._upsert_unlocked(
                db,
                key_id,
                target_day,
                delta_requests=-1 if consumed else 0,
                add_errors=1,
                cooldown_until=target_dt.isoformat(),
            )
            metrics.GEMINI_REQUESTS.labels(key_id=key_id, outcome='rate_limited').inc()
            if target_day == today:
                self._update_quota_metric(key_id, row)
            logger.warning(
                'Pool slot %s rate-limited; cooling down for %ds (streak=%d)',
                key_id,
                int(math.ceil(delay)),
                streak,
            )
            return delay

    async def record_auth_error(self, key_id: str, *, lease: Optional[KeyLease] = None) -> None:
        """Record HTTP 400/401/403 auth error, disable key for its acquisition day, log ONE ERROR."""
        if key_id not in self._keys_by_id:
            logger.warning('Ignoring record_auth_error for unknown key_id %s', key_id)
            return
        db, lock = self._snapshot_db_and_lock()
        async with lock:
            await self._ensure_db_connected_unlocked(db)
            now = self._now_utc()
            today = self._pacific_day(now)
            self._prune_old_days_unlocked(today, db)
            consumed, target_day = self._consume_lease_unlocked(key_id, today, lease)

            existing = await self._fetch_one_unlocked(db, key_id, target_day)
            was_disabled = bool(existing.get('disabled'))
            row = await self._upsert_unlocked(
                db,
                key_id,
                target_day,
                delta_requests=-1 if consumed else 0,
                add_errors=1,
                disable=True,
            )
            metrics.GEMINI_REQUESTS.labels(key_id=key_id, outcome='auth').inc()
            if target_day == today:
                self._update_quota_metric(key_id, row)

            log_key = (key_id, target_day)
            if not was_disabled and log_key not in self._auth_logged_days:
                self._auth_logged_days.add(log_key)
                logger.error(
                    'Pool slot %s rejected by provider (auth error); '
                    'disabled for Pacific day %s',
                    key_id,
                    target_day,
                )

    async def record_transient_error(
        self,
        key_id: str,
        *,
        lease: Optional[KeyLease] = None,
    ) -> None:
        """Record HTTP 5xx, timeout, or network error without disabling the key."""
        if key_id not in self._keys_by_id:
            logger.warning('Ignoring record_transient_error for unknown key_id %s', key_id)
            return
        db, lock = self._snapshot_db_and_lock()
        async with lock:
            await self._ensure_db_connected_unlocked(db)
            now = self._now_utc()
            today = self._pacific_day(now)
            self._prune_old_days_unlocked(today, db)
            consumed, target_day = self._consume_lease_unlocked(key_id, today, lease)
            row = await self._upsert_unlocked(
                db,
                key_id,
                target_day,
                delta_requests=-1 if consumed else 0,
                add_errors=1,
            )
            metrics.GEMINI_REQUESTS.labels(key_id=key_id, outcome='error').inc()
            if target_day == today:
                self._update_quota_metric(key_id, row)

    async def status_summary(self) -> list[dict]:
        """Return safe per-key status dicts (key_id only, never raw keys)."""
        db, lock = self._snapshot_db_and_lock()
        async with lock:
            await self._ensure_db_connected_unlocked(db)
            now = self._now_utc()
            day = self._pacific_day(now)
            self._prune_old_days_unlocked(day, db)
            rows = await self._fetch_day_rows_unlocked(db, day)
            active_cooldowns = await self._fetch_active_cooldowns_unlocked(db, now)

            summary: list[dict] = []
            for entry in self._keys:
                row = rows.get(entry.key_id)
                requests = int(row['requests']) if row else 0
                errors = int(row['errors']) if row else 0
                disabled = bool(row['disabled']) if row else False
                cooldown_dt = active_cooldowns.get(entry.key_id)
                if cooldown_dt is not None and cooldown_dt > now:
                    active_cooldown = cooldown_dt.isoformat()
                    cooldown_seconds = int(math.ceil((cooldown_dt - now).total_seconds()))
                else:
                    active_cooldown = None
                    cooldown_seconds = 0
                remaining = self._remaining_for(row)
                usable = self._is_usable(row, now, active_cooldown=cooldown_dt)
                self._update_quota_metric(entry.key_id, row)
                summary.append({
                    'key_id': entry.key_id,
                    'day': day,
                    'requests': requests,
                    'errors': errors,
                    'daily_quota': self._daily_quota,
                    'remaining': remaining,
                    'disabled': disabled,
                    'cooldown_until': active_cooldown,
                    'cooldown_seconds': cooldown_seconds,
                    'usable': usable,
                })
            return summary
