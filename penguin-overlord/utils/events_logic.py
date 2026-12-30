# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Pure decisions for the events system: no Discord, no database.

Everything time-related takes an explicit `today` so tests pin the clock.
"Today" for reminder math is the calendar date in EVENTS_TIMEZONE, not the
event's own zone: a Saturday con gets its reminder on the same Eastern
morning wherever it is.
"""

import calendar
import json
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Mapping, Optional, Sequence
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

_ASSETS = Path(__file__).resolve().parent.parent / 'assets' / 'events'

TOPICS = ('cyber', 'ham', 'foss', 'other')
TOPIC_LABELS = {'cyber': 'Cybersecurity', 'ham': 'Ham Radio', 'foss': 'FOSS', 'other': 'Other'}
TOPIC_ROLES = {'cyber': 'Cybersecurity Events', 'ham': 'Ham Radio Events', 'foss': 'FOSS Events'}
STATUSES = ('pending', 'approved', 'rejected', 'cancelled', 'retired')
DATE_STATUSES = ('confirmed', 'estimated')
RECURRENCES = ('none', 'annual')
PROVENANCES = ('member', 'calendar', 'ai', 'hackertracker', 'rollover')
LOCATION_UNSET = 'Location TBD'    # city placeholder for discovered rows; approval refuses it
AUTO_INFERRED_LOCATION_NOTE = 'auto-inferred location - verify'

MAX_NOTES = 500
MAX_TITLE = 120
# The edit modal's location line is capped at 80 by Discord, so a longer
# city could never be edited back once it was submitted.
MAX_CITY = 80
MAX_URL = 300
MAX_YEARS_AHEAD = 2
_UNSAFE_URL_RE = re.compile(r'[\x00-\x20\x7f<>]')
_CONTROL_WS_RE = re.compile(r'[\x00-\x1f\x7f]+')


def clean_single_line(text: Optional[str]) -> str:
    """Collapse control characters and line breaks into single spaces so
    titles and cities cannot inject forged lines into Markdown embeds."""
    return _SPACES.sub(' ', _CONTROL_WS_RE.sub(' ', text or '')).strip()


def clean_http_url(url: Optional[str]) -> Optional[str]:
    """Return a trimmed http(s) URL if well-formed and safe for Discord
    embeds, Markdown angle-bracket links, and RFC 5545 URL properties;
    otherwise None."""
    text = (url or '').strip()
    if not text or len(text) > MAX_URL or _UNSAFE_URL_RE.search(text):
        return None
    try:
        parsed = urlsplit(text)
        _ = parsed.port
    except ValueError:
        return None
    if parsed.scheme.lower() not in ('http', 'https'):
        return None
    if not parsed.hostname or parsed.username is not None or parsed.password is not None:
        return None
    return text

# Everything that is not a unicode word character, plus the underscore
# \w includes. Latin letters, Cyrillic, kana and kanji all survive.
_PUNCT = re.compile(r'[\W_]+', re.UNICODE)
_NUMBER_WORD = re.compile(r'\b\d+\b')          # a year or an edition number on its own
_SPACES = re.compile(r'\s+')


# -- fingerprint ---------------------------------------------------------------

def normalize_title(title: str) -> str:
    """NFKC, casefolded, punctuation gone, standalone numbers gone (years
    and edition numbers), whitespace collapsed. 'DEF CON 34' and 'DEF CON
    35' collide on purpose; the start year in fingerprint() separates them.

    Word characters are kept in any script. An earlier version folded to
    ASCII first, which left every Japanese or Cyrillic title as the empty
    string, so all of them collided on ':YYYY' and only the first one could
    ever be stored. An ASCII title normalises to exactly what it did then."""
    text = unicodedata.normalize('NFKC', title or '').casefold()
    text = _PUNCT.sub(' ', text)
    text = _NUMBER_WORD.sub(' ', text)
    return _SPACES.sub(' ', text).strip()


def fingerprint(title: str, start_date: date) -> str:
    return f'{normalize_title(title)}:{start_date.year}'


# -- dates ---------------------------------------------------------------------

def parse_date(text: str) -> date:
    text = (text or '').strip()
    if not re.fullmatch(r'\d{4}-\d{2}-\d{2}', text):
        raise ValueError(f'{text!r} is not a date in YYYY-MM-DD form')
    try:
        return date.fromisoformat(text)
    except ValueError:
        raise ValueError(f'{text!r} is not a real calendar date') from None


def local_today(tz_name: str, now: Optional[datetime] = None) -> date:
    now = now or datetime.now(ZoneInfo('UTC'))
    return now.astimezone(ZoneInfo(tz_name)).date()


def days_until(start_date, today: date) -> int:
    if isinstance(start_date, str):
        start_date = date.fromisoformat(start_date)
    return (start_date - today).days


def due_window(days: int, windows: Sequence[int]) -> Optional[str]:
    """The reminder window a countdown lands on, as the string key used in
    event_reminders.window, or None."""
    return str(days) if days in windows else None


def next_annual_dates(start: date, end: date) -> tuple[date, date]:
    """Same ordinal weekday next year (third Saturday stays third Saturday);
    a fifth occurrence that does not exist becomes the last one. Duration
    is preserved."""
    ordinal = (start.day - 1) // 7 + 1
    year = start.year + 1
    first_weekday, days_in_month = calendar.monthrange(year, start.month)
    first_match = 1 + (start.weekday() - first_weekday) % 7
    day = first_match + 7 * (ordinal - 1)
    while day > days_in_month:
        day -= 7
    new_start = date(year, start.month, day)
    return new_start, new_start + (end - start)


# -- submissions ---------------------------------------------------------------

def validate_submission(*, title: str, topic: str, start: str, end: Optional[str],
                        city: str, url: Optional[str], notes: Optional[str],
                        today: date) -> tuple[Optional[dict], Optional[str]]:
    """Returns (clean_fields, None) or (None, reason). The reason is member-
    facing, so it says exactly which field and why."""
    title = clean_single_line(title)
    if not title:
        return None, 'A title is required.'
    if len(title) > MAX_TITLE:
        return None, f'The title is over {MAX_TITLE} characters.'
    if topic not in TOPICS:
        return None, f'Unknown topic; pick one of {", ".join(TOPICS)}.'
    try:
        start_date = parse_date(start)
        end_date = parse_date(end) if end and end.strip() else start_date
    except ValueError as e:
        return None, f'{e}. Dates are YYYY-MM-DD.'
    if end_date < start_date:
        return None, 'The end date is before the start date.'
    if start_date < today:
        return None, 'That start date is in the past.'
    try:
        cutoff = today.replace(year=today.year + MAX_YEARS_AHEAD)
    except ValueError:
        # Feb 29 in a leap year, target year is not a leap year
        cutoff = today.replace(year=today.year + MAX_YEARS_AHEAD, day=28)
    if start_date > cutoff:
        return None, 'That start is more than two years out.'
    city = clean_single_line(city)
    if not city:
        return None, 'A city is required (use Online for virtual events).'
    if len(city) > MAX_CITY:
        return None, f'The city is over {MAX_CITY} characters.'
    url = (url or '').strip() or None
    if url:
        if len(url) > MAX_URL:
            return None, f'The url is over {MAX_URL} characters.'
        if clean_http_url(url) is None:
            return None, 'The url must be a valid http:// or https:// web address with no spaces.'
    notes = (notes or '').strip() or None
    if notes and len(notes) > MAX_NOTES:
        return None, f'Notes are limited to {MAX_NOTES} characters.'
    return {
        'title': title, 'fingerprint': fingerprint(title, start_date), 'topic': topic,
        'start_date': start_date.isoformat(), 'end_date': end_date.isoformat(),
        'city': city, 'url': url, 'notes': notes,
    }, None


def parse_dates_field(text: str) -> tuple[date, date]:
    """'2026-09-24' or '2026-09-24 to 2026-09-25' (the edit modal's field)."""
    parts = [p.strip() for p in re.split(r'\s+(?:to|-)\s+|\s*/\s*', (text or '').strip()) if p.strip()]
    if not 1 <= len(parts) <= 2:
        raise ValueError('Dates are YYYY-MM-DD or YYYY-MM-DD to YYYY-MM-DD.')
    start = parse_date(parts[0])
    end = parse_date(parts[1]) if len(parts) == 2 else start
    if end < start:
        raise ValueError('The end date is before the start date.')
    return start, end


# -- regions and roles ---------------------------------------------------------

@dataclass(frozen=True)
class Regions:
    regions: Mapping[str, str]      # 'US-MI' -> 'Michigan'
    countries: Mapping[str, str]    # 'US' -> 'United States' (dedicated picker role)
    iso_countries: Mapping[str, str] = field(default_factory=dict)  # 'QA' -> 'Qatar' (fallback role)
    fallback_role: Optional[str] = None

    def name(self, code: Optional[str]) -> Optional[str]:
        if not code:
            return None
        return self.regions.get(code) or self.countries.get(code) or self.iso_countries.get(code)

    def has_country(self, code: Optional[str]) -> bool:
        if not code:
            return False
        return code in self.countries or code in self.iso_countries

    def country_role(self, code: Optional[str]) -> Optional[str]:
        if not code:
            return None
        if code in self.countries:
            return self.countries[code]
        if code in self.iso_countries:
            return self.fallback_role
        return None

    @staticmethod
    def country_of(region_code: str) -> str:
        return region_code.split('-', 1)[0]


def load_regions(path: Optional[Path] = None) -> Regions:
    data = json.loads((path or _ASSETS / 'regions.json').read_text(encoding='utf-8'))
    return Regions(
        regions=dict(data['regions']),
        countries=dict(data['countries']),
        iso_countries=dict(data.get('iso_countries') or {}),
        fallback_role=data.get('fallback_role'),
    )


def role_names_for(event: Mapping, regions: Regions) -> list[str]:
    """Role names a reminder mentions: the topic role (none for 'other'),
    then the region role for regional events or the country role for
    national ones (falling back to regions.fallback_role for valid ISO-2
    countries without a dedicated country role). Online events (no codes)
    get the topic role only."""
    names = []
    topic_role = TOPIC_ROLES.get(event.get('topic'))
    if topic_role:
        names.append(topic_role)
    if event.get('scope') == 'national':
        geo = regions.country_role(event.get('country_code') or '')
    else:
        geo = regions.regions.get(event.get('region_code') or '')
        if geo is None and not event.get('region_code'):
            geo = regions.country_role(event.get('country_code') or '')
    if geo:
        names.append(geo)
    return names


def region_choices(regions: Regions, current: str, limit: int = 25) -> list[tuple[str, str]]:
    """Autocomplete rows: (label, value). Online first (there are more
    regions than the Discord option cap, so it would never survive the
    truncation below otherwise), then regions, then dedicated countries,
    then ISO-2 fallback countries; a prefix on the name or a substring of
    the code matches."""
    needle = (current or '').strip().lower()
    rows = [('Online', 'online')]
    rows += [(f'{name} ({code})', code) for code, name in regions.regions.items()]
    rows += [(f'{name} ({code})', code) for code, name in regions.countries.items()]
    rows += [(f'{name} ({code})', code) for code, name in regions.iso_countries.items()
             if code not in regions.countries]
    if needle:
        rows = [(label, value) for label, value in rows
                if label.lower().startswith(needle) or needle in value.lower()
                or any(word.startswith(needle) for word in label.lower().split())]
    return rows[:limit]


def resolve_place(where: str, national: bool, regions: Regions) -> tuple[Optional[str], Optional[str], str]:
    """The /events submit `where` value (an autocomplete code, or 'online')
    to (region_code, country_code, scope). A country code alone is a
    national event; `national` promotes a regional code to the country
    role."""
    code = (where or '').strip()
    if code.lower() == 'online':
        return None, None, 'regional'
    code = code.upper()
    if code in regions.regions:
        return code, Regions.country_of(code), 'national' if national else 'regional'
    if regions.has_country(code):
        return None, code, 'national'
    raise ValueError('Pick a place from the list (start typing a state, province or country), or Online.')


def parse_location_field(text: str, regions: Regions) -> tuple[str, Optional[str], Optional[str], str]:
    """The edit modal's location line: 'City, US-MI[, national]', 'City, DE'
    (country only, national), a lone city (an online or virtual event with
    no place), or 'Online'. Returns (city, region_code, country_code, scope).

    Parsed from the right so a city that itself contains a comma (for
    example 'Washington, D.C., US-DC') still works: the last part is the
    optional 'national' flag, the part before that (once the flag is
    stripped) is checked as a region or country code, and whatever remains
    is rejoined as the city.

    A trailing 'Online' is the anchor location_field emits for an event
    with no codes, so 'Washington, D.C., Online' and 'DE, Online' come
    back as cities rather than as a bad code."""
    parts = [p.strip() for p in (text or '').split(',') if p.strip()]
    if not parts:
        raise ValueError('Location is City, CODE (for example Grand Rapids, US-MI) or Online.')
    if len(parts) > 1 and parts[-1].lower() == 'online':
        return ', '.join(parts[:-1]), None, None, 'regional'
    national = parts[-1].lower() == 'national'
    if national:
        parts = parts[:-1]
        if not parts:
            raise ValueError('Location is City, CODE (for example Grand Rapids, US-MI) or Online.')
    code = parts[-1].upper()
    if code in regions.regions or regions.has_country(code):
        city = ', '.join(parts[:-1])
        if not city:
            raise ValueError('Add the region or country code after the city, for example Grand Rapids, US-MI.')
        if code in regions.regions:
            return city, code, Regions.country_of(code), 'national' if national else 'regional'
        return city, None, code, 'national'
    if national:
        raise ValueError(f'Unknown region or country code {code}.')
    if len(parts) == 1:
        if parts[0].lower() == 'online':
            return 'Online', None, None, 'regional'
        return parts[0], None, None, 'regional'
    raise ValueError(f'Unknown region or country code {code}.')


def location_field(event: Mapping) -> str:
    """The edit modal's prefilled location line; parse_location_field
    reads it back.

    An event with no codes gets an explicit 'Online' anchor after the
    city. Without it, a bare city that contains a comma ('Washington,
    D.C.') or is spelled like a code ('DE') re-parsed as something else
    and the modal refused a field the moderator never touched."""
    code = event.get('region_code') or event.get('country_code')
    if not code:
        city = (event.get('city') or '').strip()
        if not city or city.lower() == 'online':
            return 'Online'
        return f'{city}, Online'
    text = f"{event['city']}, {code}"
    if event.get('scope') == 'national' and event.get('region_code'):
        text += ', national'
    return text


# -- CSV import -----------------------------------------------------------------

CSV_TOPICS = {'cybersecurity': 'cyber', 'ham radio': 'ham', 'foss': 'foss'}
_CA_CODES = frozenset(('AB', 'BC', 'MB', 'NB', 'NL', 'NT', 'NS', 'NU', 'ON', 'PE', 'QC', 'SK', 'YT'))
_US_CODES = frozenset((
    'AL', 'AK', 'AZ', 'AR', 'CA', 'CO', 'CT', 'DE', 'DC', 'FL', 'GA', 'HI',
    'ID', 'IL', 'IN', 'IA', 'KS', 'KY', 'LA', 'ME', 'MD', 'MA', 'MI', 'MN',
    'MS', 'MO', 'MT', 'NE', 'NV', 'NH', 'NJ', 'NM', 'NY', 'NC', 'ND', 'OH',
    'OK', 'OR', 'PA', 'RI', 'SC', 'SD', 'TN', 'TX', 'UT', 'VT', 'VA', 'WA',
    'WV', 'WI', 'WY',
))


def _resolve_csv_location(row: Mapping[str, str], title: str,
                          regions: Optional[Regions] = None) -> tuple[Optional[str], Optional[str], str]:
    """Resolve (region_code, country_code, scope) from CSV State and optional Country columns."""
    state = (row.get('State') or '').strip().upper()
    country_col = (row.get('Country') or '').strip().upper()
    default_scope = 'national' if normalize_title(title).startswith('def con') else 'regional'
    if country_col:
        if country_col == 'ONLINE':
            return None, None, 'regional'
        loaded = regions or load_regions()
        if country_col in ('US', 'CA') and state:
            region_code = state if '-' in state else f'{country_col}-{state}'
            if region_code not in loaded.regions or Regions.country_of(region_code) != country_col:
                raise ValueError(f'Unknown region code {region_code!r} for country {country_col!r}')
            return region_code, country_col, default_scope
        if loaded.has_country(country_col):
            return None, country_col, 'national'
        raise ValueError(f'Unknown country code {country_col!r}')
    if state == 'ONLINE' or not state:
        return None, None, 'regional'
    if state in _CA_CODES:
        return f'CA-{state}', 'CA', default_scope
    if state in _US_CODES:
        return f'US-{state}', 'US', default_scope
    loaded = regions or load_regions()
    if state in loaded.regions:
        return state, Regions.country_of(state), default_scope
    if loaded.has_country(state):
        return None, state, 'national'
    raise ValueError(f'Unknown state or country code {state!r}')


def csv_row_to_event(row: Mapping[str, str], guild_id: int, *,
                     regions: Optional[Regions] = None) -> dict:
    """One events/*.csv row (Event, Start Date, End Date, City, State,
    [Country], URL, Source, Type, Date Status) to an approved, annual,
    calendar-provenance row ready for EventsStore.insert(). Raises
    ValueError on a bad date or unknown region/country code.

    decided_at is the import moment: actor 0 decided these rows the second
    the script ran, and without it every card for an imported event reads
    'Approved by the sweep at unknown time'."""
    title = row['Event'].strip()
    start = parse_date(row['Start Date'])
    end = parse_date(row['End Date']) if row.get('End Date', '').strip() else start
    region_code, country_code, scope = _resolve_csv_location(row, title, regions=regions)
    url = row.get('URL', '').strip() or None
    return {
        'guild_id': guild_id, 'title': title, 'fingerprint': fingerprint(title, start),
        'topic': CSV_TOPICS.get(row['Type'].strip().lower(), 'other'),
        'start_date': start.isoformat(), 'end_date': end.isoformat(),
        'start_time': None, 'timezone': None,
        'date_status': row['Date Status'].strip().lower() or 'estimated',
        'city': row['City'].strip(), 'region_code': region_code, 'country_code': country_code,
        'scope': scope,
        'url': url, 'notes': None, 'recurrence': 'annual', 'parent_event_id': None,
        'status': 'approved', 'provenance': 'calendar', 'submitted_by': None,
        'source_url': None, 'source_note': row.get('Source', '').strip() or None,
        'decided_by': 0, 'decided_at': datetime.now(timezone.utc).isoformat(),
        'reject_reason': None,
    }


# -- auto-location enrichment --------------------------------------------------

# Compact BSides / well-known abbreviation hints (normalized title token -> city, region, country).
_TITLE_ABBREV_LOCATIONS: Mapping[str, tuple[str, Optional[str], str]] = {
    'bsidessf': ('San Francisco', 'US-CA', 'US'),
    'bsideslv': ('Las Vegas', 'US-NV', 'US'),
    'bsidesdc': ('Washington, D.C.', 'US-DC', 'US'),
    'bsidesnyc': ('New York', 'US-NY', 'US'),
    'bsidesdfw': ('Dallas', 'US-TX', 'US'),
    'bsidesnova': ('Arlington', 'US-VA', 'US'),
    'bsidesla': ('Los Angeles', 'US-CA', 'US'),
    'bsidesstl': ('St. Louis', 'US-MO', 'US'),
    'bsideskc': ('Kansas City', 'US-MO', 'US'),
    'bsidespdx': ('Portland', 'US-OR', 'US'),
    'bsidesphx': ('Phoenix', 'US-AZ', 'US'),
    'bsidesslc': ('Salt Lake City', 'US-UT', 'US'),
    'bsidesatl': ('Atlanta', 'US-GA', 'US'),
    'bsidesbos': ('Boston', 'US-MA', 'US'),
    'bsidescbus': ('Columbus', 'US-OH', 'US'),
    'bsidescle': ('Cleveland', 'US-OH', 'US'),
    'bsidescincy': ('Cincinnati', 'US-OH', 'US'),
    'bsidesdet': ('Detroit', 'US-MI', 'US'),
    'bsideschi': ('Chicago', 'US-IL', 'US'),
    'bsides312': ('Chicago', 'US-IL', 'US'),
    'bsidesldn': ('London', None, 'GB'),
    'bsideszh': ('Zurich', None, 'CH'),
}

# Known conference hub cities matched on whole-word boundaries in titles.
_CITY_HINTS: Mapping[str, tuple[str, Optional[str], str]] = {
    # US hubs
    'salt lake city': ('Salt Lake City', 'US-UT', 'US'),
    'new york city': ('New York', 'US-NY', 'US'),
    'san francisco': ('San Francisco', 'US-CA', 'US'),
    'oklahoma city': ('Oklahoma City', 'US-OK', 'US'),
    'grand rapids': ('Grand Rapids', 'US-MI', 'US'),
    'kansas city': ('Kansas City', 'US-MO', 'US'),
    'new orleans': ('New Orleans', 'US-LA', 'US'),
    'san antonio': ('San Antonio', 'US-TX', 'US'),
    'los angeles': ('Los Angeles', 'US-CA', 'US'),
    'des moines': ('Des Moines', 'US-IA', 'US'),
    'las vegas': ('Las Vegas', 'US-NV', 'US'),
    'san diego': ('San Diego', 'US-CA', 'US'),
    'st louis': ('St. Louis', 'US-MO', 'US'),
    'san jose': ('San Jose', 'US-CA', 'US'),
    'new york': ('New York', 'US-NY', 'US'),
    'washington dc': ('Washington, D.C.', 'US-DC', 'US'),
    'albuquerque': ('Albuquerque', 'US-NM', 'US'),
    'indianapolis': ('Indianapolis', 'US-IN', 'US'),
    'jacksonville': ('Jacksonville', 'US-FL', 'US'),
    'minneapolis': ('Minneapolis', 'US-MN', 'US'),
    'philadelphia': ('Philadelphia', 'US-PA', 'US'),
    'pittsburgh': ('Pittsburgh', 'US-PA', 'US'),
    'sacramento': ('Sacramento', 'US-CA', 'US'),
    'cincinnati': ('Cincinnati', 'US-OH', 'US'),
    'charleston': ('Charleston', 'US-SC', 'US'),
    'providence': ('Providence', 'US-RI', 'US'),
    'louisville': ('Louisville', 'US-KY', 'US'),
    'huntsville': ('Huntsville', 'US-AL', 'US'),
    'birmingham': ('Birmingham', 'US-AL', 'US'),
    'wilmington': ('Wilmington', 'US-DE', 'US'),
    'anchorage': ('Anchorage', 'US-AK', 'US'),
    'baltimore': ('Baltimore', 'US-MD', 'US'),
    'charlotte': ('Charlotte', 'US-NC', 'US'),
    'cleveland': ('Cleveland', 'US-OH', 'US'),
    'knoxville': ('Knoxville', 'US-TN', 'US'),
    'milwaukee': ('Milwaukee', 'US-WI', 'US'),
    'nashville': ('Nashville', 'US-TN', 'US'),
    'rochester': ('Rochester', 'US-NY', 'US'),
    'columbus': ('Columbus', 'US-OH', 'US'),
    'hartford': ('Hartford', 'US-CT', 'US'),
    'honolulu': ('Honolulu', 'US-HI', 'US'),
    'portland': ('Portland', 'US-OR', 'US'),
    'richmond': ('Richmond', 'US-VA', 'US'),
    'atlanta': ('Atlanta', 'US-GA', 'US'),
    'augusta': ('Augusta', 'US-GA', 'US'),
    'buffalo': ('Buffalo', 'US-NY', 'US'),
    'chicago': ('Chicago', 'US-IL', 'US'),
    'detroit': ('Detroit', 'US-MI', 'US'),
    'houston': ('Houston', 'US-TX', 'US'),
    'madison': ('Madison', 'US-WI', 'US'),
    'oakland': ('Oakland', 'US-CA', 'US'),
    'orlando': ('Orlando', 'US-FL', 'US'),
    'phoenix': ('Phoenix', 'US-AZ', 'US'),
    'raleigh': ('Raleigh', 'US-NC', 'US'),
    'seattle': ('Seattle', 'US-WA', 'US'),
    'austin': ('Austin', 'US-TX', 'US'),
    'boston': ('Boston', 'US-MA', 'US'),
    'dallas': ('Dallas', 'US-TX', 'US'),
    'dayton': ('Dayton', 'US-OH', 'US'),
    'denver': ('Denver', 'US-CO', 'US'),
    'newark': ('Newark', 'US-NJ', 'US'),
    'tucson': ('Tucson', 'US-AZ', 'US'),
    'boise': ('Boise', 'US-ID', 'US'),
    'miami': ('Miami', 'US-FL', 'US'),
    'omaha': ('Omaha', 'US-NE', 'US'),
    'tampa': ('Tampa', 'US-FL', 'US'),
    'tulsa': ('Tulsa', 'US-OK', 'US'),
    'nyc': ('New York', 'US-NY', 'US'),
    # Canadian hubs
    'quebec city': ('Quebec City', 'CA-QC', 'CA'),
    'vancouver': ('Vancouver', 'CA-BC', 'CA'),
    'burlington': ('Burlington', 'CA-ON', 'CA'),
    'kitchener': ('Kitchener', 'CA-ON', 'CA'),
    'edmonton': ('Edmonton', 'CA-AB', 'CA'),
    'montreal': ('Montreal', 'CA-QC', 'CA'),
    'victoria': ('Victoria', 'CA-BC', 'CA'),
    'waterloo': ('Waterloo', 'CA-ON', 'CA'),
    'winnipeg': ('Winnipeg', 'CA-MB', 'CA'),
    'calgary': ('Calgary', 'CA-AB', 'CA'),
    'halifax': ('Halifax', 'CA-NS', 'CA'),
    'toronto': ('Toronto', 'CA-ON', 'CA'),
    'ottawa': ('Ottawa', 'CA-ON', 'CA'),
    # International hubs
    'buenos aires': ('Buenos Aires', None, 'AR'),
    'kuala lumpur': ('Kuala Lumpur', None, 'MY'),
    'johannesburg': ('Johannesburg', None, 'ZA'),
    'mexico city': ('Mexico City', None, 'MX'),
    'abu dhabi': ('Abu Dhabi', None, 'AE'),
    'cape town': ('Cape Town', None, 'ZA'),
    'hong kong': ('Hong Kong', None, 'HK'),
    'sao paulo': ('Sao Paulo', None, 'BR'),
    'amsterdam': ('Amsterdam', None, 'NL'),
    'barcelona': ('Barcelona', None, 'ES'),
    'bengaluru': ('Bengaluru', None, 'IN'),
    'bangalore': ('Bengaluru', None, 'IN'),
    'copenhagen': ('Copenhagen', None, 'DK'),
    'edinburgh': ('Edinburgh', None, 'GB'),
    'frankfurt': ('Frankfurt', None, 'DE'),
    'hyderabad': ('Hyderabad', None, 'IN'),
    'jerusalem': ('Jerusalem', None, 'IL'),
    'manchester': ('Manchester', None, 'GB'),
    'melbourne': ('Melbourne', None, 'AU'),
    'rotterdam': ('Rotterdam', None, 'NL'),
    'singapore': ('Singapore', None, 'SG'),
    'stockholm': ('Stockholm', None, 'SE'),
    'wellington': ('Wellington', None, 'NZ'),
    'auckland': ('Auckland', None, 'NZ'),
    'brisbane': ('Brisbane', None, 'AU'),
    'brussels': ('Brussels', None, 'BE'),
    'bucharest': ('Bucharest', None, 'RO'),
    'budapest': ('Budapest', None, 'HU'),
    'canberra': ('Canberra', None, 'AU'),
    'helsinki': ('Helsinki', None, 'FI'),
    'lausanne': ('Lausanne', None, 'CH'),
    'santiago': ('Santiago', None, 'CL'),
    'tel aviv': ('Tel Aviv', None, 'IL'),
    'bangkok': ('Bangkok', None, 'TH'),
    'belfast': ('Belfast', None, 'GB'),
    'bristol': ('Bristol', None, 'GB'),
    'cologne': ('Cologne', None, 'DE'),
    'hamburg': ('Hamburg', None, 'DE'),
    'jakarta': ('Jakarta', None, 'ID'),
    'tallinn': ('Tallinn', None, 'EE'),
    'utrecht': ('Utrecht', None, 'NL'),
    'athens': ('Athens', None, 'GR'),
    'berlin': ('Berlin', None, 'DE'),
    'bogota': ('Bogota', None, 'CO'),
    'dublin': ('Dublin', None, 'IE'),
    'geneva': ('Geneva', None, 'CH'),
    'krakow': ('Krakow', None, 'PL'),
    'lisbon': ('Lisbon', None, 'PT'),
    'london': ('London', None, 'GB'),
    'madrid': ('Madrid', None, 'ES'),
    'manila': ('Manila', None, 'PH'),
    'mumbai': ('Mumbai', None, 'IN'),
    'munich': ('Munich', None, 'DE'),
    'prague': ('Prague', None, 'CZ'),
    'riyadh': ('Riyadh', None, 'SA'),
    'sydney': ('Sydney', None, 'AU'),
    'taipei': ('Taipei', None, 'TW'),
    'vienna': ('Vienna', None, 'AT'),
    'warsaw': ('Warsaw', None, 'PL'),
    'zurich': ('Zurich', None, 'CH'),
    'delhi': ('Delhi', None, 'IN'),
    'dubai': ('Dubai', None, 'AE'),
    'lagos': ('Lagos', None, 'NG'),
    'milan': ('Milan', None, 'IT'),
    'osaka': ('Osaka', None, 'JP'),
    'paris': ('Paris', None, 'FR'),
    'perth': ('Perth', None, 'AU'),
    'seoul': ('Seoul', None, 'KR'),
    'tokyo': ('Tokyo', None, 'JP'),
    'doha': ('Doha', None, 'QA'),
    'lyon': ('Lyon', None, 'FR'),
    'oslo': ('Oslo', None, 'NO'),
    'rome': ('Rome', None, 'IT'),
}

# Unambiguous city-state / single-hub IANA timezones only. Multi-city US/CA
# zones (America/New_York, America/Los_Angeles, America/Detroit) and large
# multi-city country zones (Europe/Berlin, Europe/London, Europe/Paris,
# Asia/Tokyo) are excluded so regional cons are never mis-assigned to a
# capital or anchor city.
_UNAMBIGUOUS_TIMEZONE_LOCATIONS: Mapping[str, tuple[str, Optional[str], str, str]] = {
    'Asia/Singapore': ('Singapore', None, 'SG', 'national'),
    'Asia/Dubai': ('Dubai', None, 'AE', 'national'),
    'Asia/Qatar': ('Doha', None, 'QA', 'national'),
    'Asia/Hong_Kong': ('Hong Kong', None, 'HK', 'national'),
    'Asia/Taipei': ('Taipei', None, 'TW', 'national'),
    'Asia/Kuala_Lumpur': ('Kuala Lumpur', None, 'MY', 'national'),
    'Asia/Bangkok': ('Bangkok', None, 'TH', 'national'),
    'Europe/Zurich': ('Zurich', None, 'CH', 'national'),
    'Europe/Brussels': ('Brussels', None, 'BE', 'national'),
    'Europe/Amsterdam': ('Amsterdam', None, 'NL', 'national'),
    'Europe/Vienna': ('Vienna', None, 'AT', 'national'),
    'Europe/Dublin': ('Dublin', None, 'IE', 'national'),
    'Europe/Luxembourg': ('Luxembourg', None, 'LU', 'national'),
    'Europe/Prague': ('Prague', None, 'CZ', 'national'),
    'Europe/Tallinn': ('Tallinn', None, 'EE', 'national'),
    'Europe/Lisbon': ('Lisbon', None, 'PT', 'national'),
    'Pacific/Auckland': ('Auckland', None, 'NZ', 'national'),
}

# Broad IANA continent prefix -> countries plausibly in that continent, used to
# avoid cross-continent city-name collisions (e.g. BSides Birmingham in
# Europe/London must not resolve to Birmingham, Alabama).
_CONTINENT_COUNTRIES: Mapping[str, frozenset[str]] = {
    'America': frozenset(('US', 'CA', 'MX', 'BR', 'AR', 'CL', 'CO', 'PE', 'CR', 'PA', 'UY', 'EC')),
    'Europe': frozenset((
        'GB', 'IE', 'DE', 'FR', 'NL', 'BE', 'CH', 'AT', 'ES', 'IT', 'PL', 'SE', 'NO', 'DK', 'FI',
        'CZ', 'EE', 'PT', 'LU', 'GR', 'HU', 'RO', 'UA', 'RS', 'HR', 'BG', 'SK', 'SI', 'LT', 'LV',
    )),
    'Asia': frozenset(('SG', 'AE', 'SA', 'QA', 'IL', 'IN', 'JP', 'KR', 'TW', 'HK', 'TH', 'MY', 'PH', 'ID', 'VN', 'CN')),
    'Australia': frozenset(('AU',)),
    'Pacific': frozenset(('NZ', 'AU', 'US')),
    'Africa': frozenset(('ZA', 'NG', 'KE', 'EG', 'MA', 'GH')),
}

# City names shared across regions, disambiguated strictly by exact IANA
# timezone (never by broad continent). When the timezone does not match a
# specific entry, leave the location unset rather than guessing wrong.
_AMBIGUOUS_CITIES: Mapping[str, Mapping[str, tuple[str, Optional[str], str]]] = {
    'birmingham': {
        'America/Chicago': ('Birmingham', 'US-AL', 'US'),
        'Europe/London': ('Birmingham', None, 'GB'),
    },
    'london': {
        'Europe/London': ('London', None, 'GB'),
        'America/Toronto': ('London', 'CA-ON', 'CA'),
        'America/Detroit': ('London', 'CA-ON', 'CA'),
    },
    'victoria': {
        'America/Vancouver': ('Victoria', 'CA-BC', 'CA'),
        'Australia/Melbourne': ('Melbourne', None, 'AU'),
    },
}

_SORTED_CITY_KEYS: tuple[str, ...] = tuple(sorted(_CITY_HINTS, key=len, reverse=True))


def _tz_compatible(timezone_name: Optional[str], country_code: str) -> bool:
    if not timezone_name or '/' not in timezone_name:
        return True
    continent = timezone_name.split('/', 1)[0]
    allowed = _CONTINENT_COUNTRIES.get(continent)
    if allowed is None:
        return True
    return country_code in allowed


def _fold_ascii(text: str) -> str:
    decomposed = unicodedata.normalize('NFKD', text or '')
    stripped = ''.join(ch for ch in decomposed if not unicodedata.combining(ch))
    return _SPACES.sub(' ', _PUNCT.sub(' ', stripped.casefold())).strip()


def infer_location(
    title: Optional[str],
    timezone_name: Optional[str] = None,
    *,
    regions: Optional[Regions] = None,
) -> Optional[tuple[str, Optional[str], Optional[str], str]]:
    """Deterministically infer (city, region_code, country_code, scope) from
    a conference title or unambiguous IANA timezone before falling back to
    Location TBD. Returns None when no reliable match exists."""
    loaded = regions or load_regions()
    tz_key = (timezone_name or '').strip()
    folded = _fold_ascii(title or '')
    if folded:
        tokens = folded.split()
        padded = f' {folded} '
        for tok in tokens:
            if tok in _TITLE_ABBREV_LOCATIONS:
                city, region_code, country_code = _TITLE_ABBREV_LOCATIONS[tok]
                if not _tz_compatible(tz_key, country_code):
                    continue
                if region_code and region_code in loaded.regions:
                    return city, region_code, country_code, 'regional'
                if loaded.has_country(country_code):
                    return city, None, country_code, 'national'
        for key in _SORTED_CITY_KEYS:
            if f' {key} ' in padded:
                if key in _AMBIGUOUS_CITIES:
                    matched = _AMBIGUOUS_CITIES[key].get(tz_key)
                    if matched is None:
                        continue
                    city, region_code, country_code = matched
                else:
                    city, region_code, country_code = _CITY_HINTS[key]
                if not _tz_compatible(tz_key, country_code):
                    continue
                if region_code and region_code in loaded.regions:
                    return city, region_code, country_code, 'regional'
                if loaded.has_country(country_code):
                    return city, None, country_code, 'national'
        # Match full US state / Canadian province names (longest first).
        for code, name in sorted(loaded.regions.items(), key=lambda kv: len(kv[1]), reverse=True):
            name_folded = _fold_ascii(name)
            if name_folded and len(name_folded) >= 4 and f' {name_folded} ' in padded:
                country_code = Regions.country_of(code)
                if not _tz_compatible(tz_key, country_code):
                    continue
                return name, code, country_code, 'regional'
        # Match full country names (dedicated countries first, then ISO-2 fallback).
        all_countries = list(loaded.countries.items()) + [
            (c, n) for c, n in loaded.iso_countries.items() if c not in loaded.countries
        ]
        for code, name in sorted(all_countries, key=lambda kv: len(kv[1]), reverse=True):
            name_folded = _fold_ascii(name)
            if name_folded and len(name_folded) >= 4 and f' {name_folded} ' in padded:
                if not _tz_compatible(tz_key, code):
                    continue
                return name, None, code, 'national'

    if tz_key in _UNAMBIGUOUS_TIMEZONE_LOCATIONS:
        city, region_code, country_code, scope = _UNAMBIGUOUS_TIMEZONE_LOCATIONS[tz_key]
        if region_code and region_code in loaded.regions:
            return city, region_code, country_code, scope
        if loaded.has_country(country_code):
            return city, None, country_code, scope
    return None


def strip_inferred_location_note(source_note: Optional[str]) -> Optional[str]:
    """Remove the auto-inferred location marker once a moderator confirms or edits the place."""
    if not source_note:
        return None
    parts = [p.strip() for p in source_note.split(' | ') if p.strip() and p.strip().lower() != AUTO_INFERRED_LOCATION_NOTE]
    return ' | '.join(parts) or None


def has_inferred_location(event: Mapping) -> bool:
    note = (event.get('source_note') or '').lower()
    return 'auto-inferred location' in note


def format_source_note(base_note: Optional[str], *, inferred_location: bool) -> Optional[str]:
    base = (base_note or '').strip()
    if not inferred_location:
        return base or None
    if not base:
        return AUTO_INFERRED_LOCATION_NOTE
    if AUTO_INFERRED_LOCATION_NOTE in base:
        return base
    return f'{base} | {AUTO_INFERRED_LOCATION_NOTE}'
