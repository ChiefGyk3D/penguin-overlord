# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""EventsStore against a real aiosqlite file in a temp dir. Every write
that changes state must leave an audit row; fingerprints are unique per
guild."""

import json

import pytest

from utils import database
from utils.events_store import EventsStore


@pytest.fixture
async def store(tmp_data_dir):
    database.reset_database()
    db = await database.get_database()
    yield EventsStore(db)
    await db.close()
    database.reset_database()


def event(**over):
    base = dict(
        guild_id=1, title='BSides Detroit', fingerprint='bsides detroit:2026',
        topic='cyber', start_date='2026-05-30', end_date='2026-05-30',
        start_time=None, timezone=None, date_status='confirmed',
        city='Detroit', region_code='US-MI', country_code='US', scope='regional',
        url='https://bsidesdetroit.com', notes=None, recurrence='annual',
        parent_event_id=None, status='pending', provenance='member',
        submitted_by=42, source_url=None, source_note=None,
    )
    base.update(over)
    return base


async def test_schema_is_v4_with_events_tables_and_cfp_columns(store):
    cursor = await store.db.conn.execute('SELECT version FROM schema_version')
    assert (await cursor.fetchone())['version'] == 4
    cursor = await store.db.conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")
    names = {row['name'] for row in await cursor.fetchall()}
    assert {'events', 'event_reminders', 'event_proposals', 'event_audit',
            'event_discovery_runs', 'ai_key_usage'} <= names
    col_cur = await store.db.conn.execute('PRAGMA table_info(events)')
    cols = {row[1] for row in await col_cur.fetchall()}
    assert {'cfp_url', 'cfp_close_date', 'ticket_url'} <= cols


async def test_v3_database_migrates_to_v4_preserving_existing_events(tmp_path):
    import sqlite3
    path = str(tmp_path / 'v3.db')
    conn = sqlite3.connect(path)
    conn.executescript("""
        CREATE TABLE schema_version (version INTEGER NOT NULL);
        INSERT INTO schema_version VALUES (3);
        CREATE TABLE events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            guild_id INTEGER NOT NULL,
            title TEXT NOT NULL,
            fingerprint TEXT NOT NULL,
            topic TEXT NOT NULL,
            start_date TEXT NOT NULL,
            end_date TEXT NOT NULL,
            start_time TEXT,
            timezone TEXT,
            date_status TEXT NOT NULL,
            city TEXT,
            region_code TEXT,
            country_code TEXT,
            scope TEXT NOT NULL DEFAULT 'regional',
            url TEXT,
            notes TEXT,
            recurrence TEXT NOT NULL DEFAULT 'none',
            parent_event_id INTEGER,
            status TEXT NOT NULL,
            provenance TEXT NOT NULL,
            submitted_by INTEGER,
            source_url TEXT,
            source_note TEXT,
            ai_relevance TEXT,
            review_message_id INTEGER,
            decided_by INTEGER,
            decided_at TEXT,
            reject_reason TEXT,
            last_verified_at TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        INSERT INTO events (
            guild_id, title, fingerprint, topic, start_date, end_date,
            date_status, city, region_code, country_code, scope, url,
            status, provenance, created_at, updated_at
        ) VALUES (
            1, 'Legacy Con', 'legacy con:2027', 'cyber', '2027-08-01', '2027-08-02',
            'confirmed', 'Detroit', 'US-MI', 'US', 'regional', 'https://legacy.example',
            'approved', 'calendar', '2026-12-01T00:00:00+00:00', '2026-12-01T00:00:00+00:00'
        );
    """)
    conn.commit()
    conn.close()

    db = database.ModerationDatabase(path=path)
    await db.connect()
    try:
        cur = await db.conn.execute('SELECT version FROM schema_version')
        assert (await cur.fetchone())['version'] == 4
        migrated_store = EventsStore(db)
        row = await migrated_store.get(1)
        assert row is not None and row['title'] == 'Legacy Con'
        assert row['cfp_url'] is None and row['cfp_close_date'] is None and row['ticket_url'] is None
        updated = await migrated_store.update(
            1,
            {'cfp_url': 'https://legacy.example/cfp', 'cfp_close_date': '2027-05-01',
             'ticket_url': 'https://legacy.example/tickets'},
            actor_id=7,
        )
        assert updated['cfp_url'] == 'https://legacy.example/cfp'
        assert updated['cfp_close_date'] == '2027-05-01'
        assert updated['ticket_url'] == 'https://legacy.example/tickets'
    finally:
        await db.close()


async def test_insert_returns_id_and_writes_audit(store):
    eid = await store.insert(event(), actor_id=42, action='submit')
    row = await store.get(eid)
    assert row['title'] == 'BSides Detroit' and row['status'] == 'pending'
    assert row['created_at'] and row['updated_at']
    audit = await store.audit_rows(eid)
    assert [a['action'] for a in audit] == ['submit']
    assert audit[0]['actor_id'] == 42
    assert json.loads(audit[0]['after_json'])['title'] == 'BSides Detroit'


async def test_fingerprint_is_unique_per_guild(store):
    await store.insert(event(), actor_id=42, action='submit')
    with pytest.raises(database.aiosqlite.IntegrityError):
        await store.insert(event(title='BSides Detroit 2026'), actor_id=42, action='submit')
    # Another guild may hold the same fingerprint.
    assert await store.insert(event(guild_id=2), actor_id=42, action='submit')


async def test_find_fingerprint(store):
    eid = await store.insert(event(), actor_id=42, action='submit')
    found = await store.find_fingerprint(1, 'bsides detroit:2026')
    assert found['id'] == eid
    assert await store.find_fingerprint(1, 'nothing:2026') is None


# -- listing -----------------------------------------------------------------------

async def _seed(store):
    ids = {}
    ids['grr'] = await store.insert(event(title='GrrCON', fingerprint='grrcon:2026',
                                          start_date='2026-09-24', end_date='2026-09-25',
                                          status='approved', submitted_by=None, city=None), actor_id=0, action='import')
    ids['ham'] = await store.insert(event(title='Ontario Hamfest', fingerprint='ontario hamfest:2026',
                                          topic='ham', start_date='2026-09-12', end_date='2026-09-12',
                                          region_code='CA-ON', country_code='CA', status='approved',
                                          submitted_by=None, city=None),
                                    actor_id=0, action='import')
    ids['pend'] = await store.insert(event(title='Queen City Con', fingerprint='queen city con:2026',
                                           start_date='2026-10-10', end_date='2026-10-11',
                                           region_code='US-OH'), actor_id=42, action='submit')
    ids['old'] = await store.insert(event(title='BSides SF', fingerprint='bsides sf:2026',
                                          start_date='2026-03-21', end_date='2026-03-22',
                                          region_code='US-CA', status='approved', submitted_by=None),
                                    actor_id=0, action='import')
    return ids


async def test_list_upcoming_filters_by_window_topic_and_place(store):
    await _seed(store)
    rows = await store.list_upcoming(1, today='2026-09-03', days=30)
    assert [r['title'] for r in rows] == ['Ontario Hamfest', 'GrrCON']       # pending and past excluded
    assert [r['title'] for r in await store.list_upcoming(1, today='2026-09-03', days=30, topic='ham')] == ['Ontario Hamfest']
    assert [r['title'] for r in await store.list_upcoming(1, today='2026-09-03', days=365, region_code='US-MI')] == ['GrrCON']
    assert [r['title'] for r in await store.list_upcoming(1, today='2026-09-03', days=365, country_code='CA')] == ['Ontario Hamfest']
    assert await store.list_upcoming(1, today='2026-09-03', days=5) == []


async def test_list_upcoming_online_filter_excludes_in_person_events(store):
    await store.insert(event(title='VirtualCon', fingerprint='virtualcon:2026', start_date='2026-09-24',
                             end_date='2026-09-24', status='approved', submitted_by=None,
                             region_code=None, country_code=None), actor_id=0, action='import')
    await store.insert(event(title='InPersonCon', fingerprint='inpersoncon:2026', start_date='2026-09-25',
                             end_date='2026-09-25', status='approved', submitted_by=None), actor_id=0, action='import')
    rows = await store.list_upcoming(1, today='2026-09-03', days=30, online=True)
    assert [r['title'] for r in rows] == ['VirtualCon']


async def test_search_matches_title_or_city_case_insensitively(store):
    await _seed(store)
    assert [r['title'] for r in await store.search(1, 'grr', today='2026-09-03')] == ['GrrCON']
    assert [r['title'] for r in await store.search(1, 'detroit', today='2026-09-03')] == []
    # past events are not searchable; pending ones are not either
    assert await store.search(1, 'bsides', today='2026-09-03') == []
    assert await store.search(1, 'queen', today='2026-09-03') == []


async def test_search_treats_like_wildcards_as_literal_text(store):
    # Unescaped, '%' and '_' in a member's query are LIKE wildcards, so
    # '100%' matched every title and '_' matched any single character.
    for title in ('1000 attendees', '100% Free Con', 'AB Con', 'A_B Con'):
        await store.insert(event(title=title, fingerprint=f'{title.lower()}:2026',
                                 start_date='2026-10-01', end_date='2026-10-01',
                                 status='approved'), actor_id=0, action='import')
    assert [r['title'] for r in await store.search(1, '100%', today='2026-09-03')] == ['100% Free Con']
    assert [r['title'] for r in await store.search(1, 'a_b', today='2026-09-03')] == ['A_B Con']
    assert await store.search(1, r'100\%', today='2026-09-03') == []


async def test_mine_and_open_submission_count(store):
    ids = await _seed(store)
    assert await store.count_open_submissions(1, 42) == 1
    mine = await store.mine(1, 42)
    assert [m['id'] for m in mine] == [ids['pend']]
    assert await store.decide(ids['pend'], status='rejected', moderator_id=7, reason='dupe')
    assert await store.count_open_submissions(1, 42) == 0
    assert (await store.mine(1, 42))[0]['reject_reason'] == 'dupe'


# -- decisions ---------------------------------------------------------------------

async def test_decide_is_first_click_wins(store):
    ids = await _seed(store)
    assert await store.decide(ids['pend'], status='approved', moderator_id=7) is True
    assert await store.decide(ids['pend'], status='rejected', moderator_id=8, reason='no') is False
    row = await store.get(ids['pend'])
    assert row['status'] == 'approved' and row['decided_by'] == 7 and row['decided_at']
    assert [a['action'] for a in await store.audit_rows(ids['pend'])] == ['submit', 'approve']


async def test_pending_listing_and_counts(store):
    ids = await _seed(store)
    pending = await store.list_pending(1)
    assert [p['id'] for p in pending] == [ids['pend']]
    assert await store.pending_count(1) == 1
    assert await store.counts(1) == {'approved': 3, 'pending': 1}
    await store.set_review_message(ids['pend'], 555)
    assert (await store.get(ids['pend']))['review_message_id'] == 555


async def test_cancel_only_from_approved(store):
    ids = await _seed(store)
    assert await store.cancel(ids['pend'], moderator_id=7, reason='x') is False
    assert await store.cancel(ids['grr'], moderator_id=7, reason='venue lost') is True
    row = await store.get(ids['grr'])
    assert row['status'] == 'cancelled' and row['reject_reason'] == 'venue lost'
    assert (await store.audit_rows(ids['grr']))[-1]['action'] == 'cancel'


async def test_update_records_before_and_after(store):
    ids = await _seed(store)
    row = await store.update(ids['grr'], {'city': 'Grand Rapids', 'end_date': '2026-09-26'}, actor_id=7)
    assert row['city'] == 'Grand Rapids' and row['end_date'] == '2026-09-26'
    last = (await store.audit_rows(ids['grr']))[-1]
    assert last['action'] == 'edit'
    assert json.loads(last['before_json'])['end_date'] == '2026-09-25'
    assert json.loads(last['after_json'])['end_date'] == '2026-09-26'
    assert await store.update(9999, {'city': 'x'}, actor_id=7) is None


# -- reminders ---------------------------------------------------------------------

async def test_reminder_window_posts_once_ever(store):
    ids = await _seed(store)
    rid = await store.claim_reminder(ids['grr'], '30', channel_id=99)
    assert rid
    assert await store.claim_reminder(ids['grr'], '30', channel_id=99) is None
    await store.mark_reminder_sent(rid, message_id=123, roles_mentioned='Cybersecurity Events, Michigan')
    assert await store.dated_reminder_sent(ids['grr']) is True
    assert await store.claim_reminder(ids['grr'], '7', channel_id=99)


async def test_released_reminder_can_be_claimed_again(store):
    ids = await _seed(store)
    rid = await store.claim_reminder(ids['grr'], '7', channel_id=99)
    await store.release_reminder(rid)
    assert await store.dated_reminder_sent(ids['grr']) is False
    assert await store.claim_reminder(ids['grr'], '7', channel_id=99)


async def _age_claim(store, reminder_id, expression="datetime('now', '-7 hours')"):
    """Backdate a claim so the reaper's six hour floor is behind it."""
    await store.db.conn.execute(
        f'UPDATE event_reminders SET claimed_at = {expression} WHERE id = ?', (reminder_id,))
    await store.db.conn.commit()


async def test_release_unposted_claims_drops_only_the_unsent_ones(store):
    ids = await _seed(store)
    orphan = await store.claim_reminder(ids['grr'], '30', channel_id=99)     # never followed by a send
    await _age_claim(store, orphan)
    sent = await store.claim_reminder(ids['grr'], '7', channel_id=99)
    await _age_claim(store, sent)
    await store.mark_reminder_sent(sent, message_id=1, roles_mentioned='')
    assert await store.release_unposted_claims() == 1
    assert await store.claim_reminder(ids['grr'], '30', channel_id=99) is not None   # freed, reclaimable
    assert orphan   # sanity: the claim really was taken before the release
    assert await store.dated_reminder_sent(ids['grr']) is True                       # the sent one survives


async def test_release_unposted_claims_spares_a_claim_the_poster_may_still_be_using(store):
    # The reaper and the poster can run in the same minute
    # (EVENTS_POST_AT=03:00 puts them on top of each other), so a claim
    # younger than six hours belongs to a send that may still be in
    # flight; only a claim old enough to be a crash survivor is freed.
    ids = await _seed(store)
    fresh = await store.claim_reminder(ids['grr'], '30', channel_id=99)
    assert await store.release_unposted_claims() == 0
    assert await store.claim_reminder(ids['grr'], '30', channel_id=99) is None   # still held
    await _age_claim(store, fresh)
    assert await store.release_unposted_claims() == 1
    assert await store.claim_reminder(ids['grr'], '30', channel_id=99) is not None


async def test_changed_window_does_not_count_as_dated(store):
    ids = await _seed(store)
    rid = await store.claim_reminder(ids['grr'], 'changed', channel_id=99)
    await store.mark_reminder_sent(rid, message_id=1, roles_mentioned='')
    assert await store.dated_reminder_sent(ids['grr']) is False


async def test_dated_reminder_sent_ignores_a_scoped_changed_window(store):
    # A second schedule change scopes its claim to the new date
    # ('changed:2026-10-02') so it is not swallowed by the UNIQUE index on
    # the first 'changed' claim; dated_reminder_sent must not mistake that
    # scoped window for a 30/7/1 reminder having gone out.
    ids = await _seed(store)
    rid = await store.claim_reminder(ids['grr'], 'changed:2026-10-02', channel_id=99)
    await store.mark_reminder_sent(rid, message_id=1, roles_mentioned='')
    assert await store.dated_reminder_sent(ids['grr']) is False


async def test_dated_reminder_sent_accepts_custom_numeric_windows(store):
    ids = await _seed(store)
    rid = await store.claim_reminder(ids['grr'], '14', channel_id=99)
    await store.mark_reminder_sent(rid, message_id=1, roles_mentioned='')
    assert await store.dated_reminder_sent(ids['grr']) is True
    assert await store.dated_reminder_sent(ids['grr'], windows=(14, 3)) is True
    assert await store.dated_reminder_sent(ids['grr'], windows=(30, 7, 1)) is False
    assert await store.dated_reminder_sent(ids['grr'], windows=()) is False
    # Non-numeric windows like digest or cancelled never match.
    rid_cancel = await store.claim_reminder(ids['ham'], 'cancelled', channel_id=99)
    await store.mark_reminder_sent(rid_cancel, message_id=2, roles_mentioned='')
    rid_digest = await store.claim_reminder(ids['ham'], 'digest:2026-09-07', channel_id=99)
    await store.mark_reminder_sent(rid_digest, message_id=3, roles_mentioned='')
    assert await store.dated_reminder_sent(ids['ham']) is False


async def test_approved_between_spans_guilds(store):
    await _seed(store)
    await store.insert(event(guild_id=2, title='Other', fingerprint='other:2026',
                             start_date='2026-09-20', end_date='2026-09-20', status='approved'),
                       actor_id=0, action='import')
    rows = await store.approved_between('2026-09-03', '2026-10-03')
    assert [r['title'] for r in rows] == ['Ontario Hamfest', 'Other', 'GrrCON']


# -- sweep -------------------------------------------------------------------------

async def test_retire_ended_and_rollover_flag(store):
    ids = await _seed(store)
    retired = await store.retire_ended('2026-09-03')
    assert [r['id'] for r in retired] == [ids['old']]
    assert (await store.get(ids['old']))['status'] == 'retired'
    assert (await store.audit_rows(ids['old']))[-1]['action'] == 'retire'
    assert await store.has_rollover(ids['old']) is False
    await store.insert(event(title='BSides SF', fingerprint='bsides sf:2027', start_date='2027-03-20',
                             end_date='2027-03-21', parent_event_id=ids['old'], provenance='rollover',
                             date_status='estimated'), actor_id=0, action='rollover')
    assert await store.has_rollover(ids['old']) is True
    assert await store.retire_ended('2026-09-03') == []


async def test_expire_pending_leaves_rollover_rows_pending(store):
    # A rollover is the calendar's own next-year row, not a member's
    # forgotten suggestion: expiring it drops the annual event for good,
    # because the parent is already retired and has_rollover still sees
    # the rejected child.
    ids = await _seed(store)
    rollover = await store.insert(
        event(title='BSides SF', fingerprint='bsides sf:2027', start_date='2027-03-20',
              end_date='2027-03-21', provenance='rollover', submitted_by=None,
              parent_event_id=ids['old'], date_status='estimated'),
        actor_id=0, action='rollover')
    assert await store.expire_pending('2999-01-01T00:00:00+00:00') == [ids['pend']]
    assert (await store.get(rollover))['status'] == 'pending'


async def test_expire_pending_and_purge_rejected(store):
    ids = await _seed(store)
    assert await store.expire_pending('2020-01-01T00:00:00+00:00') == []
    expired = await store.expire_pending('2999-01-01T00:00:00+00:00')
    assert expired == [ids['pend']]
    row = await store.get(ids['pend'])
    assert row['status'] == 'rejected' and row['reject_reason'] == 'expired' and row['decided_by'] == 0
    assert await store.purge_rejected('2020-01-01T00:00:00+00:00') == 0
    assert await store.purge_rejected('2999-01-01T00:00:00+00:00') == 1
    assert await store.get(ids['pend']) is None
    assert len(await store.audit_rows(ids['pend'])) == 2      # the trail outlives the row


async def test_purge_rejected_takes_the_reminder_rows_with_it(store):
    # PRAGMA foreign_keys is off, so a reminder row survived its event and
    # kept the id claimed: a later event reusing that rowid would look as
    # though its reminders had already gone out.
    ids = await _seed(store)
    kept = await store.insert(event(fingerprint='kept:2026', status='approved'),
                              actor_id=0, action='import')
    await store.claim_reminder(kept, '30', 5000)
    await store.expire_pending('2999-01-01T00:00:00+00:00')
    doomed = ids['pend']
    await store.claim_reminder(doomed, '30', 5000)
    await store.claim_reminder(doomed, '7', 5000)
    assert await store.purge_rejected('2999-01-01T00:00:00+00:00') == 1
    cursor = await store.db.conn.execute('SELECT event_id FROM event_reminders ORDER BY id')
    assert [r['event_id'] for r in await cursor.fetchall()] == [kept]


# -- discovery lookups ---------------------------------------------------------------

async def test_find_source_note_returns_the_latest_edition(store):
    old = await store.insert(event(title='DEF CON 33', fingerprint='def con:2025', start_date='2025-08-07',
                                   end_date='2025-08-10', status='retired', source_note='ht:DEFCON'),
                             actor_id=0, action='import')
    new = await store.insert(event(title='DEF CON 34', fingerprint='def con:2026', start_date='2026-08-06',
                                   end_date='2026-08-09', source_note='ht:DEFCON'),
                             actor_id=0, action='import')
    found = await store.find_source_note(1, 'ht:DEFCON')
    assert found['id'] == new and found['id'] != old
    assert await store.find_source_note(1, 'ht:NOPE') is None
    assert await store.find_source_note(2, 'ht:DEFCON') is None


async def test_update_records_the_caller_action_in_the_audit_trail(store):
    event_id = await store.insert(event(), actor_id=0, action='import')
    await store.update(event_id, {'source_url': 'https://hackertracker.app/X', 'source_note': 'ht:X'},
                       actor_id=0, action='hackertracker_link')
    actions = [r['action'] for r in await store.audit_rows(event_id)]
    assert actions[-1] == 'hackertracker_link'
    await store.update(event_id, {'notes': 'n'}, actor_id=0)
    assert (await store.audit_rows(event_id))[-1]['action'] == 'edit'


async def test_last_audit_returns_the_newest_row_for_one_action(store):
    event_id = await store.insert(event(), actor_id=0, action='import')
    assert await store.last_audit(event_id, 'hackertracker_mismatch') is None
    await store.audit(event_id, 0, 'hackertracker_mismatch', None, {'start_date': '2026-10-01', 'end_date': '2026-10-02'})
    await store.audit(event_id, 0, 'hackertracker_mismatch', None, {'start_date': '2026-10-03', 'end_date': '2026-10-04'})
    last = await store.last_audit(event_id, 'hackertracker_mismatch')
    assert last['after'] == {'start_date': '2026-10-03', 'end_date': '2026-10-04'}


async def test_confirm_dates_is_atomic_and_rejects_inactive_rows(store):
    await _seed(store)
    eid = await store.insert(event(title='Estimated Con', fingerprint='estimated con:2026',
                                   date_status='estimated', status='pending'),
                             actor_id=0, action='rollover')
    outcome, row = await store.confirm_dates(eid, moderator_id=7)
    assert outcome == 'confirmed' and row['date_status'] == 'confirmed'
    assert (await store.audit_rows(eid))[-1]['action'] == 'confirm'
    assert (await store.confirm_dates(eid, moderator_id=7))[0] == 'already_confirmed'

    # Rejected row cannot be confirmed even if estimated.
    rej_id = await store.insert(event(title='Rejected Est', fingerprint='rejected est:2026',
                                      date_status='estimated', status='pending'),
                                actor_id=42, action='submit')
    await store.decide(rej_id, status='rejected', moderator_id=7, reason='no')
    outcome, row = await store.confirm_dates(rej_id, moderator_id=8)
    assert outcome == 'inactive' and row['status'] == 'rejected'
    assert (await store.get(rej_id))['date_status'] == 'estimated'
    assert (await store.confirm_dates(99999, moderator_id=7)) == ('missing', None)


# -- verification, proposals, and CFP queries ---------------------------------

async def test_due_for_verification_prioritizes_estimated_and_respects_stale_days(store):
    from datetime import datetime, timezone
    now = datetime(2026, 9, 3, 12, 0, tzinfo=timezone.utc)
    confirmed_id = await store.insert(
        event(title='Confirmed Con', fingerprint='confirmed con:2026', start_date='2026-10-01',
              end_date='2026-10-02', status='approved', date_status='confirmed'),
        actor_id=0, action='import',
    )
    estimated_id = await store.insert(
        event(title='Estimated Con', fingerprint='estimated con:2026', start_date='2026-11-01',
              end_date='2026-11-02', status='approved', date_status='estimated'),
        actor_id=0, action='import',
    )
    fresh_id = await store.insert(
        event(title='Fresh Con', fingerprint='fresh con:2026', start_date='2026-10-15',
              end_date='2026-10-15', status='approved', last_verified_at='2026-08-20T00:00:00+00:00'),
        actor_id=0, action='import',
    )
    no_url_id = await store.insert(
        event(title='No URL Con', fingerprint='no url con:2026', start_date='2026-10-20',
              end_date='2026-10-20', status='approved', url=None),
        actor_id=0, action='import',
    )
    due = await store.due_for_verification(limit=25, stale_days=30, today='2026-09-03', now=now)
    assert [r['id'] for r in due] == [estimated_id, confirmed_id]
    assert fresh_id not in [r['id'] for r in due]
    assert no_url_id not in [r['id'] for r in due]

    marked = await store.mark_verified(confirmed_id)
    assert marked['last_verified_at'] is not None
    assert (await store.audit_rows(confirmed_id))[-1]['action'] == 'verify_match'


async def test_proposals_insert_dedupe_and_atomic_apply_and_ignore(store):
    eid = await store.insert(
        event(title='GrrCON', fingerprint='grrcon:2026', start_date='2026-09-24', end_date='2026-09-25',
              status='approved', date_status='estimated'),
        actor_id=0, action='import',
    )
    pid = await store.insert_proposal(
        eid,
        {'start_date': '2026-09-25', 'end_date': '2026-09-26',
         'cfp_url': 'https://grrcon.com/cfp', 'cfp_close_date': '2026-07-01',
         'ticket_url': 'https://grrcon.com/tickets', '_source': 'jsonld'},
    )
    assert pid is not None
    # Identical open proposal is deduplicated even if display metadata differs.
    dup = await store.insert_proposal(
        eid,
        {'start_date': '2026-09-25', 'end_date': '2026-09-26',
         'cfp_url': 'https://grrcon.com/cfp', 'cfp_close_date': '2026-07-01',
         'ticket_url': 'https://grrcon.com/tickets', '_source': 'remote_ai'},
    )
    assert dup is None
    await store.set_proposal_review_message(pid, 7777)
    loaded = await store.get_proposal(pid)
    assert loaded['review_message_id'] == 7777 and loaded['status'] == 'open'
    assert loaded['proposed']['cfp_close_date'] == '2026-07-01'

    decided, prop, after = await store.decide_proposal(pid, 'apply', actor_id=7)
    assert decided is True
    assert prop['status'] == 'applied' and prop['decided_by'] == 7
    assert after['start_date'] == '2026-09-25' and after['end_date'] == '2026-09-26'
    assert after['date_status'] == 'confirmed'
    assert after['cfp_url'] == 'https://grrcon.com/cfp'
    assert after['cfp_close_date'] == '2026-07-01'
    assert after['ticket_url'] == 'https://grrcon.com/tickets'
    assert after['last_verified_at'] is not None
    assert [a['action'] for a in await store.audit_rows(eid)] == ['import', 'verify_propose', 'apply']

    # Second click on already-decided proposal is atomic no-op.
    decided2, prop2, _ = await store.decide_proposal(pid, 'ignore', actor_id=8)
    assert decided2 is False and prop2['status'] == 'applied' and prop2['decided_by'] == 7

    # Ignore path leaves event untouched and writes 'ignore' audit.
    pid2 = await store.insert_proposal(eid, {'start_date': '2026-10-01', 'end_date': '2026-10-02'})
    assert pid2 is not None
    decided3, prop3, unchanged = await store.decide_proposal(pid2, 'ignore', actor_id=9)
    assert decided3 is True and prop3['status'] == 'ignored'
    assert unchanged['start_date'] == '2026-09-25'
    assert (await store.audit_rows(eid))[-1]['action'] == 'ignore'


async def test_proposal_apply_recomputes_fingerprint_and_rolls_back_on_collision(store):
    first = await store.insert(
        event(title='Alpha Con', fingerprint='alpha con:2026', start_date='2026-09-01',
              end_date='2026-09-02', status='approved'),
        actor_id=0, action='import',
    )
    await store.insert(
        event(title='Alpha Con', fingerprint='alpha con:2027', start_date='2027-09-01',
              end_date='2027-09-02', status='approved'),
        actor_id=0, action='import',
    )
    pid = await store.insert_proposal(first, {'start_date': '2027-09-10', 'end_date': '2027-09-11'})
    with pytest.raises(database.aiosqlite.IntegrityError):
        await store.decide_proposal(pid, 'apply', actor_id=7)
    # Rolled back cleanly: proposal stays open and original event is untouched.
    assert (await store.get_proposal(pid))['status'] == 'open'
    assert (await store.get(first))['start_date'] == '2026-09-01'


async def test_find_source_note_matches_annotated_inferred_location_notes(store):
    eid = await store.insert(
        event(title='BSides Detroit', fingerprint='bsides detroit:2026',
              source_note='ht:BSIDESDET2026 | auto-inferred location - verify'),
        actor_id=0, action='discover',
    )
    found = await store.find_source_note(1, 'ht:BSIDESDET2026')
    assert found is not None and found['id'] == eid


async def test_cfps_closing_between_returns_only_approved_in_window(store):
    in_win = await store.insert(
        event(title='Open CFP Con', fingerprint='open cfp:2026', status='approved',
              start_date='2026-11-01', end_date='2026-11-02',
              cfp_url='https://example.org/cfp', cfp_close_date='2026-09-10'),
        actor_id=0, action='import',
    )
    await store.insert(
        event(title='Pending CFP Con', fingerprint='pending cfp:2026', status='pending',
              start_date='2026-11-05', end_date='2026-11-06', cfp_close_date='2026-09-10'),
        actor_id=42, action='submit',
    )
    await store.insert(
        event(title='Late CFP Con', fingerprint='late cfp:2026', status='approved',
              start_date='2026-12-01', end_date='2026-12-02', cfp_close_date='2026-10-15'),
        actor_id=0, action='import',
    )
    rows = await store.cfps_closing_between('2026-09-03', '2026-09-17')
    assert [r['id'] for r in rows] == [in_win]


async def test_open_proposals_do_not_starve_due_and_ignored_proposals_do_not_respam(store):
    from datetime import datetime, timezone
    now = datetime(2026, 9, 3, 12, 0, tzinfo=timezone.utc)
    eid = await store.insert(
        event(title='Alpha Con', fingerprint='alpha con:2026', start_date='2026-10-01',
              end_date='2026-10-02', status='approved'),
        actor_id=0, action='import',
    )
    pid = await store.insert_proposal(eid, {'start_date': '2026-10-05', 'end_date': '2026-10-06'})
    assert pid is not None
    # Fresh open proposal excludes the event from due_for_verification so it cannot starve others.
    due = await store.due_for_verification(limit=25, stale_days=30, today='2026-09-03', now=now)
    assert eid not in [r['id'] for r in due]

    # Ignoring stamps last_verified_at and prevents re-inserting the same proposal payload.
    decided, prop, _ = await store.decide_proposal(pid, 'ignore', actor_id=7)
    assert decided is True and prop['status'] == 'ignored'
    assert (await store.get(eid))['last_verified_at'] is not None
    assert await store.insert_proposal(eid, {'start_date': '2026-10-05', 'end_date': '2026-10-06'}) is None

    # A genuinely different proposal payload still inserts.
    pid2 = await store.insert_proposal(eid, {'start_date': '2026-10-08', 'end_date': '2026-10-09'})
    assert pid2 is not None

    # mark_verified atomically supersedes any obsolete open proposal.
    await store.mark_verified(eid)
    assert (await store.get_proposal(pid2))['status'] == 'ignored'


async def test_decide_proposal_refuses_inactive_event_and_rolls_back_on_failure(store):
    eid = await store.insert(
        event(title='Retired Con', fingerprint='retired con:2026', start_date='2026-10-01',
              end_date='2026-10-02', status='approved'),
        actor_id=0, action='import',
    )
    pid = await store.insert_proposal(eid, {'start_date': '2026-10-05', 'end_date': '2026-10-06'})
    await store.cancel(eid, moderator_id=7, reason='cancelled')
    decided, prop, row = await store.decide_proposal(pid, 'apply', actor_id=7)
    assert decided is False and prop['status'] == 'open' and row['status'] == 'cancelled'
    assert row['start_date'] == '2026-10-01'


# -- discovery runs & fuzzy merge (#291) --------------------------------------

async def test_discovery_runs_persistence_and_recent_ordering(store):
    ids = []
    for idx, src in enumerate(('hackertracker', 'infosecmap', 'bsides', 'arrl_hamfests', 'foss_events', 'extra')):
        rid = await store.record_discovery_run(src, key_id='abcd1234' if idx == 5 else None)
        await store.finish_discovery_run(
            rid,
            fetched_bytes=1000 * (idx + 1),
            candidates=10 + idx,
            queued=idx,
            dup_skipped=2,
            offtopic_skipped=1 if idx % 2 else 0,
            error='HTTP 503\nService Unavailable' if idx == 4 else None,
        )
        ids.append(rid)

    recent = await store.recent_discovery_runs(limit=5)
    assert len(recent) == 5
    assert [r['id'] for r in recent] == list(reversed(ids[-5:]))
    assert recent[0]['source_key'] == 'extra' and recent[0]['key_id'] == 'abcd1234'
    assert recent[1]['source_key'] == 'foss_events'
    assert recent[1]['error'] == 'HTTP 503 Service Unavailable'
    assert recent[1]['fetched_bytes'] == 5000 and recent[1]['queued'] == 4


async def test_merge_into_existing_backfills_missing_metadata_and_audits(store):
    target_id = await store.insert(
        event(title='BSides San Francisco 2027', fingerprint='bsides san francisco:2027',
              start_date='2027-03-20', end_date='2027-03-21', status='approved',
              url='https://bsidessf.org', cfp_url=None, ticket_url=None),
        actor_id=0, action='import',
    )
    pending_id = await store.insert(
        event(title='BSidesSF 2027', fingerprint='bsidessf:2027',
              start_date='2027-03-20', end_date='2027-03-21', status='pending',
              provenance='ai', url='https://other.example.org',
              cfp_url='https://bsidessf.org/cfp', cfp_close_date='2027-01-15',
              ticket_url='https://bsidessf.org/tickets',
              source_url='https://infosecmap.com/', source_note='discovery:infosecmap'),
        actor_id=0, action='discover',
    )

    cands = await store.list_candidates_for_dedupe(1, year=2027)
    assert {r['id'] for r in cands} == {target_id, pending_id}

    merged, after_pending, after_target = await store.merge_into_existing(
        pending_id, target_id, moderator_id=77
    )
    assert merged is True
    assert after_pending['status'] == 'rejected'
    assert after_pending['reject_reason'] == f'Merged into #{target_id}'
    # Existing target URL is preserved while empty CFP/ticket/source fields are backfilled.
    assert after_target['url'] == 'https://bsidessf.org'
    assert after_target['cfp_url'] == 'https://bsidessf.org/cfp'
    assert after_target['cfp_close_date'] == '2027-01-15'
    assert after_target['ticket_url'] == 'https://bsidessf.org/tickets'
    assert (await store.audit_rows(pending_id))[-1]['action'] == 'merge'
    assert (await store.audit_rows(target_id))[-1]['action'] == 'merge'

    # Second merge attempt is a clean no-op.
    merged_again, _, _ = await store.merge_into_existing(pending_id, target_id, moderator_id=77)
    assert merged_again is False


async def test_merge_refuses_rejected_or_cancelled_target_and_strips_inferred_note(store):
    rejected_target = await store.insert(
        event(title='Old Con', fingerprint='old con:2027', start_date='2027-05-01',
              end_date='2027-05-01', status='rejected'),
        actor_id=7, action='reject',
    )
    cancelled_target = await store.insert(
        event(title='Can Con', fingerprint='can con:2027', start_date='2027-05-02',
              end_date='2027-05-02', status='cancelled'),
        actor_id=7, action='cancel',
    )
    approved_target = await store.insert(
        event(title='Good Con', fingerprint='good con:2027', start_date='2027-05-03',
              end_date='2027-05-03', status='approved', source_note=None),
        actor_id=7, action='import',
    )
    pending_id = await store.insert(
        event(title='Good Con Detroit', fingerprint='good con detroit:2027',
              start_date='2027-05-03', end_date='2027-05-03', status='pending',
              source_note='discovery:infosecmap | auto-inferred location - verify'),
        actor_id=0, action='discover',
    )

    ok_rej, _, _ = await store.merge_into_existing(pending_id, rejected_target, moderator_id=77)
    assert ok_rej is False
    ok_can, _, _ = await store.merge_into_existing(pending_id, cancelled_target, moderator_id=77)
    assert ok_can is False
    assert (await store.get(pending_id))['status'] == 'pending'

    ok_app, _, after_target = await store.merge_into_existing(pending_id, approved_target, moderator_id=77)
    assert ok_app is True
    assert after_target['source_note'] == 'discovery:infosecmap'
