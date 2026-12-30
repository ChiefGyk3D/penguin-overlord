# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Tests for ai/keypool.py: round-robin rotation, deduplication, Pacific
midnight quota rollover, SQLite persistence, 429 exponential backoff,
auth disable, exhaustion, and secret safety."""

from datetime import datetime, timedelta, timezone
import logging

import pytest

from ai.keypool import (
    BASE_COOLDOWN_SECONDS,
    MAX_COOLDOWN_SECONDS,
    KeyPool,
    compute_key_id,
    parse_retry_after,
)
from utils import database, metrics
from utils.config import load_config
from utils.logging_setup import SecretRedactionFilter, clear_redacted_secrets

KEY_A = 'pool-secret-alpha-0001'
KEY_B = 'pool-secret-bravo-0002'
KEY_C = 'pool-secret-charlie-03'


@pytest.fixture(autouse=True)
def reset_redaction_registry():
    clear_redacted_secrets()
    yield
    clear_redacted_secrets()


@pytest.fixture
async def db(tmp_data_dir):
    database.reset_database()
    conn = await database.get_database()
    yield conn
    await conn.close()
    database.reset_database()


class MutableClock:
    def __init__(self, current: datetime):
        self.current = current

    def __call__(self) -> datetime:
        return self.current

    def advance(self, **kwargs) -> None:
        self.current += timedelta(**kwargs)


# -- initialization, deduplication, config fallback, secret safety ----------

def test_deduplication_preserves_order_and_strips_whitespace():
    pool = KeyPool([f'  {KEY_A}  ', '', 'your_api_key_here', KEY_B, KEY_A, KEY_C])
    assert len(pool) == 3
    assert pool.key_ids == (
        compute_key_id(KEY_A),
        compute_key_id(KEY_B),
        compute_key_id(KEY_C),
    )


def test_from_config_falls_back_to_single_key_and_appends_unique():
    cfg_single = load_config({
        'DISCORD_BOT_TOKEN': 'x',
        'GEMINI_API_KEY': KEY_A,
        'GEMINI_KEY_DAILY_QUOTA': '50',
    }).ai
    pool_single = KeyPool.from_config(cfg_single)
    assert pool_single.key_ids == (compute_key_id(KEY_A),)
    assert pool_single.daily_quota == 50

    cfg_both = load_config({
        'DISCORD_BOT_TOKEN': 'x',
        'GEMINI_API_KEYS': f'{KEY_A}, {KEY_B}, {KEY_A}',
        'GEMINI_API_KEY': KEY_C,
    }).ai
    pool_both = KeyPool.from_config(cfg_both)
    assert pool_both.key_ids == (
        compute_key_id(KEY_A),
        compute_key_id(KEY_B),
        compute_key_id(KEY_C),
    )

    cfg_dup_single = load_config({
        'DISCORD_BOT_TOKEN': 'x',
        'GEMINI_API_KEYS': f'{KEY_A}, {KEY_B}',
        'GEMINI_API_KEY': KEY_A,
    }).ai
    assert KeyPool.from_config(cfg_dup_single).key_ids == (
        compute_key_id(KEY_A),
        compute_key_id(KEY_B),
    )


def test_pool_and_lease_never_expose_raw_keys_and_register_redaction():
    pool = KeyPool([KEY_A, KEY_B])
    assert KEY_A not in repr(pool) and KEY_B not in repr(pool)
    assert KEY_A not in str(pool) and KEY_B not in str(pool)

    # Initializing the pool must automatically register keys for log redaction.
    redactor = SecretRedactionFilter()
    record = logging.LogRecord('test', logging.ERROR, __file__, 1, 'leaked %s', (KEY_A,), None)
    redactor.filter(record)
    assert KEY_A not in record.getMessage()
    assert f'[API_KEY:{compute_key_id(KEY_A)}]' in record.getMessage()


def test_invalid_daily_quota_raises():
    with pytest.raises(ValueError):
        KeyPool([KEY_A], daily_quota=0)


# -- round-robin selection & exhaustion -------------------------------------

async def test_round_robin_selection_and_safe_lease(db):
    clock = MutableClock(datetime(2026, 6, 15, 18, 0, tzinfo=timezone.utc))
    pool = KeyPool([KEY_A, KEY_B, KEY_C], db=db, daily_quota=10, clock=clock)

    leases = [await pool.acquire() for _ in range(5)]
    ids = [lease.key_id for lease in leases]
    expected_a, expected_b, expected_c = compute_key_id(KEY_A), compute_key_id(KEY_B), compute_key_id(KEY_C)
    assert ids == [expected_a, expected_b, expected_c, expected_a, expected_b]
    assert leases[0].reveal() == KEY_A
    assert KEY_A not in repr(leases[0]) and KEY_A not in str(leases[0])


async def test_empty_pool_and_exhausted_pool_return_none(db):
    empty = KeyPool([], db=db)
    assert await empty.acquire() is None

    clock = MutableClock(datetime(2026, 6, 15, 18, 0, tzinfo=timezone.utc))
    pool = KeyPool([KEY_A, KEY_B], db=db, daily_quota=1, clock=clock)

    first = await pool.acquire()
    await pool.record_success(first.key_id)
    second = await pool.acquire()
    assert second.key_id != first.key_id
    await pool.record_success(second.key_id)

    # Every key is now at daily quota: acquire() stops cleanly with None.
    assert await pool.acquire() is None


# -- Pacific midnight rollover & SQLite persistence across reload -----------

async def test_pacific_midnight_rollover_and_persistence_across_reload(db):
    # 2026-07-01 06:59:30 UTC is 2026-06-30 23:59:30 PDT (America/Los_Angeles, UTC-7).
    clock = MutableClock(datetime(2026, 7, 1, 6, 59, 30, tzinfo=timezone.utc))
    pool1 = KeyPool([KEY_A], db=db, daily_quota=2, clock=clock)

    lease = await pool1.acquire()
    await pool1.record_success(lease.key_id)
    await pool1.record_success(lease.key_id)
    assert await pool1.acquire() is None

    # Simulate a process restart with a brand new KeyPool on the same DB before Pacific midnight.
    pool2 = KeyPool([KEY_A], db=db, daily_quota=2, clock=clock)
    assert await pool2.acquire() is None
    summary_before = await pool2.status_summary()
    assert len(summary_before) == 1
    assert summary_before[0]['day'] == '2026-06-30'
    assert summary_before[0]['requests'] == 2
    assert summary_before[0]['remaining'] == 0
    assert summary_before[0]['usable'] is False
    assert KEY_A not in str(summary_before)

    # Cross Pacific midnight (07:00:30 UTC == 2026-07-01 00:00:30 PDT): quota resets!
    clock.advance(seconds=60)
    summary_after = await pool2.status_summary()
    assert summary_after[0]['day'] == '2026-07-01'
    assert summary_after[0]['requests'] == 0
    assert summary_after[0]['remaining'] == 2
    assert summary_after[0]['usable'] is True

    renewed = await pool2.acquire()
    assert renewed is not None and renewed.key_id == compute_key_id(KEY_A)
    assert (await pool2.status_summary())[0]['remaining'] == 1
    await pool2.release(renewed.key_id)
    assert (await pool2.status_summary())[0]['remaining'] == 2


async def test_pacific_standard_time_winter_boundary(db):
    # 2026-01-15 07:59:00 UTC is 2026-01-14 23:59:00 PST (UTC-8).
    clock = MutableClock(datetime(2026, 1, 15, 7, 59, 0, tzinfo=timezone.utc))
    pool = KeyPool([KEY_A], db=db, daily_quota=1, clock=clock)
    lease = await pool.acquire()
    await pool.record_success(lease.key_id)
    assert (await pool.status_summary())[0]['day'] == '2026-01-14'
    assert await pool.acquire() is None

    # 2 minutes later: 08:01:00 UTC is 2026-01-15 00:01:00 PST.
    clock.advance(minutes=2)
    assert (await pool.status_summary())[0]['day'] == '2026-01-15'
    assert await pool.acquire() is not None


# -- HTTP 429 exponential backoff and Retry-After ---------------------------

async def test_429_exponential_backoff_caps_at_one_hour_and_resets_on_success(db):
    clock = MutableClock(datetime(2026, 6, 15, 18, 0, tzinfo=timezone.utc))
    pool = KeyPool([KEY_A], db=db, daily_quota=100, clock=clock)
    kid = compute_key_id(KEY_A)

    expected_delays = [60, 120, 240, 480, 960, 1920, 3600, 3600]
    for expected in expected_delays:
        delay = await pool.record_rate_limit(kid)
        assert delay == expected
        # Key is cooled down immediately after 429.
        assert await pool.acquire() is None
        # Cooldown persists across reload.
        reloaded = KeyPool([KEY_A], db=db, daily_quota=100, clock=clock)
        assert await reloaded.acquire() is None
        # Advance just past the cooldown so key becomes usable again.
        clock.advance(seconds=expected + 1)
        assert await pool.acquire() is not None

    # A success resets the consecutive 429 streak back to BASE_COOLDOWN_SECONDS (60s).
    await pool.record_success(kid)
    delay_after_success = await pool.record_rate_limit(kid)
    assert delay_after_success == BASE_COOLDOWN_SECONDS


async def test_429_honors_larger_bounded_retry_after(db):
    clock = MutableClock(datetime(2026, 6, 15, 18, 0, tzinfo=timezone.utc))
    pool = KeyPool([KEY_A], db=db, daily_quota=100, clock=clock)
    kid = compute_key_id(KEY_A)

    # Larger Retry-After (300s > 60s) is honored.
    delay = await pool.record_rate_limit(kid, retry_after='300')
    assert delay == 300.0
    summary = await pool.status_summary()
    assert summary[0]['cooldown_seconds'] == 300
    assert summary[0]['usable'] is False

    # Smaller Retry-After (10s < 120s backoff) does not shorten exponential backoff.
    clock.advance(seconds=301)
    delay2 = await pool.record_rate_limit(kid, retry_after='10')
    assert delay2 == 120.0

    # Huge Retry-After (99999s) is capped at MAX_COOLDOWN_SECONDS (3600s).
    clock.advance(seconds=121)
    delay3 = await pool.record_rate_limit(kid, retry_after='99999')
    assert delay3 == float(MAX_COOLDOWN_SECONDS)


def test_parse_retry_after_handles_seconds_http_date_and_garbage():
    now = datetime(2026, 6, 15, 18, 0, 0, tzinfo=timezone.utc)
    assert parse_retry_after('120', now) == 120.0
    assert parse_retry_after(45, now) == 45.0
    assert parse_retry_after('Mon, 15 Jun 2026 18:05:00 GMT', now) == 300.0
    assert parse_retry_after('Mon, 15 Jun 2026 17:00:00 GMT', now) == 0.0
    assert parse_retry_after('not-a-date', now) is None
    assert parse_retry_after('-5', now) is None
    assert parse_retry_after(True, now) is None
    assert parse_retry_after('nan', now) is None


# -- HTTP 400/401/403 day-disable + single ERROR log ------------------------

async def test_auth_error_disables_key_for_day_and_logs_once_without_raw_key(db, caplog):
    clock = MutableClock(datetime(2026, 6, 15, 18, 0, tzinfo=timezone.utc))
    pool = KeyPool([KEY_A, KEY_B], db=db, daily_quota=50, clock=clock)
    kid_a = compute_key_id(KEY_A)
    kid_b = compute_key_id(KEY_B)

    with caplog.at_level(logging.ERROR, logger='ai.keypool'):
        await pool.record_auth_error(kid_a)
        await pool.record_auth_error(kid_a)

    errors = [rec for rec in caplog.records if rec.levelno == logging.ERROR]
    assert len(errors) == 1
    assert kid_a in errors[0].getMessage()
    assert KEY_A not in errors[0].getMessage()

    # Key A is disabled for today; acquire() returns Key B only.
    assert (await pool.acquire()).key_id == kid_b
    assert (await pool.acquire()).key_id == kid_b

    # Persists across reload.
    reloaded = KeyPool([KEY_A, KEY_B], db=db, daily_quota=50, clock=clock)
    summary = {row['key_id']: row for row in await reloaded.status_summary()}
    assert summary[kid_a]['disabled'] is True
    assert summary[kid_a]['remaining'] == 0
    assert summary[kid_a]['usable'] is False
    assert summary[kid_a]['errors'] == 2

    # Next Pacific day: key A is re-enabled cleanly.
    clock.advance(hours=24)
    ids_next_day = {(await reloaded.acquire()).key_id, (await reloaded.acquire()).key_id}
    assert ids_next_day == {kid_a, kid_b}


# -- transient errors & metrics ---------------------------------------------

async def test_transient_error_increments_errors_without_disabling(db):
    clock = MutableClock(datetime(2026, 6, 15, 18, 0, tzinfo=timezone.utc))
    pool = KeyPool([KEY_A], db=db, daily_quota=5, clock=clock)
    kid = compute_key_id(KEY_A)

    await pool.record_transient_error(kid)
    summary = (await pool.status_summary())[0]
    assert summary['errors'] == 1
    assert summary['requests'] == 0
    assert summary['disabled'] is False
    assert summary['usable'] is True
    assert await pool.acquire() is not None


async def test_metrics_are_updated_with_key_id_only(db, monkeypatch):
    recorded_reqs = []
    recorded_quota = []

    class FakeCounterChild:
        def __init__(self, labels):
            self.labels = labels

        def inc(self, amount=1):
            recorded_reqs.append((self.labels, amount))

    class FakeCounter:
        def labels(self, **kwargs):
            return FakeCounterChild(kwargs)

    class FakeGaugeChild:
        def __init__(self, labels):
            self.labels = labels

        def set(self, value):
            recorded_quota.append((self.labels, value))

    class FakeGauge:
        def labels(self, **kwargs):
            return FakeGaugeChild(kwargs)

    monkeypatch.setattr(metrics, 'GEMINI_REQUESTS', FakeCounter())
    monkeypatch.setattr(metrics, 'GEMINI_QUOTA_REMAINING', FakeGauge())

    clock = MutableClock(datetime(2026, 6, 15, 18, 0, tzinfo=timezone.utc))
    pool = KeyPool([KEY_A], db=db, daily_quota=3, clock=clock)
    kid = compute_key_id(KEY_A)

    await pool.record_success(kid)
    await pool.record_rate_limit(kid)
    await pool.record_transient_error(kid)
    await pool.record_auth_error(kid)

    assert [lbl for lbl, _ in recorded_reqs] == [
        {'key_id': kid, 'outcome': 'ok'},
        {'key_id': kid, 'outcome': 'rate_limited'},
        {'key_id': kid, 'outcome': 'error'},
        {'key_id': kid, 'outcome': 'auth'},
    ]
    assert recorded_quota[-1] == ({'key_id': kid}, 0)
    assert KEY_A not in str(recorded_reqs)
    assert KEY_A not in str(recorded_quota)


# -- concurrent reservation, error budget, release, DST rollover ------------

async def test_concurrent_acquire_reserves_quota_and_never_overshoots(db):
    import asyncio
    clock = MutableClock(datetime(2026, 6, 15, 18, 0, tzinfo=timezone.utc))
    pool = KeyPool([KEY_A], db=db, daily_quota=1, clock=clock)

    leases = await asyncio.gather(pool.acquire(), pool.acquire(), pool.acquire())
    acquired = [lease for lease in leases if lease is not None]
    assert len(acquired) == 1
    assert (await pool.status_summary())[0]['remaining'] == 0

    # Releasing an unused reservation (e.g. cancelled task) returns capacity.
    await pool.release(acquired[0].key_id)
    assert (await pool.status_summary())[0]['remaining'] == 1
    reacquired = await pool.acquire()
    assert reacquired is not None


async def test_repeated_errors_count_against_daily_request_budget(db):
    clock = MutableClock(datetime(2026, 6, 15, 18, 0, tzinfo=timezone.utc))
    pool = KeyPool([KEY_A], db=db, daily_quota=2, clock=clock)
    kid = compute_key_id(KEY_A)

    lease1 = await pool.acquire()
    assert lease1 is not None
    await pool.record_transient_error(kid)

    lease2 = await pool.acquire()
    assert lease2 is not None
    await pool.record_rate_limit(kid)
    clock.advance(seconds=120)

    # 2 total outbound attempts (errors) hit daily_quota=2 even with 0 successes.
    assert await pool.acquire() is None
    summary = (await pool.status_summary())[0]
    assert summary['errors'] == 2
    assert summary['requests'] == 0
    assert summary['remaining'] == 0
    assert summary['usable'] is False


async def test_pacific_dst_spring_forward_rollover(db):
    # 2026-03-08 is US spring-forward day (PST UTC-8 -> PDT UTC-7 at 02:00 local).
    # 2026-03-09 06:59:00 UTC is 2026-03-08 23:59:00 PDT.
    clock = MutableClock(datetime(2026, 3, 9, 6, 59, 0, tzinfo=timezone.utc))
    pool = KeyPool([KEY_A], db=db, daily_quota=1, clock=clock)
    lease = await pool.acquire()
    await pool.record_success(lease.key_id)
    assert (await pool.status_summary())[0]['day'] == '2026-03-08'
    assert await pool.acquire() is None

    # 2 minutes later: 2026-03-09 07:01:00 UTC is 2026-03-09 00:01:00 PDT.
    clock.advance(minutes=2)
    assert (await pool.status_summary())[0]['day'] == '2026-03-09'
    assert await pool.acquire() is not None


async def test_preserved_longer_cooldown_matches_returned_delay(db):
    clock = MutableClock(datetime(2026, 6, 15, 18, 0, tzinfo=timezone.utc))
    pool = KeyPool([KEY_A], db=db, daily_quota=10, clock=clock)
    kid = compute_key_id(KEY_A)

    delay1 = await pool.record_rate_limit(kid, retry_after='1800')
    assert delay1 == 1800.0
    # Second hit 10s later with no Retry-After (backoff=120s) preserves the remaining ~1790s.
    clock.advance(seconds=10)
    delay2 = await pool.record_rate_limit(kid)
    assert delay2 == 1790.0


async def test_pre_midnight_lease_release_cannot_touch_post_midnight_lease(db):
    # 2026-07-01 06:59:50 UTC is 2026-06-30 23:59:50 PDT.
    clock = MutableClock(datetime(2026, 7, 1, 6, 59, 50, tzinfo=timezone.utc))
    pool = KeyPool([KEY_A], db=db, daily_quota=1, clock=clock)

    old_lease = await pool.acquire()
    assert old_lease is not None and old_lease.day == '2026-06-30'

    # Cross Pacific midnight and acquire a fresh lease for the new day (quota=1).
    clock.advance(seconds=20)
    new_lease = await pool.acquire()
    assert new_lease is not None and new_lease.day == '2026-07-01'
    assert await pool.acquire() is None

    # Releasing the pre-midnight lease must refund 2026-06-30 ONLY, never 2026-07-01.
    assert await pool.release(old_lease) is True
    assert await pool.release(old_lease) is False  # idempotent
    assert await pool.acquire() is None
    summary = (await pool.status_summary())[0]
    assert summary['day'] == '2026-07-01'
    assert summary['remaining'] == 0


async def test_acquire_persists_attempt_before_send_surviving_restart(db):
    clock = MutableClock(datetime(2026, 6, 15, 18, 0, tzinfo=timezone.utc))
    pool1 = KeyPool([KEY_A], db=db, daily_quota=1, clock=clock)

    lease = await pool1.acquire()
    assert lease is not None
    # Simulate process crash/restart BEFORE outcome is recorded.
    pool2 = KeyPool([KEY_A], db=db, daily_quota=1, clock=clock)
    assert await pool2.acquire() is None
    summary = (await pool2.status_summary())[0]
    assert summary['requests'] == 1
    assert summary['remaining'] == 0


async def test_429_streak_persists_across_restart_and_clears_on_success(db):
    clock = MutableClock(datetime(2026, 6, 15, 18, 0, tzinfo=timezone.utc))
    pool1 = KeyPool([KEY_A], db=db, daily_quota=20, clock=clock)
    kid = compute_key_id(KEY_A)

    assert await pool1.record_rate_limit(kid) == 60.0
    clock.advance(seconds=61)

    # Simulate restart: a fresh KeyPool continues exponential backoff at 120s.
    pool2 = KeyPool([KEY_A], db=db, daily_quota=20, clock=clock)
    assert await pool2.record_rate_limit(kid) == 120.0
    clock.advance(seconds=121)

    # Success clears persisted streak; next restart + 429 starts at 60s again.
    await pool2.record_success(kid)
    pool3 = KeyPool([KEY_A], db=db, daily_quota=20, clock=clock)
    assert await pool3.record_rate_limit(kid) == 60.0


async def test_active_cooldown_carries_across_pacific_midnight_while_quota_resets(db):
    # 2026-07-01 06:59:30 UTC is 2026-06-30 23:59:30 PDT.
    clock = MutableClock(datetime(2026, 7, 1, 6, 59, 30, tzinfo=timezone.utc))
    pool = KeyPool([KEY_A], db=db, daily_quota=10, clock=clock)
    kid = compute_key_id(KEY_A)

    await pool.record_rate_limit(kid, retry_after='300')
    # Cross Pacific midnight (07:00:30 UTC == 2026-07-01 00:00:30 PDT):
    # 240s of Retry-After remain, so key must stay unusable until cooldown expires.
    clock.advance(seconds=60)
    assert await pool.acquire() is None
    summary = (await pool.status_summary())[0]
    assert summary['day'] == '2026-07-01'
    assert summary['requests'] == 0
    assert summary['remaining'] == 10
    assert summary['cooldown_seconds'] == 240
    assert summary['usable'] is False

    # After the cooldown expires, key becomes usable on the new day.
    clock.advance(seconds=241)
    assert await pool.acquire() is not None


async def test_pre_midnight_auth_error_stays_scoped_to_acquisition_day(db):
    clock = MutableClock(datetime(2026, 7, 1, 6, 59, 50, tzinfo=timezone.utc))
    pool = KeyPool([KEY_A], db=db, daily_quota=5, clock=clock)
    old_lease = await pool.acquire()
    assert old_lease is not None and old_lease.day == '2026-06-30'

    # Cross midnight before recording the old lease's auth error.
    clock.advance(seconds=20)
    await pool.record_auth_error(old_lease.key_id, lease=old_lease)
    summary = (await pool.status_summary())[0]
    assert summary['day'] == '2026-07-01'
    assert summary['disabled'] is False
    assert summary['usable'] is True
