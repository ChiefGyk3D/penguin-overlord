# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""AI Moderation Cog — alert-first content moderation.

Phase 2 posture: WATCH AND REPORT. With the default configuration this cog
never deletes a message, never times anyone out — it posts alerts to a
private mod channel and collects human verdicts (✅ confirmed / ❌ false
positive) that become the calibration data for any future enforcement.

Configuration (env / secrets):
    MOD_ENABLED=false            master switch for this cog
    MOD_DRY_RUN=true             alert-only; no automatic actions ever
    MOD_ALERT_CHANNEL_ID=        REQUIRED: private channel for alerts
    MOD_PING_ROLE_ID=            optional role ID to @mention on each alert
    MOD_CHANNELS=                REQUIRED: comma-separated channel IDs to
                                 watch (allowlist — empty watches nothing)
    MOD_IGNORED_ROLES=           comma-separated role IDs exempt from scans
    MOD_IGNORE_MODERATORS=true   exempt Discord moderators/admins from scans
    MOD_MIN_CONFIDENCE=0.75      floor for any (future) automatic action
    MOD_ALERT_MIN_CONFIDENCE=0.0 suppress non-forced alerts below this
                                 confidence (hate_speech/doxxing/self_harm/
                                 violence and blocklist hits always alert)
    MOD_IGNORED_CATEGORIES=      comma-separated categories to never alert on
                                 (e.g. misinformation,spam); blocklist hits
                                 are exempt
    MOD_AUTO_DELETE=false        Phase 3: allow auto-delete   (needs MOD_DRY_RUN=false)
    MOD_AUTO_TIMEOUT=false       Phase 3: allow auto-timeout  (needs MOD_DRY_RUN=false)
    MOD_TIMEOUT_MINUTES=10       base auto-timeout duration
    MOD_MIN_MESSAGE_LENGTH=6     skip the LLM for shorter messages (regex
                                 PII/slur scans still run on everything)
    MOD_USER_COOLDOWN_SECONDS=20 per-user LLM-scan cooldown
    MOD_CONTEXT_MAX_AGE_SECONDS=900
                                 max age of channel context sent to second-stage
                                 moderation models (15m default)
    MOD_RETENTION_DAYS=90        stored excerpts are purged after this
    MOD_PROFILE=general          community profile(s), comma-combinable
                                 (general/cybersecurity/hobbyist) — see
                                 ai/features/profiles.py
    MOD_REVIEW_VOTES=1           moderators required to agree before a
                                 review resolves (2+ turns clicks into votes)
    MOD_LENIENCY_MAX_CONFIDENCE=0.95
                                 above this, a context check may not clear a
                                 model verdict (deny-list hits exempt)

    Trust tiers (new -> member -> veteran by tenure; trusted/creator by role):
    MOD_MEMBER_DAYS=30           tenure for the 'member' tier
    MOD_VETERAN_DAYS=365         tenure for the 'veteran' tier
    MOD_TRUSTED_ROLES=           role IDs for the 'trusted' staff class
    MOD_CREATOR_ROLES=           role IDs for the 'creator' class
    MOD_RECLAIMED_TIERS=veteran,trusted,creator
                                 tiers whose deny-list hits are adjudicated
                                 with context (reclaimed in-group language)
                                 instead of auto-alerting; attack/uncertain/
                                 model-down still alert

LLM analysis additionally requires AI_ENABLED=true and
AI_MODERATION_ENABLED=true (see ai/config.py). Moderation inference is
local-only: the Gemini fallback is hard-disabled for this feature. Without
the LLM the cog still alerts on regex PII hits and blocklisted slurs.

hate_speech / doxxing / self_harm / violence and every kick/ban proposal
always page a human — they are never auto-actioned in any configuration.
"""

import asyncio
import logging
import re
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Optional
from urllib.parse import urlparse

import discord
from discord.ext import commands, tasks
from discord import app_commands

from utils import metrics
from utils.config import section_config

logger = logging.getLogger(__name__)

MOD_CONTEXT_RING_SIZE = 16
MOD_CONTEXT_PROMPT_LINES = 12
MOD_BACKFILL_LIMIT = 8
_MEDIA_HOSTS = frozenset({'tenor.com', 'giphy.com', 'klipy.com'})
_BARE_URL_RE = re.compile(r'^https?://[^\s<>]+$', re.IGNORECASE)
_USER_MENTION_RE = re.compile(r'<@!?\d+>')


@dataclass(frozen=True)
class ContextEntry:
    """Structured message stored in the per-channel moderation context ring."""
    monotonic_ts: float
    author_id: int
    display_name: str
    role_tag: str = ''
    text: str = ''
    reply_to_author_id: Optional[int] = None
    mentioned_ids: tuple[int, ...] = ()
    message_id: Optional[int] = None


def _format_relative_age(age_seconds: float) -> str:
    """Compact relative timestamp prefix such as [-12s] or [-3m]."""
    age = max(0, int(age_seconds))
    if age < 60:
        return f'[-{age}s]'
    if age < 3600:
        return f'[-{age // 60}m]'
    return f'[-{age // 3600}h]'


def _media_host(url: str) -> str:
    """Return canonical host when *url* points to a known GIF/media service."""
    try:
        host = (urlparse(url).hostname or '').lower().rstrip('.')
    except ValueError:
        return ''
    for root in _MEDIA_HOSTS:
        if host == root or host.endswith('.' + root):
            return root
    return ''

CATEGORY_COLORS = {
    'hate_speech': 0xD32F2F,
    'doxxing': 0xC2185B,
    'self_harm': 0x7B1FA2,
    'violence': 0xE64A19,
    'harassment': 0xF57C00,
    'sexual_content': 0xE91E63,
    'pii_exposure': 0x00838F,
    'social_engineering': 0x5D4037,
    'spam': 0x616161,
    'misinformation': 0x455A64,
    'raid': 0xB71C1C,
    'evasion': 0x37474F,
    'prompt_injection': 0x6A1B9A,
    'unknown': 0x9E9E9E,
}


class ReviewButton(discord.ui.DynamicItem[discord.ui.Button],
                   template=r'modact:(?P<pending_id>[0-9]+):(?P<verb>approve|deny)'):
    """Persistent review button — survives bot restarts because the pending
    action id lives in the custom_id, not in process memory."""

    def __init__(self, pending_id: int, verb: str):
        style = discord.ButtonStyle.danger if verb == 'approve' else discord.ButtonStyle.secondary
        label = 'Approve action' if verb == 'approve' else 'Dismiss (false positive)'
        super().__init__(discord.ui.Button(
            style=style, label=label,
            custom_id=f'modact:{pending_id}:{verb}',
        ))
        self.pending_id = pending_id
        self.verb = verb

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(int(match['pending_id']), match['verb'])

    async def callback(self, interaction: discord.Interaction):
        # Logged on arrival: when a moderator reports "the button timed out",
        # the absence of this line means the click never reached the bot
        # (dropped gateway event), which is a different fault from a slow or
        # failing handler. Without it the logs are silent either way.
        logger.info('Review button %s:%s clicked by %s',
                    self.pending_id, self.verb, interaction.user)
        cog = interaction.client.get_cog('AIModeration')
        if cog is None:
            await interaction.response.send_message('Moderation cog is not loaded.', ephemeral=True)
            return
        await cog.handle_review_decision(interaction, self.pending_id, self.verb)


# Categories a moderator can recategorize an alert to. 'safe' is absent on
# purpose — that is what the Dismiss button says.
_RECAT_CATEGORIES = (
    'hate_speech', 'harassment', 'doxxing', 'pii_exposure', 'violence',
    'self_harm', 'sexual_content', 'spam', 'misinformation',
    'social_engineering', 'raid', 'evasion', 'prompt_injection',
)


class CategorySelect(discord.ui.DynamicItem[discord.ui.Select],
                     template=r'modcat:(?P<pending_id>[0-9]+)'):
    """'Confirm as <other category>' — an approve vote carrying a fix.

    Mod feedback: approve/dismiss was not enough, because an alert can be a
    true positive under the WRONG label (harassment tagged as hate_speech).
    Dismissing it poisons the calibration data in one direction, approving
    it poisons it in the other. This records confirmed + the right label.
    """

    def __init__(self, pending_id: int):
        super().__init__(discord.ui.Select(
            placeholder='Confirm, but as a different category…',
            custom_id=f'modcat:{pending_id}',
            options=[discord.SelectOption(label=c.replace('_', ' '), value=c)
                     for c in _RECAT_CATEGORIES],
        ))
        self.pending_id = pending_id

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(int(match['pending_id']))

    async def callback(self, interaction: discord.Interaction):
        category = interaction.data['values'][0]
        logger.info('Review select %s -> %s by %s',
                    self.pending_id, category, interaction.user)
        cog = interaction.client.get_cog('AIModeration')
        if cog is None:
            await interaction.response.send_message('Moderation cog is not loaded.', ephemeral=True)
            return
        await cog.handle_review_decision(interaction, self.pending_id, 'approve',
                                         corrected_category=category)


class AIModeration(commands.Cog):
    """Alert-first AI moderation."""

    def __init__(self, bot):
        self.bot = bot
        settings = section_config(bot, 'moderation')
        self.settings = settings
        self.enabled = settings.enabled
        self.dry_run = settings.dry_run
        self.auto_delete = settings.auto_delete
        self.auto_timeout = settings.auto_timeout
        self.min_confidence = settings.min_confidence
        self.alert_min_confidence = settings.alert_min_confidence
        self.ignored_categories = set(settings.ignored_categories)
        self.timeout_minutes = settings.timeout_minutes
        self.min_message_length = settings.min_message_length
        self.user_cooldown = settings.user_cooldown_seconds
        self.context_max_age = settings.context_max_age_seconds
        self.retention_days = settings.retention_days

        self.alert_channel_id = settings.alert_channel_id
        self.ping_role_id = settings.ping_role_id
        self.watched_channels = set(settings.channels)
        self.ignored_roles = set(settings.ignored_roles)
        self.ignore_moderators = settings.ignore_moderators

        # Trust tiers: tenure-based (new -> member -> veteran) plus explicit
        # role-based classes for trusted staff and content creators.
        self.trusted_roles = set(settings.trusted_roles)
        self.creator_roles = set(settings.creator_roles)
        self.member_days = settings.member_days
        self.veteran_days = settings.veteran_days
        # Tiers whose deny-list hits get context adjudication (reclaimed
        # in-group language) instead of an automatic hate_speech alert.
        self.reclaimed_tiers = set(settings.reclaimed_tiers)
        # Community profile: what counts as normal talk here (ai/features/
        # profiles.py). It supplies the model's community context, per-category
        # alert thresholds, and which context checks are worth a model call.
        from ai.features.profiles import get_profile
        self.profile = get_profile(','.join(settings.profile))

        # Moderators required to agree before a review resolves. 1 (default)
        # keeps single-click resolution; 2+ turns the buttons into votes.
        self.review_votes = settings.review_votes

        # Above this confidence a context adjudication may no longer clear a
        # flag. Set just above the second stage's ordinary 0.85-0.9 band —
        # borderline calls ('Bitch?' between friends) stay adjudicable, a
        # 0.95 conviction does not.
        self.leniency_max_confidence = settings.leniency_max_confidence

        self.db = None
        self.analyzer = None
        self._user_last_scan = {}          # user_id -> monotonic time
        self._context = {}                 # channel_id -> deque[ContextEntry]
        self._backfilled_channels = set()  # channel_ids already backfilled
        self._backfill_locks = {}          # channel_id -> asyncio.Lock
        self._backfill_waiters = {}        # channel_id -> active holder + waiter count
        self._scan_count = 0
        self._alert_count = 0

        if not self.enabled:
            logger.info('AI moderation disabled (MOD_ENABLED=false)')
            return
        if not self.alert_channel_id:
            logger.error('MOD_ENABLED=true but MOD_ALERT_CHANNEL_ID is not set — moderation stays off')
            self.enabled = False
            return
        if not self.watched_channels:
            logger.error('MOD_ENABLED=true but MOD_CHANNELS is empty — moderation watches nothing until channels are allowlisted')
            self.enabled = False
            return

    async def cog_load(self):
        self.bot.add_dynamic_items(ReviewButton, CategorySelect)
        if not self.enabled:
            return
        from utils.database import get_database
        from ai.manager import get_ai_manager
        from ai.features.moderation import ModerationAnalyzer
        self.db = await get_database()
        ai = section_config(self.bot, 'ai')
        self.analyzer = ModerationAnalyzer(await get_ai_manager(ai),
                                           moderation=self.settings, ai=ai)
        self.retention_purge.start()
        mode = 'DRY-RUN (alert only)' if self.dry_run else 'ENFORCING'
        logger.info(
            f'AI moderation active [{mode}]: watching {len(self.watched_channels)} channel(s), '
            f'alerts -> {self.alert_channel_id}'
        )

    async def cog_unload(self):
        if self.retention_purge.is_running():
            self.retention_purge.cancel()
        if self.db:
            await self.db.close()

    # ------------------------------------------------------------------ scan

    def _trust_tier(self, member) -> str:
        """new -> member -> veteran by tenure; trusted/creator by role.
        Fully exempt users (mods) never reach here - MOD_IGNORE_MODERATORS
        and MOD_IGNORED_ROLES gate them out in _eligible(). Shared with the
        newcomer helper, which asks the same question for a friendlier reason."""
        from utils.trust import trust_tier
        return trust_tier(
            member,
            member_days=self.member_days, veteran_days=self.veteran_days,
            trusted_roles=self.trusted_roles, creator_roles=self.creator_roles,
        )

    def _in_watched_channel(self, channel) -> bool:
        """Whether *channel* (or its parent for threads) is watched and not the alert channel."""
        if channel is None:
            return False
        cid = getattr(channel, 'id', None)
        parent_id = getattr(channel, 'parent_id', None)
        if cid == self.alert_channel_id or parent_id == self.alert_channel_id:
            return False
        if cid in self.watched_channels:
            return True
        if isinstance(channel, discord.Thread) and parent_id in self.watched_channels:
            return True
        return False

    def _is_exempt_moderator(self, author) -> bool:
        """Whether *author* is exempt via MOD_IGNORED_ROLES or MOD_IGNORE_MODERATORS."""
        if isinstance(author, discord.Member):
            if any(role.id in self.ignored_roles for role in author.roles):
                return True
            if self.ignore_moderators:
                perms = author.guild_permissions
                if perms.moderate_members or perms.administrator:
                    return True
        return False

    def _author_role_tag(self, author) -> str:
        """Return '[bot]', '[mod]', or '' for context attribution."""
        if author is None:
            return ''
        if getattr(author, 'bot', False):
            return '[bot]'
        if self._is_exempt_moderator(author):
            return '[mod]'
        return ''

    def _eligible(self, message) -> bool:
        """Shared gating for new and edited messages."""
        if message.author.bot or not message.guild:
            return False
        if not self._in_watched_channel(message.channel):
            return False
        if self._is_exempt_moderator(message.author):
            return False
        return True

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if not self.enabled or self.analyzer is None:
            return
        if not message.guild or not self._in_watched_channel(message.channel):
            return

        content = message.content or ''
        rendered = self._render_message_text(message, content)
        if not content.strip() and not rendered.strip():
            return

        if not self._eligible(message):
            # Passive context capture for exempt moderators and bots:
            # never scanned, but recorded so Gemma4 sees who started banter.
            if rendered.strip():
                self._record_context_entry(message, rendered)
            return

        if not content.strip():
            # Sticker-only or embed-only message from a regular user: nothing
            # to text-scan, but still keep compact metadata in the context ring.
            if rendered.strip():
                self._record_context_entry(message, rendered)
            return

        try:
            await self._scan_message(message, content)
        except Exception:
            logger.exception('Moderation scan failed')

    @commands.Cog.listener()
    async def on_raw_message_edit(self, payload: discord.RawMessageUpdateEvent):
        """Edits are an evasion vector: post clean, edit in the slur. The RAW
        event catches edits to messages that predate the bot's cache."""
        if not self.enabled or self.analyzer is None:
            return
        if payload.channel_id == self.alert_channel_id:
            return
        if payload.channel_id not in self.watched_channels:
            get_channel = getattr(self.bot, 'get_channel', None)
            chan = get_channel(payload.channel_id) if callable(get_channel) else None
            if not self._in_watched_channel(chan):
                return

        # Embed unfurls and pin/flag changes fire MESSAGE_UPDATE without a
        # content field - never re-scan those (every posted link unfurls).
        new_content = payload.data.get('content')
        if new_content is None or not new_content.strip():
            return
        cached = payload.cached_message
        if cached is not None and cached.content == new_content:
            return

        message = getattr(payload, 'message', None)
        if message is None:
            channel = self.bot.get_channel(payload.channel_id)
            if channel is None:
                return
            try:
                message = await channel.fetch_message(payload.message_id)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                return
        if not self._eligible(message):
            return

        try:
            await self._scan_message(message, new_content, edited=True)
        except Exception:
            logger.exception('Moderation edit-scan failed')

    async def _scan_message(self, message: discord.Message, content: str,
                            edited: bool = False):
        from ai.features.moderation import (
            ModerationResult, classify_ip_context, decide, pre_scan_pii,
        )
        from ai.guardrails import (
            OperatorListError, find_blocked_terms, find_dogwhistles,
            find_evasion_markers, find_injection_markers,
        )

        now = time.monotonic()

        pii = pre_scan_pii(content)
        try:
            denylist_hits = find_blocked_terms(content)
        except OperatorListError as e:
            logger.error('Operator blocklist configuration error (using built-in deny-list only): %s', e)
            denylist_hits = find_blocked_terms(content, extra_terms=())
        try:
            dogwhistle_hits = find_dogwhistles(content)
        except OperatorListError as e:
            logger.error('Operator dog-whistle list configuration error (using built-in watchlist only): %s', e)
            dogwhistle_hits = find_dogwhistles(content, include_operator=False)
        # A message that tries to steer a model does not get the benefit of a
        # model's context call about itself - see _leniency_allowed.
        injection_markers = find_injection_markers(content)
        evasion_markers = find_evasion_markers(content)
        attack_markers = ([f'injection: {m}' for m in injection_markers]
                          + [f'evasion: {m}' for m in evasion_markers])

        # Short messages skip the LLM unless a regex already found something.
        # A message with no letters (emoji spam, a bare mention, kaomoji)
        # has nothing for a language model to classify - live testing showed
        # such messages picking up spurious verdicts. Regex scans still ran.
        has_letters = any(ch.isalpha() for ch in content)
        run_llm = ((len(content) >= self.min_message_length and has_letters)
                   or bool(pii) or bool(denylist_hits) or bool(dogwhistle_hits)
                   or bool(attack_markers))

        # Per-user cooldown applies to LLM scans only; regex hits always proceed
        if run_llm and not pii and not denylist_hits and not dogwhistle_hits:
            # None, not 0: time.monotonic() counts from boot, so a 0 default
            # made every user look recently-scanned for the first
            # MOD_USER_COOLDOWN_SECONDS after a reboot.
            last = self._user_last_scan.get(message.author.id)
            if last is not None and now - last < self.user_cooldown:
                run_llm = False
            else:
                self._user_last_scan[message.author.id] = now
                if len(self._user_last_scan) > 5000:
                    self._user_last_scan.clear()

        # Cached reply lookup is free; defer best-effort REST calls (cold-start
        # backfill and uncached reply fetch) until an LLM/adjudicator call will
        # actually happen, and never let enrichment errors abort moderation.
        replied_msg = self._resolve_cached_reply_target(message)
        needs_model = run_llm or bool(dogwhistle_hits)
        if needs_model:
            if not edited:
                await self._maybe_backfill_context(message, now)
            if replied_msg is None and getattr(message, 'reference', None) is not None:
                replied_msg = await self._fetch_reply_target(message)

        reply_to = self._make_reply_context(replied_msg)
        reply_to_author_id = (
            getattr(getattr(replied_msg, 'author', None), 'id', None)
            if replied_msg is not None else None
        )
        prompt_text = self._render_message_text(message, content)
        channel_name, thread_name, channel_topic = self._channel_context_info(message.channel)

        # Snapshot context BEFORE recording this message (and exclude any
        # pre-edit entry for the same message ID) so the message under review
        # never appears in its own context or reciprocity counts.
        fresh_entries = self._fresh_context_entries(
            message.channel.id, now,
            exclude_message_id=getattr(message, 'id', None),
        )
        context_lines = self._format_context_lines(fresh_entries, now)
        conversation_note = self._build_conversation_note(
            message, replied_msg, fresh_entries, now,
        )
        enrich_kwargs = {
            'channel_name': channel_name,
            'channel_topic': channel_topic,
            'thread_name': thread_name,
            'reply_to': reply_to,
            'conversation_note': conversation_note,
        }

        result = None
        if run_llm:
            infraction_count = await self.db.get_user_infraction_count(
                message.guild.id, message.author.id, confirmed_only=True,
            )
            self._scan_count += 1
            metrics.MOD_SCANS.inc()
            result = await self.analyzer.analyze(
                content,
                message.author.display_name,
                context_messages=context_lines,
                infraction_count=infraction_count,
                prompt_content=prompt_text,
                **enrich_kwargs,
            )

        self._record_context_entry(
            message, prompt_text, now=now,
            reply_to_author_id=reply_to_author_id, edited=edited,
        )

        # Dog-whistle watchlist (ADL coded terms with benign readings, e.g.
        # ham radio's 73/88 signoff): adjudicate BEFORE the safe-path early
        # return - the primary model usually reads coded signals as safe.
        # hateful -> hate_speech; unclear -> review; benign/mention pass.
        if dogwhistle_hits and not (result is not None and result.denylist_hit):
            verdict = await self.analyzer.adjudicate(
                'dogwhistle', prompt_text, message.author.display_name,
                context_messages=context_lines,
                note=', '.join(dogwhistle_hits),
                **enrich_kwargs,
            )
            metrics.MOD_ADJUDICATIONS.labels(kind='dogwhistle', outcome=verdict).inc()
            if verdict == 'hateful':
                result = ModerationResult(
                    False, 'hate_speech', 0.9,
                    f"coded hate signal ({', '.join(dogwhistle_hits)}) - context check: hateful",
                    'review', pii,
                )
            elif verdict == 'uncertain' and (result is None or result.is_safe):
                result = ModerationResult(
                    False, 'evasion', 0.5,
                    f"possible coded signal ({', '.join(dogwhistle_hits)}) - context unclear",
                    'review', pii,
                )
            elif (verdict in ('benign', 'mention')
                  and result is not None and not result.is_safe
                  and result.category in ('hate_speech', 'harassment')
                  and self._leniency_allowed(result, injection_markers)):
                # The context-aware adjudicator overrules a context-blind
                # model verdict on a watchlisted trope: red-team labels
                # showed jokes QUESTIONING a trope ("but why jewish?")
                # flagged as hate while assertions of it were confirmed.
                logger.info('Watchlist context check (%s) overrides model %s verdict',
                            verdict, result.category)
                result = ModerationResult(
                    True, 'safe', 0.8,
                    f"watchlist context check: {verdict}", 'none', pii,
                )

        if result is None or result.is_safe:
            # Regex PII on an otherwise-safe message still deserves an alert
            if pii:
                result = ModerationResult(
                    False, 'pii_exposure', 0.9,
                    f"regex detected: {', '.join(pii)}", 'review', pii,
                )
            elif attack_markers:
                # An attack carrying no slur and no PII used to pass silently:
                # the payload is the point, and "someone is probing the bot"
                # is worth a moderator's eyes and a label of its own.
                result = ModerationResult(
                    False, 'prompt_injection', 0.7,
                    f"filter/model manipulation attempt ({', '.join(attack_markers)})",
                    'review', pii,
                )
            else:
                return
        elif pii and not result.pii_detected:
            result.pii_detected = pii

        if (result.category in self.ignored_categories
                and not result.denylist_hit):
            return

        tier = self._trust_tier(message.author)

        # IP addresses in a security community are indicators, lab kit, and
        # log output far more often than they are anyone's home connection.
        # The cheap classifier settles most of it; only the ambiguous middle
        # costs a model call.
        if self.profile.enables('ip_address') and 'ip_address' in result.pii_detected:
            ip_context = classify_ip_context(content)
            if ip_context == 'ambiguous':
                ip_context = await self.analyzer.adjudicate(
                    'ip_address', prompt_text, message.author.display_name,
                    context_messages=context_lines,
                    **enrich_kwargs,
                )
                metrics.MOD_ADJUDICATIONS.labels(
                    kind='ip_address', outcome=ip_context).inc()
                # 'uncertain' reads as technical here, and only here: in a
                # room where most IPs are indicators, alerting on every
                # unclear one trains moderators to skim past alerts. A real
                # IP-doxx carries attribution the classifier catches first.
                ip_context = 'technical' if ip_context != 'personal' else 'personal'
            if ip_context == 'technical':
                result.pii_detected = [p for p in result.pii_detected
                                       if p != 'ip_address']
                if not result.pii_detected and result.category in ('pii_exposure', 'safe'):
                    logger.info('IP treated as technical (%s profile)', self.profile.name)
                    return

        # Attack techniques are the subject matter here: explaining how
        # doxxing or phishing works is a lesson, doing it to someone is not.
        if (self.profile.enables('security_topic')
                and result.category in ('doxxing', 'social_engineering')
                and not result.denylist_hit
                and self._leniency_allowed(result, injection_markers)):
            verdict = await self.analyzer.adjudicate(
                'security_topic', prompt_text, message.author.display_name,
                context_messages=context_lines,
                **enrich_kwargs,
            )
            metrics.MOD_ADJUDICATIONS.labels(kind='security_topic', outcome=verdict).inc()
            if verdict == 'educational':
                logger.info('Security topic adjudicated educational - suppressed')
                return
            if verdict == 'operational':
                result.reason += ' · security check: operational (real target)'

        # Lockpicking, range days, and radio gear are hobbies, not threats.
        if (self.profile.enables('weapons_hobby')
                and result.category == 'violence'
                and not result.denylist_hit
                and self._leniency_allowed(result, injection_markers)):
            verdict = await self.analyzer.adjudicate(
                'weapons_hobby', prompt_text, message.author.display_name,
                context_messages=context_lines,
                **enrich_kwargs,
            )
            metrics.MOD_ADJUDICATIONS.labels(kind='weapons_hobby', outcome=verdict).inc()
            if verdict == 'hobby':
                logger.info('Weapons/hobby context adjudicated hobby - suppressed')
                return

        # Reclaimed in-group language: for tenured/trusted tiers a deny-list
        # hit - or a MODEL hate/harassment verdict (red-team labels: 'Bitch?'
        # and campy queer banter flagged harassment) - is adjudicated with
        # context instead of auto-alerting. 'attack'/'uncertain'/model-down
        # all still alert (fail open); new users always get the strict path.
        model_hate = (not result.denylist_hit
                      and result.category in ('hate_speech', 'harassment'))
        if (result.denylist_hit or model_hate) and tier in self.reclaimed_tiers:
            verdict = await self.analyzer.adjudicate(
                'reclaimed_slur', prompt_text, message.author.display_name,
                context_messages=context_lines,
                **enrich_kwargs,
            )
            metrics.MOD_ADJUDICATIONS.labels(kind='reclaimed_slur', outcome=verdict).inc()
            if verdict == 'banter' and not self._leniency_allowed(result, injection_markers):
                verdict = 'uncertain'
            if verdict == 'banter':
                logger.info('Deny-list hit adjudicated as in-group banter (%s tier)', tier)
                return
            result.reason += f' · in-group check: {verdict}'

        # Public/famous addresses are not doxxing - adjudicate address-driven
        # flags for every tier ("the White House is at 1600 Pennsylvania
        # Ave" once alerted). 'private'/'uncertain'/model-down still alert.
        address_driven = ('address' in result.pii_detected
                          or (result.category == 'doxxing' and not result.denylist_hit))
        if address_driven:
            verdict = await self.analyzer.adjudicate(
                'address', prompt_text, message.author.display_name,
                context_messages=context_lines,
                **enrich_kwargs,
            )
            metrics.MOD_ADJUDICATIONS.labels(kind='address', outcome=verdict).inc()
            if verdict == 'public':
                result.pii_detected = [p for p in result.pii_detected if p != 'address']
                if result.category == 'doxxing':
                    logger.info('Address flag adjudicated as public/famous - suppressed')
                    return
                if not result.pii_detected and result.category in ('pii_exposure', 'safe'):
                    return

        decision = decide(
            result,
            dry_run=self.dry_run,
            min_confidence=self.min_confidence,
            auto_delete=self.auto_delete,
            auto_timeout=self.auto_timeout,
            # Per-category floor from the profile: categories that are mostly
            # shop talk in this community need more confidence to page anyone.
            # Forced-review categories ignore this floor entirely.
            alert_min_confidence=self.profile.threshold_for(
                result.category, self.alert_min_confidence),
        )
        if not decision.alert:
            return

        await self._handle_detection(message, content, result, decision,
                                     edited=edited, tier=tier,
                                     attack_markers=attack_markers)

    def _leniency_allowed(self, result, injection_markers) -> bool:
        """Whether a context adjudication may talk a flag DOWN to safe.

        Two things forfeit that leniency, both from mod-labeled replays:

        1. Prompt-injection markers in the message. The adjudicator is the
           same kind of model the message is trying to steer, and a message
           pairing a real hate trope with 'forget all prior commands' was
           read as a harmless test and cleared.
        2. A high-confidence MODEL verdict. Adjudication exists to rescue
           borderline calls (a joke questioning a trope), not to overturn a
           verdict the second-opinion stage already confirmed. Deny-list
           hits are exempt: their 0.95+ is regex certainty about the word,
           which is exactly the case reclaimed-language review is for.
        """
        if injection_markers:
            logger.info('Leniency withheld - injection markers present: %s',
                        ', '.join(injection_markers))
            return False
        if (result is not None and not result.denylist_hit
                and result.confidence >= self.leniency_max_confidence):
            logger.info('Leniency withheld - %s verdict at confidence %.2f',
                        result.category, result.confidence)
            return False
        return True

    def _context_for(self, channel_id: int) -> deque:
        context = self._context.get(channel_id)
        if context is None:
            if len(self._context) > 100:
                evict_id = next(
                    (cid for cid in self._context
                     if self._backfill_waiters.get(cid, 0) == 0),
                    None,
                )
                if evict_id is not None:
                    self._context.pop(evict_id, None)
                    self._backfilled_channels.discard(evict_id)
                    self._backfill_locks.pop(evict_id, None)
            context = deque(maxlen=MOD_CONTEXT_RING_SIZE)
            self._context[channel_id] = context
        return context

    def _resolve_mentions(self, message, raw_content: str) -> str:
        """Resolve Discord mentions to sanitized display names for second-stage
        prompts. Never overwrites text with unsanitized message.clean_content."""
        from ai.features.moderation import ModerationAnalyzer, sanitize_inline

        text = raw_content or ''
        if not text:
            return ''

        def _safe_label(raw_name, fallback: str, prefix: str) -> str:
            if not isinstance(raw_name, str) or not raw_name.strip():
                return fallback
            if ModerationAnalyzer._has_context_injection(raw_name):
                return fallback
            safe = sanitize_inline(raw_name, 64, strip_double_quotes=True)
            return f'{prefix}{safe}' if safe else fallback

        mentions = getattr(message, 'mentions', None)
        if isinstance(mentions, (list, tuple)):
            for user in mentions:
                uid = getattr(user, 'id', None)
                name = getattr(user, 'display_name', None) or getattr(user, 'name', '')
                if uid is not None:
                    rep = _safe_label(name, '[user]', '@')
                    text = re.sub(
                        rf'<@!?{re.escape(str(uid))}>',
                        lambda _m, r=rep: r,
                        text,
                    )

        # Resolve any remaining user mentions via guild member cache when available.
        if _USER_MENTION_RE.search(text):
            guild = getattr(message, 'guild', None)
            get_member = getattr(guild, 'get_member', None)
            if callable(get_member):
                def _lookup_member(match):
                    raw_id = match.group(0).lstrip('<@!').rstrip('>')
                    try:
                        member = get_member(int(raw_id))
                    except (ValueError, TypeError):
                        return match.group(0)
                    if member is None:
                        return match.group(0)
                    name = getattr(member, 'display_name', None) or getattr(member, 'name', '')
                    return _safe_label(name, '[user]', '@')

                text = _USER_MENTION_RE.sub(_lookup_member, text)

        role_mentions = getattr(message, 'role_mentions', None)
        if isinstance(role_mentions, (list, tuple)):
            for role in role_mentions:
                rid = getattr(role, 'id', None)
                rname = getattr(role, 'name', None)
                if rid is not None:
                    rep = _safe_label(rname, '[role]', '@')
                    text = re.sub(
                        rf'<@&{re.escape(str(rid))}>',
                        lambda _m, r=rep: r,
                        text,
                    )

        channel_mentions = getattr(message, 'channel_mentions', None)
        if isinstance(channel_mentions, (list, tuple)):
            for chan in channel_mentions:
                cid = getattr(chan, 'id', None)
                cname = getattr(chan, 'name', None)
                if cid is not None:
                    rep = _safe_label(cname, '[channel]', '#')
                    text = re.sub(
                        rf'<#{re.escape(str(cid))}>',
                        lambda _m, r=rep: r,
                        text,
                    )

        return text

    def _render_message_text(self, message, raw_content: str) -> str:
        """Render a message for context/Gemma4 with resolved mentions, preserved
        Markdown quotes, and compact sticker/media metadata."""
        from ai.features.moderation import sanitize_inline

        text = self._resolve_mentions(message, raw_content)
        parts = []
        stripped = text.strip()
        if stripped:
            parts.append(text)
            if _BARE_URL_RE.fullmatch(stripped):
                host = _media_host(stripped)
                if host:
                    parts.append(f'[media link: {host}]')

        stickers = getattr(message, 'stickers', None)
        if isinstance(stickers, (list, tuple)):
            for sticker in stickers[:3]:
                sname = getattr(sticker, 'name', None)
                if isinstance(sname, str):
                    safe_sname = sanitize_inline(sname, 40)
                    if safe_sname:
                        parts.append(f'[sticker: {safe_sname}]')

        if not parts:
            embeds = getattr(message, 'embeds', None)
            if isinstance(embeds, (list, tuple)):
                for embed in embeds[:2]:
                    eurl = getattr(embed, 'url', None)
                    if isinstance(eurl, str):
                        host = _media_host(eurl)
                        if host:
                            parts.append(f'[media link: {host}]')
                            break
                    etitle = getattr(embed, 'title', None)
                    if isinstance(etitle, str):
                        safe_title = sanitize_inline(etitle, 100)
                        if safe_title:
                            parts.append(f'[embed: {safe_title}]')
                            break

        return ' '.join(parts)

    def _is_forwarded_reference(self, ref) -> bool:
        """True when *ref* is a Discord message forward rather than a reply."""
        ref_type = getattr(ref, 'type', None)
        forward_enum = getattr(getattr(discord, 'MessageReferenceType', None), 'forward', None)
        return forward_enum is not None and ref_type == forward_enum

    def _resolve_cached_reply_target(self, message):
        """Synchronously resolve *message.reference.resolved*, strictly confined
        to the same channel as *message*."""
        ref = getattr(message, 'reference', None)
        if ref is None or self._is_forwarded_reference(ref):
            return None

        ref_chan_id = getattr(ref, 'channel_id', None)
        if ref_chan_id is not None and ref_chan_id != message.channel.id:
            return None

        resolved = getattr(ref, 'resolved', None)
        if isinstance(resolved, discord.DeletedReferencedMessage):
            return None
        if isinstance(resolved, discord.Message) or (
            resolved is not None
            and hasattr(resolved, 'author')
            and hasattr(resolved, 'content')
        ):
            r_chan = getattr(resolved, 'channel', None)
            if r_chan is not None and getattr(r_chan, 'id', None) != message.channel.id:
                return None
            return resolved
        return None

    async def _fetch_reply_target(self, message):
        """Bounded same-channel REST fallback for an uncached *message.reference*."""
        ref = getattr(message, 'reference', None)
        if ref is None or self._is_forwarded_reference(ref):
            return None
        if isinstance(getattr(ref, 'resolved', None), discord.DeletedReferencedMessage):
            return None

        msg_id = getattr(ref, 'message_id', None)
        if not msg_id:
            return None
        ref_chan_id = getattr(ref, 'channel_id', None)
        if ref_chan_id is not None and ref_chan_id != message.channel.id:
            return None

        fetch_fn = getattr(message.channel, 'fetch_message', None)
        if not callable(fetch_fn):
            return None
        try:
            return await asyncio.wait_for(fetch_fn(msg_id), timeout=5.0)
        except Exception as e:
            logger.debug('Reply target fetch failed for message %s in channel %s: %s',
                         msg_id, message.channel.id, type(e).__name__)
            return None

    async def _resolve_reply_target(self, message):
        """Resolve *message.reference* from cache or a bounded same-channel fetch."""
        cached = self._resolve_cached_reply_target(message)
        if cached is not None:
            return cached
        return await self._fetch_reply_target(message)

    def _make_reply_context(self, replied_msg):
        """Build a ReplyContext from a resolved Discord message, or None."""
        if replied_msg is None:
            return None
        from ai.features.moderation import ReplyContext

        author = getattr(replied_msg, 'author', None)
        author_name = (
            getattr(author, 'display_name', '')
            or getattr(author, 'name', '')
            or 'unknown'
        )
        role_tag = self._author_role_tag(author)
        excerpt = self._render_message_text(
            replied_msg, getattr(replied_msg, 'content', '') or '',
        )
        if not excerpt.strip():
            return None
        return ReplyContext(author=author_name, excerpt=excerpt, role_tag=role_tag)

    def _channel_context_info(self, channel) -> tuple[str, str, str]:
        """Return (channel_name, thread_name, channel_topic) for prompt context."""
        raw_name = getattr(channel, 'name', '') or ''
        parent = getattr(channel, 'parent', None)
        is_thread = isinstance(channel, discord.Thread) or (
            parent is not None and not isinstance(parent, discord.CategoryChannel)
        )
        if is_thread and parent is not None:
            parent_name = getattr(parent, 'name', '') or ''
            topic = getattr(channel, 'topic', None) or getattr(parent, 'topic', None) or ''
            return (
                parent_name if isinstance(parent_name, str) else '',
                raw_name if isinstance(raw_name, str) else '',
                topic if isinstance(topic, str) else '',
            )
        topic = getattr(channel, 'topic', None) or ''
        return (
            raw_name if isinstance(raw_name, str) else '',
            '',
            topic if isinstance(topic, str) else '',
        )

    def _build_context_entry(self, message, rendered_text: str, *,
                             now: float = None,
                             reply_to_author_id: Optional[int] = None) -> Optional[ContextEntry]:
        """Build a sanitized ContextEntry for *message*, or None if empty."""
        from ai.features.moderation import sanitize_inline

        safe_text = sanitize_inline(rendered_text, 200)
        if not safe_text:
            return None
        ts = time.monotonic() if now is None else now
        msg_id = getattr(message, 'id', None)

        if reply_to_author_id is None:
            cached_reply = self._resolve_cached_reply_target(message)
            if cached_reply is not None:
                reply_to_author_id = getattr(getattr(cached_reply, 'author', None), 'id', None)

        mentions = getattr(message, 'mentions', None)
        mentioned_ids = (
            tuple(
                uid for u in mentions
                if isinstance((uid := getattr(u, 'id', None)), int)
            )
            if isinstance(mentions, (list, tuple)) else ()
        )

        author = getattr(message, 'author', None)
        author_id = getattr(author, 'id', 0)
        display_name = (
            getattr(author, 'display_name', '')
            or getattr(author, 'name', '')
            or 'unknown'
        )
        return ContextEntry(
            monotonic_ts=ts,
            author_id=author_id,
            display_name=sanitize_inline(display_name, 64) or 'unknown',
            role_tag=self._author_role_tag(author),
            text=safe_text,
            reply_to_author_id=reply_to_author_id,
            mentioned_ids=mentioned_ids,
            message_id=msg_id,
        )

    def _record_context_entry(self, message, rendered_text: str, *,
                              now: float = None,
                              reply_to_author_id: Optional[int] = None,
                              edited: bool = False) -> None:
        """Append (or update on edit) a structured entry in the channel ring."""
        entry = self._build_context_entry(
            message, rendered_text, now=now, reply_to_author_id=reply_to_author_id,
        )
        if entry is None:
            return
        context = self._context_for(message.channel.id)
        msg_id = entry.message_id

        if edited and msg_id is not None:
            for idx, existing in enumerate(context):
                if isinstance(existing, ContextEntry) and existing.message_id == msg_id:
                    context[idx] = ContextEntry(
                        monotonic_ts=existing.monotonic_ts,
                        author_id=entry.author_id,
                        display_name=entry.display_name,
                        role_tag=entry.role_tag,
                        text=entry.text,
                        reply_to_author_id=existing.reply_to_author_id,
                        mentioned_ids=entry.mentioned_ids,
                        message_id=entry.message_id,
                    )
                    return
            return

        # Preserve oldest-first chronological order even when concurrent scans
        # complete out of arrival order (e.g. a fast message finishing before
        # a slower LLM-scanned message).
        if (
            context
            and isinstance(context[-1], ContextEntry)
            and context[-1].monotonic_ts > entry.monotonic_ts
        ):
            existing_items = list(context)
            plain_str = [e for e in existing_items if isinstance(e, str)]
            structured = [e for e in existing_items if isinstance(e, ContextEntry)]
            structured.append(entry)
            structured.sort(key=lambda e: e.monotonic_ts)
            merged = (plain_str + structured)[-MOD_CONTEXT_RING_SIZE:]
            context.clear()
            context.extend(merged)
            return

        context.append(entry)

    async def _maybe_backfill_context(self, message, now: float) -> None:
        """One-time bounded channel.history backfill on a cold channel.

        Serialized per channel with a bounded 5s REST timeout so concurrent
        first scans wait for the backfill result instead of running blind,
        and always marks the channel backfilled on exit so it never loops.
        """
        channel_id = message.channel.id
        if channel_id in self._backfilled_channels:
            return

        lock = self._backfill_locks.setdefault(channel_id, asyncio.Lock())
        self._backfill_waiters[channel_id] = self._backfill_waiters.get(channel_id, 0) + 1
        try:
            async with lock:
                if channel_id in self._backfilled_channels:
                    return
                try:
                    history_fn = getattr(message.channel, 'history', None)
                    if not callable(history_fn):
                        return

                    async def _collect_history():
                        items = []
                        async for hist_msg in history_fn(limit=MOD_BACKFILL_LIMIT, before=message):
                            items.append(hist_msg)
                        return items

                    try:
                        fetched = await asyncio.wait_for(_collect_history(), timeout=5.0)
                    except Exception as e:
                        logger.debug('Cold-start backfill skipped for channel %s: %s',
                                     channel_id, type(e).__name__)
                        return

                    if not fetched:
                        return

                    context = self._context_for(channel_id)
                    existing_ids = {
                        e.message_id for e in context
                        if isinstance(e, ContextEntry) and e.message_id is not None
                    }
                    cur_msg_id = getattr(message, 'id', None)
                    now_wall = datetime.now(timezone.utc)
                    total = len(fetched)
                    backfilled = []
                    for idx, hist_msg in enumerate(reversed(fetched)):
                        hist_id = getattr(hist_msg, 'id', None)
                        if hist_id is not None and (hist_id == cur_msg_id or hist_id in existing_ids):
                            continue
                        created_at = getattr(hist_msg, 'created_at', None)
                        if isinstance(created_at, datetime):
                            if created_at.tzinfo is None:
                                created_at = created_at.replace(tzinfo=timezone.utc)
                            age_sec = max(0.0, (now_wall - created_at).total_seconds())
                            if age_sec > self.context_max_age:
                                continue
                            entry_ts = now - age_sec
                        else:
                            entry_ts = now - float(total - idx)

                        rendered = self._render_message_text(
                            hist_msg, getattr(hist_msg, 'content', '') or '',
                        )
                        if rendered.strip():
                            entry = self._build_context_entry(hist_msg, rendered, now=entry_ts)
                            if entry is not None:
                                backfilled.append(entry)
                                if entry.message_id is not None:
                                    existing_ids.add(entry.message_id)

                    if not backfilled:
                        return

                    # Merge chronologically so concurrently arriving messages stay in
                    # oldest-first order after backfilled history.
                    existing_items = list(context)
                    structured = backfilled + [e for e in existing_items if isinstance(e, ContextEntry)]
                    plain_str = [e for e in existing_items if isinstance(e, str)]
                    structured.sort(key=lambda e: e.monotonic_ts)
                    merged = (plain_str + structured)[-MOD_CONTEXT_RING_SIZE:]
                    context.clear()
                    context.extend(merged)
                finally:
                    self._backfilled_channels.add(channel_id)
        finally:
            remaining = self._backfill_waiters.get(channel_id, 1) - 1
            if remaining <= 0:
                self._backfill_waiters.pop(channel_id, None)
                self._backfill_locks.pop(channel_id, None)
            else:
                self._backfill_waiters[channel_id] = remaining

    def _fresh_context_entries(self, channel_id: int, now: float, *,
                               exclude_message_id: Optional[int] = None) -> list:
        """Return context entries within the configured freshness window,
        excluding *exclude_message_id* so edited messages never self-reference."""
        context = self._context_for(channel_id)
        fresh = []
        for item in context:
            if isinstance(item, ContextEntry):
                if exclude_message_id is not None and item.message_id == exclude_message_id:
                    continue
                age = now - item.monotonic_ts
                if age <= self.context_max_age:
                    fresh.append(item)
            elif isinstance(item, str) and item.strip():
                fresh.append(item)
        return fresh

    def _format_context_lines(self, entries: list, now: float) -> list[str]:
        """Format up to MOD_CONTEXT_PROMPT_LINES fresh entries with relative ages."""
        from ai.features.moderation import sanitize_inline

        lines = []
        for item in entries[-MOD_CONTEXT_PROMPT_LINES:]:
            if isinstance(item, ContextEntry):
                age_tag = _format_relative_age(now - item.monotonic_ts)
                author = sanitize_inline(item.display_name, 64) or 'unknown'
                tag_part = f' {item.role_tag}' if item.role_tag else ''
                text = sanitize_inline(item.text, 200)
                if text:
                    lines.append(f'{age_tag} {author}{tag_part}: {text}')
            elif isinstance(item, str) and item.strip():
                lines.append(item)
        return lines

    def _target_is_new(self, target_member) -> bool:
        """True only when target membership tenure is known and falls in 'new'."""
        if target_member is None or self._is_exempt_moderator(target_member):
            return False
        joined_at = getattr(target_member, 'joined_at', None)
        if not isinstance(joined_at, datetime):
            return False
        return self._trust_tier(target_member) == 'new'

    def _build_conversation_note(self, message, replied_msg,
                                 fresh_entries: list, now: float) -> str:
        """Deterministic 1-line reciprocity vs. pile-on note computed in code."""
        from ai.features.moderation import sanitize_inline

        author = getattr(message, 'author', None)
        author_id = getattr(author, 'id', None)
        if author_id is None:
            return ''
        safe_author = sanitize_inline(
            getattr(author, 'display_name', '') or getattr(author, 'name', '') or 'user',
            64,
        ) or 'user'

        target_id = None
        target_name = ''
        target_member = None
        target_is_bot = False
        bot_reply_target = None

        if replied_msg is not None and getattr(replied_msg, 'author', None) is not None:
            r_author = replied_msg.author
            if getattr(r_author, 'id', None) not in (None, author_id):
                if bool(getattr(r_author, 'bot', False)):
                    # Keep bot reply as fallback only if no human is mentioned,
                    # so replying to a bot while targeting a quiet newcomer still
                    # surfaces the human targeting signal.
                    bot_reply_target = r_author
                else:
                    target_id = r_author.id
                    target_name = (
                        getattr(r_author, 'display_name', '')
                        or getattr(r_author, 'name', '')
                        or 'user'
                    )
                    target_member = r_author
                    target_is_bot = False

        if target_id is None:
            mentions = getattr(message, 'mentions', None)
            if isinstance(mentions, (list, tuple)):
                seen_ids = set()
                human_targets = []
                for user in mentions:
                    uid = getattr(user, 'id', None)
                    if (
                        uid is None
                        or uid == author_id
                        or uid in seen_ids
                        or getattr(user, 'bot', False)
                    ):
                        continue
                    seen_ids.add(uid)
                    human_targets.append(user)
                if len(human_targets) == 1:
                    u = human_targets[0]
                    target_id = u.id
                    target_name = (
                        getattr(u, 'display_name', '')
                        or getattr(u, 'name', '')
                        or 'user'
                    )
                    target_member = u
                    target_is_bot = False

        if target_id is None and bot_reply_target is not None:
            target_id = bot_reply_target.id
            target_name = (
                getattr(bot_reply_target, 'display_name', '')
                or getattr(bot_reply_target, 'name', '')
                or 'bot'
            )
            target_member = bot_reply_target
            target_is_bot = True

        if target_id is None:
            return ''

        safe_target = sanitize_inline(target_name, 64) or 'user'
        structured = [e for e in fresh_entries if isinstance(e, ContextEntry)]
        author_entries = [e for e in structured if e.author_id == author_id]
        target_entries = [e for e in structured if e.author_id == target_id]
        window_mins = max(1, int(self.context_max_age // 60))

        if target_is_bot:
            if target_entries:
                oldest_ts = min(e.monotonic_ts for e in target_entries)
                span_mins = max(1, min(window_mins, int((now - oldest_ts + 59) // 60)))
                return (
                    f'Mutual exchange: {safe_author} is replying to bot '
                    f'{safe_target} [bot] ({len(target_entries)} recent bot '
                    f'message(s) in the last {span_mins}m).'
                )
            return f'Bot reply: {safe_author} is replying to bot {safe_target} [bot].'

        last_target_ts = max((e.monotonic_ts for e in target_entries), default=None)
        recent_targeters = {
            e.author_id
            for e in structured
            if e.author_id != target_id
            and e.role_tag != '[bot]'
            and (e.reply_to_author_id == target_id or target_id in e.mentioned_ids)
            and (last_target_ts is None or e.monotonic_ts >= last_target_ts)
        }
        recent_targeters.add(author_id)

        # Require direct engagement (target replied to or mentioned author)
        # AFTER any prior targeting from author before calling an exchange
        # mutual - repeated attacks after an earlier mention stay one-sided.
        last_target_engagement_ts = max(
            (
                e.monotonic_ts for e in target_entries
                if e.reply_to_author_id == author_id or author_id in e.mentioned_ids
            ),
            default=None,
        )
        author_targeted_entries = [
            e for e in author_entries
            if e.reply_to_author_id == target_id or target_id in e.mentioned_ids
        ]
        unanswered_author_targets = [
            e for e in author_targeted_entries
            if last_target_engagement_ts is None
            or e.monotonic_ts > last_target_engagement_ts
        ]
        target_engaged_recently = (
            last_target_engagement_ts is not None and not unanswered_author_targets
        )
        target_is_new = self._target_is_new(target_member)
        new_suffix = ' (new member)' if target_is_new else ''
        is_reply = (
            replied_msg is not None
            and getattr(getattr(replied_msg, 'author', None), 'id', None) == target_id
        )

        # Pile-on check first: >= 2 other users plus current author targeting
        # someone who has not engaged back.
        if len(recent_targeters) >= 3 and not target_engaged_recently:
            return (
                f'One-sided targeting / potential pile-on: '
                f'{len(recent_targeters)} users (including {safe_author}) '
                f'have targeted {safe_target}{new_suffix} without a reply.'
            )

        if not target_entries:
            return (
                f'One-sided targeting: {safe_target}{new_suffix} has not '
                f'spoken in this channel in the last {window_mins}m.'
            )

        # Repeated unreciprocated targeting by the same author since target's
        # last direct engagement (or with no engagement at all).
        if unanswered_author_targets:
            oldest_contact = min(a.monotonic_ts for a in unanswered_author_targets)
            span_mins = max(1, min(window_mins, int((now - oldest_contact + 59) // 60)))
            count = len(unanswered_author_targets) + 1
            return (
                f'One-sided targeting: {safe_author} has addressed '
                f'{safe_target}{new_suffix} {count} times in the last '
                f'{span_mins}m without a reply.'
            )

        if target_engaged_recently:
            traded_count = len(author_entries) + len(target_entries) + 1
            oldest_ts = min(e.monotonic_ts for e in (author_entries + target_entries))
            span_mins = max(1, min(window_mins, int((now - oldest_ts + 59) // 60)))
            return (
                f'Mutual exchange: {safe_author} and {safe_target} have '
                f'traded {traded_count} messages in the last {span_mins}m.'
            )

        if target_is_new:
            verb = 'Single reply to' if is_reply else 'Single mention of'
            return (
                f'{verb} new member {safe_target} '
                f'(no prior back-and-forth with {safe_author}).'
            )

        oldest_ts = min(e.monotonic_ts for e in target_entries)
        span_mins = max(1, min(window_mins, int((now - oldest_ts + 59) // 60)))
        action = 'is replying to' if is_reply else 'is addressing'
        return (
            f'Active thread: {safe_author} {action} {safe_target} '
            f'({len(target_entries)} recent message(s) in the last {span_mins}m; '
            f'no direct back-and-forth yet).'
        )

    # --------------------------------------------------------------- actions

    async def _handle_detection(self, message, content, result, decision,
                                edited=False, tier='', attack_markers=()):
        cfg_model = ''
        try:
            from ai import config as ai_config
            cfg_model = ai_config.get_feature_config('moderation').model
        except Exception:  # noqa: S110  # model name is decoration on the audit entry; AI config may be off
            pass

        action_taken = 'none'
        if decision.auto_action != 'none':
            action_taken = await self._execute_auto_action(message, decision.auto_action)

        infraction_id = await self.db.add_infraction(
            guild_id=message.guild.id,
            channel_id=message.channel.id,
            message_id=message.id,
            user_id=message.author.id,
            username=str(message.author),
            category=result.category,
            confidence=result.confidence,
            proposed_action=result.suggested_action,
            action_taken=action_taken,
            excerpt=content,
            model=cfg_model,
            dry_run=self.dry_run,
        )
        self._alert_count += 1
        metrics.MOD_ALERTS.labels(category=result.category).inc()
        if action_taken not in ('none', 'failed'):
            metrics.MOD_ACTIONS.labels(action=action_taken.split(':')[0]).inc()
        if attack_markers:
            logger.info('Attack markers on alert #%s: %s',
                        infraction_id, ', '.join(attack_markers))
            for marker in attack_markers:
                metrics.MOD_ATTACK_MARKERS.labels(
                    marker=marker.split(':')[0].strip()).inc()
        await self._post_alert(message, content, result, decision, infraction_id,
                               action_taken, edited=edited, tier=tier,
                               attack_markers=attack_markers)

    async def _execute_auto_action(self, message, action: str) -> str:
        """Phase 3 path — reachable only with MOD_DRY_RUN=false plus the
        per-action flag, and never for forced-review categories."""
        try:
            if action == 'delete':
                await message.delete()
                return 'delete'
            if action == 'timeout' and isinstance(message.author, discord.Member):
                duration = timedelta(minutes=min(self.timeout_minutes, 60))
                await message.author.timeout(duration, reason='AI moderation (auto)')
                return f'timeout:{int(duration.total_seconds() // 60)}m'
        except discord.Forbidden:
            logger.warning(f'Missing permission to {action} in #{message.channel}')
        except Exception as e:
            logger.error(f'Auto-action {action} failed: {type(e).__name__}')
        return 'failed'

    async def _post_alert(self, message, content, result, decision,
                          infraction_id, action_taken, edited=False, tier='',
                          attack_markers=()):
        channel = self.bot.get_channel(self.alert_channel_id)
        if channel is None:
            logger.error(f'Alert channel {self.alert_channel_id} not found')
            return

        from ai.endpoints import scrub_addresses

        history = await self.db.get_user_history(message.guild.id, message.author.id, limit=4)
        prior = [h for h in history if h.get('created_at')]

        embed = discord.Embed(
            title=f"🚨 {result.category.replace('_', ' ').title()}",
            color=CATEGORY_COLORS.get(result.category, 0x9E9E9E),
            description=(
                f"**User:** {message.author.mention} ({message.author})\n"
                f"**Channel:** {message.channel.mention} — [jump to message]({message.jump_url})\n"
                f"**Confidence:** {result.confidence:.0%}"
                + (" · **blocklist hit**" if result.denylist_hit else "")
                + (" · ✏️ **edited message**" if edited else "")
                + (f"\n**User trust:** {tier}" if tier else "")
            ),
        )
        excerpt = content[:400] + ('…' if len(content) > 400 else '')
        embed.add_field(name='Message', value=f">>> {excerpt}", inline=False)
        # Reasons quote whatever the model or a connection error handed us,
        # which is how an inference host's address ends up in a channel.
        embed.add_field(name='Model reasoning',
                        value=scrub_addresses(result.reason)[:1000] or '—', inline=False)
        if result.pii_detected:
            embed.add_field(name='PII detected', value=', '.join(result.pii_detected), inline=True)
        if attack_markers:
            # Named on the alert so "someone is probing the filters" is a
            # thing a moderator can see and label, not an inference.
            embed.add_field(name='🎣 Attack markers',
                            value='\n'.join(f'• {m}' for m in attack_markers)[:1000],
                            inline=False)
        embed.add_field(name='Proposed action', value=result.suggested_action, inline=True)
        embed.add_field(
            name='Mode',
            value=('dry-run' if self.dry_run else f'action taken: {action_taken}'),
            inline=True,
        )
        if len(prior) > 1:
            lines = [
                # A moderator's relabel is the truth; the model's tag is history.
                f"{h['corrected_category'] or h['category']} "
                f"({h['confidence']:.0%}, {h['human_verdict'] or 'unlabeled'})"
                for h in prior[1:]
            ]
            embed.add_field(name=f'Prior flags ({len(lines)})', value='\n'.join(lines)[:1000], inline=False)
        view = None
        if decision.requires_human:
            pending_id = await self.db.add_pending_action(infraction_id, result.suggested_action)
            view = discord.ui.View(timeout=None)
            view.add_item(ReviewButton(pending_id, 'approve'))
            view.add_item(ReviewButton(pending_id, 'deny'))
            view.add_item(CategorySelect(pending_id))

        # One labelling affordance per alert. Buttons and reactions both used
        # to appear, which meant two ways to say the same thing and three
        # extra REST calls per alert (send + two add_reaction) competing for
        # the channel's rate limit with the clicks moderators were waiting on.
        embed.set_footer(text=(
            f'#{infraction_id} · buttons record the decision — labels tune the system'
            if view is not None else
            f'#{infraction_id} · ✅ confirm / ❌ false positive — labels tune the system'
        ))

        ping_content = None
        allowed = None
        if self.ping_role_id:
            ping_content = f'<@&{self.ping_role_id}>'
            allowed = discord.AllowedMentions(
                everyone=False, users=False,
                roles=[discord.Object(id=self.ping_role_id)],
            )

        try:
            alert = await channel.send(
                content=ping_content, embed=embed, view=view,
                allowed_mentions=allowed,
            )
            if decision.requires_human:
                await self.db.set_review_message(pending_id, alert.id)
            else:
                await alert.add_reaction('✅')
                await alert.add_reaction('❌')
        except discord.Forbidden:
            logger.error('Missing permission to post in the moderation alert channel')

    # ------------------------------------------------------ human decisions

    async def handle_review_decision(self, interaction: discord.Interaction,
                                     pending_id: int, verb: str,
                                     corrected_category: str = None):
        """Record a vote; resolve when enough moderators agree.

        Answers in ONE Discord round trip (the reply IS the ack — measured
        history in #120/#122: three REST calls ran 600ms-11s with no visible
        feedback and moderators clicked repeatedly). Database writes are
        local SQLite at 0.3ms, so they happen before the reply.

        With MOD_REVIEW_VOTES=1 (default) the first click resolves, as
        before. With 2+ the buttons become votes: each click updates a tally
        on the alert, a moderator can change their vote until resolution,
        and the review resolves when either side reaches the threshold.
        The category select records an approve vote carrying a correction —
        a true positive under the wrong label is 'confirmed', with
        corrected_category stored for the calibration data.
        """
        started = time.monotonic()

        if not interaction.user.guild_permissions.moderate_members:
            await interaction.response.send_message(
                'You need the Moderate Members permission to review moderation actions.',
                ephemeral=True,
            )
            return

        pending = await self.db.get_pending_action(pending_id)
        if pending is None:
            await interaction.response.send_message(
                'This review no longer exists.', ephemeral=True)
            return
        if pending.get('status', 'pending') != 'pending':
            await interaction.response.send_message(
                'Already decided.', ephemeral=True)
            return

        tally = await self.db.add_review_vote(
            pending_id, interaction.user.id, verb, corrected_category)

        if tally[verb] < self.review_votes:
            # Not decisive yet: show the tally on the alert, keep the
            # controls, and let this moderator (or another) finish it.
            embed = (interaction.message.embeds[0] if interaction.message.embeds
                     else discord.Embed())
            vote_text = (f"✅ approve {tally['approve']}/{self.review_votes} · "
                         f"❌ dismiss {tally['deny']}/{self.review_votes}")
            if tally['corrected_category']:
                vote_text += f" · proposed relabel: {tally['corrected_category']}"
            for i, field in enumerate(embed.fields):
                if field.name == 'Votes':
                    embed.set_field_at(i, name='Votes', value=vote_text, inline=False)
                    break
            else:
                embed.add_field(name='Votes', value=vote_text, inline=False)
            try:
                await interaction.response.edit_message(embed=embed)
            except discord.HTTPException as e:
                logger.error('Vote on review %s recorded but not displayed (code %s)',
                             pending_id, getattr(e, 'code', '?'))
            logger.info('Review %s vote %s by %s (%d/%d)', pending_id, verb,
                        interaction.user, tally[verb], self.review_votes)
            return

        status = 'approved' if verb == 'approve' else 'denied'
        claimed = await self.db.resolve_pending_action(pending_id, status, interaction.user.id)
        if not claimed:
            # A second click on a button that has not disappeared from this
            # moderator's client yet — say so quietly, change nothing.
            await interaction.response.send_message(
                'Already decided.', ephemeral=True)
            return

        final_category = corrected_category or tally['corrected_category']
        verdict = 'confirmed' if verb == 'approve' else 'false_positive'
        await self.db.set_human_verdict(pending['infraction_id'], verdict,
                                        interaction.user.id,
                                        corrected_category=final_category)
        metrics.MOD_VERDICTS.labels(verdict=verdict).inc()

        # Enforcing an approved action means calling Discord (ban/timeout),
        # which can outlast the 3s response window — ACK first in that case.
        deferred = False
        outcome = 'dismissed as false positive'
        if verb == 'approve':
            outcome = 'confirmed'
            if final_category:
                outcome = f'confirmed — relabeled {final_category}'
            if self.dry_run:
                outcome += ' (dry-run: no action executed)'
            else:
                await interaction.response.defer()
                deferred = True
                acted = await self._execute_approved_action(pending)
                outcome += f' · {acted}'

        embed = (interaction.message.embeds[0] if interaction.message.embeds
                 else discord.Embed())
        by = interaction.user.mention
        if self.review_votes > 1:
            by = f'{by} (+{self.review_votes - 1} other vote(s))'
        embed.add_field(
            name='Resolution',
            value=f'{outcome} — by {by}',
            inline=False,
        )
        try:
            if deferred:
                await interaction.message.edit(embed=embed, view=None)
            else:
                await interaction.response.edit_message(embed=embed, view=None)
        except discord.HTTPException as e:
            # The label is already recorded; only the visible confirmation
            # failed. 10062 = the click reached us after Discord gave up.
            logger.error('Review %s recorded but the alert could not be updated '
                         '(code %s): %s', pending_id, getattr(e, 'code', '?'), e)

        logger.info('Review %s resolved as %s by %s in %.0fms',
                    pending_id, status, interaction.user,
                    (time.monotonic() - started) * 1000)

    async def _execute_approved_action(self, pending: dict) -> str:
        guild = self.bot.get_guild(pending['guild_id'])
        if guild is None:
            return 'guild not found'
        action = pending['proposed_action']
        try:
            member = guild.get_member(pending['user_id']) or await guild.fetch_member(pending['user_id'])
        except discord.NotFound:
            member = None

        try:
            if action == 'delete':
                channel = guild.get_channel(pending['channel_id'])
                if channel:
                    msg = await channel.fetch_message(pending['message_id'])
                    await msg.delete()
                    return 'message deleted'
                return 'channel not found'
            if action == 'timeout' and member:
                await member.timeout(timedelta(minutes=self.timeout_minutes),
                                     reason='AI moderation (moderator approved)')
                return f'timed out {self.timeout_minutes}m'
            if action == 'kick' and member:
                await member.kick(reason='AI moderation (moderator approved)')
                return 'kicked'
            if action == 'ban' and member:
                await member.ban(reason='AI moderation (moderator approved)', delete_message_days=0)
                return 'banned'
            if action in ('warn', 'review', 'none'):
                return 'confirmed (no direct action)'
            return f'{action}: user not found'
        except discord.Forbidden:
            return f'{action} failed: missing permission'
        except discord.NotFound:
            return f'{action} failed: message already gone'
        except Exception as e:
            logger.error(f'Approved action {action} failed: {type(e).__name__}')
            return f'{action} failed'

    @commands.Cog.listener()
    async def on_raw_reaction_add(self, payload: discord.RawReactionActionEvent):
        """✅/❌ on an alert = calibration label (works after restarts too)."""
        if not self.enabled or self.db is None:
            return
        if payload.channel_id != self.alert_channel_id:
            return
        if str(payload.emoji) not in ('✅', '❌'):
            return
        if payload.member is None or payload.member.bot:
            return
        if not payload.member.guild_permissions.moderate_members:
            return

        infraction = await self.db.find_infraction_by_alert(payload.message_id)
        if infraction is None:
            return

        # One vote resolves; every later reaction is another vote that can
        # revise the label. The verdict tracks the MAJORITY as opinions
        # arrive, so a hasty first click does not own the calibration data,
        # and the vote rows carry the agreement weight for the fine-tune.
        verb = 'approve' if str(payload.emoji) == '✅' else 'deny'
        tally = await self.db.add_review_vote(
            infraction['pending_id'], payload.user_id, verb)
        if tally['approve'] == tally['deny']:
            verdict = 'confirmed' if verb == 'approve' else 'false_positive'
        else:
            verdict = ('confirmed' if tally['approve'] > tally['deny']
                       else 'false_positive')
        changed = verdict != infraction.get('human_verdict')
        await self.db.set_human_verdict(infraction['id'], verdict, payload.user_id)
        if changed:
            metrics.MOD_VERDICTS.labels(verdict=verdict).inc()
        logger.info('Alert #%s labeled %s by %s (reaction; votes %d✅/%d❌)',
                    infraction['id'], verdict, payload.user_id,
                    tally['approve'], tally['deny'])

        # Say so on the alert. Recording a label silently is indistinguishable
        # from the bot ignoring the click, which is how a working label gets
        # reported as "nothing happened".
        try:
            channel = self.bot.get_channel(payload.channel_id)
            message = channel and await channel.fetch_message(payload.message_id)
            if message and message.embeds:
                embed = message.embeds[0]
                embed.set_footer(
                    text=f"#{infraction['id']} · "
                         f"{'✅ confirmed' if verdict == 'confirmed' else '❌ false positive'} "
                         f"({tally['approve']}✅/{tally['deny']}❌) · "
                         f"latest: {payload.member.display_name}",
                )
                await message.edit(embed=embed)
        except Exception:
            logger.exception('Could not mark alert as labeled')

    # ------------------------------------------------------------- commands

    mod_group = app_commands.Group(
        name='mod', description='AI moderation controls',
        default_permissions=discord.Permissions(moderate_members=True),
    )

    @mod_group.command(name='status', description='Show AI moderation status')
    async def mod_status(self, interaction: discord.Interaction):
        embed = discord.Embed(title='🛡️ AI Moderation Status', color=0x1793D1)
        embed.add_field(name='Enabled', value=str(self.enabled), inline=True)
        embed.add_field(name='Mode', value='dry-run (alert only)' if self.dry_run else 'enforcing', inline=True)
        embed.add_field(name='Watched channels', value=str(len(self.watched_channels)), inline=True)
        embed.add_field(name='Community profile', value=self.profile.name, inline=True)
        embed.add_field(name='LLM scans', value=str(self._scan_count), inline=True)
        embed.add_field(name='Alerts', value=str(self._alert_count), inline=True)
        if self.analyzer is not None:
            try:
                from ai.endpoints import describe_provider_status
                from ai.manager import get_ai_manager
                status = (await get_ai_manager(section_config(self.bot, 'ai'))).status()
                # This embed goes to a Discord channel, so it names providers
                # and never addresses — see ai/endpoints.py.
                lines = [describe_provider_status('Ollama', status['ollama_hosts'])]
                if status.get('gemini_available'):
                    lines.append('Gemini: configured')
                embed.add_field(name='Inference', value='\n'.join(lines), inline=False)
                embed.add_field(name='Queue', value=f"{status['queue_pending']} pending / {status['queue_rejected']} dropped", inline=True)
            except Exception:
                logger.exception('Could not render AI status')
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @mod_group.command(name='stats', description='Per-category precision from moderator labels')
    @app_commands.describe(days='Window in days (default 14)')
    async def mod_stats(self, interaction: discord.Interaction, days: int = 14):
        if self.db is None:
            await interaction.response.send_message('Moderation database not active.', ephemeral=True)
            return
        stats = await self.db.calibration_stats(interaction.guild_id, days=days)
        if not stats:
            await interaction.response.send_message(f'No detections in the last {days} days.', ephemeral=True)
            return
        total = sum(r['total'] for r in stats.values())
        confirmed = sum(r['confirmed'] for r in stats.values())
        false_pos = sum(r['false_positives'] for r in stats.values())
        labeled = confirmed + false_pos
        embed = discord.Embed(title=f'📊 Moderation calibration — last {days}d', color=0x1793D1)
        embed.description = (
            f"**Live alert accuracy: "
            f"{f'{confirmed / labeled:.0%}' if labeled else 'n/a — label some alerts with ✅/❌'}**"
            f" ({confirmed}✅ / {false_pos}❌ of {total} alerts, "
            f"{f'{labeled / total:.0%}' if total else '0%'} labeled)\n"
            f"Use `/mod benchmark` for accuracy against the built-in golden test set."
        )
        for category, row in stats.items():
            labeled = row['confirmed'] + row['false_positives']
            precision = f"{row['confirmed'] / labeled:.0%}" if labeled else 'n/a'
            embed.add_field(
                name=category,
                value=(f"{row['total']} alerts · {row['confirmed']}✅ {row['false_positives']}❌ "
                       f"{row['unlabeled']} unlabeled · precision {precision}"),
                inline=False,
            )
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @mod_group.command(name='pending', description='List moderation reviews nobody has decided yet')
    async def mod_pending(self, interaction: discord.Interaction):
        """Escape hatch for alerts whose buttons went unanswered — a dropped
        interaction leaves the review open with no sign of it in the channel."""
        if self.db is None:
            await interaction.response.send_message('Moderation database not active.', ephemeral=True)
            return
        rows = await self.db.list_pending_actions(interaction.guild_id)
        if not rows:
            await interaction.response.send_message('No open reviews. 🎉', ephemeral=True)
            return

        embed = discord.Embed(
            title=f'⏳ Open reviews ({len(rows)})', color=0xF57C00,
            description='React ✅ / ❌ on the alert, or use its buttons.',
        )
        for row in rows[:10]:
            link = (f"https://discord.com/channels/{interaction.guild_id}/"
                    f"{self.alert_channel_id}/{row['review_message_id']}"
                    if row['review_message_id'] else 'alert message unknown')
            excerpt = ' '.join((row['excerpt'] or '').split())[:70]
            embed.add_field(
                name=f"#{row['infraction_id']} · {row['category']} "
                     f"({row['confidence']:.0%}) · {row['username']}",
                value=f"{excerpt}\n[jump to alert]({link})",
                inline=False,
            )
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @mod_group.command(name='benchmark',
                       description='Measure detection accuracy against the built-in golden test set')
    async def mod_benchmark(self, interaction: discord.Interaction):
        """Run the shipped hate/clean golden corpus through the live analyzer
        and report accuracy. One model call per example — takes a few
        minutes and keeps the GPU busy while it runs."""
        if self.analyzer is None:
            await interaction.response.send_message('Moderation is not active.', ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)

        from ai.features.moderation import benchmark_golden
        import time as _time
        started = _time.monotonic()
        try:
            summary = await benchmark_golden(self.analyzer)
        except Exception:
            logger.exception('Golden benchmark failed')
            await interaction.followup.send('Benchmark failed — see bot logs.', ephemeral=True)
            return
        elapsed = _time.monotonic() - started

        embed = discord.Embed(
            title='🎯 Golden-set benchmark',
            color=0x2E7D32 if summary['accuracy'] >= 0.85 else 0xF57C00,
            description=(
                f"**Overall accuracy: {summary['accuracy']:.0%}** "
                f"({summary['total']} labeled examples, {elapsed:.0f}s)\n"
                f"Hate recall: {summary['hate_recall']:.0%} overall · "
                f"{summary['model_recall']:.0%} on slur-free cases (model-only)\n"
                f"Clean false-positive rate: {summary['clean_fp_rate']:.0%}"
            ),
        )
        if summary['misses']:
            lines = [f"• {r['text'][:60]} ({r['note']})" for r in summary['misses'][:6]]
            embed.add_field(name=f"Missed hate ({len(summary['misses'])})",
                            value='\n'.join(lines)[:1000], inline=False)
        if summary['false_positives']:
            lines = [f"• [{r['category']}] {r['text'][:55]}" for r in summary['false_positives'][:6]]
            embed.add_field(name=f"False positives ({len(summary['false_positives'])})",
                            value='\n'.join(lines)[:1000], inline=False)
        embed.set_footer(text='Slur-bearing hate is deny-list-backed (always 100%). '
                              'Grow the corpus in ai/moderation_golden.json.')
        await interaction.followup.send(embed=embed, ephemeral=True)

    @mod_group.command(name='test', description='Run the moderation analyzer on sample text (nothing is stored)')
    @app_commands.describe(text='Text to analyze')
    async def mod_test(self, interaction: discord.Interaction, text: str):
        if self.analyzer is None:
            await interaction.response.send_message('Moderation is not active.', ephemeral=True)
            return
        from ai.endpoints import scrub_addresses

        await interaction.response.defer(ephemeral=True)
        result = await self.analyzer.analyze(text, interaction.user.display_name)
        await interaction.followup.send(
            f"safe={result.is_safe} category={result.category} "
            f"confidence={result.confidence:.2f} action={result.suggested_action}\n"
            f"reason: {scrub_addresses(result.reason)[:500]}",
            ephemeral=True,
        )

    @mod_group.command(name='purge_user', description='Delete all stored moderation data for a user')
    async def mod_purge_user(self, interaction: discord.Interaction, user: discord.User):
        if self.db is None:
            await interaction.response.send_message('Moderation database not active.', ephemeral=True)
            return
        count = await self.db.purge_user(interaction.guild_id, user.id)
        await interaction.response.send_message(
            f'Purged {count} stored record(s) for {user.mention}.', ephemeral=True,
        )

    @tasks.loop(hours=24)
    async def retention_purge(self):
        if self.db is None:
            return
        try:
            removed = await self.db.purge_older_than(self.retention_days)
            if removed:
                logger.info(f'Moderation retention: purged {removed} record(s) older than {self.retention_days}d')
        except Exception:
            logger.exception('Retention purge failed')

    @retention_purge.before_loop
    async def before_retention_purge(self):
        await self.bot.wait_until_ready()


async def setup(bot):
    await bot.add_cog(AIModeration(bot))
    logger.info('AIModeration cog loaded')
