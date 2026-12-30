# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Events embeds: what members and moderators see, and the one mention
policy every post goes through."""

import re
import types
from urllib.parse import urlsplit

import pytest

from utils import events_cards as cards
from utils.events_logic import load_regions


@pytest.fixture(scope='module')
def regions():
    return load_regions()


def event(**over):
    base = dict(id=12, guild_id=1, title='GrrCON', topic='cyber', start_date='2026-09-24',
                end_date='2026-09-25', date_status='confirmed', city='Grand Rapids',
                region_code='US-MI', country_code='US', scope='regional',
                url='https://grrcon.com', notes=None, status='approved', provenance='member',
                submitted_by=42, decided_by=None, decided_at=None, reject_reason=None,
                created_at='2026-09-01T12:00:00+00:00')
    base.update(over)
    return base


# -- mention policy -----------------------------------------------------------

def test_allowed_mentions_never_pings_users_or_everyone():
    role = types.SimpleNamespace(id=5, name='Michigan')
    am = cards.allowed_mentions([role])
    assert am.everyone is False and am.users is False
    assert am.roles == [role]


def test_allowed_mentions_with_no_roles_pings_nothing():
    am = cards.allowed_mentions([])
    assert am.roles == [] and am.users is False and am.everyone is False


# -- text pieces --------------------------------------------------------------

@pytest.mark.parametrize('start, end, status, expected', [
    ('2026-09-24', '2026-09-25', 'confirmed', 'Sep 24 to 25, 2026'),
    ('2026-09-12', '2026-09-12', 'confirmed', 'Sep 12, 2026'),
    ('2026-08-06', '2026-08-09', 'estimated', 'Aug 6 to 9, 2026 (estimated)'),
    ('2026-12-30', '2027-01-02', 'confirmed', 'Dec 30, 2026 to Jan 2, 2027'),
])
def test_format_dates(start, end, status, expected):
    assert cards.format_dates(event(start_date=start, end_date=end, date_status=status)) == expected


def test_location_variants(regions):
    assert cards.location(event(), regions) == 'Grand Rapids, Michigan'
    assert cards.location(event(city='Online', region_code=None, country_code=None), regions) == 'Online'
    assert cards.location(event(city='Berlin', region_code=None, country_code='DE', scope='national'),
                          regions) == 'Berlin, Germany (national)'
    assert cards.location(event(city='Las Vegas', region_code='US-NV', scope='national'),
                          regions) == 'Las Vegas, Nevada (national)'


@pytest.mark.parametrize('days, expected', [(30, 'in 30 days'), (7, 'in 7 days'), (1, 'tomorrow'), (0, 'today')])
def test_countdown(days, expected):
    assert cards.countdown(days) == expected


# -- review card --------------------------------------------------------------

def test_review_card_shows_everything_a_mod_needs(regions):
    embed = cards.review_card(event(notes='Bring a badge'), regions,
                              provenance_line='Submitted by <@42>')
    assert embed.title == 'Event #12: GrrCON'
    names = {f.name: f.value for f in embed.fields}
    assert names['When'] == 'Sep 24 to 25, 2026'
    assert names['Where'] == 'Grand Rapids, Michigan'
    assert names['Topic'] == 'Cybersecurity'
    assert names['Link'] == 'https://grrcon.com'
    assert names['Notes'] == 'Bring a badge'
    assert names['Reminder tags'] == 'Cybersecurity Events, Michigan'
    assert 'Submitted by <@42>' in embed.description
    assert embed.footer.text == 'Pending review'


def test_review_card_decided_footer(regions):
    embed = cards.review_card(event(status='rejected', reject_reason='dupe'), regions,
                              provenance_line='Submitted by <@42>',
                              decided='Rejected by <@7> at 2026-09-02 10:00 ET: dupe')
    assert embed.footer.text == 'Rejected by <@7> at 2026-09-02 10:00 ET: dupe'


def test_review_card_has_no_em_dash(regions):
    embed = cards.review_card(event(), regions, provenance_line='Imported from the calendar')
    blob = (embed.title or '') + (embed.description or '') + ''.join(f.value for f in embed.fields)
    assert '—' not in blob


# -- reminders ----------------------------------------------------------------

def test_reminder_embed_and_text(regions):
    embed = cards.reminder_embed(event(), regions, 7)
    assert embed.title == 'GrrCON in 7 days'
    assert embed.url == 'https://grrcon.com'
    assert 'Sep 24 to 25, 2026' in embed.description
    assert 'Grand Rapids, Michigan' in embed.description
    assert embed.author.name == 'Con Recon'
    text = cards.reminder_text(event(), ['<@&1>', '<@&2>'], missing=['Michigan'])
    assert text.startswith('<@&1> <@&2>')
    assert 'Michigan' in text            # missing role named in plain text


def test_reminder_text_with_nothing_to_mention_is_plain(regions):
    assert cards.reminder_text(event(), [], missing=[]) == 'Upcoming event'


def test_cancelled_reminder_says_so(regions):
    embed = cards.reminder_embed(event(status='cancelled', reject_reason='venue lost'), regions, 0)
    assert embed.title.startswith('Cancelled: GrrCON')
    assert 'venue lost' in embed.description


def test_changed_reminder_is_marked_updated(regions):
    embed = cards.reminder_embed(event(), regions, 12, changed=True)
    assert embed.title == 'Updated: GrrCON in 12 days'


# -- lists and digest ---------------------------------------------------------

def test_list_embed_pages_and_strikes_cancelled(regions):
    rows = [event(), event(id=13, title='Ontario Hamfest', topic='ham', start_date='2026-09-12',
                           end_date='2026-09-12', city='Milton', region_code='CA-ON',
                           country_code='CA', status='cancelled')]
    embed = cards.list_embed(rows, regions, today='2026-09-03', page=1, pages=3, heading='Next 90 days')
    assert embed.title == 'Next 90 days'
    assert embed.footer.text == 'Page 1 of 3'
    assert '~~Ontario Hamfest~~' in embed.description
    assert '**GrrCON**' in embed.description and 'in 21 days' in embed.description
    assert '—' not in embed.description


def test_list_embed_empty(regions):
    embed = cards.list_embed([], regions, today='2026-09-03', page=1, pages=1, heading='Next 90 days')
    assert 'Nothing' in embed.description


def test_digest_embed_groups_by_week(regions):
    rows = [event(start_date='2026-09-08', end_date='2026-09-08'),
            event(id=14, title='Later', start_date='2026-09-30', end_date='2026-09-30')]
    embed = cards.digest_embed(rows, regions, today='2026-09-07')
    assert embed.title == 'Con Recon: this month'
    assert 'GrrCON' in embed.description and 'Later' in embed.description
    assert embed.description.index('GrrCON') < embed.description.index('Later')


def test_mine_lines(regions):
    text = cards.mine_lines([event(status='pending'), event(id=9, status='rejected', reject_reason='dupe')])
    assert '#12' in text and 'pending' in text
    assert '#9' in text and 'rejected (dupe)' in text


# -- Hacker Tracker link -------------------------------------------------------

def ht_event(**over):
    base = dict(provenance='hackertracker', source_url='https://hackertracker.app/DEFCON34',
               source_note='ht:DEFCON34', url='https://defcon.org')
    base.update(over)
    return event(**base)


def test_source_link_only_for_hackertracker_rows():
    assert cards.source_link(ht_event()) == 'On Hacker Tracker: https://hackertracker.app/DEFCON34'
    assert cards.source_link(event(source_url='https://example.com')) is None
    assert cards.source_link(ht_event(source_url=None)) is None


def test_review_card_link_field_carries_both_links(regions):
    embed = cards.review_card(ht_event(), regions, provenance_line='Found on Hacker Tracker')
    link = next(f for f in embed.fields if f.name == 'Link')
    assert link.value == 'https://defcon.org\nOn Hacker Tracker: https://hackertracker.app/DEFCON34'
    plain = cards.review_card(event(), regions, provenance_line='x')
    assert 'Hacker Tracker' not in next(f for f in plain.fields if f.name == 'Link').value


def test_reminder_embed_ends_with_the_listing_link(regions):
    embed = cards.reminder_embed(ht_event(), regions, 7)
    assert embed.description.splitlines()[-1] == '[On Hacker Tracker](https://hackertracker.app/DEFCON34)'
    assert embed.url == 'https://defcon.org'
    assert 'Hacker Tracker' not in cards.reminder_embed(event(), regions, 7).description


def test_mismatch_embed_names_both_date_pairs_and_the_edit_command():
    embed = cards.mismatch_embed(ht_event(id=12), ht_start='2026-08-05', ht_end='2026-08-09',
                                 source_url='https://hackertracker.app/DEFCON34')
    assert embed.title == 'Hacker Tracker disagrees on #12: GrrCON'
    assert 'Sep 24 to 25, 2026' in embed.description
    assert '2026-08-05' in embed.description and '2026-08-09' in embed.description
    assert '/events edit 12' in embed.description
    assert 'https://hackertracker.app/DEFCON34' in embed.description
    assert embed.author.name == 'Con Recon'


def test_list_embed_line_carries_the_hacker_tracker_link(regions):
    embed = cards.list_embed([ht_event()], regions, today='2026-09-03', page=1, pages=1, heading='Next 90 days')
    assert embed.description.endswith('[On Hacker Tracker](<https://hackertracker.app/DEFCON34>)')
    assert '<https://defcon.org> [On Hacker Tracker]' in embed.description


def test_list_embed_line_omits_the_link_for_non_hackertracker_rows(regions):
    embed = cards.list_embed([event()], regions, today='2026-09-03', page=1, pages=1, heading='Next 90 days')
    assert 'Hacker Tracker' not in embed.description


# -- Tier 1 upgrades: timestamps, grouped digest, pending, info, calendar -----

def test_format_dates_renders_discord_timestamp_when_time_and_tz_valid():
    ev = event(start_date='2026-09-24', end_date='2026-09-24', start_time='09:00', timezone='America/Detroit')
    formatted = cards.format_dates(ev)
    assert formatted.startswith('Sep 24, 2026 (<t:') and formatted.endswith(':F>)')
    bad = event(start_date='2026-09-24', end_date='2026-09-24', start_time='09:00', timezone='Mars/Olympus')
    assert cards.format_dates(bad) == 'Sep 24, 2026'


def test_location_renders_fallback_iso_country_name(regions):
    ev = event(city='Doha', region_code=None, country_code='QA', scope='national')
    assert cards.location(ev, regions) == 'Doha, Qatar (national)'


def _extract_gcal_url(text: str) -> str:
    match = re.search(r'\[Add to Google Calendar\]\(([^)]+)\)', text)
    assert match is not None, f'missing Google Calendar link in {text!r}'
    return match.group(1)


def test_reminder_embed_includes_google_calendar_field_for_active_only(regions):
    active = cards.reminder_embed(event(), regions, 7)
    cal = next((f for f in active.fields if f.name == 'Calendar'), None)
    assert cal is not None
    parsed = urlsplit(_extract_gcal_url(cal.value))
    assert parsed.scheme == 'https' and parsed.hostname == 'calendar.google.com'
    assert parsed.path == '/calendar/render'
    cancelled = cards.reminder_embed(event(status='cancelled', reject_reason='nope'), regions, 0)
    assert not any(f.name == 'Calendar' for f in cancelled.fields)


def test_digest_embed_groups_by_topic_and_bounds_length(regions):
    rows = [
        event(id=1, title='FOSDEM', topic='foss', start_date='2026-09-10', end_date='2026-09-11'),
        event(id=2, title='Hamfest', topic='ham', start_date='2026-09-12', end_date='2026-09-12'),
        event(id=3, title='GrrCON', topic='cyber', start_date='2026-09-24', end_date='2026-09-25'),
    ]
    embed = cards.digest_embed(rows, regions, today='2026-09-07')
    desc = embed.description
    assert '**Cybersecurity**' in desc and '**Ham Radio**' in desc and '**FOSS**' in desc
    assert desc.index('**Cybersecurity**') < desc.index('**Ham Radio**') < desc.index('**FOSS**')

    many = [event(id=i, title=f'Long Conference Name Number {i:03d} ' + 'X' * 40,
                  start_date='2026-09-10', end_date='2026-09-11') for i in range(60)]
    big = cards.digest_embed(many, regions, today='2026-09-07')
    assert len(big.description) <= 4096
    assert 'more event(s)' in big.description


def test_pending_embed_shows_location_tbd_and_jump_links():
    rows = [
        event(id=5, title='HT Con', city='Location TBD', provenance='hackertracker',
              submitted_by=None, review_message_id=999, status='pending'),
        event(id=6, title='Member Con', city='Detroit', provenance='member',
              submitted_by=42, review_message_id=None, status='pending'),
    ]
    embed = cards.pending_embed(rows, page=1, pages=2, total=10, guild_id=1, review_channel_id=6000)
    assert embed.title == 'Pending review (10)'
    assert embed.footer.text == 'Page 1 of 2'
    assert '[Location TBD]' in embed.description
    assert 'https://discord.com/channels/1/6000/999' in embed.description
    assert 'from <@42>' in embed.description


def test_info_embed_member_vs_mod(regions):
    ev = event(recurrence='annual', notes='Bring badges', date_status='estimated')
    member_embed = cards.info_embed(ev, regions, is_mod=False)
    member_fields = {f.name: f.value for f in member_embed.fields}
    assert 'Links & Calendar' in member_fields
    parsed = urlsplit(_extract_gcal_url(member_fields['Links & Calendar']))
    assert parsed.scheme == 'https' and parsed.hostname == 'calendar.google.com'
    assert parsed.path == '/calendar/render'
    assert '/events ical' in member_fields['Links & Calendar']
    assert 'Recent audit' not in member_fields
    assert 'Reminder tags' not in member_fields

    audit = [{'action': 'submit', 'actor_id': 42, 'created_at': '2026-09-01T12:00:00+00:00'}]
    mod_embed = cards.info_embed(ev, regions, is_mod=True, audit_rows=audit)
    mod_fields = {f.name: f.value for f in mod_embed.fields}
    assert 'Recent audit' in mod_fields and '`submit`' in mod_fields['Recent audit']
    assert 'Reminder tags' in mod_fields


def test_calendar_fields_stay_under_discord_1024_limit_and_strip_unsafe_urls(regions):
    big = event(
        title='A' * 110,
        notes='Detailed schedule and CFP info & details?\n' * 12,
        url='https://example.org/' + 'a' * 270,
        provenance='hackertracker',
        source_url='https://hackertracker.app/' + 'B' * 265,
    )
    rem = cards.reminder_embed(big, regions, 7)
    for field in rem.fields:
        assert len(field.value) <= 1024
    info = cards.info_embed(big, regions, is_mod=False)
    links = next(f.value for f in info.fields if f.name == 'Links & Calendar')
    assert len(links) <= 1024
    assert links.endswith('iCal export: use `/events ical` to download an .ics file.')
    # Google Calendar markdown link stays well-formed (closed parenthesis, never sliced mid-URL).
    gcal_line = next(line for line in links.splitlines() if line.startswith('[Add to Google Calendar]('))
    assert gcal_line.endswith(')')

    # Stored malformed URL cannot break out of angle brackets or Embed.url.
    bad = event(url='https://example.com> [spoof](https://evil.example)')
    listed = cards.list_embed([bad], regions, today='2026-09-03', page=1, pages=1, heading='List')
    assert 'spoof' not in listed.description
    assert cards.reminder_embed(bad, regions, 7).url is None

    # Embedded newlines in title cannot forge a fake queue entry in pending_embed.
    forged = event(id=5, title='Real Con\n#999 **Forged Con** (2026-10-01)', status='pending')
    pend = cards.pending_embed([forged], page=1, pages=1, total=1, guild_id=1, review_channel_id=6000)
    assert len(pend.description.splitlines()) == 1


# -- Phase 2b: proposal cards, CFP reminders, CFP digest & ticket links -------

def test_proposal_card_shows_old_to_proposed_diff_without_em_dash(regions):
    ev = event(id=12, start_date='2026-09-24', end_date='2026-09-25', date_status='estimated')
    proposal = {
        'id': 4,
        'event_id': 12,
        'status': 'open',
        'proposed': {
            'start_date': '2026-09-25',
            'end_date': '2026-09-26',
            'date_status': 'confirmed',
            'cfp_url': 'https://grrcon.com/cfp',
            'cfp_close_date': '2026-07-01',
            'ticket_url': 'https://grrcon.com/tickets',
            '_source': 'jsonld',
            '_source_url': 'https://grrcon.com',
        },
    }
    embed = cards.proposal_card(ev, proposal, regions)
    assert embed.title == 'Proposal #4 for Event #12: GrrCON'
    assert embed.author.name == 'Con Recon'
    fields = {f.name: f.value for f in embed.fields}
    assert 'Sep 24 to 25, 2026 (estimated) -> Sep 25 to 26, 2026' in fields['Dates']
    assert 'none -> https://grrcon.com/cfp' == fields['CFP URL']
    assert 'none -> 2026-07-01' == fields['CFP Closes']
    assert 'none -> https://grrcon.com/tickets' == fields['Tickets URL']
    blob = (embed.title or '') + (embed.description or '') + ''.join(f.value for f in embed.fields)
    assert '\u2014' not in blob and '\u2013' not in blob


def test_cfp_and_ticket_rendering_in_info_reminder_and_digest(regions):
    ev = event(
        id=12,
        start_date='2026-10-20',
        end_date='2026-10-21',
        cfp_url='https://grrcon.com/cfp',
        cfp_close_date='2026-09-14',
        ticket_url='https://grrcon.com/tickets',
    )
    info = cards.info_embed(ev, regions, is_mod=False)
    links = next(f.value for f in info.fields if f.name == 'Links & Calendar')
    assert 'CFP (closes 2026-09-14): https://grrcon.com/cfp' in links
    assert 'Tickets: https://grrcon.com/tickets' in links

    rem = cards.reminder_embed(ev, regions, 7)
    assert 'CFP closes 2026-09-14' in rem.description
    assert '[Submit CFP](https://grrcon.com/cfp)' in rem.description
    assert '[Tickets](https://grrcon.com/tickets)' in rem.description

    cfp_rem = cards.cfp_reminder_embed(ev, regions, 7)
    assert cfp_rem.title == 'CFP Closing: GrrCON in 7 days'
    assert cfp_rem.url == 'https://grrcon.com/cfp'
    assert '2026-09-14' in cfp_rem.description

    digest = cards.digest_embed([], regions, today='2026-09-07', cfp_events=[ev])
    assert '**CFPs Closing Soon**' in digest.description
    assert '**GrrCON**: closes 2026-09-14 (in 7 days) <https://grrcon.com/cfp>' in digest.description


def test_location_deduplicates_matching_city_and_area(regions):
    assert cards.location(event(city='Singapore', region_code=None, country_code='SG', scope='national'),
                          regions) == 'Singapore (national)'
    assert cards.location(event(city='Ohio', region_code='US-OH', country_code='US', scope='regional'),
                          regions) == 'Ohio'


def test_review_card_displays_ai_triage_and_near_duplicate_warning(regions):
    from utils.events_logic import NearDuplicate
    dup = NearDuplicate(
        event_id=9,
        title='BSides San Francisco 2027',
        start_date='2027-03-20',
        end_date='2027-03-21',
        status='approved',
        score=1.0,
        reason='canonical title match',
        ai_verdict='same',
    )
    embed = cards.review_card(
        event(id=44, title='BSidesSF 2027', status='pending', ai_relevance='relevant'),
        regions,
        provenance_line='Discovered from infosecmap',
        near_duplicates=[dup],
    )
    fields = {f.name: f.value for f in embed.fields}
    assert fields['AI triage'] == 'Relevant'
    assert 'Possible duplicate of #9 (BSides San Francisco 2027, Mar 20 to 21, 2027) [approved] [AI: same]' in (
        fields['Possible duplicate']
    )
    blob = (embed.title or '') + (embed.description or '') + ''.join(f.value for f in embed.fields)
    assert '\u2014' not in blob and '\u2013' not in blob

    unavail = cards.review_card(
        event(id=45, status='pending'),
        regions,
        provenance_line='Submitted by <@42>',
        ai_relevance='unavailable',
    )
    unavail_fields = {f.name: f.value for f in unavail.fields}
    assert unavail_fields['AI triage'] == 'AI unavailable'
