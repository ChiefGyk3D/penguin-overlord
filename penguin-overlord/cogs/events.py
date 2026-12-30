# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Community events: member submissions, moderator review, dated reminders.

Thin Discord layer. Decisions live in utils.events_logic, SQL in
utils.events_store, embeds in utils.events_cards. Spec:
docs/superpowers/specs/2026-09-03-conference-database-design.md.
"""

import asyncio
import io
import logging
import re
import time
from datetime import date, datetime, timedelta
from datetime import time as datetime_time
from pathlib import Path
from typing import Callable, Optional
from zoneinfo import ZoneInfo

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands, tasks

from ai import config as ai_config
from ai import extract as ai_extract
from ai.features import events_triage
from ai.keypool import KeyPool
from ai.manager import get_ai_manager
from utils import database
from utils import events_cards as cards
from utils import events_discovery, events_ical, hackertracker
from utils.config import section_config
from utils.database import get_database
from utils.events_logic import (DATE_STATUSES, LOCATION_UNSET, MAX_URL, RECURRENCES, TOPIC_LABELS, TOPIC_ROLES,
                                TOPICS, clean_http_url, clean_single_line, days_until, due_window,
                                find_near_duplicates, fingerprint, has_inferred_location,
                                load_known_events, load_regions, local_today, location_field, next_annual_dates,
                                parse_dates_field, parse_location_field, region_choices, resolve_place,
                                role_names_for, seed_target_year, strip_inferred_location_note, validate_submission)
from utils.events_store import EVENT_COLUMNS, EventsStore
from utils.http import client_session
from utils.metrics import (EVENTS_DECISIONS, EVENTS_DISCOVERY, EVENTS_DISCOVERY_CANDIDATES, EVENTS_PENDING,
                           EVENTS_POST_ERRORS, EVENTS_REMINDERS, EVENTS_ROLE_MISSING, EVENTS_SUBMISSIONS)
from utils.state import resolve_data_dir

logger = logging.getLogger('penguin.events')

PAGE_SIZE = 5
PENDING_PAGE_SIZE = 8
PAGER_TIMEOUT = 180
ICAL_MAX_EVENTS = 200
DISCOVER_COOLDOWN_SECONDS = 3600
LIST_DAYS = 365
NEXT_DAYS = 30
DISABLED_TEXT = 'Con Recon is not enabled on this server.'
TOPIC_CHOICES = [app_commands.Choice(name=label, value=key) for key, label in TOPIC_LABELS.items()]
RECURRENCE_CHOICES = [
    app_commands.Choice(name='None (one-off)', value='none'),
    app_commands.Choice(name='Annual', value='annual'),
]
DATE_STATUS_CHOICES = [
    app_commands.Choice(name='Confirmed', value='confirmed'),
    app_commands.Choice(name='Estimated', value='estimated'),
]
SWEEP_AT = (3, 0)
DIGEST_DAYS = 30
CFP_REMINDER_DAYS = 7
CFP_DIGEST_DAYS = 14
VERIFY_MAX_PER_RUN = 25
VERIFY_STALE_DAYS = 30
REJECTED_KEEP_DAYS = 180
MOD_ONLY_TEXT = 'Only moderators can do that.'
PROVENANCE_LINES = {
    'member': 'Submitted by <@{submitted_by}>',
    'calendar': 'Imported from the calendar',
    'rollover': 'Rolled over from #{parent_event_id}; dates are estimated until confirmed',
    'ai': 'Suggested by the discovery job',
    'hackertracker': 'Found on Hacker Tracker; the organizer set the dates. Set the location (Edit) before approving.',
}


class EventButton(discord.ui.DynamicItem[discord.ui.Button],
                  template=r'event:(?P<event_id>[0-9]+):(?P<verb>approve|reject|edit)'):
    """Persistent review button: the event id lives in the custom_id, so
    the card still works after a restart."""

    STYLES = {'approve': (discord.ButtonStyle.success, 'Approve'),
              'reject': (discord.ButtonStyle.danger, 'Reject'),
              'edit': (discord.ButtonStyle.secondary, 'Edit')}

    def __init__(self, event_id: int, verb: str):
        style, label = self.STYLES[verb]
        super().__init__(discord.ui.Button(style=style, label=label, custom_id=f'event:{event_id}:{verb}'))
        self.event_id = event_id
        self.verb = verb

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(int(match['event_id']), match['verb'])

    async def callback(self, interaction: discord.Interaction):
        logger.info('Event button %s:%s clicked by %s', self.event_id, self.verb, interaction.user)
        cog = interaction.client.get_cog('Events')
        if cog is None or cog.store is None:
            await interaction.response.send_message(DISABLED_TEXT, ephemeral=True)
            return
        await cog.handle_button(interaction, self.event_id, self.verb)


class EventMergeButton(discord.ui.DynamicItem[discord.ui.Button],
                       template=r'eventmerge:(?P<event_id>[0-9]+):(?P<target_id>[0-9]+)'):
    """Persistent one-click Merge button for fuzzy near-duplicate review cards."""

    def __init__(self, event_id: int, target_id: int):
        super().__init__(discord.ui.Button(
            style=discord.ButtonStyle.primary,
            label=f'Merge into #{target_id}',
            custom_id=f'eventmerge:{event_id}:{target_id}',
        ))
        self.event_id = event_id
        self.target_id = target_id

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(int(match['event_id']), int(match['target_id']))

    async def callback(self, interaction: discord.Interaction):
        logger.info('Event merge button %s->%s clicked by %s', self.event_id, self.target_id, interaction.user)
        cog = interaction.client.get_cog('Events')
        if cog is None or cog.store is None:
            await interaction.response.send_message(DISABLED_TEXT, ephemeral=True)
            return
        await cog.handle_merge_button(interaction, self.event_id, self.target_id)


def review_view(event_id: int, *, merge_target_id: Optional[int] = None) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    for verb in ('approve', 'reject', 'edit'):
        view.add_item(EventButton(event_id, verb))
    if merge_target_id is not None:
        view.add_item(EventMergeButton(event_id, merge_target_id))
    return view


class EventProposalButton(discord.ui.DynamicItem[discord.ui.Button],
                          template=r'eventprop:(?P<proposal_id>[0-9]+):(?P<verb>apply|ignore)'):
    """Persistent 1-click proposal button: the proposal id lives in the
    custom_id so proposal cards still work across restarts."""

    STYLES = {
        'apply': (discord.ButtonStyle.success, 'Apply'),
        'ignore': (discord.ButtonStyle.secondary, 'Ignore'),
    }

    def __init__(self, proposal_id: int, verb: str):
        style, label = self.STYLES[verb]
        super().__init__(discord.ui.Button(style=style, label=label, custom_id=f'eventprop:{proposal_id}:{verb}'))
        self.proposal_id = proposal_id
        self.verb = verb

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(int(match['proposal_id']), match['verb'])

    async def callback(self, interaction: discord.Interaction):
        logger.info('Event proposal button %s:%s clicked by %s', self.proposal_id, self.verb, interaction.user)
        cog = interaction.client.get_cog('Events')
        if cog is None or cog.store is None:
            await interaction.response.send_message(DISABLED_TEXT, ephemeral=True)
            return
        await cog.handle_proposal_button(interaction, self.proposal_id, self.verb)


def proposal_view(proposal_id: int) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    for verb in ('apply', 'ignore'):
        view.add_item(EventProposalButton(proposal_id, verb))
    return view


class EventPagerView(discord.ui.View):
    """Interactive Prev/Next pager with bounded timeout and author check so
    other users cannot flip someone else's results."""

    def __init__(self, *, author_id: int, page: int, pages: int,
                 render: Callable[[int], discord.Embed], timeout: float = PAGER_TIMEOUT):
        super().__init__(timeout=timeout)
        self.author_id = author_id
        self.page = page
        self.pages = pages
        self.render = render
        self.interaction: Optional[discord.Interaction] = None
        self._sync_buttons()

    def _sync_buttons(self) -> None:
        self.prev_button.disabled = self.page <= 1
        self.next_button.disabled = self.page >= self.pages

    async def _guard_author(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message(
                'Only the person who ran this command can change pages.', ephemeral=True)
            return False
        return True

    @discord.ui.button(label='Previous', style=discord.ButtonStyle.secondary)
    async def prev_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await self._guard_author(interaction):
            return
        self.page = max(1, self.page - 1)
        self._sync_buttons()
        await interaction.response.edit_message(embed=self.render(self.page), view=self)

    @discord.ui.button(label='Next', style=discord.ButtonStyle.secondary)
    async def next_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await self._guard_author(interaction):
            return
        self.page = min(self.pages, self.page + 1)
        self._sync_buttons()
        await interaction.response.edit_message(embed=self.render(self.page), view=self)

    async def on_timeout(self) -> None:
        for child in self.children:
            if isinstance(child, discord.ui.Button):
                child.disabled = True
        if self.interaction is not None:
            try:
                await self.interaction.edit_original_response(view=self)
            except (discord.HTTPException, AttributeError) as exc:
                logger.debug('EventPagerView timeout edit skipped: %s', exc)


class RejectModal(discord.ui.Modal, title='Reject event'):
    reason = discord.ui.TextInput(label='Reason (the submitter sees this)', max_length=200)

    def __init__(self, cog, event_id: int):
        super().__init__()
        self.cog = cog
        self.event_id = event_id

    async def on_submit(self, interaction: discord.Interaction):
        await self.cog.decide(interaction, self.event_id, 'rejected', reason=self.reason.value.strip())


class EditModal(discord.ui.Modal):
    """Moderator edit of any event, any status. Free-text fields that the
    logic module parses back; a parse failure is reported and nothing is
    saved."""

    def __init__(self, cog, event: dict):
        super().__init__(title=f"Edit event #{event['id']}")
        self.cog = cog
        self.event_id = event['id']
        dates = event['start_date'] if event['start_date'] == event['end_date'] \
            else f"{event['start_date']} to {event['end_date']}"
        self.title_field = discord.ui.TextInput(label='Title', default=event['title'], max_length=120)
        self.dates = discord.ui.TextInput(label='Dates: YYYY-MM-DD or YYYY-MM-DD to YYYY-MM-DD',
                                          default=dates, max_length=24)
        self.location = discord.ui.TextInput(label='Location: City, US-MI[, national] or Online',
                                             default=location_field(event), max_length=80)
        self.url = discord.ui.TextInput(label='URL', default=event['url'] or '', required=False, max_length=300)
        self.notes = discord.ui.TextInput(label='Notes', style=discord.TextStyle.paragraph,
                                          default=event['notes'] or '', required=False, max_length=500)
        for item in (self.title_field, self.dates, self.location, self.url, self.notes):
            self.add_item(item)

    async def on_submit(self, interaction: discord.Interaction):
        try:
            changes = self.cog.parse_edit(title=self.title_field.value, dates=self.dates.value,
                                          location=self.location.value, url=self.url.value,
                                          notes=self.notes.value)
        except ValueError as e:
            await interaction.response.send_message(str(e), ephemeral=True)
            return
        await self.cog.apply_edit(interaction, self.event_id, changes)


class Events(commands.Cog):
    """Conference and meetup calendar with role-targeted reminders."""

    def __init__(self, bot):
        self.bot = bot
        self.cfg = section_config(bot, 'events')
        self.store: Optional[EventsStore] = None
        self.regions = load_regions()
        self._warned_roles: dict = {}    # role name -> local date it was last warned about
        self._discover_last_run: dict[int, float] = {}    # guild_id -> monotonic timestamp
        self._monotonic = time.monotonic
        self._verify_has_keys: bool = True
        self._status_keypool_keys: Optional[tuple[str, ...]] = None
        self._status_keypool: Optional[KeyPool] = None
        tz = ZoneInfo(self.cfg.timezone)
        self.poster = tasks.loop(time=datetime_time(*self.cfg.post_at, tzinfo=tz))(self._poster_tick)
        self.sweeper = tasks.loop(time=datetime_time(*SWEEP_AT, tzinfo=tz))(self._sweep_tick)
        self.poster.before_loop(self._wait_ready)
        self.sweeper.before_loop(self._wait_ready)

    # -- lifecycle ------------------------------------------------------------

    async def cog_load(self):
        if not self.cfg.enabled:
            logger.info('Events disabled (EVENTS_ENABLED=false)')
            return
        await self.attach()
        self.bot.add_dynamic_items(EventButton, EventMergeButton, EventProposalButton)
        if self.cfg.verify_enabled:
            ai_settings = getattr(getattr(self.bot, 'config', None), 'ai', None)
            self._verify_has_keys = bool(ai_config.gemini_api_keys(ai_settings))
            if not self._verify_has_keys:
                logger.warning(
                    'Events: EVENTS_VERIFY_ENABLED=true but no usable remote API key pool is configured; '
                    'Sunday verify job will run structured JSON-LD verification only until keys are set.'
                )
        self.poster.start()
        self.sweeper.start()
        logger.info('Events active: channel=%s review=%s dry_run=%s post_at=%02d:%02d %s reminders=%s',
                    self.cfg.channel_id, self.cfg.review_channel_id, self.cfg.dry_run,
                    *self.cfg.post_at, self.cfg.timezone, self.cfg.reminder_days)
        if not self.cfg.review_channel_id:
            logger.warning('Events: no review channel (set EVENTS_REVIEW_CHANNEL_ID or MOD_ALERT_CHANNEL_ID). '
                           'Submissions will be stored but no review cards will post; '
                           'moderators can only find them with /events pending.')
        guilds = getattr(self.bot, 'guilds', None) or []
        if len(guilds) > 1:
            logger.warning('Events: the bot is in %d guilds, but phase 1 posts to one channel. '
                           'Only events from the guild that owns the events channel are posted; '
                           'the other guilds are ignored.', len(guilds))

    async def cog_unload(self):
        self.poster.cancel()
        self.sweeper.cancel()
        # Loop.cancel() only requests cancellation; the underlying task is
        # not actually done until the event loop gets a turn to process it,
        # so is_running() would still read True to a caller that checks
        # right after unload. Yield once so cog_unload really does leave
        # both loops stopped, not just asked to stop.
        await asyncio.sleep(0)

    async def _wait_ready(self):
        await self.bot.wait_until_ready()

    async def _poster_tick(self):
        try:
            await self.run_poster()
        except Exception:
            logger.exception('Events poster failed')

    async def _sweep_tick(self):
        try:
            await self.run_sweep()
        except Exception:
            logger.exception('Events sweep failed')

    async def attach(self):
        """Open the store. Separate from cog_load so tests can attach
        without starting the clock loops."""
        self.store = EventsStore(await get_database())

    def today(self) -> date:
        return local_today(self.cfg.timezone)

    async def _refuse_if_off(self, interaction: discord.Interaction) -> bool:
        if self.store is None:
            await interaction.response.send_message(DISABLED_TEXT, ephemeral=True)
            return True
        return False

    # -- autocomplete ---------------------------------------------------------

    async def _where_autocomplete(self, interaction: discord.Interaction, current: str):
        return [app_commands.Choice(name=label, value=value)
                for label, value in region_choices(self.regions, current)]

    async def _source_autocomplete(self, interaction: discord.Interaction, current: str):
        needle = (current or '').strip().lower()
        choices = [('Hacker Tracker (hackertracker)', 'hackertracker')]
        for src in self._discovery_sources():
            choices.append((f'{src.name} ({src.key})', src.key))
        if needle:
            choices = [(label, val) for label, val in choices
                       if needle in label.lower() or needle in val.lower()]
        return [app_commands.Choice(name=label[:100], value=val) for label, val in choices[:25]]

    # -- member commands ------------------------------------------------------

    # guild_only: every command below reads or writes rows keyed on
    # interaction.guild_id, which is None in a DM.
    events = app_commands.Group(name='events', description='Con Recon: the community conference calendar',
                                guild_only=True)

    def _pager_view(self, author_id: int, page: int, pages: int,
                    render: Callable[[int], discord.Embed]) -> Optional[EventPagerView]:
        if pages <= 1:
            return None
        return EventPagerView(author_id=author_id, page=page, pages=pages, render=render)

    def _resolve_where_filter(self, where: Optional[str]) -> tuple[Optional[str], Optional[str], bool]:
        region_code = country_code = None
        online = bool(where) and where.strip().lower() == 'online'
        if where and not online:
            region_code, country_code, _ = resolve_place(where, False, self.regions)
            if region_code:
                country_code = None                      # filter on the region alone
        return region_code, country_code, online

    @events.command(name='list', description='Upcoming events, soonest first')
    @app_commands.describe(topic='Only this topic', where='Only this state, province or country',
                           page='Page number')
    @app_commands.choices(topic=TOPIC_CHOICES)
    @app_commands.autocomplete(where=_where_autocomplete)
    async def events_list(self, interaction: discord.Interaction, topic: Optional[str] = None,
                          where: Optional[str] = None, page: app_commands.Range[int, 1, 50] = 1):
        if await self._refuse_if_off(interaction):
            return
        try:
            region_code, country_code, online = self._resolve_where_filter(where)
        except ValueError as e:
            await interaction.response.send_message(str(e), ephemeral=True)
            return
        today = self.today().isoformat()
        rows = await self.store.list_upcoming(interaction.guild_id, today=today, days=LIST_DAYS,
                                              topic=topic, region_code=region_code, country_code=country_code,
                                              online=online)
        pages = max(1, (len(rows) + PAGE_SIZE - 1) // PAGE_SIZE)
        page = min(page, pages)
        heading = 'Upcoming events'
        if topic:
            heading += f': {TOPIC_LABELS[topic]}'
        if where:
            heading += f' in {self.regions.name(region_code or country_code) or "Online"}'

        def render(p: int) -> discord.Embed:
            chunk = rows[(p - 1) * PAGE_SIZE:p * PAGE_SIZE]
            return cards.list_embed(chunk, self.regions, today=today, page=p, pages=pages, heading=heading)

        view = self._pager_view(interaction.user.id, page, pages, render)
        kwargs = {'embed': render(page), 'allowed_mentions': cards.allowed_mentions([])}
        if view is not None:
            kwargs['view'] = view
        await interaction.response.send_message(**kwargs)
        if view is not None:
            view.interaction = interaction

    @events.command(name='next', description=f'Everything in the next {NEXT_DAYS} days')
    @app_commands.describe(topic='Only this topic')
    @app_commands.choices(topic=TOPIC_CHOICES)
    async def events_next(self, interaction: discord.Interaction, topic: Optional[str] = None):
        if await self._refuse_if_off(interaction):
            return
        today = self.today().isoformat()
        rows = await self.store.list_upcoming(interaction.guild_id, today=today, days=NEXT_DAYS, topic=topic)
        pages = max(1, (len(rows) + PAGE_SIZE - 1) // PAGE_SIZE)
        heading = f'Next {NEXT_DAYS} days'
        if topic:
            heading += f': {TOPIC_LABELS[topic]}'

        def render(p: int) -> discord.Embed:
            chunk = rows[(p - 1) * PAGE_SIZE:p * PAGE_SIZE]
            return cards.list_embed(chunk, self.regions, today=today, page=p, pages=pages, heading=heading)

        view = self._pager_view(interaction.user.id, 1, pages, render)
        kwargs = {'embed': render(1), 'allowed_mentions': cards.allowed_mentions([])}
        if view is not None:
            kwargs['view'] = view
        await interaction.response.send_message(**kwargs)
        if view is not None:
            view.interaction = interaction

    @events.command(name='search', description='Find an event by name or city')
    @app_commands.describe(query='Part of the name or city')
    async def events_search(self, interaction: discord.Interaction, query: app_commands.Range[str, 2, 80]):
        if await self._refuse_if_off(interaction):
            return
        today = self.today().isoformat()
        rows = await self.store.search(interaction.guild_id, query, today=today)
        pages = max(1, (len(rows) + PAGE_SIZE - 1) // PAGE_SIZE)
        heading = f'Events matching "{query}"'

        def render(p: int) -> discord.Embed:
            chunk = rows[(p - 1) * PAGE_SIZE:p * PAGE_SIZE]
            return cards.list_embed(chunk, self.regions, today=today, page=p, pages=pages, heading=heading)

        view = self._pager_view(interaction.user.id, 1, pages, render)
        kwargs = {'embed': render(1), 'ephemeral': True}
        if view is not None:
            kwargs['view'] = view
        await interaction.response.send_message(**kwargs)
        if view is not None:
            view.interaction = interaction

    @events.command(name='info', description='Full details for one event')
    @app_commands.describe(event_id='Event id')
    async def events_info(self, interaction: discord.Interaction, event_id: int):
        if await self._refuse_if_off(interaction):
            return
        row = await self.store.get(event_id)
        if row is None or row['guild_id'] != interaction.guild_id:
            await interaction.response.send_message(f'No event #{event_id} here.', ephemeral=True)
            return
        is_mod = self._is_mod(interaction)
        if row['status'] not in ('approved', 'cancelled') and not is_mod and row.get('submitted_by') != interaction.user.id:
            await interaction.response.send_message(f'No event #{event_id} here.', ephemeral=True)
            return
        audit_rows = await self.store.audit_rows(event_id) if is_mod else None
        embed = cards.info_embed(row, self.regions, is_mod=is_mod, audit_rows=audit_rows, format_time=self._local)
        await interaction.response.send_message(embed=embed, ephemeral=True,
                                                allowed_mentions=cards.allowed_mentions([]))

    @events.command(name='ical', description='Export matching upcoming events as an .ics calendar file')
    @app_commands.describe(topic='Only this topic', where='Only this state, province or country')
    @app_commands.choices(topic=TOPIC_CHOICES)
    @app_commands.autocomplete(where=_where_autocomplete)
    async def events_ical(self, interaction: discord.Interaction, topic: Optional[str] = None,
                          where: Optional[str] = None):
        if await self._refuse_if_off(interaction):
            return
        try:
            region_code, country_code, online = self._resolve_where_filter(where)
        except ValueError as e:
            await interaction.response.send_message(str(e), ephemeral=True)
            return
        today = self.today().isoformat()
        rows = await self.store.list_upcoming(interaction.guild_id, today=today, days=LIST_DAYS,
                                              topic=topic, region_code=region_code, country_code=country_code,
                                              online=online)
        approved = [r for r in rows if r['status'] == 'approved']
        if not approved:
            await interaction.response.send_message('No upcoming approved events match those filters.',
                                                    ephemeral=True)
            return
        exported = approved[:ICAL_MAX_EVENTS]
        ics_bytes = events_ical.build_calendar(exported, self.regions)
        attachment = discord.File(io.BytesIO(ics_bytes), filename='con-recon-events.ics')
        note = f'Exported {len(exported)} upcoming event(s).'
        if len(approved) > ICAL_MAX_EVENTS:
            note += f' (capped at {ICAL_MAX_EVENTS} of {len(approved)} matching events)'
        await interaction.response.send_message(note, file=attachment, ephemeral=True)

    @events.command(name='submit', description='Suggest an event for the calendar')
    @app_commands.describe(title='Event name', topic='What kind of event', start='Start date, YYYY-MM-DD',
                           end='End date, YYYY-MM-DD (blank for one day)',
                           city='City, or Online', where='State, province or country (start typing)',
                           url='Event website', notes='Anything else, up to 500 characters',
                           national='Notify the whole country, not just the state or province')
    @app_commands.choices(topic=TOPIC_CHOICES)
    @app_commands.autocomplete(where=_where_autocomplete)
    async def events_submit(self, interaction: discord.Interaction, title: str, topic: str, start: str,
                            city: str, where: str, end: Optional[str] = None, url: Optional[str] = None,
                            notes: Optional[str] = None, national: bool = False):
        if await self._refuse_if_off(interaction):
            return
        guild_id, user = interaction.guild_id, interaction.user
        clean, problem = validate_submission(title=title, topic=topic, start=start, end=end, city=city,
                                             url=url, notes=notes, today=self.today())
        if problem:
            await interaction.response.send_message(problem, ephemeral=True)
            return
        try:
            region_code, country_code, scope = resolve_place(where, national, self.regions)
        except ValueError as e:
            await interaction.response.send_message(str(e), ephemeral=True)
            return
        # The sync validation is done; everything from here does I/O
        # (post_review_card becomes a real HTTP call once Task 8 lands), so
        # acknowledge the interaction now rather than risk the 3 second
        # token expiring after the row is already inserted.
        await interaction.response.defer(ephemeral=True, thinking=True)
        existing = await self.store.find_fingerprint(guild_id, clean['fingerprint'])
        if existing:
            await interaction.followup.send(
                f"That matches #{existing['id']}, {existing['title']} ({existing['status']}). "
                'If the details changed, ask a moderator to edit it.', ephemeral=True)
            return
        open_count = await self.store.count_open_submissions(guild_id, user.id)
        if open_count >= self.cfg.max_pending_per_member:
            await interaction.followup.send(
                f'You already have {open_count} submissions waiting for review. '
                'Once a moderator handles those you can add more.', ephemeral=True)
            return
        row = {
            **clean, 'guild_id': guild_id, 'start_time': None, 'timezone': None,
            'date_status': 'confirmed', 'region_code': region_code, 'country_code': country_code,
            'scope': scope, 'recurrence': 'none', 'parent_event_id': None, 'status': 'pending',
            'provenance': 'member', 'submitted_by': user.id, 'source_url': None, 'source_note': None,
        }
        ai_relevance, near_dups, ai_enabled = await self._triage_candidate(guild_id, row)
        row['ai_relevance'] = ai_relevance
        event_id = await self.store.insert(row, actor_id=user.id, action='submit')
        EVENTS_SUBMISSIONS.labels(provenance='member').inc()
        # The gauge has no guild label, so it is the count across every
        # guild; a per-guild number here made the last writer win.
        EVENTS_PENDING.set(await self.store.pending_count())
        event = await self.store.get(event_id)
        card_ai = ai_relevance if ai_relevance is not None else ('unavailable' if ai_enabled else None)
        message_id = await self._send_review_card(event, ai_relevance=card_ai, near_duplicates=near_dups)
        if message_id:
            await self.store.set_review_message(event_id, message_id)
        logger.info('Event #%d submitted by %s: %s (%s)', event_id, user.id, clean['title'], clean['start_date'])
        await interaction.followup.send(
            f"Thanks. #{event_id} {clean['title']} is in the review queue; a moderator will look at it. "
            'You can check on it with /events mine.', ephemeral=True)

    @events.command(name='mine', description='Your submissions and what happened to them')
    async def events_mine(self, interaction: discord.Interaction):
        if await self._refuse_if_off(interaction):
            return
        rows = await self.store.mine(interaction.guild_id, interaction.user.id)
        await interaction.response.send_message(cards.mine_lines(rows), ephemeral=True)

    # -- moderator surface -----------------------------------------------------

    async def _channel(self, channel_id: Optional[int]):
        if not channel_id:
            return None
        channel = self.bot.get_channel(channel_id)
        if channel is None and hasattr(self.bot, 'fetch_channel'):
            try:
                channel = await self.bot.fetch_channel(channel_id)
            except discord.HTTPException:
                channel = None
        return channel

    def _local(self, iso: Optional[str]) -> str:
        if not iso:
            return 'unknown time'
        stamp = datetime.fromisoformat(iso).astimezone(ZoneInfo(self.cfg.timezone))
        return stamp.strftime('%Y-%m-%d %H:%M ') + ('ET' if self.cfg.timezone == 'America/New_York'
                                                    else stamp.strftime('%Z'))

    def decided_line(self, event: dict) -> str:
        who = 'the sweep' if not event.get('decided_by') else f"<@{event['decided_by']}>"
        text = f"{event['status'].capitalize()} by {who} at {self._local(event.get('decided_at'))}"
        if event.get('reject_reason'):
            text += f": {event['reject_reason']}"
        return text

    def _card(
        self,
        event: dict,
        *,
        ai_relevance: Optional[str] = None,
        near_duplicates: Optional[list] = None,
    ) -> discord.Embed:
        prov = event['provenance']
        if prov == 'hackertracker':
            if has_inferred_location(event):
                line = ('Found on Hacker Tracker; the organizer set the dates. '
                        'Auto-inferred location - verify before approving.')
            elif event.get('city') == LOCATION_UNSET:
                line = PROVENANCE_LINES['hackertracker']
            else:
                line = 'Found on Hacker Tracker; the organizer set the dates.'
        elif prov == 'ai':
            src_note = (event.get('source_note') or '').split(' | ', 1)[0].strip()
            if src_note.startswith('discovery:'):
                src_label = src_note.split(':', 1)[1]
                line = f'Discovered from {src_label}'
            elif src_note.startswith('seed:'):
                line = 'Discovered from curated small-con seed'
            else:
                line = PROVENANCE_LINES['ai']
            if has_inferred_location(event):
                line += '. Auto-inferred location - verify before approving.'
        else:
            line = PROVENANCE_LINES.get(prov, 'Unknown source').format(**event)
        decided = self.decided_line(event) if event['status'] != 'pending' else None
        effective_ai = ai_relevance
        if effective_ai is None and event.get('ai_relevance') is None:
            ai_settings = getattr(getattr(self.bot, 'config', None), 'ai', None)
            if (
                prov in ('member', 'ai', 'hackertracker')
                and events_triage.is_events_ai_enabled(ai_settings)
            ):
                effective_ai = 'unavailable'
        return cards.review_card(
            event,
            self.regions,
            provenance_line=line,
            decided=decided,
            ai_relevance=effective_ai,
            near_duplicates=near_duplicates,
        )

    def proposal_decided_line(self, proposal: dict) -> str:
        who = 'the sweep' if not proposal.get('decided_by') else f"<@{proposal['decided_by']}>"
        return f"{proposal['status'].capitalize()} by {who} at {self._local(proposal.get('decided_at'))}"

    def _proposal_card(self, event: dict, proposal: dict) -> discord.Embed:
        decided = self.proposal_decided_line(proposal) if proposal.get('status') != 'open' else None
        return cards.proposal_card(event, proposal, self.regions, decided=decided)

    async def post_proposal_card(self, event: dict, proposal: dict) -> Optional[int]:
        channel = await self._channel(self.cfg.review_channel_id)
        if channel is None:
            logger.warning('Proposal #%d (Event #%d): no review channel (%s); card not posted',
                           proposal['id'], event['id'], self.cfg.review_channel_id)
            return None
        try:
            message = await channel.send(
                embed=self._proposal_card(event, proposal),
                view=proposal_view(proposal['id']),
                allowed_mentions=cards.allowed_mentions([]),
            )
        except discord.HTTPException as e:
            logger.error('Proposal #%d (Event #%d): proposal card failed: %s',
                         proposal['id'], event['id'], e)
            return None
        return message.id

    async def refresh_proposal_card(self, event: dict, proposal: dict, *, preserve_embed: bool = False) -> None:
        channel = await self._channel(self.cfg.review_channel_id)
        if channel is None or not proposal.get('review_message_id'):
            return
        try:
            message = await channel.fetch_message(proposal['review_message_id'])
            view = proposal_view(proposal['id']) if proposal.get('status') == 'open' else None
            if preserve_embed:
                await message.edit(view=view)
            else:
                await message.edit(embed=self._proposal_card(event, proposal), view=view)
        except discord.HTTPException as e:
            logger.warning('Proposal #%d: card refresh failed: %s', proposal['id'], e)

    async def post_review_card(
        self,
        event: dict,
        *,
        ai_relevance: Optional[str] = None,
        near_duplicates: Optional[list] = None,
    ) -> Optional[int]:
        channel = await self._channel(self.cfg.review_channel_id)
        if channel is None:
            logger.warning('Event #%d: no review channel (%s); card not posted',
                           event['id'], self.cfg.review_channel_id)
            return None
        merge_target_id = None
        if near_duplicates:
            for cand_dup in near_duplicates:
                dup_status = cand_dup.status if hasattr(cand_dup, 'status') else cand_dup.get('status')
                if dup_status in ('approved', 'pending'):
                    merge_target_id = (
                        cand_dup.event_id if hasattr(cand_dup, 'event_id') else cand_dup.get('event_id')
                    )
                    break
        try:
            message = await channel.send(
                embed=self._card(event, ai_relevance=ai_relevance, near_duplicates=near_duplicates),
                view=review_view(event['id'], merge_target_id=merge_target_id),
                allowed_mentions=cards.allowed_mentions([]),
            )
        except discord.HTTPException as e:
            logger.error('Event #%d: review card failed: %s', event['id'], e)
            return None
        return message.id

    async def _send_review_card(
        self,
        event: dict,
        *,
        ai_relevance: Optional[str] = None,
        near_duplicates: Optional[list] = None,
    ) -> Optional[int]:
        if ai_relevance is None and not near_duplicates:
            return await self.post_review_card(event)
        return await self.post_review_card(
            event, ai_relevance=ai_relevance, near_duplicates=near_duplicates
        )

    async def refresh_card(self, event: dict) -> None:
        """Rewrite the card after a decision or edit; buttons come off once
        the row is no longer pending."""
        channel = await self._channel(self.cfg.review_channel_id)
        if channel is None or not event.get('review_message_id'):
            return
        near_dups = None
        merge_target_id = None
        if event['status'] == 'pending':
            start_str = event.get('start_date') or ''
            if len(start_str) >= 4 and start_str[:4].isdigit():
                existing_rows = await self.store.list_candidates_for_dedupe(
                    event['guild_id'], year=int(start_str[:4])
                )
                near_dups = find_near_duplicates(event, existing_rows) or None
                if near_dups:
                    for dup in near_dups:
                        if dup.status in ('approved', 'pending'):
                            merge_target_id = dup.event_id
                            break
        try:
            message = await channel.fetch_message(event['review_message_id'])
            view = (
                review_view(event['id'], merge_target_id=merge_target_id)
                if event['status'] == 'pending'
                else None
            )
            await message.edit(embed=self._card(event, near_duplicates=near_dups), view=view)
        except discord.HTTPException as e:
            logger.warning('Event #%d: card refresh failed: %s', event['id'], e)

    async def handle_merge_button(self, interaction: discord.Interaction, event_id: int, target_id: int) -> None:
        if not self._is_mod(interaction):
            await self._reply(interaction, MOD_ONLY_TEXT)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        pending = await self.store.get(event_id)
        if pending is None or (interaction.guild_id and pending['guild_id'] != interaction.guild_id):
            await self._reply(interaction, f'Event #{event_id} no longer exists.')
            return
        if pending['status'] != 'pending':
            await self.refresh_card(pending)
            await self._reply(interaction, f'Already decided. {self.decided_line(pending)}')
            return
        target = await self.store.get(target_id)
        if target is None or target['guild_id'] != pending['guild_id']:
            await self._reply(interaction, f'Target event #{target_id} no longer exists.')
            return
        if target['status'] not in ('approved', 'pending'):
            await self._reply(
                interaction,
                f"Cannot merge into #{target_id} because its status is {target['status']}.",
            )
            return
        merged, after_pending, after_target = await self.store.merge_into_existing(
            event_id, target_id, moderator_id=interaction.user.id
        )
        if not merged:
            if after_pending is not None and after_pending['status'] != 'pending':
                await self.refresh_card(after_pending)
                await self._reply(interaction, f'Already decided. {self.decided_line(after_pending)}')
            else:
                await self._reply(interaction, f'Could not merge #{event_id} into #{target_id}.')
            return
        EVENTS_DECISIONS.labels(decision='merge').inc()
        EVENTS_PENDING.set(await self.store.pending_count())
        logger.info('Event #%d merged into #%d by %s', event_id, target_id, interaction.user.id)
        if after_pending is not None:
            await self.refresh_card(after_pending)
        if after_target is not None:
            await self.refresh_card(after_target)
        await self._reply(
            interaction,
            f"Merged #{event_id} into #{target_id} ({after_target['title'] if after_target else target['title']}).",
        )

    @staticmethod
    def _is_mod(interaction: discord.Interaction) -> bool:
        perms = getattr(interaction.user, 'guild_permissions', None)
        return bool(perms and perms.moderate_members)

    @staticmethod
    def _is_proposal_mod(interaction: discord.Interaction) -> bool:
        perms = getattr(interaction.user, 'guild_permissions', None)
        return bool(
            perms and (
                perms.moderate_members
                or perms.manage_messages
                or perms.manage_guild
                or perms.administrator
            )
        )

    async def _reply(self, interaction: discord.Interaction, text: str) -> None:
        if interaction.response.is_done():
            await interaction.followup.send(text, ephemeral=True)
        else:
            await interaction.response.send_message(text, ephemeral=True)

    async def handle_button(self, interaction: discord.Interaction, event_id: int, verb: str) -> None:
        if not self._is_mod(interaction):
            await self._reply(interaction, MOD_ONLY_TEXT)
            return
        event = await self.store.get(event_id)
        if event is None:
            await self._reply(interaction, f'Event #{event_id} no longer exists.')
            return
        if verb == 'edit':
            await interaction.response.send_modal(EditModal(self, event))
            return
        if event['status'] != 'pending':
            # refresh_card is Discord HTTP (fetch_message + edit); defer
            # first so it does not race the interaction's 3 second budget,
            # the same fix decide/apply_edit/events_cancel already needed.
            await interaction.response.defer(ephemeral=True, thinking=True)
            await self.refresh_card(event)    # an earlier refresh may have failed; this click repairs it
            await self._reply(interaction, f'Already decided. {self.decided_line(event)}')
            return
        if verb == 'approve':
            await self.decide(interaction, event_id, 'approved')
        else:
            await interaction.response.send_modal(RejectModal(self, event_id))

    async def handle_proposal_button(self, interaction: discord.Interaction, proposal_id: int, verb: str) -> None:
        if interaction.guild_id is None:
            await self._reply(interaction, 'Proposals can only be decided inside a server.')
            return
        if not self._is_proposal_mod(interaction):
            await self._reply(interaction, MOD_ONLY_TEXT)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        existing = await self.store.get_proposal(proposal_id)
        if existing is None:
            await self._reply(interaction, f'Proposal #{proposal_id} no longer exists.')
            return
        before_event = await self.store.get(existing['event_id'])
        if before_event is not None and before_event['guild_id'] != interaction.guild_id:
            await self._reply(interaction, f'Proposal #{proposal_id} does not belong to this server.')
            return
        try:
            decided, proposal, event = await self.store.decide_proposal(
                proposal_id, verb, interaction.user.id
            )
        except database.aiosqlite.IntegrityError:
            await self._reply(
                interaction,
                f'Applying proposal #{proposal_id} collides with an existing event. Nothing was changed.',
            )
            return
        if proposal is None:
            await self._reply(interaction, f'Proposal #{proposal_id} no longer exists.')
            return
        if not decided:
            if event is not None and proposal.get('status') != 'open':
                await self.refresh_proposal_card(
                    event, proposal, preserve_embed=(proposal.get('status') == 'applied')
                )
            if proposal.get('status') != 'open':
                await self._reply(interaction, f'Already decided. {self.proposal_decided_line(proposal)}')
            elif event is not None and event.get('status') not in ('pending', 'approved'):
                await self._reply(
                    interaction,
                    f"Event #{event['id']} is {event['status']}; proposal #{proposal_id} cannot be applied.",
                )
            else:
                await self._reply(interaction, f'Event #{proposal["event_id"]} no longer exists.')
            return
        EVENTS_DECISIONS.labels(decision=verb).inc()
        logger.info('Event proposal #%d (%s) for event #%d decided by %s',
                    proposal_id, verb, proposal['event_id'], interaction.user.id)
        if event is not None:
            card_event = before_event if (verb == 'apply' and before_event is not None) else event
            await self.refresh_proposal_card(card_event, proposal)
        if verb == 'apply' and event is not None:
            await self.refresh_card(event)
            await self._reply(interaction, f"Proposal #{proposal_id} applied to #{event['id']} {event['title']}.")
            schedule_changed = before_event is not None and any(
                before_event[k] != event[k] for k in self.SCHEDULE_FIELDS
            )
            if event['status'] == 'approved' and schedule_changed and await self.store.dated_reminder_sent(event['id']):
                await self.notify(event, self._changed_window(event), changed=True)
        else:
            await self._reply(interaction, f'Proposal #{proposal_id} ignored.')

    async def decide(self, interaction: discord.Interaction, event_id: int, status: str,
                     reason: Optional[str] = None) -> None:
        # Authorization travels with the write: a button click is already
        # gated by handle_button, but a modal's on_submit reaches decide()
        # directly, possibly minutes after the mod role that opened it was
        # removed, so the check is repeated here.
        if not self._is_mod(interaction):
            await self._reply(interaction, MOD_ONLY_TEXT)
            return
        if status == 'approved':
            current = await self.store.get(event_id)
            if current and current.get('city') == LOCATION_UNSET:
                await self._reply(interaction,
                                  f'#{event_id} has no location yet. Use Edit (or /events edit {event_id}) '
                                  f'to set the city and place, then approve.')
                return
        # Defer before any Discord HTTP round trip (refresh_card below is a
        # fetch_message plus an edit): the initial response has a 3 second
        # budget, and a slow review channel must not cost the interaction.
        await interaction.response.defer(ephemeral=True, thinking=True)
        done = await self.store.decide(event_id, status=status, moderator_id=interaction.user.id, reason=reason)
        event = await self.store.get(event_id)
        if not done:
            if event is None:
                await self._reply(interaction, f'Event #{event_id} no longer exists.')
                return
            await self.refresh_card(event)    # an earlier refresh may have failed; this click repairs it
            await self._reply(interaction, f'Already decided. {self.decided_line(event)}')
            return
        EVENTS_DECISIONS.labels(decision=status).inc()
        EVENTS_PENDING.set(await self.store.pending_count())
        logger.info('Event #%d %s by %s%s', event_id, status, interaction.user.id,
                    f': {reason}' if reason else '')
        await self.refresh_card(event)
        await self._reply(interaction, f"#{event_id} {event['title']} {status}.")

    def parse_edit(self, *, title: str, dates: str, location: str, url: str, notes: str) -> dict:
        title = clean_single_line(title)
        if not title:
            raise ValueError('A title is required.')
        start, end = parse_dates_field(dates)
        city, region_code, country_code, scope = parse_location_field(clean_single_line(location), self.regions)
        url = (url or '').strip() or None
        if url:
            if len(url) > MAX_URL:
                raise ValueError(f'The url is over {MAX_URL} characters.')
            if clean_http_url(url) is None:
                raise ValueError('The url must be a valid http:// or https:// web address with no spaces.')
        return {
            'title': title, 'start_date': start.isoformat(), 'end_date': end.isoformat(),
            # The modal always carries the whole title and date pair, so
            # recomputing here is the merged value. Without it the column
            # keeps the fingerprint from insert time and a later duplicate
            # of the edited event slips past find_fingerprint and the
            # UNIQUE index, which is two reminder sets for one event.
            'fingerprint': fingerprint(title, start),
            'city': city, 'region_code': region_code, 'country_code': country_code, 'scope': scope,
            'url': url, 'notes': (notes or '').strip() or None,
        }

    SCHEDULE_FIELDS = ('start_date', 'end_date', 'city', 'region_code', 'country_code')
    CHANGE_KEY_MAX = 128

    @classmethod
    def _changed_window(cls, event: dict) -> str:
        """The event_reminders window a change notice claims.

        Scoped to the new dates AND the new place. Keyed on the start date
        alone, a venue move that kept the date collided with the date move
        before it on the UNIQUE (event_id, window) index, and members were
        never told the con had moved across the state. Case and spacing are
        folded so retyping the same address is not a new claim."""
        def norm(value) -> str:
            return ' '.join((value or '').split()).lower()

        place = f"{norm(event.get('city'))}|{norm(event.get('region_code') or event.get('country_code'))}"
        return f"changed:{event['start_date']}:{place}"[:cls.CHANGE_KEY_MAX]

    async def apply_edit(self, interaction: discord.Interaction, event_id: int, changes: dict) -> None:
        # Same two reasons as decide(): the write needs its own
        # authorization check (EditModal.on_submit reaches this directly),
        # and the refresh_card HTTP call below must not happen before the
        # interaction is acknowledged.
        if not self._is_mod(interaction):
            await self._reply(interaction, MOD_ONLY_TEXT)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        before = await self.store.get(event_id)
        if before is None:
            await self._reply(interaction, f'Event #{event_id} no longer exists.')
            return
        if (
            any(k in changes for k in ('city', 'region_code', 'country_code'))
            and 'source_note' not in changes
            and has_inferred_location(before)
        ):
            changes = {**changes, 'source_note': strip_inferred_location_note(before.get('source_note'))}
        try:
            after = await self.store.update(event_id, changes, actor_id=interaction.user.id)
        except database.aiosqlite.IntegrityError:
            # The recomputed fingerprint hit the UNIQUE (guild_id,
            # fingerprint) index: another row is already that event on that
            # date. Name it rather than letting the error reach
            # cog_app_command_error's generic reply.
            clash = await self.store.find_fingerprint(before['guild_id'], changes.get('fingerprint'))
            named = f" with #{clash['id']} {clash['title']} ({clash['status']})" if clash else ''
            await self._reply(interaction,
                              f'That edit collides{named}. Nothing was changed; edit or reject that one first.')
            return
        if after is None:
            await self._reply(interaction, f'Event #{event_id} no longer exists.')
            return
        await self.refresh_card(after)
        logger.info('Event #%d edited by %s: %s', event_id, interaction.user.id, sorted(changes))
        await self._reply(interaction, f"#{event_id} {after['title']} updated.")
        schedule_changed = any(before[k] != after[k] for k in self.SCHEDULE_FIELDS)
        if after['status'] == 'approved' and schedule_changed and await self.store.dated_reminder_sent(event_id):
            await self.notify(after, self._changed_window(after), changed=True)

    # -- posting ---------------------------------------------------------------

    def resolve_roles(self, guild, names: list) -> tuple[list, list]:
        """(roles found, names missing). Missing names are warned once per
        role per local day: the fix is a moderator creating the role, and
        the log should not scream every run."""
        by_name = {r.name: r for r in getattr(guild, 'roles', [])}
        roles, missing = [], []
        for name in names:
            if name in by_name:
                roles.append(by_name[name])
            else:
                missing.append(name)
                today = self.today()
                if self._warned_roles.get(name) != today:
                    self._warned_roles[name] = today
                    logger.warning('Events: role %r does not exist in guild %s; mentioning by name only',
                                   name, getattr(guild, 'id', None))
        return roles, missing

    async def notify(self, event: dict, window: str, *, changed: bool = False) -> bool:
        """Post one member-facing notice for (event, window), once ever.
        True when it went out (or was logged in dry run)."""
        days = days_until(event['start_date'], self.today())
        names = role_names_for(event, self.regions)
        guild = self.bot.get_guild(event['guild_id'])
        roles, missing = self.resolve_roles(guild, names)
        if self.cfg.dry_run:
            logger.info('DRY RUN events reminder: #%d %s window=%s roles=%s missing=%s',
                        event['id'], event['title'], window, [r.name for r in roles], missing)
            # Counted here too: the documented rollout runs entirely in dry
            # run and step 3 is "watch the missing-role counter", which
            # would sit at zero the whole time otherwise.
            for name in missing:
                EVENTS_ROLE_MISSING.labels(role=name).inc()
            return True
        reminder_id = await self.store.claim_reminder(event['id'], window, self.cfg.channel_id)
        if reminder_id is None:
            return False
        channel = await self._channel(self.cfg.channel_id)
        if channel is None:
            await self.store.release_reminder(reminder_id)
            EVENTS_POST_ERRORS.inc()
            logger.error('Events: channel %s not found; reminder #%d/%s not sent',
                         self.cfg.channel_id, event['id'], window)
            return False
        try:
            message = await channel.send(
                cards.reminder_text(event, [r.mention for r in roles], missing),
                embed=cards.reminder_embed(event, self.regions, days, changed=changed),
                allowed_mentions=cards.allowed_mentions(roles))
        except discord.HTTPException as e:
            await self.store.release_reminder(reminder_id)
            EVENTS_POST_ERRORS.inc()
            logger.error('Events: reminder #%d/%s failed: %s', event['id'], window, e)
            return False
        except Exception:
            await self.store.release_reminder(reminder_id)
            raise
        await self.store.mark_reminder_sent(reminder_id, message.id, ', '.join(names))
        EVENTS_REMINDERS.labels(window=window).inc()
        for name in missing:
            EVENTS_ROLE_MISSING.labels(role=name).inc()
        logger.info('Events: reminder #%d/%s posted (%s)', event['id'], window, ', '.join(names) or 'no roles')
        return True

    async def notify_cfp(self, event: dict, *, days_left: int = CFP_REMINDER_DAYS) -> bool:
        """Post one CFP closing reminder for (event, 'cfp:<days_left>'), once ever."""
        window = f'cfp:{days_left}'
        names = role_names_for(event, self.regions)
        guild = self.bot.get_guild(event['guild_id'])
        roles, missing = self.resolve_roles(guild, names)
        if self.cfg.dry_run:
            logger.info('DRY RUN events CFP reminder: #%d %s window=%s roles=%s missing=%s',
                        event['id'], event['title'], window, [r.name for r in roles], missing)
            for name in missing:
                EVENTS_ROLE_MISSING.labels(role=name).inc()
            return True
        reminder_id = await self.store.claim_reminder(event['id'], window, self.cfg.channel_id)
        if reminder_id is None:
            return False
        channel = await self._channel(self.cfg.channel_id)
        if channel is None:
            await self.store.release_reminder(reminder_id)
            EVENTS_POST_ERRORS.inc()
            logger.error('Events: channel %s not found; CFP reminder #%d/%s not sent',
                         self.cfg.channel_id, event['id'], window)
            return False
        try:
            message = await channel.send(
                cards.reminder_text(event, [r.mention for r in roles], missing),
                embed=cards.cfp_reminder_embed(event, self.regions, days_left),
                allowed_mentions=cards.allowed_mentions(roles),
            )
        except discord.HTTPException as e:
            await self.store.release_reminder(reminder_id)
            EVENTS_POST_ERRORS.inc()
            logger.error('Events: CFP reminder #%d/%s failed: %s', event['id'], window, e)
            return False
        except Exception:
            await self.store.release_reminder(reminder_id)
            raise
        await self.store.mark_reminder_sent(reminder_id, message.id, ', '.join(names))
        EVENTS_REMINDERS.labels(window=window).inc()
        for name in missing:
            EVENTS_ROLE_MISSING.labels(role=name).inc()
        logger.info('Events: CFP reminder #%d/%s posted (%s)',
                    event['id'], window, ', '.join(names) or 'no roles')
        return True

    # -- scheduled work ----------------------------------------------------------

    async def _target_guild_id(self) -> Optional[int]:
        """The guild the one events channel lives in. approved_between
        spans every guild, but phase 1 posts to a single channel, so a row
        from anywhere else has nowhere to go. None (no channel resolved
        yet, or a channel object with no guild) means do not filter."""
        channel = await self._channel(self.cfg.channel_id)
        return getattr(getattr(channel, 'guild', None), 'id', None)

    def _for_target_guild(self, rows: list, target_guild_id: Optional[int]) -> list:
        if target_guild_id is None:
            return rows
        kept = []
        for row in rows:
            if row['guild_id'] == target_guild_id:
                kept.append(row)
            else:
                logger.debug('Events: skipping #%s from guild %s; the events channel is in guild %s',
                             row.get('id'), row['guild_id'], target_guild_id)
        return kept

    async def run_poster(self, today: Optional[date] = None) -> int:
        """Post every reminder whose window lands today (including 7-day CFP
        closing notices). No backfill: a window missed while the bot was down
        stays missed, on purpose."""
        today = today or self.today()
        target_guild_id = await self._target_guild_id()
        horizon = today + timedelta(days=max(self.cfg.reminder_days))
        posted = 0
        due = self._for_target_guild(
            await self.store.approved_between(today.isoformat(), horizon.isoformat()),
            target_guild_id)
        for event in due:
            window = due_window(days_until(event['start_date'], today), self.cfg.reminder_days)
            if window and await self.notify(event, window):
                posted += 1
        cfp_horizon = today + timedelta(days=CFP_REMINDER_DAYS)
        cfp_due = self._for_target_guild(
            await self.store.cfps_closing_between(today.isoformat(), cfp_horizon.isoformat()),
            target_guild_id)
        for event in cfp_due:
            if days_until(event['cfp_close_date'], today) == CFP_REMINDER_DAYS:
                if await self.notify_cfp(event, days_left=CFP_REMINDER_DAYS):
                    posted += 1
        logger.info('Events poster: %d reminder(s) for %s', posted, today)
        if self.cfg.digest_enabled and today.weekday() == 0:
            await self.run_digest(today)
        return posted

    async def run_digest(self, today: Optional[date] = None) -> bool:
        today = today or self.today()
        target_guild_id = await self._target_guild_id()
        rows = self._for_target_guild(
            await self.store.approved_between(today.isoformat(),
                                              (today + timedelta(days=DIGEST_DAYS)).isoformat()),
            target_guild_id)
        cfp_rows = self._for_target_guild(
            await self.store.cfps_closing_between(today.isoformat(),
                                                  (today + timedelta(days=CFP_DIGEST_DAYS)).isoformat()),
            target_guild_id)
        embed = cards.digest_embed(rows, self.regions, today=today.isoformat(), cfp_events=cfp_rows)
        if self.cfg.dry_run:
            logger.info('DRY RUN events digest: %d event(s), %d CFP(s)', len(rows), len(cfp_rows))
            return True
        # event_id 0 is a sentinel: the digest is not about one event, and
        # PRAGMA foreign_keys is off, so the row is not checked against a
        # real events.id. This is the same claim/send/mark dance notify()
        # uses, keyed on the day so a second run this Monday cannot double-post.
        reminder_id = await self.store.claim_reminder(0, f'digest:{today.isoformat()}', self.cfg.channel_id)
        if reminder_id is None:
            logger.info('Events digest already posted for %s', today)
            return False
        channel = await self._channel(self.cfg.channel_id)
        if channel is None:
            await self.store.release_reminder(reminder_id)
            EVENTS_POST_ERRORS.inc()
            logger.error('Events: channel %s not found; digest not sent', self.cfg.channel_id)
            return False
        try:
            message = await channel.send(embed=embed, allowed_mentions=cards.allowed_mentions([]))
        except discord.HTTPException as e:
            await self.store.release_reminder(reminder_id)
            EVENTS_POST_ERRORS.inc()
            logger.error('Events: digest failed: %s', e)
            return False
        await self.store.mark_reminder_sent(reminder_id, message.id, '')
        logger.info('Events digest posted: %d event(s)', len(rows))
        return True

    @staticmethod
    def _rolled_title(title: str, old_year: int, new_year: int) -> str:
        """'HamCation 2026' rolled into 2027 is 'HamCation 2027'. Only a
        standalone four-digit year equal to the parent's start year moves,
        so 'Dayton Hamvention' and an edition number are left alone."""
        if old_year == new_year:
            return title
        return re.sub(rf'\b{old_year}\b', str(new_year), title)

    def _rollover_row(self, parent: dict) -> dict:
        parent_start = date.fromisoformat(parent['start_date'])
        start, end = next_annual_dates(parent_start, date.fromisoformat(parent['end_date']))
        title = self._rolled_title(parent['title'], parent_start.year, start.year)
        child = {col: parent.get(col) for col in EVENT_COLUMNS}
        child.update({
            'title': title,
            'start_date': start.isoformat(), 'end_date': end.isoformat(),
            'fingerprint': fingerprint(title, start), 'date_status': 'estimated',
            'cfp_url': None, 'cfp_close_date': None, 'ticket_url': None,
            'status': 'pending', 'provenance': 'rollover', 'parent_event_id': parent['id'],
            'submitted_by': None, 'review_message_id': None, 'decided_by': None, 'decided_at': None,
            'reject_reason': None, 'last_verified_at': None,
        })
        return child

    async def run_sweep(self, today: Optional[date] = None, now: Optional[datetime] = None) -> dict:
        """Nightly: reap crashed reminder claims, retire ended events, roll
        annual ones into next year's pending row, expire stale submissions,
        purge old rejections."""
        today = today or self.today()
        now = now or datetime.now(ZoneInfo('UTC'))
        released_claims = await self.store.release_unposted_claims()
        if released_claims:
            logger.info('Events sweep: released %d orphaned reminder claim(s)', released_claims)
        retired = await self.store.retire_ended(today.isoformat())
        rolled = 0
        for row in retired:
            if row['recurrence'] != 'annual' or row['status'] != 'approved':
                continue
            if await self.store.has_rollover(row['id']):
                continue
            child = self._rollover_row(row)
            try:
                child_id = await self.store.insert(child, actor_id=0, action='rollover')
            except database.aiosqlite.IntegrityError:
                logger.info('Events: rollover of #%d skipped, %s already listed', row['id'], child['fingerprint'])
                continue
            EVENTS_SUBMISSIONS.labels(provenance='rollover').inc()
            event = await self.store.get(child_id)
            message_id = await self.post_review_card(event)
            if message_id:
                await self.store.set_review_message(child_id, message_id)
            rolled += 1
        expired_ids = await self.store.expire_pending(
            (now - timedelta(days=self.cfg.pending_expire_days)).isoformat())
        for event_id in expired_ids:
            EVENTS_DECISIONS.labels(decision='expired').inc()
            expired_row = await self.store.get(event_id)
            if expired_row:
                await self.refresh_card(expired_row)
        purged = await self.store.purge_rejected((now - timedelta(days=REJECTED_KEEP_DAYS)).isoformat())
        discovery = None
        if self.cfg.discovery_enabled and today.weekday() == 0:
            try:
                discovery = await self.run_discovery(today)
            except Exception:
                logger.exception('Hacker Tracker discovery crashed; the rest of the sweep continues')
                discovery = dict(self.EMPTY_DISCOVERY)
        verify = None
        if self.cfg.verify_enabled and today.weekday() == 6:
            try:
                verify = await self.run_verify(today)
            except Exception:
                logger.exception('Events verify job crashed; the rest of the sweep continues')
                verify = dict(self.EMPTY_VERIFY)
        EVENTS_PENDING.set(await self.store.pending_count())
        result = {'retired': len(retired), 'rolled': rolled, 'expired': len(expired_ids), 'purged': purged,
                  'released_claims': released_claims}
        if discovery is not None:
            result['discovery'] = discovery
        if verify is not None:
            result['verify'] = verify
        logger.info('Events sweep for %s: %s', today, result)
        return result

    # -- verify job ------------------------------------------------------------

    EMPTY_VERIFY = {'checked': 0, 'matched': 0, 'proposed': 0, 'errors': 0, 'skipped': 0}

    def _known_events(self):
        return load_known_events(regions=self.regions)

    def _discovery_sources(self):
        return events_discovery.load_discovery_sources(regions=self.regions)

    async def _get_ai_manager(self):
        ai_settings = getattr(getattr(self.bot, 'config', None), 'ai', None)
        return await get_ai_manager(ai_settings, db=self.store.db if self.store else None)

    async def _triage_candidate(
        self,
        guild_id: int,
        row: dict,
        *,
        ai_manager=None,
    ) -> tuple[Optional[str], list, bool]:
        """Find fuzzy near-duplicates and run optional local Gemma4 advisory triage.

        Returns (ai_relevance, near_duplicates, ai_enabled). Never raises.
        """
        near_dups = []
        existing_by_id: dict[int, dict] = {}
        start_str = row.get('start_date') or ''
        if len(start_str) >= 4 and start_str[:4].isdigit():
            existing_rows = await self.store.list_candidates_for_dedupe(
                guild_id, year=int(start_str[:4])
            )
            existing_by_id = {int(r['id']): r for r in existing_rows}
            near_dups = find_near_duplicates(row, existing_rows)

        ai_settings = getattr(getattr(self.bot, 'config', None), 'ai', None)
        if ai_settings is None and ai_manager is not None:
            ai_settings = getattr(ai_manager, 'ai_settings', None)
        ai_enabled = events_triage.is_events_ai_enabled(ai_settings)
        if not ai_enabled:
            return None, near_dups, False

        manager = ai_manager if ai_manager is not None else await self._get_ai_manager()
        ai_relevance = await events_triage.classify_event_relevance(
            row, ai_manager=manager, ai_settings=ai_settings
        )
        if near_dups:
            top = near_dups[0]
            existing_match = existing_by_id.get(top.event_id)
            if existing_match is not None:
                verdict = await events_triage.check_near_duplicate(
                    row, existing_match, ai_manager=manager, ai_settings=ai_settings
                )
                if verdict:
                    near_dups = [top.with_ai_verdict(verdict), *near_dups[1:]]
        return ai_relevance, near_dups, True

    async def _verify_known_seeds(
        self,
        seeds,
        *,
        guild_id: int,
        today: date,
        manager,
        session=None,
        resolver=None,
    ) -> tuple[int, int, int, int]:
        """Check curated known_events.json entries 1-4 months ahead of usual_month.

        Returns (seed_checked, seed_queued, seed_proposed, seed_errors).
        """
        seed_checked = 0
        seed_queued = 0
        seed_proposed = 0
        seed_errors = 0
        for seed in seeds:
            target_year = seed_target_year(seed.usual_month, today)
            if target_year is None:
                continue
            probe_fp = fingerprint(seed.title, date(target_year, seed.usual_month, 1))
            existing = await self.store.find_fingerprint(guild_id, probe_fp)
            if existing is not None:
                if not (existing['status'] == 'pending' and existing.get('date_status') == 'estimated'):
                    continue
                if await self.store.has_open_proposal(existing['id']):
                    continue
            seed_checked += 1
            try:
                extraction = await ai_extract.extract_event_from_url(
                    seed.url,
                    expected_title=seed.title,
                    regions=self.regions,
                    ai_manager=manager,
                    session=session,
                    max_bytes=self.cfg.fetch_max_bytes,
                    resolver=resolver,
                    today=today,
                )
            except ai_extract.FetchError as exc:
                logger.warning('Verify seed %s fetch blocked/failed: %s', seed.title, exc)
                seed_errors += 1
                continue
            except Exception:
                logger.exception('Verify seed %s failed unexpectedly', seed.title)
                seed_errors += 1
                continue
            if extraction is None:
                continue
            data = extraction.data
            if data.get('title') and not ai_extract._titles_compatible(seed.title, data.get('title')):
                logger.info('Verify seed %s: extracted unrelated event %r; skipping',
                            seed.title, data.get('title'))
                continue
            start_str = data.get('start_date')
            end_str = data.get('end_date') or start_str
            if not start_str or not end_str:
                continue
            try:
                start_obj = date.fromisoformat(start_str)
                end_obj = date.fromisoformat(end_str)
            except ValueError:
                continue
            if start_obj.year != target_year or start_obj < today or end_obj < start_obj:
                continue

            if existing is not None:
                diff = ai_extract.build_proposal_diff(existing, extraction)
                if diff:
                    proposal_id = await self.store.insert_proposal(existing['id'], diff)
                    if proposal_id is not None:
                        proposal = await self.store.get_proposal(proposal_id)
                        if proposal is not None:
                            msg_id = await self.post_proposal_card(existing, proposal)
                            if msg_id:
                                await self.store.set_proposal_review_message(proposal_id, msg_id)
                                seed_proposed += 1
                            else:
                                await self.store.discard_unposted_proposal(proposal_id)
                                seed_errors += 1
                continue

            fp = fingerprint(seed.title, start_obj)
            if await self.store.find_fingerprint(guild_id, fp) is not None:
                continue
            row = {
                'guild_id': guild_id,
                'title': f'{seed.title} {target_year}',
                'fingerprint': fp,
                'topic': seed.topic,
                'start_date': start_obj.isoformat(),
                'end_date': end_obj.isoformat(),
                'start_time': None,
                'timezone': None,
                'date_status': 'confirmed',
                'city': seed.city,
                'region_code': seed.region,
                'country_code': seed.country,
                'scope': seed.scope,
                'url': data.get('url') or seed.url,
                'cfp_url': data.get('cfp_url'),
                'cfp_close_date': data.get('cfp_close_date'),
                'ticket_url': data.get('ticket_url'),
                'notes': None,
                'recurrence': 'annual',
                'parent_event_id': None,
                'status': 'pending',
                'provenance': 'ai',
                'submitted_by': None,
                'source_url': seed.url,
                'source_note': f'seed:{seed.title}',
            }
            ai_rel, near_dups, ai_enabled = await self._triage_candidate(
                guild_id, row, ai_manager=manager
            )
            row['ai_relevance'] = ai_rel
            try:
                event_id = await self.store.insert(row, actor_id=0, action='discover')
            except database.aiosqlite.IntegrityError:
                continue
            EVENTS_SUBMISSIONS.labels(provenance='ai').inc()
            event = await self.store.get(event_id)
            card_ai = ai_rel if ai_rel is not None else ('unavailable' if ai_enabled else None)
            msg_id = await self._send_review_card(event, ai_relevance=card_ai, near_duplicates=near_dups)
            if msg_id:
                await self.store.set_review_message(event_id, msg_id)
            seed_queued += 1
        return seed_checked, seed_queued, seed_proposed, seed_errors

    async def run_verify(
        self,
        today: Optional[date] = None,
        *,
        session=None,
        ai_manager=None,
        limit: int = VERIFY_MAX_PER_RUN,
        stale_days: int = VERIFY_STALE_DAYS,
        resolver=None,
        known_events=None,
    ) -> dict:
        """Recheck approved upcoming event URLs (JSON-LD first, then remote AI),
        stamping last_verified_at when the page agrees or posting 1-click
        proposal cards when updates are detected, then check curated
        known_events.json entries whose usual_month is 1-4 months away."""
        today = today or self.today()
        result = dict(self.EMPTY_VERIFY)
        guild_id = await self._target_guild_id()
        due = self._for_target_guild(
            await self.store.due_for_verification(
                limit=limit,
                stale_days=stale_days,
                today=today.isoformat(),
                guild_id=guild_id,
            ),
            guild_id,
        )
        seeds = self._known_events() if known_events is None else tuple(known_events)
        if not due and not seeds:
            return result
        manager = ai_manager if ai_manager is not None else await self._get_ai_manager()
        for event in due:
            url = clean_http_url(event.get('url'))
            if not url:
                result['skipped'] += 1
                continue
            result['checked'] += 1
            try:
                extraction = await ai_extract.extract_event_from_url(
                    url,
                    expected_title=event['title'],
                    regions=self.regions,
                    ai_manager=manager,
                    session=session,
                    max_bytes=self.cfg.fetch_max_bytes,
                    resolver=resolver,
                    today=today,
                )
            except ai_extract.FetchError as exc:
                logger.warning('Verify event #%d (%s) fetch blocked/failed: %s',
                               event['id'], event['title'], exc)
                result['errors'] += 1
                continue
            except Exception:
                logger.exception('Verify event #%d (%s) failed unexpectedly',
                                 event['id'], event['title'])
                result['errors'] += 1
                continue
            if extraction is None:
                result['skipped'] += 1
                continue
            diff = ai_extract.build_proposal_diff(event, extraction)
            if diff is None:
                logger.info('Verify event #%d (%s): extracted unrelated event %r; skipping',
                            event['id'], event['title'], extraction.data.get('title'))
                result['skipped'] += 1
                continue
            if not diff:
                _, closed = await self.store.mark_verified_and_close(event['id'])
                for obsolete in closed:
                    await self.refresh_proposal_card(event, obsolete)
                result['matched'] += 1
                continue
            proposal_id = await self.store.insert_proposal(event['id'], diff)
            if proposal_id is None:
                await self.store.touch_verified(event['id'])
                result['skipped'] += 1
                continue
            proposal = await self.store.get_proposal(proposal_id)
            if proposal is not None:
                msg_id = await self.post_proposal_card(event, proposal)
                if msg_id:
                    await self.store.set_proposal_review_message(proposal_id, msg_id)
                    result['proposed'] += 1
                else:
                    await self.store.discard_unposted_proposal(proposal_id)
                    result['errors'] += 1

        if seeds and guild_id is not None:
            seed_checked, seed_queued, seed_proposed, seed_errors = await self._verify_known_seeds(
                seeds,
                guild_id=guild_id,
                today=today,
                manager=manager,
                session=session,
                resolver=resolver,
            )
            result['seed_checked'] = seed_checked
            result['seed_queued'] = seed_queued
            result['proposed'] += seed_proposed
            result['errors'] += seed_errors
            if seed_queued:
                EVENTS_PENDING.set(await self.store.pending_count())

        logger.info('Events verify for %s: %s', today, result)
        return result

    # -- discovery -------------------------------------------------------------

    EMPTY_DISCOVERY = {'source': 'failed', 'fetched': 0, 'new': 0, 'linked': 0, 'mismatches': 0, 'skipped': 0}

    def discovery_cache_path(self) -> Path:
        config = getattr(self.bot, 'config', None)
        data_dir = config.paths.data_dir if config is not None else resolve_data_dir()
        return hackertracker.cache_path(Path(data_dir))

    async def _run_aggregator_source(
        self,
        src: events_discovery.DiscoverySource,
        *,
        guild_id: int,
        today: date,
        remaining_quota: int,
        session=None,
        ai_manager=None,
        resolver=None,
    ) -> dict:
        run_id = await self.store.record_discovery_run(src.key)
        manager = ai_manager
        if manager is None and src.extract == 'llm':
            manager = await self._get_ai_manager()
        try:
            report = await events_discovery.fetch_source_candidates(
                src,
                regions=self.regions,
                today=today,
                session=session,
                ai_manager=manager,
                max_bytes=self.cfg.fetch_max_bytes,
                resolver=resolver,
            )
        except Exception as exc:
            logger.exception('Discovery source %s crashed unexpectedly', src.key)
            EVENTS_DISCOVERY.labels(source=src.key, outcome='failed').inc()
            await self.store.finish_discovery_run(run_id, error=f'{type(exc).__name__}: {exc}')
            return {
                'fetched_bytes': 0,
                'candidates': 0,
                'queued': 0,
                'dup_skipped': 0,
                'offtopic_skipped': 0,
                'invalid': 0,
                'error': f'{type(exc).__name__}: {exc}',
            }

        if report.error:
            EVENTS_DISCOVERY.labels(source=src.key, outcome='failed').inc()
            await self.store.finish_discovery_run(
                run_id,
                fetched_bytes=report.fetched_bytes,
                error=report.error,
            )
            return {
                'fetched_bytes': report.fetched_bytes,
                'candidates': 0,
                'queued': 0,
                'dup_skipped': 0,
                'offtopic_skipped': 0,
                'invalid': 0,
                'error': report.error,
            }

        EVENTS_DISCOVERY.labels(source=src.key, outcome='ok').inc()
        for _ in range(report.invalid_count):
            EVENTS_DISCOVERY_CANDIDATES.labels(outcome='invalid').inc()

        queued = 0
        dup_skipped = 0
        offtopic_skipped = 0
        for cand in report.candidates:
            row = cand.to_event_row(guild_id=guild_id)
            if await self.store.find_fingerprint(guild_id, row['fingerprint']) is not None:
                dup_skipped += 1
                EVENTS_DISCOVERY_CANDIDATES.labels(outcome='dup').inc()
                continue
            if queued >= remaining_quota:
                break
            ai_rel, near_dups, ai_enabled = await self._triage_candidate(
                guild_id, row, ai_manager=ai_manager
            )
            if ai_rel == 'off_topic':
                offtopic_skipped += 1
                EVENTS_DISCOVERY_CANDIDATES.labels(outcome='offtopic').inc()
                continue
            row['ai_relevance'] = ai_rel
            try:
                event_id = await self.store.insert(row, actor_id=0, action='discover')
            except database.aiosqlite.IntegrityError:
                dup_skipped += 1
                EVENTS_DISCOVERY_CANDIDATES.labels(outcome='dup').inc()
                continue
            EVENTS_SUBMISSIONS.labels(provenance='ai').inc()
            EVENTS_DISCOVERY_CANDIDATES.labels(outcome='queued').inc()
            event = await self.store.get(event_id)
            card_ai = ai_rel if ai_rel is not None else ('unavailable' if ai_enabled else None)
            msg_id = await self._send_review_card(event, ai_relevance=card_ai, near_duplicates=near_dups)
            if msg_id:
                await self.store.set_review_message(event_id, msg_id)
            queued += 1

        total_candidates = len(report.candidates) + report.invalid_count
        await self.store.finish_discovery_run(
            run_id,
            fetched_bytes=report.fetched_bytes,
            candidates=total_candidates,
            queued=queued,
            dup_skipped=dup_skipped,
            offtopic_skipped=offtopic_skipped,
        )
        return {
            'fetched_bytes': report.fetched_bytes,
            'candidates': total_candidates,
            'queued': queued,
            'dup_skipped': dup_skipped,
            'offtopic_skipped': offtopic_skipped,
            'invalid': report.invalid_count,
            'error': None,
        }

    async def run_discovery(
        self,
        today: Optional[date] = None,
        *,
        session=None,
        source: Optional[str] = None,
        sources=None,
        ai_manager=None,
        resolver=None,
    ) -> dict:
        """Run Hacker Tracker first, then enabled discovery_sources.json sources
        (or a single named source), persisting every run to event_discovery_runs
        and enforcing EVENTS_DISCOVERY_MAX_QUEUE. Never raises."""
        today = today or self.today()
        result = dict(self.EMPTY_DISCOVERY)
        guild_id = await self._target_guild_id()
        if guild_id is None:
            logger.warning('Discovery: no events channel guild resolved; discovery skipped')
            EVENTS_DISCOVERY.labels(source=source or 'hackertracker', outcome='no_guild').inc()
            result['error'] = 'No events channel guild resolved; discovery skipped.'
            return result

        selected = (source or '').strip().lower() or None
        all_sources = self._discovery_sources() if sources is None else tuple(sources)
        run_ht = selected in (None, 'hackertracker')
        if selected is None:
            agg_sources = [s for s in all_sources if s.enabled]
        elif selected == 'hackertracker':
            agg_sources = []
        else:
            agg_sources = [s for s in all_sources if s.key == selected]
            if not agg_sources:
                result['error'] = f'Unknown discovery source: {selected}'
                return result
            result['source'] = selected

        max_queue = self.cfg.discovery_max_queue
        queued_total = 0

        if run_ht:
            ht_run_id = await self.store.record_discovery_run('hackertracker')
            own_session = session is None
            ht_session = session
            if own_session:
                ht_session = client_session(timeout=aiohttp.ClientTimeout(total=20),
                                            headers={'Accept': 'application/json'})
            confs = None
            ht_source = 'failed'
            ht_error = None
            try:
                confs, ht_source = await hackertracker.fetch_or_cache(ht_session, self.discovery_cache_path())
            except hackertracker.HackerTrackerError as e:
                logger.warning('Hacker Tracker: discovery failed: %s', e)
                EVENTS_DISCOVERY.labels(source='hackertracker', outcome='failed').inc()
                ht_error = str(e)
            except Exception as e:
                logger.exception('Hacker Tracker: unexpected discovery crash')
                EVENTS_DISCOVERY.labels(source='hackertracker', outcome='failed').inc()
                ht_error = f'{type(e).__name__}: {e}'
            finally:
                if own_session and ht_session is not None:
                    await ht_session.close()
            if confs is not None:
                result['source'] = ht_source
                result['fetched'] = len(confs)
                EVENTS_DISCOVERY.labels(source='hackertracker', outcome=ht_source).inc()
                try:
                    for conf in confs:
                        if conf.hidden or conf.end_date < today:
                            result['skipped'] += 1
                            continue
                        outcome = await self._reconcile_conference(
                            conf,
                            guild_id,
                            today,
                            can_queue=(queued_total < max_queue),
                            ai_manager=ai_manager,
                        )
                        result[outcome] += 1
                        if outcome == 'new':
                            queued_total += 1
                except Exception as e:
                    logger.exception('Hacker Tracker: conference reconciliation failed')
                    ht_error = f'{type(e).__name__}: {e}'
                await self.store.finish_discovery_run(
                    ht_run_id,
                    candidates=result['fetched'],
                    queued=result['new'],
                    dup_skipped=result['linked'] + result['skipped'],
                    error=ht_error,
                )
            else:
                await self.store.finish_discovery_run(ht_run_id, error=ht_error)

        if agg_sources:
            agg_results: dict[str, dict] = {}
            for src in agg_sources:
                remaining = max(0, max_queue - queued_total)
                if remaining <= 0:
                    logger.info(
                        'Discovery queue cap (%d) reached; skipping remaining source %s',
                        max_queue, src.key,
                    )
                    break
                src_summary = await self._run_aggregator_source(
                    src,
                    guild_id=guild_id,
                    today=today,
                    remaining_quota=remaining,
                    session=session,
                    ai_manager=ai_manager,
                    resolver=resolver,
                )
                agg_results[src.key] = src_summary
                queued_total += src_summary['queued']
            result['aggregators'] = agg_results
            result['queued'] = queued_total

        EVENTS_PENDING.set(await self.store.pending_count())
        logger.info('Events discovery for %s: %s', today, result)
        return result

    async def _reconcile_conference(
        self,
        conf,
        guild_id: int,
        today: date,
        *,
        can_queue: bool = True,
        ai_manager=None,
    ) -> str:
        """One conference against the table. Returns the counter to bump:
        'new', 'linked', 'mismatches' or 'skipped'."""
        row = hackertracker.conference_to_event(conf, guild_id=guild_id, regions=self.regions)
        ht_key = f'ht:{conf.code}'
        known = await self.store.find_source_note(guild_id, ht_key)
        if known is not None:
            same_year = known['start_date'][:4] == row['start_date'][:4]
            # A retired/cancelled/rejected row is always reusable. An
            # approved row is too once it has ended: run_sweep retires an
            # ended row before it calls run_discovery, but /events discover
            # calls run_discovery directly with no sweep in front of it, so
            # a con whose previous edition already ended but has not yet
            # been retired must not be mistaken for a date change on itself.
            if not same_year and (known['status'] in ('retired', 'cancelled', 'rejected')
                                  or known['end_date'] < today.isoformat()):
                known = None                     # next year's edition under a reused code
        if known is None:
            twin = await self.store.find_fingerprint(guild_id, row['fingerprint'])
            if twin is not None:
                if not twin.get('source_note'):
                    changes = {'source_url': row['source_url'], 'source_note': ht_key}
                    if twin['status'] == 'pending' and twin.get('date_status') == 'estimated':
                        changes.update({'start_date': row['start_date'], 'end_date': row['end_date'],
                                        'date_status': 'confirmed'})
                    await self.store.update(twin['id'], changes, actor_id=0, action='hackertracker_link')
                    logger.info('Hacker Tracker: linked #%d %s to %s', twin['id'], twin['title'], row['source_url'])
                    linked = await self.store.get(twin['id'])
                    if linked:
                        await self.refresh_card(linked)
                    return 'linked'
                return 'skipped'
            if not can_queue:
                return 'skipped'
            ai_rel, near_dups, ai_enabled = await self._triage_candidate(
                guild_id, row, ai_manager=ai_manager
            )
            row['ai_relevance'] = ai_rel
            try:
                event_id = await self.store.insert(row, actor_id=0, action='discover')
            except database.aiosqlite.IntegrityError:
                return 'skipped'
            EVENTS_SUBMISSIONS.labels(provenance='hackertracker').inc()
            EVENTS_DISCOVERY_CANDIDATES.labels(outcome='queued').inc()
            event = await self.store.get(event_id)
            card_ai = ai_rel if ai_rel is not None else ('unavailable' if ai_enabled else None)
            message_id = await self._send_review_card(
                event, ai_relevance=card_ai, near_duplicates=near_dups
            )
            if message_id:
                await self.store.set_review_message(event_id, message_id)
            return 'new'
        if known['status'] != 'approved':
            return 'skipped'
        if (known['start_date'], known['end_date']) == (row['start_date'], row['end_date']):
            return 'skipped'
        last = await self.store.last_audit(known['id'], 'hackertracker_mismatch')
        theirs = {'start_date': row['start_date'], 'end_date': row['end_date']}
        if last and last.get('after') == theirs:
            return 'skipped'
        channel = await self._channel(self.cfg.review_channel_id)
        if channel is None:
            return 'skipped'
        proposal_payload = {
            'start_date': row['start_date'],
            'end_date': row['end_date'],
            'date_status': 'confirmed',
            '_source': 'hackertracker',
            '_source_url': row['source_url'],
        }
        proposal_id = await self.store.insert_proposal(known['id'], proposal_payload, actor_id=0)
        if proposal_id is None:
            return 'skipped'
        proposal = await self.store.get_proposal(proposal_id)
        msg_id = await self.post_proposal_card(known, proposal) if proposal is not None else None
        if msg_id is None:
            await self.store.discard_unposted_proposal(proposal_id)
            return 'skipped'
        await self.store.set_proposal_review_message(proposal_id, msg_id)
        await self.store.audit(known['id'], 0, 'hackertracker_mismatch', None, theirs)
        return 'mismatches'

    # -- mod commands ----------------------------------------------------------

    @events.command(name='pending', description='Submissions waiting for review')
    @app_commands.describe(repost='Post review cards again for any whose card is gone')
    @app_commands.checks.has_permissions(moderate_members=True)
    async def events_pending(self, interaction: discord.Interaction, repost: bool = False):
        if await self._refuse_if_off(interaction):
            return
        if not self._is_mod(interaction):
            await self._reply(interaction, MOD_ONLY_TEXT)
            return
        rows = await self.store.list_pending(interaction.guild_id)
        if not rows:
            await interaction.response.send_message('Nothing is waiting for review.', ephemeral=True)
            return
        pages = max(1, (len(rows) + PENDING_PAGE_SIZE - 1) // PENDING_PAGE_SIZE)
        guild_id = interaction.guild_id
        review_channel_id = self.cfg.review_channel_id

        def render(p: int) -> discord.Embed:
            chunk = rows[(p - 1) * PENDING_PAGE_SIZE:p * PENDING_PAGE_SIZE]
            return cards.pending_embed(chunk, page=p, pages=pages, total=len(rows),
                                       guild_id=guild_id, review_channel_id=review_channel_id)

        view = self._pager_view(interaction.user.id, 1, pages, render)
        kwargs = {'embed': render(1), 'ephemeral': True, 'allowed_mentions': cards.allowed_mentions([])}
        if view is not None:
            kwargs['view'] = view
        await interaction.response.send_message(**kwargs)
        if view is not None:
            view.interaction = interaction
        if not repost:
            return
        channel = await self._channel(self.cfg.review_channel_id)
        if channel is None:
            await interaction.followup.send('No review channel is configured; cannot repost review cards.',
                                            ephemeral=True)
            return
        reposted = 0
        for row in rows:
            present = False
            if row.get('review_message_id'):
                try:
                    await channel.fetch_message(row['review_message_id'])
                    present = True
                except discord.NotFound:
                    present = False
                except discord.HTTPException as e:
                    logger.warning('Event #%d: could not check review card %s (%s); skipping repost',
                                   row['id'], row['review_message_id'], e)
                    continue
            if present:
                continue
            message_id = await self.post_review_card(row)
            if message_id:
                await self.store.set_review_message(row['id'], message_id)
                reposted += 1
        await interaction.followup.send(f'Reposted {reposted} review card(s).', ephemeral=True)

    # The two permissions that silently stop a card or a reminder from
    # ever appearing; mention_everyone only costs the role pings.
    POST_PERMS = (('Send Messages', 'send_messages'), ('Embed Links', 'embed_links'))

    @staticmethod
    def _posting_line(label: str, channel, member, where: str) -> str:
        if channel is None:
            return f'{label}: BLOCKED, {where} does not resolve'
        perms = channel.permissions_for(member)
        missing = [name for name, attr in Events.POST_PERMS if not getattr(perms, attr)]
        if not missing:
            return f'{label}: allowed'
        return f'{label}: BLOCKED, grant {" and ".join(missing)} in {where}'

    async def _keypool_status_line(self) -> str:
        """Safe per-key_id summary (never reveals raw API keys)."""
        ai_settings = getattr(getattr(self.bot, 'config', None), 'ai', None)
        raw_keys = tuple(ai_config.gemini_api_keys(ai_settings))
        if not raw_keys:
            self._status_keypool_keys = ()
            self._status_keypool = None
            return 'key pool: 0 keys configured'
        quota = ai_config.gemini_key_daily_quota(ai_settings)
        db = self.store.db if self.store else None
        if (
            self._status_keypool is None
            or self._status_keypool_keys != raw_keys
            or self._status_keypool.daily_quota != quota
        ):
            self._status_keypool = KeyPool(raw_keys, db=db, daily_quota=quota)
            self._status_keypool_keys = raw_keys
        elif db is not None and not self._status_keypool.has_database:
            self._status_keypool.attach_database(db)
        summary = await self._status_keypool.status_summary()
        parts = []
        for item in summary[:8]:
            if item['disabled']:
                state = 'disabled'
            elif item['cooldown_seconds'] > 0:
                state = f"cooldown {item['cooldown_seconds']}s"
            elif item['remaining'] <= 0:
                state = 'exhausted'
            else:
                state = 'ok'
            parts.append(f"{item['key_id']} ({item['remaining']}/{item['daily_quota']}, {state})")
        extra = f' (+{len(summary) - 8} more)' if len(summary) > 8 else ''
        return f"key pool: {len(summary)} key(s): {', '.join(parts)}{extra}"

    @events.command(name='status', description='Con Recon health')
    @app_commands.checks.has_permissions(moderate_members=True)
    async def events_status(self, interaction: discord.Interaction):
        if await self._refuse_if_off(interaction):
            return
        # _channel below falls back to fetch_channel, a REST round trip
        # that can outlast the interaction's 3 second budget on a cold
        # cache; acknowledge first, the same way decide and apply_edit do.
        await interaction.response.defer(ephemeral=True, thinking=True)
        counts = await self.store.counts(interaction.guild_id)
        needed = set(TOPIC_ROLES.values()) | set(self.regions.regions.values()) | set(self.regions.countries.values())
        if self.regions.fallback_role:
            needed.add(self.regions.fallback_role)
        have = {r.name for r in interaction.guild.roles}
        missing = sorted(needed - have)
        next_post = self.poster.next_iteration
        next_sweep = self.sweeper.next_iteration
        channel = await self._channel(self.cfg.channel_id)
        can_mention = bool(channel) and channel.permissions_for(interaction.guild.me).mention_everyone
        review = f'<#{self.cfg.review_channel_id}>' if self.cfg.review_channel_id else 'not configured'
        review_channel = await self._channel(self.cfg.review_channel_id)
        verify_state = 'on' if self.cfg.verify_enabled else 'off'
        if self.cfg.verify_enabled and not self._verify_has_keys:
            verify_state = 'on (JSON-LD only: no keys)'
        keypool_line = await self._keypool_status_line()
        lines = [
            'Con Recon status:',
            f"dry run: {'on' if self.cfg.dry_run else 'off'}; channel <#{self.cfg.channel_id}>; "
            f'review channel: {review}',
            f"posts at {self.cfg.post_at[0]:02d}:{self.cfg.post_at[1]:02d} {self.cfg.timezone}; "
            f"reminders {', '.join(str(d) for d in self.cfg.reminder_days)} days out; "
            f"digest {'on' if self.cfg.digest_enabled else 'off'}; "
            f"discovery: {'on' if self.cfg.discovery_enabled else 'off'}; "
            f'verify: {verify_state}',
            keypool_line,
            'counts: ' + (', '.join(f'{k}: {v}' for k, v in sorted(counts.items())) or 'no events yet'),
            f"next post: {self._local(next_post.isoformat()) if next_post else 'loop not running'}; "
            f"next sweep: {self._local(next_sweep.isoformat()) if next_sweep else 'loop not running'}",
            f"missing roles: {len(missing)}" + (f" ({', '.join(missing[:8])}{', ...' if len(missing) > 8 else ''})"
                                                 if missing else ''),
            'role mentions: ' + ('allowed' if can_mention else 'BLOCKED, grant Mention @everyone, @here and All Roles '
                                                              'in the events channel'),
            self._posting_line('posting', channel, interaction.guild.me, 'the events channel'),
        ]
        if self.cfg.review_channel_id:
            lines.append(self._posting_line('review posting', review_channel, interaction.guild.me,
                                            'the review channel'))
        recent_runs = await self.store.recent_discovery_runs(limit=5)
        if recent_runs:
            lines.append('recent discovery:')
            for run in recent_runs:
                err_part = f", error={clean_single_line(run['error'])[:80]}" if run.get('error') else ''
                lines.append(
                    f"- {run['source_key']}: queued={run['queued']}, dup={run['dup_skipped']}, "
                    f"offtopic={run['offtopic_skipped']}{err_part}"
                )
        else:
            lines.append('recent discovery: none')
        await self._reply(interaction, '\n'.join(lines)[:1990])

    @events.command(name='discover', description='Run Con Recon discovery now (all sources or one named source)')
    @app_commands.describe(source='Optional: run only this source (e.g. hackertracker, infosecmap, bsides)')
    @app_commands.autocomplete(source=_source_autocomplete)
    @app_commands.checks.has_permissions(moderate_members=True)
    async def events_discover(self, interaction: discord.Interaction, source: Optional[str] = None):
        if await self._refuse_if_off(interaction):
            return
        if not self._is_mod(interaction):
            await self._reply(interaction, MOD_ONLY_TEXT)
            return
        selected = (source or '').strip().lower() or None
        if selected is not None:
            valid_keys = ['hackertracker'] + [s.key for s in self._discovery_sources()]
            if selected not in valid_keys:
                await self._reply(
                    interaction,
                    f"Unknown discovery source '{selected}'. Valid sources: {', '.join(valid_keys)}.",
                )
                return
        now_mono = self._monotonic()
        last = self._discover_last_run.get(interaction.guild_id)
        if last is not None:
            remaining = int(DISCOVER_COOLDOWN_SECONDS - (now_mono - last))
            if remaining > 0:
                mins = (remaining + 59) // 60
                await self._reply(
                    interaction,
                    f'Discovery was run recently. Try again in about {mins} minute(s).',
                )
                return
        self._discover_last_run[interaction.guild_id] = now_mono
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            result = await self.run_discovery(source=selected)
        except Exception:
            logger.exception('Discovery failed')
            await self._reply(interaction, 'Discovery failed; check the bot log.')
            return
        if result.get('error'):
            await self._reply(interaction, result['error'])
            return
        parts = []
        if selected in (None, 'hackertracker'):
            parts.append(
                f"Hacker Tracker ({result['source']}): fetched {result['fetched']}, new: {result['new']}, "
                f"linked: {result['linked']}, date mismatches: {result['mismatches']}, "
                f"skipped: {result['skipped']}."
            )
        for key, agg in (result.get('aggregators') or {}).items():
            if agg.get('error'):
                parts.append(f"{key}: error ({clean_single_line(agg['error'])[:100]})")
            else:
                parts.append(
                    f"{key}: queued {agg['queued']}, dup {agg['dup_skipped']}, "
                    f"offtopic {agg['offtopic_skipped']}, invalid {agg['invalid']}"
                )
        await self._reply(interaction, '\n'.join(parts)[:1990] if parts else 'Discovery complete.')

    @events.command(name='approve', description='Approve a pending event by id')
    @app_commands.checks.has_permissions(moderate_members=True)
    async def events_approve(self, interaction: discord.Interaction, event_id: int):
        if await self._refuse_if_off(interaction):
            return
        row = await self.store.get(event_id)
        if row is None or row['guild_id'] != interaction.guild_id:
            await interaction.response.send_message(f'No event #{event_id} here.', ephemeral=True)
            return
        await self.decide(interaction, event_id, 'approved')

    @events.command(name='reject', description='Reject a pending event by id')
    @app_commands.describe(reason='The submitter sees this')
    @app_commands.checks.has_permissions(moderate_members=True)
    async def events_reject(self, interaction: discord.Interaction, event_id: int,
                            reason: app_commands.Range[str, 1, 200]):
        if await self._refuse_if_off(interaction):
            return
        row = await self.store.get(event_id)
        if row is None or row['guild_id'] != interaction.guild_id:
            await interaction.response.send_message(f'No event #{event_id} here.', ephemeral=True)
            return
        await self.decide(interaction, event_id, 'rejected', reason=reason.strip())

    @events.command(name='edit', description='Edit an event (any status)')
    @app_commands.describe(
        event_id='Event id to edit',
        topic='Optional: set the topic directly without opening the modal',
        recurrence='Optional: set annual or one-off directly without opening the modal',
        date_status='Optional: set dates to confirmed or estimated directly without opening the modal',
    )
    @app_commands.choices(topic=TOPIC_CHOICES, recurrence=RECURRENCE_CHOICES, date_status=DATE_STATUS_CHOICES)
    @app_commands.checks.has_permissions(moderate_members=True)
    async def events_edit(self, interaction: discord.Interaction, event_id: int,
                          topic: Optional[str] = None, recurrence: Optional[str] = None,
                          date_status: Optional[str] = None):
        if await self._refuse_if_off(interaction):
            return
        if not self._is_mod(interaction):
            await self._reply(interaction, MOD_ONLY_TEXT)
            return
        event = await self.store.get(event_id)
        if event is None or event['guild_id'] != interaction.guild_id:
            await interaction.response.send_message(f'No event #{event_id} here.', ephemeral=True)
            return
        if topic is None and recurrence is None and date_status is None:
            await interaction.response.send_modal(EditModal(self, event))
            return
        changes = {}
        if topic is not None:
            if topic not in TOPICS:
                await interaction.response.send_message(
                    f'Unknown topic; pick one of {", ".join(TOPICS)}.', ephemeral=True)
                return
            changes['topic'] = topic
        if recurrence is not None:
            if recurrence not in RECURRENCES:
                await interaction.response.send_message(
                    f'Unknown recurrence; pick one of {", ".join(RECURRENCES)}.', ephemeral=True)
                return
            changes['recurrence'] = recurrence
        if date_status is not None:
            if date_status not in DATE_STATUSES:
                await interaction.response.send_message(
                    f'Unknown date status; pick one of {", ".join(DATE_STATUSES)}.', ephemeral=True)
                return
            changes['date_status'] = date_status
        await self.apply_edit(interaction, event_id, changes)

    @events.command(name='confirm', description='Confirm estimated dates for an event')
    @app_commands.describe(event_id='Event id to confirm')
    @app_commands.checks.has_permissions(moderate_members=True)
    async def events_confirm(self, interaction: discord.Interaction, event_id: int):
        if await self._refuse_if_off(interaction):
            return
        if not self._is_mod(interaction):
            await self._reply(interaction, MOD_ONLY_TEXT)
            return
        row = await self.store.get(event_id)
        if row is None or row['guild_id'] != interaction.guild_id:
            await interaction.response.send_message(f'No event #{event_id} here.', ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        outcome, after = await self.store.confirm_dates(event_id, moderator_id=interaction.user.id)
        if outcome == 'missing':
            await self._reply(interaction, f'Event #{event_id} no longer exists.')
            return
        if outcome == 'inactive':
            await self._reply(
                interaction,
                f"#{event_id} is {after['status']}; only pending or approved events can be confirmed.")
            return
        if outcome == 'already_confirmed':
            await self._reply(interaction, f"#{event_id} {after['title']} already has confirmed dates.")
            return
        await self.refresh_card(after)
        logger.info('Event #%d dates confirmed by %s', event_id, interaction.user.id)
        await self._reply(interaction, f"#{event_id} {after['title']} dates confirmed ({cards.format_dates(after)}).")

    @events.command(name='cancel', description='Cancel an approved event')
    @app_commands.describe(reason='Shown in the cancellation notice')
    @app_commands.checks.has_permissions(moderate_members=True)
    async def events_cancel(self, interaction: discord.Interaction, event_id: int,
                            reason: app_commands.Range[str, 1, 200]):
        if await self._refuse_if_off(interaction):
            return
        row = await self.store.get(event_id)
        if row is None or row['guild_id'] != interaction.guild_id:
            await interaction.response.send_message(f'No event #{event_id} here.', ephemeral=True)
            return
        # Nothing has been sent yet, so the gate above may still reply
        # directly; everything past this point does Discord HTTP
        # (refresh_card, notify), so acknowledge first.
        await interaction.response.defer(ephemeral=True, thinking=True)
        announced = await self.store.dated_reminder_sent(event_id)
        done = await self.store.cancel(event_id, moderator_id=interaction.user.id, reason=reason.strip())
        if not done:
            await self._reply(interaction,
                              f'#{event_id} is not an approved event, so there is nothing to cancel.')
            return
        event = await self.store.get(event_id)
        EVENTS_DECISIONS.labels(decision='cancelled').inc()
        await self.refresh_card(event)
        await self._reply(interaction, f"#{event_id} {event['title']} cancelled.")
        if announced:
            await self.notify(event, 'cancelled')

    async def cog_app_command_error(self, interaction: discord.Interaction, error):
        if isinstance(error, app_commands.CheckFailure):
            await self._reply(interaction, MOD_ONLY_TEXT)
            return
        logger.exception('Events command failed: %s', error)
        try:
            await self._reply(interaction, 'That did not work; the error is in the log.')
        except discord.HTTPException:
            pass


async def setup(bot):
    await bot.add_cog(Events(bot))
