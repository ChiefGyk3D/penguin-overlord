# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Pure-Python RFC 5545 (.ics) export, Google Calendar deep links, and
native Discord timestamp helpers for Con Recon. Zero external dependencies."""

import re
from datetime import date, datetime, timedelta, timezone
from typing import Mapping, Optional, Sequence
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from utils.events_logic import TOPIC_LABELS, clean_http_url

_TIME_RE = re.compile(r'^(\d{2}):(\d{2})(?::(\d{2}))?$')
# Control characters excluding \n and \r (handled explicitly) and \t (replaced with space).
_CONTROL_RE = re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]')
_MAX_OCTETS = 75
MAX_GCAL_URL = 600


def _strip_controls(text: str) -> str:
    """Remove ASCII control characters and normalize line endings to LF."""
    cleaned = (text or '').replace('\r\n', '\n').replace('\r', '\n').replace('\t', ' ')
    return _CONTROL_RE.sub('', cleaned)


def escape_ical_text(text: str) -> str:
    """Escape a TEXT property value per RFC 5545 section 3.3.11.
    Control characters are stripped first so untrusted input cannot inject
    CRLF line breaks or forged VEVENT properties."""
    cleaned = _strip_controls(text)
    cleaned = cleaned.replace('\\', '\\\\')
    cleaned = cleaned.replace(';', r'\;')
    cleaned = cleaned.replace(',', r'\,')
    cleaned = cleaned.replace('\n', r'\n')
    return cleaned


def fold_ical_line(line: str) -> str:
    """Fold one iCalendar content line at 75 UTF-8 octets per RFC 5545
    section 3.1, without splitting multibyte UTF-8 characters."""
    safe = _strip_controls(line).replace('\n', ' ')
    encoded = safe.encode('utf-8')
    if len(encoded) <= _MAX_OCTETS:
        return safe
    chunks: list[str] = []
    current: list[str] = []
    budget = _MAX_OCTETS
    used = 0
    for ch in safe:
        ch_len = len(ch.encode('utf-8'))
        if used + ch_len > budget and current:
            chunks.append(''.join(current))
            current = [ch]
            budget = _MAX_OCTETS - 1    # continuation line starts with one space byte
            used = ch_len
        else:
            current.append(ch)
            used += ch_len
    if current:
        chunks.append(''.join(current))
    return '\r\n '.join(chunks)


def _safe_http_url(url: Optional[str]) -> Optional[str]:
    return clean_http_url(url)


def event_start_datetime(event: Mapping) -> Optional[datetime]:
    """Return a timezone-aware start datetime when both a valid start_time
    (HH:MM or HH:MM:SS) and a valid IANA timezone are set on the event."""
    start_time = (event.get('start_time') or '').strip()
    tz_name = (event.get('timezone') or '').strip()
    if not start_time or not tz_name:
        return None
    match = _TIME_RE.match(start_time)
    if not match:
        return None
    hour, minute, second = int(match.group(1)), int(match.group(2)), int(match.group(3) or 0)
    if not (0 <= hour <= 23 and 0 <= minute <= 59 and 0 <= second <= 59):
        return None
    try:
        tz = ZoneInfo(tz_name)
        start_day = date.fromisoformat(event['start_date'])
    except Exception:
        return None
    return datetime(start_day.year, start_day.month, start_day.day, hour, minute, second, tzinfo=tz)


def discord_timestamp(event: Mapping, *, style: str = 'F') -> Optional[str]:
    """Native Discord timestamp <t:unix:F> when start_time and timezone are
    valid, or None when absent/invalid."""
    dt = event_start_datetime(event)
    if dt is None:
        return None
    return f'<t:{int(dt.timestamp())}:{style}>'


def _event_location_text(event: Mapping, regions) -> str:
    parts = [event.get('city') or '']
    if event.get('region_code'):
        parts.append(regions.name(event['region_code']) or '')
    elif event.get('country_code'):
        parts.append(regions.name(event['country_code']) or '')
    return ', '.join(p for p in parts if p)


def _timed_bounds_utc(event: Mapping) -> Optional[tuple[datetime, datetime]]:
    start_dt = event_start_datetime(event)
    if start_dt is None:
        return None
    start_utc = start_dt.astimezone(timezone.utc)
    end_day = date.fromisoformat(event['end_date'])
    if end_day > start_dt.date():
        end_dt = datetime(end_day.year, end_day.month, end_day.day, 23, 59, 59, tzinfo=start_dt.tzinfo)
        end_utc = end_dt.astimezone(timezone.utc)
    else:
        # Compute 1-hour duration in UTC so DST fall-back does not stretch it to 2 hours.
        end_utc = start_utc + timedelta(hours=1)
    return start_utc, end_utc


def _description_text(event: Mapping) -> str:
    parts: list[str] = []
    topic_label = TOPIC_LABELS.get(event.get('topic') or '', 'Other')
    parts.append(f'Topic: {topic_label}')
    if event.get('date_status') == 'estimated':
        parts.append('Dates: Estimated (subject to organizer confirmation)')
    if event.get('notes'):
        parts.append(str(event['notes']))
    safe_url = _safe_http_url(event.get('url'))
    if safe_url:
        parts.append(f'Website: {safe_url}')
    if event.get('provenance') == 'hackertracker':
        ht_url = _safe_http_url(event.get('source_url'))
        if ht_url:
            parts.append(f'Hacker Tracker: {ht_url}')
    return '\n'.join(parts)


def _encode_gcal_url(text: str, dates_param: str, location: str, details: str) -> str:
    params = {'action': 'TEMPLATE', 'text': text, 'dates': dates_param}
    if location:
        params['location'] = location
    if details:
        params['details'] = details
    return f'https://calendar.google.com/calendar/render?{urlencode(params)}'


def google_calendar_url(event: Mapping, regions, *, max_length: int = MAX_GCAL_URL) -> str:
    """Build a bounded Google Calendar template URL for one event so
    Markdown links always fit safely inside Discord's 1024-char field cap."""
    bounds = _timed_bounds_utc(event)
    if bounds is not None:
        start_utc, end_utc = bounds
        dates_param = f"{start_utc:%Y%m%dT%H%M%SZ}/{end_utc:%Y%m%dT%H%M%SZ}"
    else:
        start = date.fromisoformat(event['start_date'])
        end_excl = date.fromisoformat(event['end_date']) + timedelta(days=1)
        dates_param = f'{start:%Y%m%d}/{end_excl:%Y%m%d}'
    text = _strip_controls(str(event.get('title') or '')).replace('\n', ' ').strip()
    location = _strip_controls(_event_location_text(event, regions)).replace('\n', ' ').strip()
    details = _strip_controls(_description_text(event))
    url = _encode_gcal_url(text, dates_param, location, details)
    if len(url) <= max_length:
        return url
    # Trim details first via binary search so title and location stay intact.
    lo, hi = 0, len(details)
    best_details = ''
    while lo <= hi:
        mid = (lo + hi) // 2
        candidate = (details[:mid].rstrip() + '...') if mid > 0 and mid < len(details) else details[:mid]
        if len(_encode_gcal_url(text, dates_param, location, candidate)) <= max_length:
            best_details = candidate
            lo = mid + 1
        else:
            hi = mid - 1
    url = _encode_gcal_url(text, dates_param, location, best_details)
    if len(url) <= max_length:
        return url
    # Fallback for extreme multibyte titles/locations: trim location, then title.
    url = _encode_gcal_url(text, dates_param, location[:80], '')
    if len(url) <= max_length:
        return url
    url = _encode_gcal_url(text[:60], dates_param, '', '')
    if len(url) <= max_length:
        return url
    lo, hi = 0, len(text)
    best_text = ''
    while lo <= hi:
        mid = (lo + hi) // 2
        if len(_encode_gcal_url(text[:mid], dates_param, '', '')) <= max_length:
            best_text = text[:mid]
            lo = mid + 1
        else:
            hi = mid - 1
    return _encode_gcal_url(best_text, dates_param, '', '')


def build_calendar(events: Sequence[Mapping], regions, *,
                   cal_name: str = 'Con Recon Events',
                   dtstamp: Optional[datetime] = None) -> bytes:
    """Render a sequence of events as a valid UTF-8 RFC 5545 .ics payload."""
    stamp = (dtstamp or datetime.now(timezone.utc)).astimezone(timezone.utc)
    stamp_str = stamp.strftime('%Y%m%dT%H%M%SZ')
    lines = [
        'BEGIN:VCALENDAR',
        'VERSION:2.0',
        'PRODID:-//ChiefGyk3D//Penguin Overlord Con Recon//EN',
        'CALSCALE:GREGORIAN',
        'METHOD:PUBLISH',
        f'X-WR-CALNAME:{escape_ical_text(cal_name)}',
    ]
    for event in events:
        lines.append('BEGIN:VEVENT')
        lines.append(f"UID:event-{event['id']}-guild-{event['guild_id']}@con-recon.penguin-overlord")
        lines.append(f'DTSTAMP:{stamp_str}')
        bounds = _timed_bounds_utc(event)
        if bounds is not None:
            start_utc, end_utc = bounds
            lines.append(f"DTSTART:{start_utc:%Y%m%dT%H%M%SZ}")
            lines.append(f"DTEND:{end_utc:%Y%m%dT%H%M%SZ}")
        else:
            start = date.fromisoformat(event['start_date'])
            end_excl = date.fromisoformat(event['end_date']) + timedelta(days=1)
            lines.append(f'DTSTART;VALUE=DATE:{start:%Y%m%d}')
            lines.append(f'DTEND;VALUE=DATE:{end_excl:%Y%m%d}')
        lines.append(f"SUMMARY:{escape_ical_text(str(event.get('title') or ''))}")
        loc = _event_location_text(event, regions)
        if loc:
            lines.append(f'LOCATION:{escape_ical_text(loc)}')
        topic_label = TOPIC_LABELS.get(event.get('topic') or '', 'Other')
        lines.append(f'CATEGORIES:{escape_ical_text(topic_label)}')
        desc = _description_text(event)
        if desc:
            lines.append(f'DESCRIPTION:{escape_ical_text(desc)}')
        safe_url = _safe_http_url(event.get('url'))
        if safe_url:
            lines.append(f'URL:{safe_url}')
        if event.get('status') == 'cancelled':
            lines.append('STATUS:CANCELLED')
        elif event.get('date_status') == 'estimated':
            lines.append('STATUS:TENTATIVE')
        else:
            lines.append('STATUS:CONFIRMED')
        lines.append('END:VEVENT')
    lines.append('END:VCALENDAR')
    folded = [fold_ical_line(line) for line in lines]
    return ('\r\n'.join(folded) + '\r\n').encode('utf-8')
