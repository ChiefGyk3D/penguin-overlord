# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Everything the events cog shows in Discord.

One rule lives here that every poster path must honor: member-facing
posts mention roles and nothing else. `allowed_mentions` is the only way
to build the AllowedMentions for an events post, and it pins users and
everyone to False.
"""

from datetime import date
from typing import Callable, Optional

import discord

from utils.events_ical import MAX_GCAL_URL, discord_timestamp, google_calendar_url
from utils.events_logic import (LOCATION_UNSET, TOPIC_LABELS, TOPICS, clean_http_url,
                                clean_single_line, days_until, role_names_for)

COLOUR = {
    'pending': 0xF1C40F,
    'approved': 0x2ECC71,
    'rejected': 0x95A5A6,
    'cancelled': 0xE74C3C,
    'retired': 0x7F8C8D,
}

_DESC_BUDGET = 3900

_PUBLIC_PROVENANCE = {
    'member': 'Community submission',
    'calendar': 'Calendar import',
    'rollover': 'Annual rollover',
    'ai': 'Discovery',
    'hackertracker': 'Hacker Tracker',
}


def allowed_mentions(roles) -> discord.AllowedMentions:
    """Roles only. Never users, never everyone."""
    return discord.AllowedMentions(everyone=False, users=False, roles=list(roles), replied_user=False)


def format_dates(event: dict) -> str:
    start = date.fromisoformat(event['start_date'])
    end = date.fromisoformat(event['end_date'])
    if start == end:
        text = f'{start:%b} {start.day}, {start.year}'
    elif start.year == end.year and start.month == end.month:
        text = f'{start:%b} {start.day} to {end.day}, {start.year}'
    elif start.year == end.year:
        text = f'{start:%b} {start.day} to {end:%b} {end.day}, {start.year}'
    else:
        text = f'{start:%b} {start.day}, {start.year} to {end:%b} {end.day}, {end.year}'
    if event.get('date_status') == 'estimated':
        text += ' (estimated)'
    ts = discord_timestamp(event, style='F')
    if ts:
        text += f' ({ts})'
    return text


def location(event: dict, regions) -> str:
    city = clean_single_line(event.get('city'))
    area = None
    if event.get('region_code'):
        area = regions.name(event['region_code'])
    elif event.get('country_code'):
        area = regions.name(event['country_code'])
    parts = [city] if city else []
    if area and (not city or area.casefold() != city.casefold()):
        parts.append(area)
    text = ', '.join(p for p in parts if p)
    if event.get('scope') == 'national' and (event.get('region_code') or event.get('country_code')):
        text += ' (national)'
    return text


def countdown(days: int) -> str:
    if days <= 0:
        return 'today'
    if days == 1:
        return 'tomorrow'
    return f'in {days} days'


def source_link(event: dict) -> str | None:
    """The second link a discovered row carries: the listing it came from.
    Only Hacker Tracker rows have one today; the text names the source so
    a member knows what they are clicking."""
    ht_url = clean_http_url(event.get('source_url'))
    if event.get('provenance') == 'hackertracker' and ht_url:
        return f'On Hacker Tracker: {ht_url}'
    return None


def _join_bounded(lines: list[str], *, empty: str, overflow_suffix: str = '') -> str:
    if not lines:
        return empty
    kept: list[str] = []
    used = 0
    budget = _DESC_BUDGET - (len(overflow_suffix) + 1 if overflow_suffix else 0)
    for idx, line in enumerate(lines):
        sep = 1 if kept else 0
        if used + sep + len(line) > budget:
            remaining = len(lines) - idx
            if overflow_suffix:
                kept.append(overflow_suffix.format(remaining=remaining))
            break
        kept.append(line)
        used += sep + len(line)
    return '\n'.join(kept)


_AI_RELEVANCE_LABELS = {
    'relevant': 'Relevant',
    'unclear': 'Unclear',
    'off_topic': 'Off-topic',
    'unavailable': 'AI unavailable',
}


def _format_near_dup_dates(start_str: str, end_str: str) -> str:
    try:
        return format_dates({
            'start_date': start_str,
            'end_date': end_str or start_str,
            'date_status': 'confirmed',
        })
    except ValueError:
        return start_str


def review_card(
    event: dict,
    regions,
    *,
    provenance_line: str,
    decided: str | None = None,
    ai_relevance: str | None = None,
    near_duplicates: Optional[list] = None,
) -> discord.Embed:
    embed = discord.Embed(title=f"Event #{event['id']}: {event['title']}",
                          description=provenance_line,
                          colour=COLOUR.get(event['status'], 0x95A5A6))
    embed.add_field(name='When', value=format_dates(event), inline=True)
    embed.add_field(name='Where', value=location(event, regions), inline=True)
    embed.add_field(name='Topic', value=TOPIC_LABELS[event['topic']], inline=True)
    link_value = clean_http_url(event.get('url')) or 'none given'
    extra = source_link(event)
    if extra:
        link_value = f'{link_value}\n{extra}'
    embed.add_field(name='Link', value=link_value[:1024], inline=False)
    if event.get('notes'):
        embed.add_field(name='Notes', value=event['notes'][:1024], inline=False)
    effective_ai = ai_relevance if ai_relevance is not None else event.get('ai_relevance')
    if effective_ai:
        label = _AI_RELEVANCE_LABELS.get(str(effective_ai), clean_single_line(str(effective_ai)))
        embed.add_field(name='AI triage', value=label[:1024], inline=True)
    if near_duplicates:
        dup_lines = []
        for match in near_duplicates[:3]:
            eid = match.event_id if hasattr(match, 'event_id') else match['event_id']
            m_title = clean_single_line(match.title if hasattr(match, 'title') else match['title'])
            m_start = match.start_date if hasattr(match, 'start_date') else match['start_date']
            m_end = match.end_date if hasattr(match, 'end_date') else match.get('end_date', m_start)
            m_dates = _format_near_dup_dates(m_start, m_end)
            m_status = match.status if hasattr(match, 'status') else match.get('status')
            verdict = match.ai_verdict if hasattr(match, 'ai_verdict') else match.get('ai_verdict')
            tags = []
            if m_status:
                tags.append(f'[{clean_single_line(str(m_status))}]')
            if verdict:
                tags.append(f'[AI: {verdict}]')
            suffix = (' ' + ' '.join(tags)) if tags else ''
            dup_lines.append(f'Possible duplicate of #{eid} ({m_title}, {m_dates}){suffix}')
        embed.add_field(name='Possible duplicate', value='\n'.join(dup_lines)[:1024], inline=False)
    # Plain names, not mentions: the review channel must never ping.
    embed.add_field(name='Reminder tags', value=', '.join(role_names_for(event, regions)) or 'none',
                    inline=False)
    embed.set_footer(text=decided or 'Pending review')
    embed.set_author(name='Con Recon')
    return embed


def reminder_embed(event: dict, regions, days: int, *, changed: bool = False) -> discord.Embed:
    cancelled = event['status'] == 'cancelled'
    if cancelled:
        title = f"Cancelled: {event['title']}"
    elif changed:
        title = f"Updated: {event['title']} {countdown(days)}"
    else:
        title = f"{event['title']} {countdown(days)}"
    lines = [format_dates(event), location(event, regions), TOPIC_LABELS[event['topic']]]
    if cancelled and event.get('reject_reason'):
        lines.append(f"Reason: {event['reject_reason']}")
    if event.get('notes'):
        lines.append('')
        lines.append(event['notes'])
    cfp_close = event.get('cfp_close_date')
    cfp_url = clean_http_url(event.get('cfp_url'))
    if cfp_close or cfp_url:
        cfp_parts = []
        if cfp_close:
            cfp_parts.append(f'CFP closes {cfp_close}')
        if cfp_url:
            cfp_parts.append(f'[Submit CFP]({cfp_url})')
        lines.append(' - '.join(cfp_parts))
    ticket_url = clean_http_url(event.get('ticket_url'))
    if ticket_url:
        lines.append(f'[Tickets]({ticket_url})')
    ht_url = clean_http_url(event.get('source_url'))
    if event.get('provenance') == 'hackertracker' and ht_url:
        lines.append(f"[On Hacker Tracker]({ht_url})")
    embed = discord.Embed(title=title, url=clean_http_url(event.get('url')), description='\n'.join(lines),
                          colour=COLOUR['cancelled' if cancelled else 'approved'])
    if not cancelled:
        gcal = google_calendar_url(event, regions)
        embed.add_field(name='Calendar', value=f'[Add to Google Calendar]({gcal})', inline=False)
    embed.set_footer(text=f"Event #{event['id']}")
    embed.set_author(name='Con Recon')
    return embed


def cfp_reminder_embed(event: dict, regions, days_left: int) -> discord.Embed:
    """Reminder embed for an upcoming Call for Papers (CFP) closing deadline."""
    title = f"CFP Closing: {clean_single_line(event.get('title'))} {countdown(days_left)}"
    cfp_url = clean_http_url(event.get('cfp_url'))
    site_url = clean_http_url(event.get('url'))
    ticket_url = clean_http_url(event.get('ticket_url'))
    lines = [
        f"CFP closes: **{event.get('cfp_close_date')}** ({countdown(days_left)})",
        f'Event dates: {format_dates(event)}',
        location(event, regions),
        TOPIC_LABELS.get(event.get('topic'), 'Other'),
    ]
    if cfp_url:
        lines.append(f'[Submit CFP]({cfp_url})')
    if ticket_url:
        lines.append(f'[Tickets]({ticket_url})')
    if site_url and site_url != cfp_url:
        lines.append(f'Website: {site_url}')
    embed = discord.Embed(
        title=title,
        url=cfp_url or site_url,
        description='\n'.join(lines),
        colour=COLOUR['pending'],
    )
    embed.set_footer(text=f"Event #{event['id']}")
    embed.set_author(name='Con Recon')
    return embed


def proposal_card(event: dict, proposal: dict, regions=None, *, decided: str | None = None) -> discord.Embed:
    """Moderator proposal card showing side-by-side Old -> Proposed diff."""
    proposed = proposal.get('proposed') or {}
    status = proposal.get('status') or 'open'
    colour = COLOUR['pending'] if status == 'open' else (
        COLOUR['approved'] if status == 'applied' else COLOUR['rejected']
    )
    source = proposed.get('_source')
    source_url = clean_http_url(proposed.get('_source_url')) or clean_http_url(event.get('url'))
    if source == 'hackertracker':
        desc = 'Hacker Tracker reports updated dates for this event.'
    elif source == 'jsonld':
        desc = 'Verify job found structured event updates on the event site.'
    elif source == 'remote_ai':
        desc = 'Verify job extracted suggested updates from the event site.'
    else:
        desc = 'Suggested update for this event.'
    if source_url:
        desc = f'{desc}\nSource: {source_url}'

    embed = discord.Embed(
        title=f"Proposal #{proposal['id']} for Event #{event['id']}: {clean_single_line(event.get('title'))}",
        description=desc,
        colour=colour,
    )

    if 'title' in proposed and proposed['title'] != event.get('title'):
        old_t = clean_single_line(event.get('title')) or 'none'
        new_t = clean_single_line(proposed['title']) or 'none'
        embed.add_field(name='Title', value=f'{old_t} -> {new_t}'[:1024], inline=False)

    if 'start_date' in proposed or 'end_date' in proposed or 'date_status' in proposed:
        old_dates = format_dates(event)
        merged_dates = {
            **event,
            'start_date': proposed.get('start_date') or event['start_date'],
            'end_date': proposed.get('end_date') or event['end_date'],
            'date_status': proposed.get('date_status') or 'confirmed',
        }
        new_dates = format_dates(merged_dates)
        embed.add_field(name='Dates', value=f'{old_dates} -> {new_dates}'[:1024], inline=False)

    if any(k in proposed for k in ('city', 'region_code', 'country_code', 'scope')):
        if regions is not None:
            old_loc = location(event, regions) or 'none'
            merged_loc = {
                **event,
                'city': proposed.get('city', event.get('city')),
                'region_code': proposed.get('region_code', event.get('region_code')),
                'country_code': proposed.get('country_code', event.get('country_code')),
                'scope': proposed.get('scope', event.get('scope')),
            }
            new_loc = location(merged_loc, regions) or 'none'
        else:
            old_loc = clean_single_line(event.get('city')) or 'none'
            new_loc = clean_single_line(proposed.get('city')) or 'none'
        embed.add_field(name='Location', value=f'{old_loc} -> {new_loc}'[:1024], inline=False)

    if 'topic' in proposed and proposed['topic'] != event.get('topic'):
        old_topic = TOPIC_LABELS.get(event.get('topic'), str(event.get('topic') or 'none'))
        new_topic = TOPIC_LABELS.get(proposed['topic'], str(proposed['topic'] or 'none'))
        embed.add_field(name='Topic', value=f'{old_topic} -> {new_topic}'[:1024], inline=True)

    url_fields = (
        ('url', 'Website'),
        ('cfp_url', 'CFP URL'),
        ('ticket_url', 'Tickets URL'),
    )
    for key, label in url_fields:
        if key in proposed and proposed[key] != event.get(key):
            old_u = clean_http_url(event.get(key)) or 'none'
            new_u = clean_http_url(proposed[key]) or 'none'
            embed.add_field(name=label, value=f'{old_u} -> {new_u}'[:1024], inline=False)

    if 'cfp_close_date' in proposed and proposed['cfp_close_date'] != event.get('cfp_close_date'):
        old_cfp = event.get('cfp_close_date') or 'none'
        new_cfp = clean_single_line(str(proposed['cfp_close_date'] or '')) or 'none'
        embed.add_field(name='CFP Closes', value=f'{old_cfp} -> {new_cfp}'[:1024], inline=True)

    embed.set_footer(text=decided or f"Proposal #{proposal['id']} | Pending review")
    embed.set_author(name='Con Recon')
    return embed


def mismatch_embed(event: dict, *, ht_start: str, ht_end: str, source_url: str) -> discord.Embed:
    """Review-channel notice, no buttons: the organizer's dates on Hacker
    Tracker differ from an approved row. Phase 2b's verify job replaces
    this with a proposal card that applies the change in one click."""
    ours = format_dates(event)
    theirs = ht_start if ht_start == ht_end else f'{ht_start} to {ht_end}'
    body = (f'Calendar: {ours}\nHacker Tracker: {theirs}\n'
            f'Check {source_url} and use `/events edit {event["id"]}` if the organizer is right.')
    embed = discord.Embed(title=f"Hacker Tracker disagrees on #{event['id']}: {event['title']}",
                          description=body, colour=COLOUR['pending'])
    embed.set_author(name='Con Recon')
    return embed


def reminder_text(event: dict, role_mentions: list, missing: list) -> str:
    """Message content above the embed: the role pings, plus the plain
    names of roles the guild is missing so the post still says who it
    was for."""
    parts = list(role_mentions) + list(missing)
    return ' '.join(parts) if parts else 'Upcoming event'


def _line(event: dict, regions, today: date) -> str:
    title = clean_single_line(event.get('title'))
    name = f'~~{title}~~' if event['status'] == 'cancelled' else f'**{title}**'
    when = format_dates(event)
    safe_url = clean_http_url(event.get('url'))
    link = f' <{safe_url}>' if safe_url else ''
    ht_url = clean_http_url(event.get('source_url')) if event.get('provenance') == 'hackertracker' else None
    ht_link = f' [On Hacker Tracker](<{ht_url}>)' if ht_url else ''
    return (f"{name}: {when}, {location(event, regions)} "
            f"({countdown(days_until(event['start_date'], today))}){link}{ht_link}")


def list_embed(events: list, regions, *, today: str, page: int, pages: int, heading: str) -> discord.Embed:
    day = date.fromisoformat(today)
    lines = [_line(e, regions, day) for e in events]
    body = _join_bounded(lines, empty='Nothing scheduled in this window.',
                         overflow_suffix='...and {remaining} more on this page.')
    embed = discord.Embed(title=heading, description=body, colour=COLOUR['approved'])
    embed.set_footer(text=f'Page {page} of {pages}')
    embed.set_author(name='Con Recon')
    return embed


def _cfp_line(event: dict, today: date) -> str:
    title = clean_single_line(event.get('title'))
    close_date = event['cfp_close_date']
    days = days_until(close_date, today)
    cfp_url = clean_http_url(event.get('cfp_url')) or clean_http_url(event.get('url'))
    link = f' <{cfp_url}>' if cfp_url else ''
    return f'**{title}**: closes {close_date} ({countdown(days)}){link}'


def digest_embed(events: list, regions, *, today: str,
                 cfp_events: Optional[list] = None) -> discord.Embed:
    """Monday 30-day digest, grouped cleanly by topic with optional CFPs
    Closing Soon section and bounded length."""
    day = date.fromisoformat(today)
    cfps = list(cfp_events or [])
    if not events and not cfps:
        embed = discord.Embed(title='Con Recon: this month',
                              description='Nothing scheduled in the next 30 days.',
                              colour=COLOUR['approved'])
        embed.set_author(name='Con Recon')
        return embed
    grouped: dict[str, list[dict]] = {topic: [] for topic in TOPICS}
    for row in events:
        topic = row.get('topic') if row.get('topic') in grouped else 'other'
        grouped[topic].append(row)
    parts: list[str] = []
    used = 0
    truncated = 0
    suffix_reserve = 70
    budget = _DESC_BUDGET - suffix_reserve
    for topic in TOPICS:
        items = grouped[topic]
        if not items:
            continue
        header = f'**{TOPIC_LABELS[topic]}**'
        if parts:
            header = f'\n{header}'
        header_cost = len(header) + (1 if parts else 0)
        if used + header_cost > budget:
            truncated += len(items)
            continue
        first_line = _line(items[0], regions, day)
        if used + header_cost + 1 + len(first_line) > budget:
            truncated += len(items)
            continue
        parts.append(header)
        used += header_cost
        for idx, row in enumerate(items):
            line = _line(row, regions, day)
            if used + 1 + len(line) > budget:
                truncated += len(items) - idx
                break
            parts.append(line)
            used += 1 + len(line)
    if cfps:
        cfp_header = '\n**CFPs Closing Soon**' if parts else '**CFPs Closing Soon**'
        cfp_header_cost = len(cfp_header) + (1 if parts else 0)
        first_cfp = _cfp_line(cfps[0], day)
        if used + cfp_header_cost + 1 + len(first_cfp) <= budget:
            parts.append(cfp_header)
            used += cfp_header_cost
            for idx, row in enumerate(cfps):
                line = _cfp_line(row, day)
                if used + 1 + len(line) > budget:
                    truncated += len(cfps) - idx
                    break
                parts.append(line)
                used += 1 + len(line)
        else:
            truncated += len(cfps)
    if truncated:
        parts.append(f'\n...and {truncated} more event(s). Use /events list to browse all.')
    embed = discord.Embed(title='Con Recon: this month', description='\n'.join(parts), colour=COLOUR['approved'])
    embed.set_author(name='Con Recon')
    return embed


def pending_embed(events: list, *, page: int, pages: int, total: int,
                  guild_id: int, review_channel_id: Optional[int] = None) -> discord.Embed:
    """Paginated moderator pending queue with review-card jump links and
    Location TBD badges."""
    lines: list[str] = []
    for row in events:
        title = clean_single_line(row.get('title'))
        badge = ' [Location TBD]' if row.get('city') == LOCATION_UNSET else ''
        source = (f"from <@{row['submitted_by']}>" if row.get('submitted_by')
                  else row.get('provenance') or 'unknown')
        jump = ''
        if review_channel_id and row.get('review_message_id'):
            url = f"https://discord.com/channels/{guild_id}/{review_channel_id}/{row['review_message_id']}"
            jump = f' | [Review card]({url})'
        lines.append(f"#{row['id']} **{title}** ({row['start_date']}){badge}, {source}{jump}")
    body = _join_bounded(lines, empty='Nothing is waiting for review.',
                         overflow_suffix='...and {remaining} more on this page.')
    embed = discord.Embed(title=f'Pending review ({total})', description=body, colour=COLOUR['pending'])
    embed.set_footer(text=f'Page {page} of {pages}')
    embed.set_author(name='Con Recon')
    return embed


def info_embed(event: dict, regions, *, is_mod: bool = False,
               audit_rows: Optional[list[dict]] = None,
               format_time: Optional[Callable[[Optional[str]], str]] = None) -> discord.Embed:
    """Full details for one event, including calendar links and (for mods)
    recent audit history."""
    safe_url = clean_http_url(event.get('url'))
    embed = discord.Embed(title=f"Event #{event['id']}: {event['title']}",
                          url=safe_url,
                          colour=COLOUR.get(event['status'], 0x95A5A6))
    embed.add_field(name='When', value=format_dates(event), inline=True)
    embed.add_field(name='Where', value=location(event, regions), inline=True)
    embed.add_field(name='Topic', value=TOPIC_LABELS.get(event['topic'], 'Other'), inline=True)
    date_status = event.get('date_status') or 'confirmed'
    embed.add_field(name='Status', value=f"{event['status'].capitalize()} ({date_status} dates)", inline=True)
    embed.add_field(name='Recurrence', value=event.get('recurrence') or 'none', inline=True)
    prov = event.get('provenance') or 'unknown'
    if is_mod and prov == 'member' and event.get('submitted_by'):
        prov_text = f"Submitted by <@{event['submitted_by']}>"
    else:
        prov_text = _PUBLIC_PROVENANCE.get(prov, prov)
    embed.add_field(name='Provenance', value=prov_text, inline=True)

    link_lines: list[str] = []
    if safe_url:
        link_lines.append(f'Website: {safe_url}')
    cfp_url = clean_http_url(event.get('cfp_url'))
    cfp_close = event.get('cfp_close_date')
    if cfp_url and cfp_close:
        link_lines.append(f'CFP (closes {cfp_close}): {cfp_url}')
    elif cfp_url:
        link_lines.append(f'CFP: {cfp_url}')
    elif cfp_close:
        link_lines.append(f'CFP closes: {cfp_close}')
    ticket_url = clean_http_url(event.get('ticket_url'))
    if ticket_url:
        link_lines.append(f'Tickets: {ticket_url}')
    extra = source_link(event)
    if extra:
        link_lines.append(extra)
    ical_hint = 'iCal export: use `/events ical` to download an .ics file.'
    if event['status'] != 'cancelled':
        # Budget the Google Calendar URL against the remaining space inside
        # Discord's 1024-char embed field limit so neither the link nor the
        # /events ical hint is ever sliced mid-URL.
        fixed_len = sum(len(line) + 1 for line in link_lines) + len(ical_hint) + 1
        gcal_wrapper = len('[Add to Google Calendar]()')
        gcal_budget = min(MAX_GCAL_URL, 1024 - fixed_len - gcal_wrapper)
        if gcal_budget >= 120:
            gcal = google_calendar_url(event, regions, max_length=gcal_budget)
            link_lines.append(f'[Add to Google Calendar]({gcal})')
    link_lines.append(ical_hint)
    embed.add_field(name='Links & Calendar', value='\n'.join(link_lines)[:1024], inline=False)

    if event.get('notes'):
        embed.add_field(name='Notes', value=event['notes'][:1024], inline=False)
    if event.get('reject_reason') and (event['status'] == 'cancelled' or is_mod or event['status'] == 'rejected'):
        label = 'Cancellation reason' if event['status'] == 'cancelled' else 'Rejection reason'
        embed.add_field(name=label, value=event['reject_reason'][:1024], inline=False)
    if is_mod:
        embed.add_field(name='Reminder tags', value=', '.join(role_names_for(event, regions)) or 'none',
                        inline=False)
        if audit_rows:
            recent = audit_rows[-5:]
            audit_lines = []
            for row in recent:
                actor = 'system' if not row.get('actor_id') else f"<@{row['actor_id']}>"
                when = format_time(row.get('created_at')) if format_time else (row.get('created_at') or 'unknown')
                audit_lines.append(f"`{row['action']}` by {actor} at {when}")
            embed.add_field(name='Recent audit', value='\n'.join(audit_lines)[:1024], inline=False)
    embed.set_footer(text=f"Event #{event['id']}")
    embed.set_author(name='Con Recon')
    return embed


def mine_lines(events: list) -> str:
    lines = []
    for e in events:
        state = e['status']
        if state == 'rejected' and e.get('reject_reason'):
            state = f"rejected ({e['reject_reason']})"
        lines.append(f"#{e['id']} {e['title']} ({e['start_date']}): {state}")
    return '\n'.join(lines) or 'You have not submitted any events.'
