# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Queries for the events database (schema v4 tables in utils/database.py).

Borrows the connection from ModerationDatabase so there is one SQLite
file, one WAL, one lock. Rows come back as plain dicts keyed by column
name; callers never see aiosqlite.Row. Every state change writes an
event_audit row in the same call, so the trail cannot drift from the data.
"""

import json
import logging
from collections.abc import Sequence
from datetime import date, datetime, timedelta, timezone

from utils.database import ModerationDatabase
from utils.events_logic import clean_single_line, fingerprint, strip_inferred_location_note

logger = logging.getLogger(__name__)

# Columns a caller may supply on insert; everything else is set here.
EVENT_COLUMNS = (
    'guild_id', 'title', 'fingerprint', 'topic', 'start_date', 'end_date',
    'start_time', 'timezone', 'date_status', 'city', 'region_code',
    'country_code', 'scope', 'url', 'cfp_url', 'cfp_close_date', 'ticket_url',
    'notes', 'recurrence', 'parent_event_id',
    'status', 'provenance', 'submitted_by', 'source_url', 'source_note',
    'ai_relevance', 'review_message_id', 'decided_by', 'decided_at',
    'reject_reason', 'last_verified_at',
)

# Columns a moderator-applied proposal may update on an event row.
PROPOSAL_APPLY_COLUMNS = frozenset((
    'title', 'start_date', 'end_date', 'date_status', 'city', 'region_code',
    'country_code', 'scope', 'url', 'topic', 'cfp_url', 'cfp_close_date',
    'ticket_url',
))

# Columns a moderator-applied merge may backfill on a target event when empty.
MERGE_BACKFILL_COLUMNS = (
    'url', 'cfp_url', 'cfp_close_date', 'ticket_url', 'source_url', 'source_note',
)

PROPOSAL_META_KEYS = frozenset(('_source', '_source_url'))


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


def _dump(row) -> str | None:
    return None if row is None else json.dumps(dict(row), default=str, sort_keys=True)


def _like_escape(text: str) -> str:
    """Make a member's search text literal for LIKE ... ESCAPE '\\'.

    Unescaped, a query of '100%' matched every title and '_' matched any
    single character. The backslash goes first so it does not double the
    escapes this function itself adds."""
    for char in ('\\', '%', '_'):
        text = text.replace(char, '\\' + char)
    return text


class EventsStore:
    def __init__(self, db: ModerationDatabase):
        self.db = db

    @property
    def _conn(self):
        return self.db.conn

    # -- audit --------------------------------------------------------------

    async def audit(self, event_id: int, actor_id: int, action: str,
                    before=None, after=None) -> None:
        """Append one trail row. Callers that hold db.lock call _audit_unlocked."""
        async with self.db.lock:
            await self._audit_unlocked(event_id, actor_id, action, before, after)
            await self._conn.commit()

    async def _audit_unlocked(self, event_id, actor_id, action, before=None, after=None):
        await self._conn.execute(
            """INSERT INTO event_audit (event_id, actor_id, action, before_json, after_json, created_at)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (event_id, actor_id, action, _dump(before), _dump(after), _utcnow()),
        )

    async def audit_rows(self, event_id: int) -> list[dict]:
        cursor = await self._conn.execute(
            'SELECT * FROM event_audit WHERE event_id = ? ORDER BY id', (event_id,))
        return [dict(r) for r in await cursor.fetchall()]

    async def last_audit(self, event_id: int, action: str) -> dict | None:
        """Newest trail row with this action, `after_json` decoded under
        'after'. Discovery uses it to avoid repeating a notice."""
        cursor = await self._conn.execute(
            'SELECT * FROM event_audit WHERE event_id = ? AND action = ? ORDER BY id DESC LIMIT 1',
            (event_id, action))
        row = await cursor.fetchone()
        if not row:
            return None
        out = dict(row)
        out['after'] = json.loads(out['after_json']) if out.get('after_json') else None
        return out

    # -- rows ---------------------------------------------------------------

    async def insert(self, event: dict, *, actor_id: int, action: str) -> int:
        """Insert one row plus its audit entry. Raises aiosqlite.IntegrityError
        when the (guild_id, fingerprint) pair already exists; callers check
        find_fingerprint() first for the friendly message and treat the
        error as the race-loser path."""
        now = _utcnow()
        values = {col: event.get(col) for col in EVENT_COLUMNS}
        # An explicit NULL bypasses the column DEFAULT, so apply the two
        # defaults here for callers that leave them out.
        values['scope'] = values['scope'] or 'regional'
        values['recurrence'] = values['recurrence'] or 'none'
        values['created_at'] = now
        values['updated_at'] = now
        columns = ', '.join(values)
        marks = ', '.join('?' for _ in values)
        async with self.db.lock:
            cursor = await self._conn.execute(
                f'INSERT INTO events ({columns}) VALUES ({marks})', tuple(values.values()))  # noqa: S608  # columns are from EVENT_COLUMNS, values are bound
            event_id = cursor.lastrowid
            values['id'] = event_id
            await self._audit_unlocked(event_id, actor_id, action, None, values)
            await self._conn.commit()
        return event_id

    async def get(self, event_id: int) -> dict | None:
        cursor = await self._conn.execute('SELECT * FROM events WHERE id = ?', (event_id,))
        row = await cursor.fetchone()
        return dict(row) if row else None

    async def find_fingerprint(self, guild_id: int, fingerprint: str) -> dict | None:
        cursor = await self._conn.execute(
            'SELECT * FROM events WHERE guild_id = ? AND fingerprint = ?', (guild_id, fingerprint))
        row = await cursor.fetchone()
        return dict(row) if row else None

    async def list_candidates_for_dedupe(self, guild_id: int, *, year: int) -> list[dict]:
        """Non-retired events in *guild_id* starting in *year* for fuzzy near-dup checks."""
        start_min = f'{year:04d}-01-01'
        start_max = f'{year:04d}-12-31'
        cursor = await self._conn.execute(
            """SELECT * FROM events
               WHERE guild_id = ?
                 AND status IN ('approved', 'pending', 'rejected', 'cancelled')
                 AND start_date >= ? AND start_date <= ?
               ORDER BY id ASC""",
            (guild_id, start_min, start_max),
        )
        return [dict(r) for r in await cursor.fetchall()]

    async def merge_into_existing(
        self,
        pending_id: int,
        target_id: int,
        *,
        moderator_id: int,
    ) -> tuple[bool, dict | None, dict | None]:
        """Atomically merge a pending near-duplicate into an existing target event.

        Backfills empty metadata URLs/source fields on the target without
        overwriting existing approved values, marks the pending row rejected
        with reason 'Merged into #<target_id>', and writes merge audit rows on
        both events in one transaction.
        """
        if pending_id == target_id:
            return False, None, None
        async with self.db.lock:
            pending = await self._get_unlocked(pending_id)
            target = await self._get_unlocked(target_id)
            if pending is None or target is None:
                return False, pending, target
            if pending['guild_id'] != target['guild_id']:
                return False, pending, target
            if pending['status'] != 'pending' or target['status'] not in ('approved', 'pending'):
                return False, pending, target
            now = _utcnow()
            reason = f'Merged into #{target_id}'
            try:
                upd = await self._conn.execute(
                    """UPDATE events
                       SET status = 'rejected', decided_by = ?, decided_at = ?,
                           reject_reason = ?, updated_at = ?
                       WHERE id = ? AND status = 'pending'""",
                    (moderator_id, now, reason, now, pending_id),
                )
                if upd.rowcount == 0:
                    await self._conn.rollback()
                    return False, await self._get_unlocked(pending_id), target

                backfill = {}
                for col in MERGE_BACKFILL_COLUMNS:
                    if not target.get(col) and pending.get(col):
                        val = pending[col]
                        if col == 'source_note':
                            val = strip_inferred_location_note(val)
                        if val:
                            backfill[col] = val
                if backfill:
                    backfill['updated_at'] = now
                    assignments = ', '.join(f'{col} = ?' for col in backfill)
                    await self._conn.execute(
                        f'UPDATE events SET {assignments} WHERE id = ?',  # noqa: S608  # columns from MERGE_BACKFILL_COLUMNS + updated_at
                        (*backfill.values(), target_id),
                    )
                after_pending = await self._get_unlocked(pending_id)
                after_target = await self._get_unlocked(target_id)
                await self._audit_unlocked(pending_id, moderator_id, 'merge', pending, after_pending)
                await self._audit_unlocked(
                    target_id,
                    moderator_id,
                    'merge',
                    target,
                    {**(after_target or target), '_merged_from': pending_id},
                )
                await self._conn.commit()
            except BaseException:
                await self._conn.rollback()
                raise
        return True, after_pending, after_target

    async def find_source_note(self, guild_id: int, note: str) -> dict | None:
        """The row a discovery source already produced for this guild
        (`ht:<code>` for Hacker Tracker). Matches either an exact note or
        one annotated with ` | ...` (such as an auto-inferred location tag).
        Several editions can share a note when a source reuses its code
        year to year; the latest start date is the one the caller compares
        against."""
        base = (note or '').split(' | ', 1)[0].strip()
        if not base:
            return None
        prefix = f'{_like_escape(base)} | %'
        cursor = await self._conn.execute(
            r"""SELECT * FROM events
                WHERE guild_id = ?
                  AND (source_note = ? OR source_note LIKE ? ESCAPE '\')
                ORDER BY start_date DESC, id DESC LIMIT 1""",
            (guild_id, base, prefix))
        row = await cursor.fetchone()
        return dict(row) if row else None

    # -- member views -------------------------------------------------------

    async def count_open_submissions(self, guild_id: int, user_id: int) -> int:
        cursor = await self._conn.execute(
            "SELECT COUNT(*) FROM events WHERE guild_id = ? AND submitted_by = ? AND status = 'pending'",
            (guild_id, user_id))
        return (await cursor.fetchone())[0]

    async def list_upcoming(self, guild_id: int, *, today: str, days: int, topic=None,
                            region_code=None, country_code=None, online: bool = False) -> list[dict]:
        """Approved (and cancelled, shown struck through) events starting
        within `days` of `today`, soonest first. `online=True` restricts to
        events with no region or country code (how Online events are
        stored); it is independent of region_code/country_code."""
        until = (datetime.fromisoformat(today) + timedelta(days=days)).date().isoformat()
        sql = """SELECT * FROM events
                 WHERE guild_id = ? AND status IN ('approved', 'cancelled')
                   AND start_date >= ? AND start_date <= ?"""
        params: list = [guild_id, today, until]
        if topic:
            sql += ' AND topic = ?'
            params.append(topic)
        if region_code:
            sql += ' AND region_code = ?'
            params.append(region_code)
        if country_code:
            sql += ' AND country_code = ?'
            params.append(country_code)
        if online:
            sql += ' AND region_code IS NULL AND country_code IS NULL'
        sql += ' ORDER BY start_date, id'
        cursor = await self._conn.execute(sql, params)
        return [dict(r) for r in await cursor.fetchall()]

    async def search(self, guild_id: int, query: str, *, today: str, limit: int = 50) -> list[dict]:
        like = f'%{_like_escape(query.strip().lower())}%'
        cursor = await self._conn.execute(
            r"""SELECT * FROM events
                WHERE guild_id = ? AND status IN ('approved', 'cancelled') AND start_date >= ?
                  AND (lower(title) LIKE ? ESCAPE '\' OR lower(coalesce(city, '')) LIKE ? ESCAPE '\')
                ORDER BY start_date, id LIMIT ?""",
            (guild_id, today, like, like, limit))
        return [dict(r) for r in await cursor.fetchall()]

    async def mine(self, guild_id: int, user_id: int, limit: int = 10) -> list[dict]:
        cursor = await self._conn.execute(
            """SELECT * FROM events WHERE guild_id = ? AND submitted_by = ?
               ORDER BY id DESC LIMIT ?""", (guild_id, user_id, limit))
        return [dict(r) for r in await cursor.fetchall()]

    # -- moderation ---------------------------------------------------------

    async def list_pending(self, guild_id: int, limit: int = 200) -> list[dict]:
        cursor = await self._conn.execute(
            """SELECT * FROM events WHERE guild_id = ? AND status = 'pending'
               ORDER BY id ASC LIMIT ?""", (guild_id, limit))
        return [dict(r) for r in await cursor.fetchall()]

    async def pending_count(self, guild_id: int | None = None) -> int:
        """Rows awaiting review, in one guild or (guild_id=None) in all of
        them. The penguin_events_pending gauge carries no label, so it is
        the global count that belongs in it."""
        if guild_id is None:
            cursor = await self._conn.execute("SELECT COUNT(*) FROM events WHERE status = 'pending'")
        else:
            cursor = await self._conn.execute(
                "SELECT COUNT(*) FROM events WHERE guild_id = ? AND status = 'pending'", (guild_id,))
        return (await cursor.fetchone())[0]

    async def counts(self, guild_id: int) -> dict:
        cursor = await self._conn.execute(
            'SELECT status, COUNT(*) AS n FROM events WHERE guild_id = ? GROUP BY status', (guild_id,))
        return {r['status']: r['n'] for r in await cursor.fetchall()}

    async def set_review_message(self, event_id: int, message_id: int) -> None:
        async with self.db.lock:
            await self._conn.execute(
                'UPDATE events SET review_message_id = ? WHERE id = ?', (message_id, event_id))
            await self._conn.commit()

    async def decide(self, event_id: int, *, status: str, moderator_id: int,
                     reason: str = None) -> bool:
        """pending -> approved | rejected. First decision wins; False when
        the row was already decided (or does not exist)."""
        async with self.db.lock:
            before = await self._get_unlocked(event_id)
            cursor = await self._conn.execute(
                """UPDATE events SET status = ?, decided_by = ?, decided_at = ?, reject_reason = ?,
                          updated_at = ?
                   WHERE id = ? AND status = 'pending'""",
                (status, moderator_id, _utcnow(), reason, _utcnow(), event_id))
            decided = cursor.rowcount > 0
            if decided:
                after = await self._get_unlocked(event_id)
                action = 'approve' if status == 'approved' else 'reject'
                await self._audit_unlocked(event_id, moderator_id, action, before, after)
            await self._conn.commit()
        return decided

    async def cancel(self, event_id: int, *, moderator_id: int, reason: str) -> bool:
        async with self.db.lock:
            before = await self._get_unlocked(event_id)
            cursor = await self._conn.execute(
                """UPDATE events SET status = 'cancelled', decided_by = ?, decided_at = ?,
                          reject_reason = ?, updated_at = ?
                   WHERE id = ? AND status = 'approved'""",
                (moderator_id, _utcnow(), reason, _utcnow(), event_id))
            done = cursor.rowcount > 0
            if done:
                after = await self._get_unlocked(event_id)
                await self._audit_unlocked(event_id, moderator_id, 'cancel', before, after)
            await self._conn.commit()
        return done

    async def update(self, event_id: int, changes: dict, *, actor_id: int, action: str = 'edit') -> dict | None:
        """Apply a moderator edit to any status. Only EVENT_COLUMNS keys are
        written. Returns the updated row, or None when the id is unknown.
        `action` lets a discovery-driven update (e.g. linking a Hacker
        Tracker row) record its own audit action instead of 'edit'."""
        allowed = {k: v for k, v in changes.items() if k in EVENT_COLUMNS}
        if not allowed:
            return await self.get(event_id)
        async with self.db.lock:
            before = await self._get_unlocked(event_id)
            if before is None:
                return None
            allowed['updated_at'] = _utcnow()
            assignments = ', '.join(f'{col} = ?' for col in allowed)
            try:
                await self._conn.execute(
                    f'UPDATE events SET {assignments} WHERE id = ?', (*allowed.values(), event_id))  # noqa: S608  # columns are from EVENT_COLUMNS, values are bound
            except Exception:
                # An edit that recomputes fingerprint can hit the UNIQUE
                # (guild_id, fingerprint) index; roll back so the caller's
                # "nothing was changed" reply is true.
                await self._conn.rollback()
                raise
            after = await self._get_unlocked(event_id)
            await self._audit_unlocked(event_id, actor_id, action, before, after)
            await self._conn.commit()
        return after

    async def confirm_dates(self, event_id: int, *, moderator_id: int) -> tuple[str, dict | None]:
        """Atomically flip date_status -> 'confirmed' only while the event
        is still pending or approved. Returns (outcome, row) where outcome
        is one of 'confirmed', 'already_confirmed', 'inactive', or 'missing'."""
        async with self.db.lock:
            before = await self._get_unlocked(event_id)
            if before is None:
                return 'missing', None
            if before['status'] not in ('pending', 'approved'):
                return 'inactive', before
            if before.get('date_status') == 'confirmed':
                return 'already_confirmed', before
            cursor = await self._conn.execute(
                """UPDATE events SET date_status = 'confirmed', updated_at = ?
                   WHERE id = ? AND status IN ('pending', 'approved') AND date_status != 'confirmed'""",
                (_utcnow(), event_id))
            if cursor.rowcount == 0:
                current = await self._get_unlocked(event_id)
                if current is None:
                    return 'missing', None
                if current['status'] not in ('pending', 'approved'):
                    return 'inactive', current
                return 'already_confirmed', current
            after = await self._get_unlocked(event_id)
            await self._audit_unlocked(event_id, moderator_id, 'confirm', before, after)
            await self._conn.commit()
        return 'confirmed', after

    async def _get_unlocked(self, event_id: int) -> dict | None:
        cursor = await self._conn.execute('SELECT * FROM events WHERE id = ?', (event_id,))
        row = await cursor.fetchone()
        return dict(row) if row else None

    # -- reminders ----------------------------------------------------------

    async def claim_reminder(self, event_id: int, window: str, channel_id: int) -> int | None:
        """Reserve (event_id, window). None when it was already claimed: the
        UNIQUE index is the dedupe across restarts and date edits."""
        async with self.db.lock:
            cursor = await self._conn.execute(
                """INSERT OR IGNORE INTO event_reminders (event_id, window, channel_id)
                   VALUES (?, ?, ?)""", (event_id, window, channel_id))
            await self._conn.commit()
            return cursor.lastrowid if cursor.rowcount > 0 else None

    async def mark_reminder_sent(self, reminder_id: int, message_id: int, roles_mentioned: str) -> None:
        async with self.db.lock:
            await self._conn.execute(
                'UPDATE event_reminders SET message_id = ?, roles_mentioned = ?, posted_at = ? WHERE id = ?',
                (message_id, roles_mentioned, _utcnow(), reminder_id))
            await self._conn.commit()

    async def release_reminder(self, reminder_id: int) -> None:
        """The send failed: drop the claim so the next run retries."""
        async with self.db.lock:
            await self._conn.execute('DELETE FROM event_reminders WHERE id = ?', (reminder_id,))
            await self._conn.commit()

    async def release_unposted_claims(self) -> int:
        """A claim with posted_at still NULL means the process died between
        claim_reminder's commit and the send that was supposed to follow it
        (every handled failure already calls release_reminder itself, so a
        survivor here is an unhandled crash). Freeing it lets the next
        poster run retry that window instead of treating it as sent
        forever. Returns how many were freed.

        The six hour floor keeps the sweep off a claim the poster may
        still be working through: with EVENTS_POST_AT near the 03:00 sweep
        the two loops overlap, and deleting a live claim would let
        mark_reminder_sent update zero rows, so a reminder that members
        did see would read as never sent."""
        async with self.db.lock:
            cursor = await self._conn.execute(
                "DELETE FROM event_reminders "
                "WHERE posted_at IS NULL AND claimed_at < datetime('now', '-6 hours')")
            await self._conn.commit()
            return cursor.rowcount

    async def dated_reminder_sent(self, event_id: int, windows: Sequence[int] | None = None) -> bool:
        """Has a dated countdown reminder actually gone out? Decides whether
        a change or cancellation is worth a notice: nobody saw an event that
        was never announced.

        When `windows` is provided, only those numeric countdown windows
        count. When omitted, any non-empty all-digit window counts (e.g.
        '30', '14', '7', '3', '1'), while non-numeric windows such as
        'changed', 'changed:<date>:<place>', 'cancelled', or 'digest:<date>'
        are strictly excluded."""
        if windows is not None:
            keys = sorted({str(int(w)) for w in windows})
            if not keys:
                return False
            marks = ', '.join('?' for _ in keys)
            cursor = await self._conn.execute(
                f"""SELECT 1 FROM event_reminders
                    WHERE event_id = ? AND posted_at IS NOT NULL AND window IN ({marks})
                    LIMIT 1""",  # noqa: S608  # placeholders only, values are bound
                (event_id, *keys))
        else:
            cursor = await self._conn.execute(
                """SELECT 1 FROM event_reminders
                   WHERE event_id = ? AND posted_at IS NOT NULL
                     AND window != '' AND window NOT GLOB '*[^0-9]*'
                   LIMIT 1""",
                (event_id,))
        return await cursor.fetchone() is not None

    async def approved_between(self, start: str, end: str) -> list[dict]:
        """Approved events in every guild with start_date in [start, end]."""
        cursor = await self._conn.execute(
            """SELECT * FROM events WHERE status = 'approved' AND start_date >= ? AND start_date <= ?
               ORDER BY start_date, id""", (start, end))
        return [dict(r) for r in await cursor.fetchall()]

    async def cfps_closing_between(self, start: str, end: str) -> list[dict]:
        """Approved events in every guild whose cfp_close_date falls in [start, end]."""
        cursor = await self._conn.execute(
            """SELECT * FROM events
               WHERE status = 'approved'
                 AND cfp_close_date IS NOT NULL
                 AND cfp_close_date >= ? AND cfp_close_date <= ?
               ORDER BY cfp_close_date, start_date, id""",
            (start, end))
        return [dict(r) for r in await cursor.fetchall()]

    # -- verification & proposals -------------------------------------------

    async def due_for_verification(
        self,
        *,
        limit: int = 25,
        stale_days: int = 30,
        today: str | None = None,
        now: datetime | None = None,
        horizon_days: int = 365,
        guild_id: int | None = None,
    ) -> list[dict]:
        """Approved upcoming events with a URL that have never been verified
        or whose last_verified_at is older than stale_days. Estimated-date
        events are prioritized first."""
        ref_now = now or datetime.now(timezone.utc)
        ref_today = today or ref_now.date().isoformat()
        until = (date.fromisoformat(ref_today) + timedelta(days=horizon_days)).isoformat()
        stale_cutoff = (ref_now - timedelta(days=stale_days)).isoformat()
        sql = """SELECT * FROM events
                 WHERE status = 'approved'
                   AND url IS NOT NULL AND trim(url) != ''
                   AND start_date >= ? AND start_date <= ?
                   AND (last_verified_at IS NULL OR last_verified_at < ?)
                   AND NOT EXISTS (
                       SELECT 1 FROM event_proposals p
                       WHERE p.event_id = events.id
                         AND p.status = 'open'
                         AND p.created_at >= ?
                   )"""
        params: list = [ref_today, until, stale_cutoff, stale_cutoff]
        if guild_id is not None:
            sql += ' AND guild_id = ?'
            params.append(guild_id)
        sql += """ ORDER BY CASE WHEN date_status = 'estimated' THEN 0 ELSE 1 END,
                            COALESCE(last_verified_at, '') ASC,
                            start_date ASC,
                            id ASC
                   LIMIT ?"""
        params.append(limit)
        cursor = await self._conn.execute(sql, params)
        return [dict(r) for r in await cursor.fetchall()]

    async def mark_verified_and_close(
        self,
        event_id: int,
        *,
        actor_id: int = 0,
    ) -> tuple[dict | None, list[dict]]:
        """Atomically stamp last_verified_at, close any obsolete open proposals
        for *event_id*, and write the verify_match audit row in one transaction.

        Returns (updated_event, closed_proposals) so the caller can refresh
        Discord proposal cards after the single commit succeeds."""
        async with self.db.lock:
            before = await self._get_unlocked(event_id)
            if before is None:
                return None, []
            now = _utcnow()
            try:
                open_cur = await self._conn.execute(
                    "SELECT * FROM event_proposals WHERE event_id = ? AND status = 'open'",
                    (event_id,))
                superseded = [self._decode_proposal(r) for r in await open_cur.fetchall()]
                if superseded:
                    await self._conn.execute(
                        """UPDATE event_proposals
                           SET status = 'ignored', decided_by = ?, decided_at = ?
                           WHERE event_id = ? AND status = 'open'""",
                        (actor_id, now, event_id))
                await self._conn.execute(
                    'UPDATE events SET last_verified_at = ?, updated_at = ? WHERE id = ?',
                    (now, now, event_id))
                after = await self._get_unlocked(event_id)
                await self._audit_unlocked(event_id, actor_id, 'verify_match', before, after)
                await self._conn.commit()
            except BaseException:
                await self._conn.rollback()
                raise
        closed = [{**r, 'status': 'ignored', 'decided_by': actor_id, 'decided_at': now} for r in superseded]
        return after, closed

    async def mark_verified(self, event_id: int, *, actor_id: int = 0) -> dict | None:
        """Stamp last_verified_at on an event whose source page agrees,
        supersede any obsolete open proposals for that event, and write a
        verify_match audit row atomically."""
        after, _ = await self.mark_verified_and_close(event_id, actor_id=actor_id)
        return after

    async def touch_verified(self, event_id: int) -> None:
        """Stamp last_verified_at without modifying updated_at or closing open
        proposals (used when a verify diff matches an already-ignored proposal)."""
        async with self.db.lock:
            try:
                await self._conn.execute(
                    'UPDATE events SET last_verified_at = ? WHERE id = ?',
                    (_utcnow(), event_id))
                await self._conn.commit()
            except BaseException:
                await self._conn.rollback()
                raise

    @staticmethod
    def _clean_proposal_payload(proposed_dict: dict) -> dict:
        clean = {
            k: v for k, v in (proposed_dict or {}).items()
            if k in PROPOSAL_APPLY_COLUMNS or k in PROPOSAL_META_KEYS
        }
        return clean

    @staticmethod
    def _proposal_diff_key(payload: dict) -> str:
        """Canonical JSON of the actual event-field changes (ignoring display
        metadata) used to dedupe identical open proposals."""
        fields_only = {k: v for k, v in payload.items() if k in PROPOSAL_APPLY_COLUMNS}
        return json.dumps(fields_only, sort_keys=True, default=str)

    async def insert_proposal(self, event_id: int, proposed_dict: dict, *, actor_id: int = 0) -> int | None:
        """Insert an open proposal for *event_id*, deduping against any
        existing status='open' proposal OR any matching status='ignored'
        proposal decided on or after the event's last updated_at.
        Returns the new proposal id, or None when deduped / missing event."""
        clean = self._clean_proposal_payload(proposed_dict)
        diff_key = self._proposal_diff_key(clean)
        if diff_key == '{}':
            return None
        payload_json = json.dumps(clean, sort_keys=True, default=str)
        async with self.db.lock:
            before = await self._get_unlocked(event_id)
            if before is None:
                return None
            cursor = await self._conn.execute(
                """SELECT id, status, decided_at, proposed_json
                   FROM event_proposals
                   WHERE event_id = ? AND status IN ('open', 'ignored')""",
                (event_id,))
            event_updated = before.get('updated_at') or ''
            for existing in await cursor.fetchall():
                if existing['status'] == 'ignored':
                    decided_at = existing['decided_at'] or ''
                    if decided_at < event_updated:
                        continue
                try:
                    existing_payload = json.loads(existing['proposed_json'])
                except ValueError:
                    continue
                if isinstance(existing_payload, dict) and self._proposal_diff_key(existing_payload) == diff_key:
                    return None
            now = _utcnow()
            try:
                ins = await self._conn.execute(
                    """INSERT INTO event_proposals (event_id, proposed_json, status, created_at)
                       VALUES (?, ?, 'open', ?)""",
                    (event_id, payload_json, now))
                proposal_id = ins.lastrowid
                await self._audit_unlocked(
                    event_id, actor_id, 'verify_propose', before,
                    {'proposal_id': proposal_id, 'proposed': clean},
                )
                await self._conn.commit()
            except BaseException:
                await self._conn.rollback()
                raise
        return proposal_id

    @staticmethod
    def _decode_proposal(row) -> dict:
        out = dict(row)
        try:
            decoded = json.loads(out['proposed_json'])
            out['proposed'] = decoded if isinstance(decoded, dict) else {}
        except (ValueError, TypeError):
            out['proposed'] = {}
        return out

    async def has_open_proposal(self, event_id: int) -> bool:
        cursor = await self._conn.execute(
            "SELECT 1 FROM event_proposals WHERE event_id = ? AND status = 'open' LIMIT 1",
            (event_id,),
        )
        return await cursor.fetchone() is not None

    async def get_proposal(self, proposal_id: int) -> dict | None:
        cursor = await self._conn.execute('SELECT * FROM event_proposals WHERE id = ?', (proposal_id,))
        row = await cursor.fetchone()
        return self._decode_proposal(row) if row else None

    async def set_proposal_review_message(self, proposal_id: int, message_id: int) -> None:
        async with self.db.lock:
            await self._conn.execute(
                'UPDATE event_proposals SET review_message_id = ? WHERE id = ?',
                (message_id, proposal_id))
            await self._conn.commit()

    async def discard_unposted_proposal(self, proposal_id: int) -> bool:
        """Delete an open proposal whose Discord review card failed to post,
        so a future run can retry cleanly instead of deduping against an
        invisible row."""
        async with self.db.lock:
            cursor = await self._conn.execute(
                "DELETE FROM event_proposals WHERE id = ? AND status = 'open' AND review_message_id IS NULL",
                (proposal_id,))
            await self._conn.commit()
            return cursor.rowcount > 0

    async def decide_proposal(
        self,
        proposal_id: int,
        decision: str,
        actor_id: int,
    ) -> tuple[bool, dict | None, dict | None]:
        """Atomically resolve an open proposal ('apply' or 'ignore').

        Returns (decided, proposal_row, event_row). On 'apply', updates the
        target event fields, recomputes fingerprint when title/start_date
        change, flips date_status='confirmed' when dates are confirmed,
        updates CFP/ticket fields if proposed, and writes an 'apply' audit
        row in the same transaction. On IntegrityError (fingerprint clash),
        rolls back so the proposal stays open.
        """
        norm = (decision or '').strip().lower()
        if norm not in ('apply', 'ignore'):
            raise ValueError(f'Unknown proposal decision: {decision!r}')
        target_status = 'applied' if norm == 'apply' else 'ignored'

        async with self.db.lock:
            cursor = await self._conn.execute(
                'SELECT * FROM event_proposals WHERE id = ?', (proposal_id,))
            prop_row = await cursor.fetchone()
            if prop_row is None:
                return False, None, None
            proposal = self._decode_proposal(prop_row)
            event_id = proposal['event_id']
            before = await self._get_unlocked(event_id)
            if proposal['status'] != 'open':
                return False, proposal, before
            if before is None:
                return False, proposal, None
            if norm == 'apply' and before['status'] not in ('pending', 'approved'):
                return False, proposal, before

            now = _utcnow()
            try:
                upd_prop = await self._conn.execute(
                    """UPDATE event_proposals
                       SET status = ?, decided_by = ?, decided_at = ?
                       WHERE id = ? AND status = 'open'""",
                    (target_status, actor_id, now, proposal_id))
                if upd_prop.rowcount == 0:
                    await self._conn.rollback()
                    refreshed_cur = await self._conn.execute(
                        'SELECT * FROM event_proposals WHERE id = ?', (proposal_id,))
                    refreshed = await refreshed_cur.fetchone()
                    return False, (self._decode_proposal(refreshed) if refreshed else proposal), before

                if norm == 'apply':
                    proposed = proposal['proposed']
                    changes = {k: v for k, v in proposed.items() if k in PROPOSAL_APPLY_COLUMNS}
                    if ('start_date' in changes or 'end_date' in changes) and changes.get('date_status') != 'estimated':
                        changes['date_status'] = 'confirmed'
                    if 'title' in changes or 'start_date' in changes:
                        new_title = changes.get('title') or before['title']
                        new_start = changes.get('start_date') or before['start_date']
                        changes['fingerprint'] = fingerprint(new_title, date.fromisoformat(new_start))
                    changes['last_verified_at'] = now
                    changes['updated_at'] = now
                    assignments = ', '.join(f'{col} = ?' for col in changes)
                    await self._conn.execute(
                        f'UPDATE events SET {assignments} WHERE id = ?',  # noqa: S608  # columns are from PROPOSAL_APPLY_COLUMNS + fixed internal cols
                        (*changes.values(), event_id))
                    after = await self._get_unlocked(event_id)
                    await self._audit_unlocked(event_id, actor_id, 'apply', before, after)
                    await self._conn.commit()
                    updated_prop = {
                        **proposal,
                        'status': 'applied',
                        'decided_by': actor_id,
                        'decided_at': now,
                    }
                    return True, updated_prop, after

                # On 'ignore', stamp last_verified_at (without changing updated_at)
                # so the ignored proposal is remembered and the Sunday verify job
                # does not immediately re-fetch and re-spam the same card.
                await self._conn.execute(
                    'UPDATE events SET last_verified_at = ? WHERE id = ?',
                    (now, event_id))
                after_ignore = await self._get_unlocked(event_id)
                await self._audit_unlocked(
                    event_id, actor_id, 'ignore', before,
                    {'proposal_id': proposal_id, 'ignored': proposal['proposed']},
                )
                await self._conn.commit()
            except BaseException:
                await self._conn.rollback()
                raise
            updated_prop = {
                **proposal,
                'status': 'ignored',
                'decided_by': actor_id,
                'decided_at': now,
            }
            return True, updated_prop, after_ignore

    # -- nightly sweep ------------------------------------------------------

    async def retire_ended(self, today: str) -> list[dict]:
        """approved or cancelled rows whose end_date is before today become
        retired. Returns the rows as they were, for rollover decisions."""
        async with self.db.lock:
            cursor = await self._conn.execute(
                """SELECT * FROM events WHERE status IN ('approved', 'cancelled') AND end_date < ?
                   ORDER BY id""", (today,))
            rows = [dict(r) for r in await cursor.fetchall()]
            for row in rows:
                await self._conn.execute(
                    "UPDATE events SET status = 'retired', updated_at = ? WHERE id = ?",
                    (_utcnow(), row['id']))
                await self._audit_unlocked(row['id'], 0, 'retire', row, {**row, 'status': 'retired'})
            await self._conn.commit()
        return rows

    async def has_rollover(self, parent_id: int) -> bool:
        cursor = await self._conn.execute(
            'SELECT 1 FROM events WHERE parent_event_id = ? LIMIT 1', (parent_id,))
        return await cursor.fetchone() is not None

    async def expire_pending(self, cutoff_iso: str) -> list[int]:
        """pending rows created before the cutoff become rejected/expired.

        Rollover rows are exempt. They are the calendar rolling itself
        forward, not a member's forgotten suggestion: expiring one drops
        the annual event permanently, because the parent is already
        retired (so retire_ended never revisits it) and has_rollover still
        sees the rejected child, so the next sweep will not try again."""
        async with self.db.lock:
            cursor = await self._conn.execute(
                "SELECT * FROM events WHERE status = 'pending' AND created_at < ? "
                "AND provenance != 'rollover' ORDER BY id",
                (cutoff_iso,))
            rows = [dict(r) for r in await cursor.fetchall()]
            for row in rows:
                await self._conn.execute(
                    """UPDATE events SET status = 'rejected', reject_reason = 'expired', decided_by = 0,
                              decided_at = ?, updated_at = ? WHERE id = ?""",
                    (_utcnow(), _utcnow(), row['id']))
                await self._audit_unlocked(row['id'], 0, 'expire', row,
                                           {**row, 'status': 'rejected', 'reject_reason': 'expired'})
            await self._conn.commit()
        return [row['id'] for row in rows]

    async def purge_rejected(self, cutoff_iso: str) -> int:
        """Delete rejected rows decided before the cutoff (180 days in the
        sweep), and their reminder rows, in one transaction. Audit rows stay.

        PRAGMA foreign_keys is off, so nothing cascades: an orphaned
        event_reminders row would keep (event_id, window) claimed, and a
        later event that reused the rowid would read as already reminded."""
        async with self.db.lock:
            await self._conn.execute(
                """DELETE FROM event_reminders WHERE event_id IN (
                       SELECT id FROM events WHERE status = 'rejected' AND decided_at < ?)""",
                (cutoff_iso,))
            await self._conn.execute(
                """DELETE FROM event_proposals WHERE event_id IN (
                       SELECT id FROM events WHERE status = 'rejected' AND decided_at < ?)""",
                (cutoff_iso,))
            cursor = await self._conn.execute(
                "DELETE FROM events WHERE status = 'rejected' AND decided_at < ?", (cutoff_iso,))
            await self._conn.commit()
            return cursor.rowcount

    # -- discovery run history ----------------------------------------------

    async def record_discovery_run(
        self,
        source_key: str,
        *,
        key_id: str | None = None,
        started_at: str | None = None,
    ) -> int:
        """Insert a started row in event_discovery_runs and return its id."""
        now = started_at or _utcnow()
        async with self.db.lock:
            cursor = await self._conn.execute(
                """INSERT INTO event_discovery_runs (source_key, started_at, key_id)
                   VALUES (?, ?, ?)""",
                (clean_single_line(source_key)[:64], now, key_id),
            )
            await self._conn.commit()
            return cursor.lastrowid

    async def finish_discovery_run(
        self,
        run_id: int,
        *,
        fetched_bytes: int = 0,
        candidates: int = 0,
        queued: int = 0,
        dup_skipped: int = 0,
        offtopic_skipped: int = 0,
        key_id: str | None = None,
        error: str | None = None,
        finished_at: str | None = None,
    ) -> dict | None:
        """Finalize an event_discovery_runs row with counts and optional error."""
        done_at = finished_at or _utcnow()
        clean_err = clean_single_line(error)[:500] if error else None
        async with self.db.lock:
            await self._conn.execute(
                """UPDATE event_discovery_runs
                   SET finished_at = ?,
                       key_id = COALESCE(?, key_id),
                       fetched_bytes = ?,
                       candidates = ?,
                       queued = ?,
                       dup_skipped = ?,
                       offtopic_skipped = ?,
                       error = ?
                   WHERE id = ?""",
                (
                    done_at,
                    key_id,
                    max(0, int(fetched_bytes)),
                    max(0, int(candidates)),
                    max(0, int(queued)),
                    max(0, int(dup_skipped)),
                    max(0, int(offtopic_skipped)),
                    clean_err,
                    run_id,
                ),
            )
            await self._conn.commit()
            cur = await self._conn.execute(
                'SELECT * FROM event_discovery_runs WHERE id = ?',
                (run_id,),
            )
            row = await cur.fetchone()
            return dict(row) if row else None

    async def recent_discovery_runs(self, limit: int = 5) -> list[dict]:
        """Most recent discovery runs, newest first."""
        capped = max(1, min(int(limit), 50))
        cursor = await self._conn.execute(
            'SELECT * FROM event_discovery_runs ORDER BY id DESC LIMIT ?',
            (capped,),
        )
        return [dict(r) for r in await cursor.fetchall()]
