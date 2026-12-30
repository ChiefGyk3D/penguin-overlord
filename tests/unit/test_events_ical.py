# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Pure-Python RFC 5545 (.ics), Google Calendar URL, and Discord timestamp
helpers."""

from datetime import datetime, timezone

import pytest

from utils import events_ical as ical
from utils.events_logic import load_regions


@pytest.fixture(scope='module')
def regions():
    return load_regions()


def event(**over):
    base = dict(
        id=42, guild_id=1, title='GrrCON', topic='cyber',
        start_date='2027-09-23', end_date='2027-09-24',
        start_time=None, timezone=None, date_status='confirmed',
        city='Grand Rapids', region_code='US-MI', country_code='US',
        scope='regional', url='https://grrcon.com', notes='Great con',
        status='approved', provenance='calendar', source_url=None,
    )
    base.update(over)
    return base


def test_escape_ical_text_escapes_delimiters_and_blocks_crlf_injection():
    raw = 'Hello, world; a\\b\r\nLOCATION:Injected\x00\x07\nSecond line'
    escaped = ical.escape_ical_text(raw)
    assert '\r' not in escaped and '\n' not in escaped
    assert '\x00' not in escaped and '\x07' not in escaped
    assert escaped == r'Hello\, world\; a\\b\nLOCATION:Injected\nSecond line'


def test_fold_ical_line_folds_at_75_utf8_octets_without_splitting_chars():
    ascii_line = 'SUMMARY:' + 'A' * 160
    folded = ical.fold_ical_line(ascii_line)
    parts = folded.split('\r\n')
    assert len(parts) == 3
    assert len(parts[0].encode('utf-8')) <= 75
    for cont in parts[1:]:
        assert cont.startswith(' ')
        assert len(cont.encode('utf-8')) <= 75

    # Multibyte UTF-8 characters (3 bytes each) must fold cleanly on char boundaries.
    jp_line = 'SUMMARY:' + '会議' * 25
    jp_folded = ical.fold_ical_line(jp_line)
    for segment in jp_folded.split('\r\n'):
        assert len(segment.encode('utf-8')) <= 75
    unfolded = jp_folded.replace('\r\n ', '')
    assert unfolded == jp_line


def test_build_calendar_all_day_uses_exclusive_dtend(regions):
    stamp = datetime(2027, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
    payload = ical.build_calendar([event()], regions, dtstamp=stamp).decode('utf-8')
    assert payload.startswith('BEGIN:VCALENDAR\r\n')
    assert payload.endswith('END:VCALENDAR\r\n')
    assert 'DTSTART;VALUE=DATE:20270923\r\n' in payload
    assert 'DTEND;VALUE=DATE:20270925\r\n' in payload
    assert 'UID:event-42-guild-1@con-recon.penguin-overlord\r\n' in payload
    assert 'SUMMARY:GrrCON\r\n' in payload
    assert 'LOCATION:Grand Rapids\\, Michigan\r\n' in payload
    assert 'URL:https://grrcon.com\r\n' in payload
    assert 'STATUS:CONFIRMED\r\n' in payload


def test_build_calendar_timed_event_emits_utc_timestamps(regions):
    ev = event(start_date='2027-09-23', end_date='2027-09-23',
               start_time='09:30', timezone='America/Detroit', date_status='estimated')
    payload = ical.build_calendar([ev], regions).decode('utf-8')
    # America/Detroit is EDT (UTC-4) in September -> 09:30 local = 13:30 UTC
    assert 'DTSTART:20270923T133000Z\r\n' in payload
    assert 'DTEND:20270923T143000Z\r\n' in payload
    assert 'STATUS:TENTATIVE\r\n' in payload


def test_build_calendar_sanitizes_injection_and_unsafe_urls(regions):
    ev = event(
        title='Evil\r\nBEGIN:VEVENT\r\nSUMMARY:Injected',
        url='javascript:alert(1)',
        notes='Line 1\r\nATTENDEE:mailto:evil@example.com',
    )
    payload = ical.build_calendar([ev], regions).decode('utf-8')
    lines = payload.split('\r\n')
    assert lines.count('BEGIN:VEVENT') == 1
    assert not any(line.startswith('ATTENDEE:') for line in lines)
    assert not any(line.startswith('URL:') for line in lines)
    assert 'SUMMARY:Evil\\nBEGIN:VEVENT\\nSUMMARY:Injected' in lines


def test_discord_timestamp_valid_and_invalid_fallbacks():
    ev = event(start_date='2027-09-23', start_time='09:30', timezone='America/Detroit')
    ts = ical.discord_timestamp(ev)
    expected_unix = int(datetime(2027, 9, 23, 13, 30, tzinfo=timezone.utc).timestamp())
    assert ts == f'<t:{expected_unix}:F>'
    assert ical.discord_timestamp(event(start_time=None, timezone='America/Detroit')) is None
    assert ical.discord_timestamp(event(start_time='09:30', timezone='Mars/Olympus')) is None
    assert ical.discord_timestamp(event(start_time='25:99', timezone='UTC')) is None


def test_google_calendar_url_all_day_and_timed(regions):
    url = ical.google_calendar_url(event(), regions)
    assert url.startswith('https://calendar.google.com/calendar/render?')
    assert 'dates=20270923%2F20270925' in url
    assert 'text=GrrCON' in url

    timed = ical.google_calendar_url(
        event(start_date='2027-09-23', end_date='2027-09-23', start_time='09:30', timezone='America/Detroit'),
        regions,
    )
    assert 'dates=20270923T133000Z%2F20270923T143000Z' in timed


def test_google_calendar_url_caps_length_even_with_max_notes_and_unicode(regions):
    big = event(
        title='Security Conference ' + 'A' * 95,
        notes='Line with unicode 会議 and symbols & = ? /\n' * 15,
        url='https://example.org/' + 'x' * 220,
    )
    url = ical.google_calendar_url(big, regions)
    assert len(url) <= ical.MAX_GCAL_URL
    assert url.startswith('https://calendar.google.com/calendar/render?')


def test_timed_event_across_dst_fallback_stays_one_hour(regions):
    # 2027-11-07 is US DST fall-back day in America/Detroit.
    ev = event(start_date='2027-11-07', end_date='2027-11-07',
               start_time='01:30', timezone='America/Detroit')
    payload = ical.build_calendar([ev], regions).decode('utf-8')
    # 01:30 EDT = 05:30 UTC; +1 hour in UTC = 06:30 UTC (not 07:30 UTC).
    assert 'DTSTART:20271107T053000Z\r\n' in payload
    assert 'DTEND:20271107T063000Z\r\n' in payload


def test_empty_host_url_is_omitted_from_ics(regions):
    payload = ical.build_calendar([event(url='https://')], regions).decode('utf-8')
    assert not any(line.startswith('URL:') for line in payload.split('\r\n'))
