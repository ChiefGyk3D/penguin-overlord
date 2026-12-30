# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The pure decisions behind the events system. No Discord, no database:
a fixed `today` goes in, a decision comes out."""

from datetime import date, datetime, timezone

import pytest

from utils import events_logic as el


# -- fingerprint --------------------------------------------------------------

@pytest.mark.parametrize('title, expected', [
    ('BSides Detroit', 'bsides detroit'),
    ('BSides Detroit 2026', 'bsides detroit'),
    ('DEF CON 34', 'def con'),
    ('  GrrCON!!  ', 'grrcon'),
    ('BSides312 (Chicago)', 'bsides312 chicago'),
    ('Dayton Hamvention 2026', 'dayton hamvention'),
    # The accent survives now: folding to ASCII first is what erased
    # non-Latin titles entirely, so nothing is transliterated any more.
    ('Café Con', 'café con'),
    ('Код Безопасности 2026', 'код безопасности'),
    ('セキュリティキャンプ 2026', 'セキュリティキャンプ'),
])
def test_normalize_title_strips_case_punctuation_years_and_editions(title, expected):
    assert el.normalize_title(title) == expected


def test_non_latin_titles_keep_their_own_fingerprints():
    # The normaliser used to strip to [a-z0-9], so every Japanese or
    # Cyrillic title became '' and collided on ':YYYY'.
    ru = el.fingerprint('Код Безопасности 2026', date(2026, 11, 24))
    jp = el.fingerprint('セキュリティキャンプ 2026', date(2026, 8, 10))
    assert ru == 'код безопасности:2026'
    assert jp == 'セキュリティキャンプ:2026'
    assert ru != jp and not ru.startswith(':') and not jp.startswith(':')


def test_ascii_fingerprints_are_exactly_what_they_were():
    # Pinned before the normaliser learned unicode: rows already in the
    # database carry these strings, and the UNIQUE (guild_id, fingerprint)
    # index is what stops one event getting two reminder sets.
    assert el.fingerprint('GrrCON', date(2026, 9, 24)) == 'grrcon:2026'
    assert el.fingerprint('DEF CON 34', date(2026, 8, 6)) == 'def con:2026'
    assert el.fingerprint('BSides312 (Chicago)', date(2027, 3, 12)) == 'bsides312 chicago:2027'


def test_fingerprint_carries_the_start_year():
    assert el.fingerprint('BSides Detroit 2026', date(2026, 5, 30)) == 'bsides detroit:2026'
    assert el.fingerprint('BSides Detroit', date(2027, 5, 29)) == 'bsides detroit:2027'


# -- dates ---------------------------------------------------------------------

def test_parse_date_accepts_iso_only():
    assert el.parse_date('2026-09-24') == date(2026, 9, 24)
    with pytest.raises(ValueError):
        el.parse_date('09/24/2026')
    with pytest.raises(ValueError):
        el.parse_date('2026-13-01')


def test_local_today_uses_the_configured_zone():
    # 03:30 UTC on the 5th is still the 4th in New York.
    now = datetime(2026, 9, 5, 3, 30, tzinfo=timezone.utc)
    assert el.local_today('America/New_York', now) == date(2026, 9, 4)
    assert el.local_today('UTC', now) == date(2026, 9, 5)


def test_days_until_accepts_iso_strings():
    assert el.days_until('2026-09-24', date(2026, 9, 17)) == 7
    assert el.days_until(date(2026, 9, 24), date(2026, 9, 24)) == 0
    assert el.days_until('2026-09-24', date(2026, 9, 25)) == -1


def test_due_window_matches_exact_days_only():
    assert el.due_window(30, (30, 7, 1)) == '30'
    assert el.due_window(7, (30, 7, 1)) == '7'
    assert el.due_window(8, (30, 7, 1)) is None
    assert el.due_window(0, (30, 7, 1)) is None


# -- rollover ------------------------------------------------------------------

def test_rollover_keeps_the_ordinal_weekday():
    # Sat 2026-05-30 is the 5th Saturday of May; May 2027 also has five.
    start, end = el.next_annual_dates(date(2026, 5, 30), date(2026, 5, 30))
    assert start == date(2027, 5, 29) and start.weekday() == 5
    assert end == start


def test_rollover_fifth_occurrence_falls_back_to_the_last():
    # Sat 2026-08-29 is the 5th Saturday of August; August 2027 has only four.
    start, _ = el.next_annual_dates(date(2026, 8, 29), date(2026, 8, 29))
    assert start == date(2027, 8, 28) and start.weekday() == 5


def test_rollover_third_saturday_stays_third_saturday():
    # 2026-04-18 is the third Saturday of April.
    start, end = el.next_annual_dates(date(2026, 4, 18), date(2026, 4, 19))
    assert start == date(2027, 4, 17) and end == date(2027, 4, 18)


def test_rollover_keeps_duration():
    start, end = el.next_annual_dates(date(2026, 8, 6), date(2026, 8, 9))
    assert (end - start).days == 3 and start.weekday() == 3


# -- validation ----------------------------------------------------------------

def _submit(**over):
    kwargs = dict(title='GrrCON', topic='cyber', start='2026-09-24', end='2026-09-25',
                  city='Grand Rapids', url='https://grrcon.com', notes=None,
                  today=date(2026, 9, 3))
    kwargs.update(over)
    return el.validate_submission(**kwargs)


def test_valid_submission_returns_clean_fields():
    clean, problem = _submit()
    assert problem is None
    assert clean['start_date'] == '2026-09-24' and clean['end_date'] == '2026-09-25'
    assert clean['fingerprint'] == 'grrcon:2026'
    assert clean['title'] == 'GrrCON'


def test_missing_end_copies_start():
    clean, _ = _submit(end=None)
    assert clean['end_date'] == '2026-09-24'


@pytest.mark.parametrize('over, fragment', [
    (dict(start='next week'), 'YYYY-MM-DD'),
    (dict(end='2026-09-20'), 'before'),
    (dict(start='2029-01-01', end='2029-01-01'), 'two years'),
    (dict(start='2026-01-01', end='2026-01-01'), 'past'),
    (dict(url='grrcon.com'), 'http'),
    (dict(topic='crypto'), 'topic'),
    (dict(title='   '), 'title'),
    (dict(city=''), 'city'),
    (dict(city='x' * 81), '80'),
    (dict(notes='x' * 501), '500'),
])
def test_invalid_submissions_name_the_problem(over, fragment):
    clean, problem = _submit(**over)
    assert clean is None and fragment in problem


def test_city_at_the_limit_is_accepted_and_one_over_is_not():
    clean, problem = _submit(city='x' * el.MAX_CITY)
    assert problem is None and clean['city'] == 'x' * el.MAX_CITY
    clean, problem = _submit(city='x' * (el.MAX_CITY + 1))
    assert clean is None and problem == f'The city is over {el.MAX_CITY} characters.'


def test_parse_dates_field_single_and_range():
    assert el.parse_dates_field('2026-09-24') == (date(2026, 9, 24), date(2026, 9, 24))
    assert el.parse_dates_field('2026-09-24 to 2026-09-25') == (date(2026, 9, 24), date(2026, 9, 25))
    with pytest.raises(ValueError):
        el.parse_dates_field('2026-09-25 to 2026-09-24')


def test_validate_submission_leap_year_feb29_within_window():
    # 2028 is a leap year; 2029 is not, 2030 is not. Feb 29 2028 + 2 years = Feb 28 2030.
    # Start of 2029-03-01 should be valid (within 2 years of Feb 29 2028).
    clean, problem = _submit(today=date(2028, 2, 29), start='2029-03-01', end='2029-03-01')
    assert problem is None
    assert clean is not None
    assert clean['start_date'] == '2029-03-01'


def test_validate_submission_leap_year_feb29_outside_window():
    # 2028 is a leap year; 2030 is not. Feb 29 2028 + 2 years = Feb 28 2030.
    # Start of 2031-01-01 should be invalid (more than 2 years out).
    clean, problem = _submit(today=date(2028, 2, 29), start='2031-01-01', end='2031-01-01')
    assert clean is None
    assert 'two years' in problem


# -- regions and roles -----------------------------------------------------------

def test_regions_file_covers_states_provinces_and_countries():
    regions = el.load_regions()
    assert regions.regions['US-MI'] == 'Michigan'
    assert regions.regions['US-DC'] == 'District of Columbia'
    assert regions.regions['CA-ON'] == 'Ontario'
    assert regions.countries['US'] == 'United States'
    assert regions.countries['CA'] == 'Canada'
    assert regions.countries['DE'] == 'Germany'
    assert len(regions.regions) == 51 + 13
    assert regions.name('US-OH') == 'Ohio' and regions.name('nope') is None
    assert regions.country_of('CA-ON') == 'CA'


def _ev(**over):
    base = dict(topic='cyber', scope='regional', region_code='US-MI', country_code='US')
    base.update(over)
    return base


def test_regional_event_mentions_topic_and_region_only():
    assert el.role_names_for(_ev(), el.load_regions()) == ['Cybersecurity Events', 'Michigan']


def test_national_event_mentions_country_instead_of_region():
    ev = _ev(scope='national', region_code='US-NV')
    assert el.role_names_for(ev, el.load_regions()) == ['Cybersecurity Events', 'United States']


def test_online_event_mentions_topic_only():
    ev = _ev(region_code=None, country_code=None)
    assert el.role_names_for(ev, el.load_regions()) == ['Cybersecurity Events']


def test_other_topic_has_no_topic_role():
    assert el.role_names_for(_ev(topic='other'), el.load_regions()) == ['Michigan']


def test_region_choices_match_name_or_code_and_include_online():
    regions = el.load_regions()
    assert ('Online', 'online') in el.region_choices(regions, '')
    names = el.region_choices(regions, 'mich')
    assert names == [('Michigan (US-MI)', 'US-MI')]
    assert ('Ontario (CA-ON)', 'CA-ON') in el.region_choices(regions, 'ca-o')
    assert ('Canada (CA)', 'CA') in el.region_choices(regions, 'can')
    assert len(el.region_choices(regions, '')) == 25


def test_parse_location_field_variants():
    regions = el.load_regions()
    assert el.parse_location_field('Grand Rapids, US-MI', regions) == ('Grand Rapids', 'US-MI', 'US', 'regional')
    assert el.parse_location_field('Las Vegas, US-NV, national', regions) == ('Las Vegas', 'US-NV', 'US', 'national')
    assert el.parse_location_field('Online', regions) == ('Online', None, None, 'regional')
    assert el.parse_location_field('Berlin, DE', regions) == ('Berlin', None, 'DE', 'national')
    with pytest.raises(ValueError):
        el.parse_location_field('Grand Rapids, US-ZZ', regions)
    with pytest.raises(ValueError):
        el.parse_location_field('', regions)


# -- CSV mapping ------------------------------------------------------------------

def test_csv_row_maps_to_an_approved_annual_calendar_row():
    row = {'Event': 'GrrCON', 'Start Date': '2026-09-24', 'End Date': '2026-09-25',
           'City': 'Grand Rapids', 'State': 'MI', 'URL': 'https://grrcon.com',
           'Source': 'official site', 'Type': 'Cybersecurity', 'Date Status': 'Confirmed'}
    ev = el.csv_row_to_event(row, guild_id=1)
    assert ev['status'] == 'approved' and ev['provenance'] == 'calendar'
    assert ev['recurrence'] == 'annual' and ev['scope'] == 'regional'
    assert ev['topic'] == 'cyber' and ev['date_status'] == 'confirmed'
    assert ev['region_code'] == 'US-MI' and ev['country_code'] == 'US'
    assert ev['fingerprint'] == 'grrcon:2026' and ev['decided_by'] == 0
    assert ev['source_note'] == 'official site' and ev['guild_id'] == 1


def test_csv_row_stamps_decided_at_so_cards_do_not_say_unknown_time():
    row = {'Event': 'GrrCON', 'Start Date': '2026-09-24', 'End Date': '2026-09-25',
           'City': 'Grand Rapids', 'State': 'MI', 'URL': '', 'Source': '',
           'Type': 'Cybersecurity', 'Date Status': 'Confirmed'}
    before = datetime.now(timezone.utc)
    ev = el.csv_row_to_event(row, guild_id=1)
    stamped = datetime.fromisoformat(ev['decided_at'])
    assert stamped.tzinfo is not None
    assert before <= stamped <= datetime.now(timezone.utc)


def test_csv_row_ontario_is_canada_and_missing_end_copies_start():
    row = {'Event': 'Ontario Hamfest 2026 (Burlington)', 'Start Date': '2026-09-12', 'End Date': '',
           'City': 'Burlington', 'State': 'ON', 'URL': '', 'Source': 'x', 'Type': 'Ham Radio',
           'Date Status': 'Estimated'}
    ev = el.csv_row_to_event(row, guild_id=1)
    assert ev['region_code'] == 'CA-ON' and ev['country_code'] == 'CA'
    assert ev['end_date'] == '2026-09-12' and ev['topic'] == 'ham'
    assert ev['date_status'] == 'estimated' and ev['url'] is None


def test_csv_def_con_is_national():
    row = {'Event': 'DEF CON 34', 'Start Date': '2026-08-06', 'End Date': '2026-08-09',
           'City': 'Las Vegas', 'State': 'NV', 'URL': 'https://defcon.org', 'Source': 'x',
           'Type': 'Cybersecurity', 'Date Status': 'Confirmed'}
    assert el.csv_row_to_event(row, guild_id=1)['scope'] == 'national'


# -- submit: resolving the "where" autocomplete value -------------------------

@pytest.mark.parametrize('where, national, expected', [
    ('US-MI', False, ('US-MI', 'US', 'regional')),
    ('US-NV', True, ('US-NV', 'US', 'national')),
    ('DE', False, (None, 'DE', 'national')),
    ('online', False, (None, None, 'regional')),
    ('Online', True, (None, None, 'regional')),
])
def test_resolve_place(where, national, expected):
    assert el.resolve_place(where, national, el.load_regions()) == expected


def test_resolve_place_rejects_free_text():
    with pytest.raises(ValueError, match='Pick'):
        el.resolve_place('Michigan', False, el.load_regions())


# -- location field (edit modal) -----------------------------------------------

@pytest.mark.parametrize('over, expected', [
    ({}, 'Grand Rapids, US-MI'),
    ({'scope': 'national', 'region_code': 'US-NV', 'city': 'Las Vegas'}, 'Las Vegas, US-NV, national'),
    ({'region_code': None, 'country_code': 'DE', 'city': 'Berlin', 'scope': 'national'}, 'Berlin, DE'),
    ({'region_code': None, 'country_code': None, 'city': 'Online'}, 'Online'),
])
def test_location_field_round_trips(over, expected):
    ev = {'city': 'Grand Rapids', 'region_code': 'US-MI', 'country_code': 'US', 'scope': 'regional', **over}
    assert el.location_field(ev) == expected
    city, region, country, scope = el.parse_location_field(expected, el.load_regions())
    assert (city, region, country, scope) == (ev['city'], ev['region_code'], ev['country_code'], ev['scope'])


def test_parse_location_field_handles_virtual_cities_and_commas():
    regions = el.load_regions()
    assert el.parse_location_field('Virtual', regions) == ('Virtual', None, None, 'regional')
    assert el.parse_location_field('Washington, D.C., US-DC', regions) == \
        ('Washington, D.C.', 'US-DC', 'US', 'regional')
    assert el.parse_location_field('Berlin, DE, national', regions) == ('Berlin', None, 'DE', 'national')


@pytest.mark.parametrize('row', [
    dict(city='Millbrook Discord Meetup', region_code=None, country_code=None, scope='regional'),
    dict(city='Online', region_code=None, country_code=None, scope='regional'),
    dict(city='Washington, D.C.', region_code='US-DC', country_code='US', scope='regional'),
    dict(city='Berlin', region_code=None, country_code='DE', scope='national'),
    # No code and a comma in the city: the bare city used to re-parse as
    # 'Washington' plus an unknown code 'D.C.', so the edit modal refused
    # a field the moderator had not touched.
    dict(city='Washington, D.C.', region_code=None, country_code=None, scope='regional'),
    # No code and a city that is spelled like a country code.
    dict(city='DE', region_code=None, country_code=None, scope='regional'),
])
def test_location_field_and_parse_location_field_round_trip(row):
    # A row with no code (an online/virtual event named freely) or a comma
    # in the city both used to break the round trip: location_field would
    # emit a line parse_location_field refused to parse back.
    regions = el.load_regions()
    parsed = el.parse_location_field(el.location_field(row), regions)
    assert parsed == (row['city'], row['region_code'], row['country_code'], row['scope'])


def test_location_field_anchors_a_no_code_event_with_online():
    assert el.location_field({'city': 'Washington, D.C.', 'region_code': None,
                              'country_code': None, 'scope': 'regional'}) == 'Washington, D.C., Online'
    # 'Online' as the city stays the bare word rather than doubling up.
    assert el.location_field({'city': 'Online', 'region_code': None,
                              'country_code': None, 'scope': 'regional'}) == 'Online'


def test_parse_location_field_reads_a_trailing_online_as_no_code():
    regions = el.load_regions()
    assert el.parse_location_field('Washington, D.C., online', regions) == \
        ('Washington, D.C.', None, None, 'regional')
    assert el.parse_location_field('DE, Online', regions) == ('DE', None, None, 'regional')


def test_provenances_include_hackertracker_and_unset_location_constant():
    from utils.events_logic import LOCATION_UNSET, PROVENANCES
    assert 'hackertracker' in PROVENANCES
    assert LOCATION_UNSET == 'Location TBD'


# -- international coverage & ISO-2 fallback (#270) ----------------------------

@pytest.mark.parametrize('code, expected_name', [
    ('AE', 'United Arab Emirates'),
    ('SG', 'Singapore'),
    ('BE', 'Belgium'),
    ('CH', 'Switzerland'),
    ('AT', 'Austria'),
    ('KR', 'South Korea'),
    ('TW', 'Taiwan'),
    ('SA', 'Saudi Arabia'),
])
def test_dedicated_international_hubs_ping_their_own_role(code, expected_name):
    regions = el.load_regions()
    assert regions.countries[code] == expected_name
    assert el.resolve_place(code, False, regions) == (None, code, 'national')
    ev = _ev(region_code=None, country_code=code, scope='national')
    assert el.role_names_for(ev, regions) == ['Cybersecurity Events', expected_name]


@pytest.mark.parametrize('code, city, expected_name', [
    ('QA', 'Doha', 'Qatar'),
    ('EE', 'Tallinn', 'Estonia'),
    ('CO', 'Bogota', 'Colombia'),
    ('PT', 'Lisbon', 'Portugal'),
    ('CL', 'Santiago', 'Chile'),
    ('UA', 'Kyiv', 'Ukraine'),
])
def test_iso_fallback_countries_keep_real_name_and_route_to_international(code, city, expected_name):
    regions = el.load_regions()
    assert regions.fallback_role == 'International'
    assert code not in regions.countries
    assert regions.name(code) == expected_name
    assert el.resolve_place(code, False, regions) == (None, code, 'national')
    assert el.parse_location_field(f'{city}, {code}', regions) == (city, None, code, 'national')
    row = {'city': city, 'region_code': None, 'country_code': code, 'scope': 'national'}
    assert el.location_field(row) == f'{city}, {code}'
    assert el.role_names_for(_ev(**row), regions) == ['Cybersecurity Events', 'International']
    assert (f'{expected_name} ({code})', code) in el.region_choices(regions, expected_name.lower())


def test_csv_row_supports_international_country_column():
    row = {'Event': 'FOSDEM 2027', 'Start Date': '2027-02-06', 'End Date': '2027-02-07',
           'City': 'Brussels', 'State': '', 'Country': 'BE', 'URL': 'https://fosdem.org',
           'Source': 'official site', 'Type': 'FOSS', 'Date Status': 'Estimated'}
    ev = el.csv_row_to_event(row, guild_id=1)
    assert ev['region_code'] is None and ev['country_code'] == 'BE'
    assert ev['scope'] == 'national' and ev['topic'] == 'foss'
    with pytest.raises(ValueError):
        el.csv_row_to_event({**row, 'Country': 'ZZ'}, guild_id=1)
    with pytest.raises(ValueError):
        el.csv_row_to_event({**row, 'Country': 'US', 'State': 'CA-ON'}, guild_id=1)


def test_clean_http_url_rejects_malformed_and_markdown_breakout():
    assert el.clean_http_url('https://grrcon.com/2027') == 'https://grrcon.com/2027'
    assert el.clean_http_url('https://') is None
    assert el.clean_http_url('https://@') is None
    assert el.clean_http_url('https://user:pass@example.com') is None
    assert el.clean_http_url('https://example.com:99999') is None
    assert el.clean_http_url('https://example.com> [Click](https://evil.example)') is None
    assert el.clean_http_url('https://example.com/' + 'a' * 300) is None
    clean, problem = _submit(url='https://example.com> [spoof](https://evil.example)')
    assert clean is None and 'http' in problem
    # Control chars and newlines in title/city are collapsed to single spaces.
    clean2, problem2 = _submit(title='Good Con\n#999 **Forged**', city='Detroit\r\nMI')
    assert problem2 is None
    assert '\n' not in clean2['title'] and '\r' not in clean2['city']


# -- auto-location enrichment (#290) ------------------------------------------

@pytest.mark.parametrize('title, tz, expected', [
    ('BSides Detroit 2027', 'America/Detroit', ('Detroit', 'US-MI', 'US', 'regional')),
    ('DEF CON Training Singapore', 'Asia/Singapore', ('Singapore', None, 'SG', 'national')),
    ('BSides Zurich 2027', 'Europe/Zurich', ('Zurich', None, 'CH', 'national')),
    ('BSidesSF 2027', 'America/Los_Angeles', ('San Francisco', 'US-CA', 'US', 'regional')),
    ('Ohio LinuxFest 2027', 'America/New_York', ('Columbus', 'US-OH', 'US', 'regional')),
    ('GrrCON', 'America/Detroit', ('Grand Rapids', 'US-MI', 'US', 'regional')),
    ('Hackers Teaching Hackers 2027', 'America/New_York', ('Columbus', 'US-OH', 'US', 'regional')),
    ('Queen City Con 2027', 'America/New_York', ('Cincinnati', 'US-OH', 'US', 'regional')),
    ('Unnamed Dubai Event', 'Asia/Dubai', ('Dubai', None, 'AE', 'national')),
    ('Unnamed Swiss Summit', 'Europe/Zurich', ('Zurich', None, 'CH', 'national')),
    ('Unnamed SG Con', 'Asia/Singapore', ('Singapore', None, 'SG', 'national')),
])
def test_infer_location_matches_title_and_unambiguous_timezone(title, tz, expected):
    assert el.infer_location(title, tz, regions=el.load_regions()) == expected


@pytest.mark.parametrize('title, tz', [
    ('DEF CON 34', 'America/Los_Angeles'),
    ('Obscure Midwest Con', 'America/Detroit'),
    ('Mystery Con 2027', 'America/New_York'),
    ('Unknown German Con', 'Europe/Berlin'),
    ('Unknown UK Con', 'Europe/London'),
    ('Unknown Con', 'UTC'),
])
def test_infer_location_leaves_ambiguous_titles_and_zones_unset(title, tz):
    assert el.infer_location(title, tz, regions=el.load_regions()) is None


def test_infer_location_disambiguates_shared_city_names_by_timezone():
    regions = el.load_regions()
    assert el.infer_location('BSides Birmingham 2027', 'Europe/London', regions=regions) == (
        'Birmingham', None, 'GB', 'national'
    )
    assert el.infer_location('BSides Birmingham 2027', 'America/Chicago', regions=regions) == (
        'Birmingham', 'US-AL', 'US', 'regional'
    )
    assert el.infer_location('BSides London 2027', 'America/Toronto', regions=regions) == (
        'London', 'CA-ON', 'CA', 'regional'
    )
    assert el.infer_location('BSides London 2027', 'Europe/London', regions=regions) == (
        'London', None, 'GB', 'national'
    )
    # Incompatible or missing timezone for an ambiguous city leaves location unset.
    assert el.infer_location('BSides London 2027', 'America/Los_Angeles', regions=regions) is None
    assert el.infer_location('BSides Birmingham 2027', 'America/New_York', regions=regions) is None
    assert el.infer_location('BSides London 2027', None, regions=regions) is None


# -- curated seed & fuzzy near-duplicate detection (#291) ---------------------

def test_seed_target_year_handles_normal_and_december_wrap():
    assert el.seed_target_year(10, date(2026, 9, 3)) == 2026
    assert el.seed_target_year(1, date(2026, 9, 3)) == 2027
    assert el.seed_target_year(2, date(2026, 9, 3)) is None
    assert el.seed_target_year(9, date(2026, 9, 3)) is None
    assert el.seed_target_year(2, date(2026, 11, 15)) == 2027
    assert el.seed_target_year(3, date(2026, 11, 15)) == 2027
    assert el.seed_target_year(4, date(2026, 11, 15)) is None


def test_find_near_duplicates_catches_real_variants_and_avoids_distinct_cities():
    existing = [
        {'id': 1, 'title': 'BSides San Francisco 2027', 'start_date': '2027-03-20',
         'end_date': '2027-03-21', 'status': 'approved', 'region_code': 'US-CA', 'country_code': 'US'},
        {'id': 2, 'title': 'DEF CON 35', 'start_date': '2027-08-05',
         'end_date': '2027-08-08', 'status': 'approved', 'region_code': 'US-NV', 'country_code': 'US'},
        {'id': 3, 'title': 'BSides RDU', 'start_date': '2027-10-29',
         'end_date': '2027-10-29', 'status': 'approved', 'region_code': 'US-NC', 'country_code': 'US'},
        {'id': 4, 'title': 'GrrCON Grand Rapids', 'start_date': '2027-09-23',
         'end_date': '2027-09-24', 'status': 'approved', 'region_code': 'US-MI', 'country_code': 'US'},
        {'id': 5, 'title': 'BSides Boston 2027', 'start_date': '2027-05-10',
         'end_date': '2027-05-11', 'status': 'approved', 'region_code': 'US-MA', 'country_code': 'US'},
        {'id': 6, 'title': 'BSides Dayton 2027', 'start_date': '2027-05-15',
         'end_date': '2027-05-15', 'status': 'approved', 'region_code': 'US-OH', 'country_code': 'US'},
    ]

    # Positive near-matches:
    sf = el.find_near_duplicates(
        {'title': 'BSidesSF 2027', 'start_date': '2027-03-20', 'region_code': 'US-CA', 'country_code': 'US'},
        existing,
    )
    assert [m.event_id for m in sf] == [1]

    dc = el.find_near_duplicates(
        {'title': 'DEFCON 35', 'start_date': '2027-08-05', 'region_code': 'US-NV', 'country_code': 'US'},
        existing,
    )
    assert [m.event_id for m in dc] == [2]

    rdu = el.find_near_duplicates(
        {'title': 'BSides RDU (Raleigh-Durham)', 'start_date': '2027-10-29', 'region_code': 'US-NC', 'country_code': 'US'},
        existing,
    )
    assert [m.event_id for m in rdu] == [3]

    grr = el.find_near_duplicates(
        {'title': 'GrrCON', 'start_date': '2027-09-23', 'region_code': 'US-MI', 'country_code': 'US'},
        existing,
    )
    assert [m.event_id for m in grr] == [4]

    # Negative non-matches (distinct cities MUST NOT collide even without region_code):
    austin = el.find_near_duplicates(
        {'title': 'BSides Austin 2027', 'start_date': '2027-05-10'},
        existing,
    )
    assert austin == []

    detroit = el.find_near_duplicates(
        {'title': 'BSides Detroit 2027', 'start_date': '2027-05-15'},
        existing,
    )
    assert detroit == []

    # DEF CON Training Singapore must NOT collide with DEF CON 35:
    dc_sg = el.find_near_duplicates(
        {'title': 'DEF CON Training Singapore', 'start_date': '2027-08-06'},
        existing,
    )
    assert dc_sg == []

    # Different year or far-away month must NOT match:
    next_year = el.find_near_duplicates(
        {'title': 'GrrCON', 'start_date': '2028-09-23'},
        existing,
    )
    assert next_year == []
    far_month = el.find_near_duplicates(
        {'title': 'GrrCON', 'start_date': '2027-03-23'},
        existing,
    )
    assert far_month == []


def test_find_near_duplicates_guards_brand_topic_location_and_prioritizes_active():
    existing = [
        {'id': 10, 'title': 'ARRL State Convention', 'start_date': '2027-09-05',
         'end_date': '2027-09-05', 'status': 'approved', 'topic': 'ham',
         'region_code': 'US-TX', 'country_code': 'US'},
        {'id': 11, 'title': 'BSides Columbus', 'start_date': '2027-10-15',
         'end_date': '2027-10-15', 'status': 'approved', 'topic': 'cyber',
         'region_code': 'US-OH', 'country_code': 'US'},
        {'id': 12, 'title': 'Ohio Ham Radio Conference', 'start_date': '2027-10-20',
         'end_date': '2027-10-20', 'status': 'approved', 'topic': 'ham',
         'region_code': 'US-OH', 'country_code': 'US'},
        {'id': 13, 'title': 'GrrCON', 'start_date': '2027-09-23',
         'end_date': '2027-09-24', 'status': 'rejected', 'topic': 'cyber',
         'region_code': 'US-MI', 'country_code': 'US'},
        {'id': 14, 'title': 'GrrCON Grand Rapids', 'start_date': '2027-09-23',
         'end_date': '2027-09-24', 'status': 'approved', 'topic': 'cyber',
         'region_code': 'US-MI', 'country_code': 'US'},
    ]
    # Stopword-only canonical title in a conflicting state must NOT match.
    assert el.find_near_duplicates(
        {'title': 'ARRL State Convention', 'start_date': '2027-09-05', 'topic': 'ham',
         'region_code': 'US-OH', 'country_code': 'US'},
        existing,
    ) == []
    # Distinct brand ('bsides') vs non-brand ('Columbus Con') must NOT match.
    assert el.find_near_duplicates(
        {'title': 'Columbus Con', 'start_date': '2027-10-15', 'topic': 'cyber',
         'region_code': 'US-OH', 'country_code': 'US'},
        existing,
    ) == []
    # Conflicting non-other topics ('cyber' vs 'ham') must NOT match on generic words.
    assert el.find_near_duplicates(
        {'title': 'Ohio Security Conference', 'start_date': '2027-10-20', 'topic': 'cyber',
         'region_code': 'US-OH', 'country_code': 'US'},
        existing,
    ) == []
    # Active ('approved') match sorts ahead of 'rejected' match even with slightly lower score.
    ranked = el.find_near_duplicates(
        {'title': 'GrrCON', 'start_date': '2027-09-23', 'topic': 'cyber',
         'region_code': 'US-MI', 'country_code': 'US'},
        existing,
    )
    assert [m.event_id for m in ranked] == [14, 13]
