# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Arch Banter Cog - Playful jokes when someone mentions Arch Linux.
Because Arch users are the crossfit vegans of Linux!
"""

import logging
import random
import re
import time
from collections import OrderedDict, deque
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Optional

import discord
from discord import app_commands
from discord.ext import commands

from ai.features.arch_roaster import has_context_injection
from ai.features.moderation import PII_PATTERNS, _is_public_ip, sanitize_inline
from ai.features.roast_loader import DISTROS, load_roast_data
from ai.guardrails import OperatorListError, _load_operator_blocklist, find_blocked_terms, strip_invisible
from utils.config import section_config
from utils.roast_optout import (
    format_roast_message,
    get_roast_optout_status,
    is_roast_exempt,
    set_roast_exempt,
    toggle_roast_exempt,
)
from utils.state import load_json_state, save_json_state, state_path

logger = logging.getLogger(__name__)

# Bounded per-channel context ring and reply-to-bot comeback tracking.
BANTER_CONTEXT_RING_SIZE = 8
BANTER_CONTEXT_PROMPT_LINES = 6
BANTER_CONTEXT_MAX_AGE_SECONDS = 300.0
BANTER_CONTEXT_MAX_CHANNELS = 256
BANTER_CONTEXT_MAX_TEXT_CHARS = 180

TRACKED_ROAST_MAX = 200
TRACKED_ROAST_TTL_SECONDS = 900.0
_COOLDOWN_DICT_MAX = 5000

_USER_MENTION_RE = re.compile(r"<@!?\d+>")
_ROLE_MENTION_RE = re.compile(r"<@&\d+>")
_CHANNEL_MENTION_RE = re.compile(r"<#\d+>")
_CUSTOM_EMOJI_RE = re.compile(r"<a?:([A-Za-z0-9_]{1,64}):\d+>")


@dataclass(frozen=True)
class BanterContextEntry:
    """Sanitized message stored in the per-channel banter context ring."""

    monotonic_ts: float
    display_name: str
    role_tag: str = ""
    text: str = ""
    message_id: Optional[int] = None


@dataclass(frozen=True)
class _TrackedRoast:
    """Tracked bot roast eligible for at most one cooldown-capped comeback volley."""

    distro: str
    monotonic_ts: float
    channel_id: int
    roast_text: str
    raw_roast_text: str = ""


def _format_relative_age(age_seconds: float) -> str:
    """Compact relative timestamp prefix such as [-12s] or [-2m]."""
    age = max(0, int(age_seconds))
    if age < 60:
        return f"[-{age}s]"
    if age < 3600:
        return f"[-{age // 60}m]"
    return f"[-{age // 3600}h]"


def _redact_pii(text: str) -> str:
    """Redact regex-matched raw PII before storing text in the banter context ring."""
    if not text:
        return ""
    cleaned = strip_invisible(text)
    for name, pattern in PII_PATTERNS.items():
        if name == "ip_address":
            cleaned = pattern.sub(
                lambda m: "[redacted]" if _is_public_ip(m.group(0)) else m.group(0),
                cleaned,
            )
        else:
            cleaned = pattern.sub("[redacted]", cleaned)
    return cleaned


def _is_forwarded_reference(ref) -> bool:
    """True when *ref* is a Discord message forward rather than a direct reply."""
    ref_type = getattr(ref, "type", None)
    forward_enum = getattr(getattr(discord, "MessageReferenceType", None), "forward", None)
    return forward_enum is not None and ref_type == forward_enum


# Shipped roast data (jokes, house jokes). A malformed shipped file is a
# packaging bug and fails the import, which tests/unit/test_cog_loading.py catches.
_SHIPPED = {distro: load_roast_data(distro) for distro in DISTROS}

# Strip URLs (scheme-qualified and bare domain links) and Discord markup
# before trigger matching so links, mentions, channel refs, slash-command
# mentions, timestamps, and custom emoji names never trigger roasts.
# Backticks and code blocks are preserved so CLI commands like `pacman -Syu`
# or `yay -S pkg` still match, even when adjacent to a URL.
_DISCORD_MARKUP_RE = re.compile(
    r"<(?:a?:[A-Za-z0-9_]{1,64}:\d+|@[!&]?\d+|#\d+|t:\d+(?::[tTdDfFR])?|/[\w-]{1,32}(?:\s+[\w-]{1,32}){0,2}:\d+)>"
)
# Shared linear-time URL body that allows single-level balanced parentheses
# (such as Wikipedia links) while stopping before unmatched closing delimiters
# like `)`, `>`, or backticks.
_URL_TAIL = r"(?:[^\s<>`\"'()\[\]]|\([^\s<>`\"'()\[\]]*\))+"
_URL_RE = re.compile(
    r"<https?://[^\s<>`\"']+>|https?://" + _URL_TAIL,
    re.IGNORECASE,
)
# Anchor start with a negative lookbehind (not \b) and bound subdomain depth
# to keep scanning strictly O(N) on long dot-separated strings.
_BARE_DOMAIN_RE = re.compile(
    r"(?<![a-z0-9.-])(?:www\.)?[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
    r"(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?){0,6}"
    r"\.(?:org|com|net|io|dev|edu|gov|ai|tech|wiki|cloud|site|page|blog|news|"
    r"online|club|space|live|store|shop|host|link|click|top|fun|codes|work|"
    r"world|today|zone|one|social|chat|tools|systems|network|info|app|xyz|"
    r"biz|pro|gg|me|cc|tv|to|ly|is|fm|so|vc|lol|wtf|run|co|us|uk|de|fr|ca|"
    r"au|jp|nl|eu|ch|se|no|fi|dk|it|es|pl|br|in|kr|nz|tw)"
    r"(?::\d{1,5})?(?:[/?#](?:[^\s<>`\"'()\[\]]|\([^\s<>`\"'()\[\]]*\))*)?"
    r"(?=$|[\s<>`\"'()\[\],.;:!?])",
    re.IGNORECASE,
)

# Negative lookahead for CPU architecture, anatomy, or construction nouns
# that can follow "arch" (after spaces or delimiters like (, -, =, :, /).
_NON_DISTRO_ARCH_FOLLOW = (
    r"(?!(?:\s*[-=:/(]\s*|\s+)(?:x86(?:[-_](?:32|64))?|x64|amd64|arm(?:64|hf|el|v\d+[a-z]*)?|aarch64|"
    r"riscv(?:32|64)?|mips(?:64)?|ppc(?:64(?:le)?)?|powerpc(?:64(?:le)?)?|sparc(?:64)?|wasm(?:32|64)?|"
    r"i[3-6]86|s390x?|diagrams?|docs?|designs?|reviews?|supports?|insoles?|pads?|braces?|"
    r"trims?|moldings?|frames?|doors?|windows?|pains?|muscles?|tendons?|specific)\b)"
)

# Preceding words that always indicate "arch is ..." refers to architecture,
# anatomy, story arcs, or hardware/software architecture rather than Arch Linux.
_NON_DISTRO_ARCH_IS_PREFIXES = frozenset(
    {
        "stone",
        "brick",
        "wood",
        "wooden",
        "metal",
        "iron",
        "steel",
        "marble",
        "concrete",
        "triumphal",
        "garden",
        "door",
        "doorway",
        "bridge",
        "gateway",
        "golden",
        "foot",
        "feet",
        "high",
        "flat",
        "fallen",
        "story",
        "character",
        "plot",
        "redemption",
        "villain",
        "cpu",
        "target",
        "host",
        "build",
        "system",
        "kernel",
        "hardware",
        "arm",
        "x86",
        "chip",
        "network",
        "cloud",
        "software",
        "app",
        "server",
        "service",
    }
)

# Article/demonstrative prefixes rejected for ambiguous "... than windows"
# comparisons ("the arch is better than windows") while still allowing
# unambiguous distro predicates ("the Arch is a Linux distro").
_ARTICLE_ARCH_IS_PREFIXES = frozenset({"the", "a", "an", "this"})

_ARCH_IS_RE = re.compile(
    r"(?:\b(?P<prefix>[a-z0-9_-]+)\s+)?\barch\s+is\b[^.!?\n,;]{0,40}\b(?:"
    r"(?P<explicit>"
    r"distro|distribution|rolling\s+release|daily\s+driver|bleeding\s+edge|"
    r"package\s+manager|hyprland|neofetch|fastfetch|"
    r"(?:better|worse|faster|lighter|cleaner|simpler|harder|easier)\s+than\s+"
    r"(?:ubuntu|debian|fedora|mint|gentoo|nixos|opensuse|manjaro|macos)|"
    r"(?:great|good|best|worst|favorite|favourite|solid|decent|minimal|lightweight|linux)\s+os"
    r")|"
    r"(?:better|worse|faster|lighter|cleaner|simpler|harder|easier)\s+than\s+windows"
    r")\b"
)

# Case-sensitive short CLI flag check for pacman/yay/paru (runs before
# lowercasing so uppercase operation flags like -S/-R/-Q match while English
# hyphenated interjections like "yay -finally!" or "yay -Yes!" do not).
_PKG_CLI_CASE_SENSITIVE_RE = re.compile(
    r"\b(?:pacman|Pacman|PACMAN|yay|Yay|YAY|paru|Paru|PARU)\s+(?:"
    r"-S[yusiclwgqdkpa]{0,5}\b|"
    r"-R[nsucdp]{0,5}\b|"
    r"-Q[emilodqstku]{0,5}\b|"
    r"-U\b|-F[yxslqo]{0,3}\b|-D\b|-T\b|-G\b|-P[scg]{0,2}\b|-Yc{0,2}\b)"
)

_ARCH_PATTERNS = tuple(
    re.compile(pattern)
    for pattern in (
        # Explicit Arch Linux mentions and tooling
        r"\barch\s+linux\b",
        r"\barchlinux\b",
        r"\barch\s+btw\b",
        r"\bi\s+use\s+arch\b" + _NON_DISTRO_ARCH_FOLLOW,
        r"\busing\s+arch\b" + _NON_DISTRO_ARCH_FOLLOW,
        r"\barch\s+users?\b",
        r"\barch\s+wiki\b",
        r"\barchwiki\b",
        r"\barchinstall\b",
        r"\barch-chroot\b",
        # Install, switch, migrate, and running-on phrases (Linux context)
        r"\binstall(?:ed|ing)?\s+arch\b" + _NON_DISTRO_ARCH_FOLLOW,
        r"\b(?:switch(?:ed|ing)?|migrat(?:e|ed|ing)|mov(?:ed|ing))\s+(?:to|from)\s+arch\b" + _NON_DISTRO_ARCH_FOLLOW,
        r"\b(?:i(?:'m|m|\s+am)(?:\s+(?:now|back|still|currently|running))?|"
        r"we(?:'re|\s+are)|currently|still|back|been|runs?|running|gaming|booting|stuck)\s+on\s+arch\b"
        + _NON_DISTRO_ARCH_FOLLOW,
        # Package managers (pacman, yay, paru): lowercase single-letter/known
        # flag clusters, long flags, or explicit Linux context
        r"\b(?:pacman|yay|paru)\s+(?:"
        r"-(?:s|sa|sy|syu|syyu|syyuu|sua|ss|si|sc|scc|su|sw|r|rs|rns|rnsc|rdd|"
        r"q|qe|qm|qi|ql|qo|qs|qdt|qu|u|fy|c|ps|yc)\b|"
        r"--(?:sync|remove|query|upgrade|noconfirm|needed|sysupgrade|refresh|devel)\b)",
        r"\b(?:sudo|doas)\s+pacman\b",
        r"\bpacman\.(?:conf|d|log)\b",
        r"\bpacman-(?:key|mirrors|contrib|hooks?)\b",
        r"\bpacman\s+(?:packages?|mirrors?|repo(?:s|sitor(?:y|ies))?|hooks?|cache)\b",
        r"\binstall(?:ed|ing)?\s+(?:with|via|using)\s+(?:pacman|yay|paru)\b",
        # AUR: require Arch/Linux context
        r"\b(?:the|from|on|in)\s+aur\b",
        r"\baur\s+(?:helpers?|packages?|pkgs?|repo(?:s|sitor(?:y|ies))?|builds?|maintainers?|comments?)\b",
        r"\bpkgbuild\b",
        r"\bmakepkg\b",
        # Arch derivatives
        r"\bmanjarno\b",
        r"\bmanjaro\b",
        r"\bartix\b",
        r"\bendeavou?r\s*os\b",
        r"\bcachy\s*os\b",
        r"\bblackarch\b",
    )
)

_OMARCHY_PATTERNS = (re.compile(r"(?<![a-z0-9])omarchy(?![a-z0-9])"),)

_NIX_PATTERNS = tuple(
    re.compile(pattern)
    for pattern in (
        r"\bnixos\b",
        r"\bnix\s+flakes?\b",
        r"\bflake\.nix\b",
        r"\bconfiguration\.nix\b",
        r"\bnixpkgs\b",
        r"\bhome-manager\b",
        r"\bnix-shell\b",
        r"\bnix\s+develop\b",
        r"\bnix-env\b",
        r"\bnix-collect-garbage\b",
        r"\bi\s+use\s+nix\b",
        r"\bon\s+nix\b",
    )
)


def _matches_arch_is(cleaned: str) -> bool:
    """Match 'arch is <distro/OS context>' unless preceded by a non-distro modifier."""
    for match in _ARCH_IS_RE.finditer(cleaned):
        prefix = match.group("prefix")
        if prefix in _NON_DISTRO_ARCH_IS_PREFIXES:
            continue
        if prefix in _ARTICLE_ARCH_IS_PREFIXES and match.group("explicit") is None:
            continue
        return True
    return False


def detect_distro(content: str) -> Optional[str]:
    """Detect whether a message mentions Omarchy, Arch Linux, or NixOS.

    Strips URLs (scheme-qualified and bare domains) and Discord markup
    (mentions, channels, timestamps, custom emoji) before pattern matching
    while keeping backticked CLI commands intact. Returns ``'omarchy'``,
    ``'arch'``, ``'nix'``, or ``None``. Omarchy takes priority over Arch,
    and Arch wins ties over NixOS.
    """
    if not content:
        return None

    stripped = _DISCORD_MARKUP_RE.sub(" ", content)
    stripped = _URL_RE.sub(" ", stripped)
    stripped = _BARE_DOMAIN_RE.sub(" ", stripped)
    # Normalize mobile curly apostrophes so contractions like "I'm" / "We're" match.
    stripped = stripped.replace("\u2019", "'")

    cleaned = stripped.lower()

    # Check Omarchy before Arch (and before package-manager CLI flags) so
    # messages like "Omarchy Arch Linux" or "pacman -Syu on Omarchy" get the
    # dedicated Omarchy roasts rather than generic Arch ones.
    if any(pattern.search(cleaned) for pattern in _OMARCHY_PATTERNS):
        return "omarchy"

    # Check case-sensitive pacman/yay/paru operation flags before lowercasing.
    if _PKG_CLI_CASE_SENSITIVE_RE.search(stripped):
        return "arch"

    # Arch wins a tie ("migrating from Arch to NixOS") purely for seniority;
    # one message never earns two roasts.
    if _matches_arch_is(cleaned) or any(pattern.search(cleaned) for pattern in _ARCH_PATTERNS):
        return "arch"
    if any(pattern.search(cleaned) for pattern in _NIX_PATTERNS):
        return "nix"
    return None


class ArchBanter(commands.Cog):
    """Playful banter for Arch Linux mentions."""

    def __init__(self, bot):
        self.bot = bot
        # Optional AI-generated roasts (requires AI_ENABLED + AI_ROASTING_ENABLED
        # too); the static joke list below is always the fallback.
        banter = section_config(bot, "banter")
        self.llm_enabled = banter.arch_llm
        # Track recent responses to avoid spam ((user_id, distro): timestamp)
        # and per-channel distro-roast cooldowns (channel_id: monotonic_ts).
        self.recent_responses: dict[tuple[int, str], float] = {}
        self.cooldown_seconds = banter.arch_cooldown_seconds
        self.channel_cooldown_seconds = banter.arch_channel_cooldown_seconds
        self._channel_roast_cooldowns: dict[int, float] = {}
        self.static_chance = banter.arch_static_chance

        # Track recently used jokes to avoid repetition (keep last 20)
        self.recent_jokes = []
        self.max_recent_jokes = 20

        self.comeback_chance = banter.comeback_chance
        self.comeback_user_cooldown_seconds = banter.comeback_user_cooldown_seconds
        self.comeback_channel_cooldown_seconds = banter.comeback_channel_cooldown_seconds
        self.context_max_age_seconds = BANTER_CONTEXT_MAX_AGE_SECONDS
        self.tracked_roast_ttl_seconds = TRACKED_ROAST_TTL_SECONDS
        self._roaster = None

        # Bounded per-channel room context ring (channel_id -> deque[BanterContextEntry])
        # and recent bot roast IDs eligible for one comeback volley.
        self._context: OrderedDict[int, deque[BanterContextEntry]] = OrderedDict()
        self._tracked_roasts: OrderedDict[int, _TrackedRoast] = OrderedDict()
        self._consumed_roasts: OrderedDict[int, tuple[float, int]] = OrderedDict()
        self._comeback_user_cooldowns: dict[int, float] = {}
        self._comeback_channel_cooldowns: dict[int, float] = {}

        # Roast data: shipped files, each replaced wholesale by a valid
        # override file in ARCH_BANTER_DATA_DIR (invalid ones are logged and
        # ignored). Joke banks and the AI roaster both read from this.
        self._roast_data = {d: load_roast_data(d, banter.roast_data_dir) for d in DISTROS}
        self.ARCH_JOKES = list(self._roast_data["arch"].fallback_jokes)
        self.NIX_JOKES = list(self._roast_data["nix"].fallback_jokes)
        self.OMARCHY_JOKES = list(self._roast_data["omarchy"].fallback_jokes)
        self.ARCH_RARE_FALLBACKS = list(self._roast_data["arch"].rare_fallbacks)
        self.NIX_RARE_FALLBACKS = list(self._roast_data["nix"].rare_fallbacks)
        self.OMARCHY_RARE_FALLBACKS = list(self._roast_data["omarchy"].rare_fallbacks)
        house = self._roast_data["arch"].house_jokes
        if house:
            self.HOUSE_JOKES = list(house.jokes)
            self.HOUSE_JOKE_CHANCE = house.chance
        else:  # an override without a house section turns the gag off
            self.HOUSE_JOKES = []
            self.HOUSE_JOKE_CHANCE = 0.0
        omarchy_house = self._roast_data["omarchy"].house_jokes
        if omarchy_house:
            self.OMARCHY_HOUSE_JOKES = list(omarchy_house.jokes)
            self.OMARCHY_HOUSE_JOKE_CHANCE = omarchy_house.chance
        else:
            self.OMARCHY_HOUSE_JOKES = []
            self.OMARCHY_HOUSE_JOKE_CHANCE = 0.0

        # Persistent statistics file
        self.stats_file = state_path("arch_banter_stats.json")
        self.stats_file.parent.mkdir(parents=True, exist_ok=True)

        # Load or initialize statistics
        self.stats = self._load_stats()

    async def _get_roaster(self, distro: str = "arch"):
        """Lazily build the AI roaster for a distro; None when AI is off."""
        if not self.llm_enabled:
            return None
        if not isinstance(self._roaster, dict):
            self._roaster = {}
        if distro not in self._roaster:
            try:
                from ai.manager import get_ai_manager
                from ai.features.arch_roaster import ArchRoaster, RoastSettings

                manager = await get_ai_manager(section_config(self.bot, "ai"))
                self._roaster[distro] = ArchRoaster(
                    manager,
                    distro=distro,
                    data=self._roast_data[distro],
                    settings=RoastSettings.from_banter(section_config(self.bot, "banter")),
                )
            except Exception as e:
                logger.error(f"Banter AI unavailable, using static jokes: {type(e).__name__}")
                self.llm_enabled = False
                return None
        return self._roaster[distro]

    # The joke banks live in the roast data files (ai/features/roast_data/),
    # loaded through the same loader the AI roaster uses. These class attributes
    # hold the shipped data; __init__ shadows them per instance when the
    # operator points ARCH_BANTER_DATA_DIR at override files.
    # The house joke surfaces on its own rotation (see HOUSE_JOKE_CHANCE), so it
    # lands "once in a while" even with the AI on.
    HOUSE_JOKES = list(_SHIPPED["arch"].house_jokes.jokes)
    HOUSE_JOKE_CHANCE = _SHIPPED["arch"].house_jokes.chance
    OMARCHY_HOUSE_JOKES = list(_SHIPPED["omarchy"].house_jokes.jokes)
    OMARCHY_HOUSE_JOKE_CHANCE = _SHIPPED["omarchy"].house_jokes.chance
    ARCH_RARE_FALLBACKS = list(_SHIPPED["arch"].rare_fallbacks)
    NIX_RARE_FALLBACKS = list(_SHIPPED["nix"].rare_fallbacks)
    OMARCHY_RARE_FALLBACKS = list(_SHIPPED["omarchy"].rare_fallbacks)
    RARE_FALLBACK_CHANCE = 0.05
    ARCH_JOKES = list(_SHIPPED["arch"].fallback_jokes)
    NIX_JOKES = list(_SHIPPED["nix"].fallback_jokes)
    OMARCHY_JOKES = list(_SHIPPED["omarchy"].fallback_jokes)

    def _load_stats(self) -> dict:
        """Load statistics from JSON file."""
        loaded = load_json_state(self.stats_file, default=None)
        if loaded is not None:
            return loaded

        # Default structure
        return {
            "total_roasts": 0,
            "users": {},  # user_id: {'username': str, 'roast_count': int, 'last_roast': str}
            "first_roast": None,
            "last_roast": None,
        }

    def _save_stats(self):
        """Save statistics to JSON file."""
        save_json_state(self.stats_file, self.stats)

    def _record_roast(self, user_id: int, username: str):
        """Record a roast in statistics."""
        user_id_str = str(user_id)
        timestamp = datetime.now().isoformat()

        # Update total count
        self.stats["total_roasts"] += 1

        # Update user statistics
        if user_id_str not in self.stats["users"]:
            self.stats["users"][user_id_str] = {"username": username, "roast_count": 0, "first_roast": timestamp}

        self.stats["users"][user_id_str]["roast_count"] += 1
        self.stats["users"][user_id_str]["last_roast"] = timestamp
        self.stats["users"][user_id_str]["username"] = username  # Update in case of username change

        # Update first/last roast timestamps
        if not self.stats["first_roast"]:
            self.stats["first_roast"] = timestamp
        self.stats["last_roast"] = timestamp

        # Save to disk
        self._save_stats()

    def _context_for(self, channel_id: int) -> deque[BanterContextEntry]:
        """Return the bounded context deque for *channel_id*, evicting LRU channels."""
        ring = self._context.get(channel_id)
        if ring is not None:
            self._context.move_to_end(channel_id)
            return ring
        while len(self._context) >= BANTER_CONTEXT_MAX_CHANNELS:
            self._context.popitem(last=False)
        ring = deque(maxlen=BANTER_CONTEXT_RING_SIZE)
        self._context[channel_id] = ring
        return ring

    def _resolve_mentions(self, message, raw_content: str) -> str:
        """Resolve Discord mentions to sanitized display labels (never raw <@id>)."""
        text = raw_content or ""
        if not text:
            return ""

        def _safe_label(raw_name, fallback: str, prefix: str) -> str:
            if not isinstance(raw_name, str) or not raw_name.strip():
                return fallback
            if has_context_injection(raw_name):
                return fallback
            safe = sanitize_inline(raw_name, 64, strip_double_quotes=True)
            return f"{prefix}{safe}" if safe else fallback

        mentions = getattr(message, "mentions", None)
        if isinstance(mentions, (list, tuple)):
            for user in mentions:
                uid = getattr(user, "id", None)
                name = getattr(user, "display_name", None) or getattr(user, "name", "")
                if uid is not None:
                    rep = _safe_label(name, "[user]", "@")
                    text = re.sub(rf"<@!?{re.escape(str(uid))}>", lambda _m, r=rep: r, text)

        if _USER_MENTION_RE.search(text):
            guild = getattr(message, "guild", None)
            get_member = getattr(guild, "get_member", None)
            if callable(get_member):

                def _lookup_member(match):
                    raw_id = match.group(0).lstrip("<@!").rstrip(">")
                    try:
                        member = get_member(int(raw_id))
                    except (ValueError, TypeError):
                        return "[user]"
                    if member is None:
                        return "[user]"
                    name = getattr(member, "display_name", None) or getattr(member, "name", "")
                    return _safe_label(name, "[user]", "@")

                text = _USER_MENTION_RE.sub(_lookup_member, text)

        role_mentions = getattr(message, "role_mentions", None)
        if isinstance(role_mentions, (list, tuple)):
            for role in role_mentions:
                rid = getattr(role, "id", None)
                rname = getattr(role, "name", None)
                if rid is not None:
                    rep = _safe_label(rname, "[role]", "@")
                    text = re.sub(rf"<@&{re.escape(str(rid))}>", lambda _m, r=rep: r, text)

        channel_mentions = getattr(message, "channel_mentions", None)
        if isinstance(channel_mentions, (list, tuple)):
            for chan in channel_mentions:
                cid = getattr(chan, "id", None)
                cname = getattr(chan, "name", None)
                if cid is not None:
                    rep = _safe_label(cname, "[channel]", "#")
                    text = re.sub(rf"<#{re.escape(str(cid))}>", lambda _m, r=rep: r, text)

        # Normalize custom emoji syntax and replace any leftover unresolved IDs.
        text = _CUSTOM_EMOJI_RE.sub(r":\1:", text)
        text = _USER_MENTION_RE.sub("[user]", text)
        text = _ROLE_MENTION_RE.sub("[role]", text)
        text = _CHANNEL_MENTION_RE.sub("[channel]", text)
        return text

    def _append_context_entry(self, channel_id: int, entry: BanterContextEntry) -> None:
        ring = self._context_for(channel_id)
        if entry.message_id is not None and any(e.message_id == entry.message_id for e in ring):
            return
        ring.append(entry)

    def _record_context_message(self, message, *, now: Optional[float] = None) -> None:
        """Record a non-empty guild message into the channel context ring."""
        raw_content = getattr(message, "content", None) or ""
        if not raw_content.strip():
            return
        channel_id = getattr(getattr(message, "channel", None), "id", None)
        if channel_id is None:
            return
        author = getattr(message, "author", None)
        raw_name = getattr(author, "display_name", None) or getattr(author, "name", None) or "unknown"
        if has_context_injection(raw_content) or has_context_injection(raw_name):
            return

        resolved = self._resolve_mentions(message, raw_content)
        redacted = _redact_pii(resolved)
        safe_text = sanitize_inline(redacted, BANTER_CONTEXT_MAX_TEXT_CHARS, strip_double_quotes=True)
        if not safe_text:
            return
        if find_blocked_terms(safe_text, extra_terms=()):
            return

        safe_name = sanitize_inline(_redact_pii(raw_name), 64, strip_double_quotes=True) or "unknown"
        if find_blocked_terms(safe_name, extra_terms=()):
            safe_name = "user"
        role_tag = "[bot]" if getattr(author, "bot", False) else ""
        msg_id = getattr(message, "id", None)
        ts = time.monotonic() if now is None else now
        self._append_context_entry(
            channel_id,
            BanterContextEntry(
                monotonic_ts=ts,
                display_name=safe_name,
                role_tag=role_tag,
                text=safe_text,
                message_id=msg_id if isinstance(msg_id, int) else None,
            ),
        )

    def _record_bot_sent_context(self, channel_id: int, sent_msg, text: str, now: float) -> None:
        """Record the bot's own roast or comeback into the room ring immediately."""
        if not text:
            return
        redacted = _redact_pii(text)
        safe_text = sanitize_inline(redacted, BANTER_CONTEXT_MAX_TEXT_CHARS, strip_double_quotes=True)
        if not safe_text:
            return
        bot_user = getattr(self.bot, "user", None)
        raw_name = getattr(bot_user, "display_name", None) or getattr(bot_user, "name", None) or "Penguin Overlord"
        safe_name = sanitize_inline(_redact_pii(raw_name), 64, strip_double_quotes=True) or "Penguin Overlord"
        if find_blocked_terms(safe_name, extra_terms=()):
            safe_name = "Penguin Overlord"
        sent_id = getattr(sent_msg, "id", None)
        self._append_context_entry(
            channel_id,
            BanterContextEntry(
                monotonic_ts=now,
                display_name=safe_name,
                role_tag="[bot]",
                text=safe_text,
                message_id=sent_id if isinstance(sent_id, int) else None,
            ),
        )

    def _fresh_context_lines(
        self,
        channel_id: int,
        now: float,
        *,
        exclude_message_id: Optional[int] = None,
    ) -> list[str]:
        """Return up to BANTER_CONTEXT_PROMPT_LINES recent lines with relative ages."""
        ring = self._context.get(channel_id)
        if not ring:
            return []
        fresh = [
            entry
            for entry in ring
            if (now - entry.monotonic_ts) <= self.context_max_age_seconds
            and (exclude_message_id is None or entry.message_id != exclude_message_id)
        ]
        lines = []
        for entry in fresh[-BANTER_CONTEXT_PROMPT_LINES:]:
            age_tag = _format_relative_age(now - entry.monotonic_ts)
            tag_part = f" {entry.role_tag}" if entry.role_tag else ""
            lines.append(f"{age_tag} {entry.display_name}{tag_part}: {entry.text}")
        return lines

    def _prune_tracked_roasts(self, now: float) -> None:
        expired = [
            msg_id
            for msg_id, tracked in self._tracked_roasts.items()
            if (now - tracked.monotonic_ts) > self.tracked_roast_ttl_seconds
        ]
        for msg_id in expired:
            self._tracked_roasts.pop(msg_id, None)
        while len(self._tracked_roasts) > TRACKED_ROAST_MAX:
            self._tracked_roasts.popitem(last=False)

        expired_consumed = [
            msg_id
            for msg_id, (ts, _cid) in self._consumed_roasts.items()
            if (now - ts) > self.tracked_roast_ttl_seconds
        ]
        for msg_id in expired_consumed:
            self._consumed_roasts.pop(msg_id, None)
        while len(self._consumed_roasts) > TRACKED_ROAST_MAX:
            self._consumed_roasts.popitem(last=False)

    def _mark_roast_consumed(self, msg_id: Optional[int], channel_id: int, now: float) -> None:
        if not isinstance(msg_id, int):
            return
        self._consumed_roasts[msg_id] = (now, channel_id)
        self._consumed_roasts.move_to_end(msg_id)
        while len(self._consumed_roasts) > TRACKED_ROAST_MAX:
            self._consumed_roasts.popitem(last=False)

    def _track_roast_message(self, sent_msg, distro: str, channel_id: int, roast_text: str, now: float) -> None:
        """Remember a sent roast message ID so a direct reply can trigger one comeback."""
        self._prune_tracked_roasts(now)
        sent_id = getattr(sent_msg, "id", None)
        if not isinstance(sent_id, int):
            return
        safe_roast = sanitize_inline(roast_text, 250, strip_double_quotes=True)
        self._tracked_roasts[sent_id] = _TrackedRoast(
            distro=distro,
            monotonic_ts=now,
            channel_id=channel_id,
            roast_text=safe_roast,
            raw_roast_text=roast_text,
        )
        self._tracked_roasts.move_to_end(sent_id)
        while len(self._tracked_roasts) > TRACKED_ROAST_MAX:
            self._tracked_roasts.popitem(last=False)

    @staticmethod
    def _prune_cooldowns(mapping: dict[Any, float], now: float, window: float) -> None:
        expired = [key for key, ts in mapping.items() if (now - ts) >= window]
        for key in expired:
            mapping.pop(key, None)
        if len(mapping) > _COOLDOWN_DICT_MAX:
            overflow = len(mapping) - _COOLDOWN_DICT_MAX
            for key, _ts in sorted(mapping.items(), key=lambda item: item[1])[:overflow]:
                mapping.pop(key, None)

    def _pick_static_joke(
        self,
        distro: str,
        *,
        extra_terms: tuple,
        exclude: Optional[set[str]] = None,
    ) -> Optional[str]:
        """Pick an unused, deny-list-clean static joke for *distro*."""
        joke_banks = {
            "arch": self.ARCH_JOKES,
            "nix": self.NIX_JOKES,
            "omarchy": self.OMARCHY_JOKES,
        }
        jokes = joke_banks[distro]
        excluded = exclude or set()
        available_jokes = [j for j in jokes if j not in self.recent_jokes and j not in excluded]
        if len(available_jokes) < 10:
            self.recent_jokes = []
            available_jokes = [j for j in jokes if j not in excluded]
        if not available_jokes:
            return None

        random.shuffle(available_jokes)
        chosen = None
        for candidate in available_jokes[:16]:
            if not find_blocked_terms(candidate, extra_terms=extra_terms):
                chosen = candidate
                break
        if not chosen:
            return None

        self.recent_jokes.append(chosen)
        if len(self.recent_jokes) > self.max_recent_jokes:
            self.recent_jokes.pop(0)
        return chosen

    async def _maybe_handle_comeback(
        self,
        message: discord.Message,
        now_mono: float,
        context_lines: list[str],
    ) -> bool:
        """Handle a human direct reply to one of our tracked roast messages.

        Returns True when the message is handled (comeback sent or fail-closed
        on operator blocklist error) so on_message does not double-reply.
        """
        ref = getattr(message, "reference", None)
        if ref is None or _is_forwarded_reference(ref):
            return False

        ref_msg_id = getattr(ref, "message_id", None)
        if not isinstance(ref_msg_id, int):
            return False

        channel_id = message.channel.id
        ref_chan_id = getattr(ref, "channel_id", None)
        if ref_chan_id is not None and ref_chan_id != channel_id:
            return False

        self._prune_tracked_roasts(now_mono)
        consumed = self._consumed_roasts.get(ref_msg_id)
        if consumed is not None and consumed[1] == channel_id:
            # Already received its single volley (or is itself a comeback);
            # consume the reply without falling through to detect_distro().
            return True

        tracked = self._tracked_roasts.get(ref_msg_id)
        if tracked is None or tracked.channel_id != channel_id:
            return False

        if not (message.content and message.content.strip()):
            return True

        # Fail closed before any cooldown update, LLM call, or fallback if the
        # operator blocklist is configured but unreadable.
        try:
            extra_terms = _load_operator_blocklist()
        except OperatorListError as err:
            logger.error(f"Operator blocklist error in banter cog: {err}")
            return True

        user_id = message.author.id
        last_user = self._comeback_user_cooldowns.get(user_id)
        if last_user is not None and (now_mono - last_user) < self.comeback_user_cooldown_seconds:
            return True
        last_chan = self._comeback_channel_cooldowns.get(channel_id)
        if last_chan is not None and (now_mono - last_chan) < self.comeback_channel_cooldown_seconds:
            return True

        if self.comeback_chance <= 0.0 or random.random() >= self.comeback_chance:
            return True

        # Consume the tracked roast atomically BEFORE any await so concurrent
        # replies during LLM latency can never trigger a second volley, and
        # never track the comeback message ID itself (zero loops).
        self._tracked_roasts.pop(ref_msg_id, None)
        self._mark_roast_consumed(ref_msg_id, channel_id, now_mono)
        prev_cb_user_ts = self._comeback_user_cooldowns.get(user_id)
        prev_cb_chan_ts = self._comeback_channel_cooldowns.get(channel_id)
        self._comeback_user_cooldowns[user_id] = now_mono
        self._comeback_channel_cooldowns[channel_id] = now_mono
        if len(self._comeback_user_cooldowns) > _COOLDOWN_DICT_MAX:
            self._prune_cooldowns(self._comeback_user_cooldowns, now_mono, self.comeback_user_cooldown_seconds)
        if len(self._comeback_channel_cooldowns) > _COOLDOWN_DICT_MAX:
            self._prune_cooldowns(self._comeback_channel_cooldowns, now_mono, self.comeback_channel_cooldown_seconds)

        distro = tracked.distro
        comeback = None
        used_ai = False
        roaster = await self._get_roaster(distro)
        if roaster:
            try:
                candidate = await roaster.comeback(
                    message.content,
                    message.author.display_name,
                    tracked.roast_text,
                    context=f"#{message.channel.name}",
                    context_messages=context_lines,
                )
                if candidate and not find_blocked_terms(candidate, extra_terms=extra_terms):
                    comeback = candidate
                    used_ai = True
            except Exception as e:
                logger.error(f"AI comeback failed, falling back to static joke: {type(e).__name__}")
                comeback = None

        if not comeback:
            excluded_roasts = {tracked.roast_text}
            if tracked.raw_roast_text:
                excluded_roasts.add(tracked.raw_roast_text)
            comeback = self._pick_static_joke(
                distro,
                extra_terms=extra_terms,
                exclude=excluded_roasts,
            )
            if not comeback:
                logger.warning(f"All static {distro} fallback jokes blocked by deny-list; skipping comeback")
                return True

        if is_roast_exempt(message.guild.id, user_id):
            if self._comeback_user_cooldowns.get(user_id) == now_mono:
                if prev_cb_user_ts is None:
                    self._comeback_user_cooldowns.pop(user_id, None)
                else:
                    self._comeback_user_cooldowns[user_id] = prev_cb_user_ts
            if self._comeback_channel_cooldowns.get(channel_id) == now_mono:
                if prev_cb_chan_ts is None:
                    self._comeback_channel_cooldowns.pop(channel_id, None)
                else:
                    self._comeback_channel_cooldowns[channel_id] = prev_cb_chan_ts
            return True

        self._record_roast(user_id, message.author.name)

        response = format_roast_message(f"{message.author.mention} {comeback}")
        allowed_mentions = discord.AllowedMentions(everyone=False, roles=False, users=[message.author])
        try:
            sent_msg = await message.channel.send(response, allowed_mentions=allowed_mentions)
            sent_mono = time.monotonic()
            self._mark_roast_consumed(getattr(sent_msg, "id", None), channel_id, sent_mono)
            self._record_bot_sent_context(channel_id, sent_msg, comeback, sent_mono)
            mode = "AI comeback" if used_ai else "classic comeback"
            logger.info(f"Responded with {distro} comeback to {message.author.name} in {message.guild.name} [{mode}]")
        except discord.Forbidden:
            logger.warning(f"Missing permissions to send Arch banter comeback in {message.channel.name}")
        except Exception as e:
            logger.error(f"Error sending Arch banter comeback: {e}")
        return True

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        """Listen for distro mentions and direct replies to tracked roasts."""

        # Ignore DMs
        if not message.guild:
            return

        now_mono = time.monotonic()

        # Record bot messages into the room context ring (tagged [bot]) but
        # never trigger roasts or comebacks on bots.
        if message.author.bot:
            self._record_context_message(message, now=now_mono)
            return

        # Skip opted-out members before comebacks, distro detection, or
        # context capture so they are never roasted and never burn cooldowns.
        if is_roast_exempt(message.guild.id, message.author.id):
            return

        # Snapshot fresh channel context BEFORE appending this message so the
        # triggering message never appears in its own BACKGROUND block.
        msg_id = getattr(message, "id", None)
        context_lines = self._fresh_context_lines(
            message.channel.id,
            now_mono,
            exclude_message_id=msg_id if isinstance(msg_id, int) else None,
        )
        self._record_context_message(message, now=now_mono)

        if await self._maybe_handle_comeback(message, now_mono, context_lines):
            return

        distro = detect_distro(message.content)
        if distro is None:
            return

        # Check channel-wide cooldown across Arch, NixOS, and Omarchy roasts
        # combined regardless of poster. Direct reply-to-bot comebacks run
        # above and stay outside this window.
        channel_id = message.channel.id
        if self.channel_cooldown_seconds > 0:
            last_chan = self._channel_roast_cooldowns.get(channel_id)
            if last_chan is not None and (now_mono - last_chan) < self.channel_cooldown_seconds:
                return

        # Check per-(user_id, distro) cooldown so triggering one distro does
        # not mute another while still preventing spam on the same topic.
        current_time = time.time()
        user_id = message.author.id
        cooldown_key = (user_id, distro)

        if self.cooldown_seconds > 0 and cooldown_key in self.recent_responses:
            last_response_time = self.recent_responses[cooldown_key]
            if current_time - last_response_time < self.cooldown_seconds:
                # Still in cooldown, don't respond
                return

        # Fail closed before any cooldown update, rare/house/LLM/static roast
        # path if the operator blocklist is configured but unreadable.
        try:
            extra_terms = _load_operator_blocklist()
        except OperatorListError as err:
            logger.error(f"Operator blocklist error in banter cog: {err}")
            return

        # Update both cooldown trackers atomically BEFORE any await so
        # concurrent distro mentions in the same channel cannot slip past.
        prev_chan_ts = self._channel_roast_cooldowns.get(channel_id)
        prev_user_ts = self.recent_responses.get(cooldown_key)
        if self.channel_cooldown_seconds > 0:
            self._channel_roast_cooldowns[channel_id] = now_mono
            if len(self._channel_roast_cooldowns) > _COOLDOWN_DICT_MAX:
                self._prune_cooldowns(self._channel_roast_cooldowns, now_mono, self.channel_cooldown_seconds)
        if self.cooldown_seconds > 0:
            self.recent_responses[cooldown_key] = current_time
            if len(self.recent_responses) > _COOLDOWN_DICT_MAX:
                self._prune_cooldowns(self.recent_responses, current_time, self.cooldown_seconds)

        # The house joke surfaces on its own rotation - "once in a while",
        # even when the AI path is on and would otherwise always answer.
        joke = None
        used_ai = False

        # Rare spawns fire verbatim on a low chance (without LLM truncation).
        rare_banks = {
            "arch": self.ARCH_RARE_FALLBACKS,
            "nix": self.NIX_RARE_FALLBACKS,
            "omarchy": self.OMARCHY_RARE_FALLBACKS,
        }
        rare_fallbacks = rare_banks[distro]
        if rare_fallbacks and random.random() < self.RARE_FALLBACK_CHANCE:
            candidates = list(rare_fallbacks)
            random.shuffle(candidates)
            for candidate in candidates:
                if not find_blocked_terms(candidate, extra_terms=extra_terms):
                    joke = candidate
                    break

        if not joke:
            if distro == "arch":
                house_jokes = self.HOUSE_JOKES
                house_chance = self.HOUSE_JOKE_CHANCE
            elif distro == "omarchy":
                house_jokes = self.OMARCHY_HOUSE_JOKES
                house_chance = self.OMARCHY_HOUSE_JOKE_CHANCE
            else:
                house_jokes = []
                house_chance = 0.0

            if house_jokes and random.random() < house_chance:
                candidates = list(house_jokes)
                random.shuffle(candidates)
                for candidate in candidates:
                    if not find_blocked_terms(candidate, extra_terms=extra_terms):
                        joke = candidate
                        break

        # Try an AI-generated roast (opt-in), mixing in curated static roasts at
        # self.static_chance so hand-picked lines surface alongside live LLM burns.
        use_static = not joke and self.llm_enabled and self.static_chance > 0.0 and random.random() < self.static_chance
        roaster = None if (joke or use_static) else await self._get_roaster(distro)
        if roaster:
            try:
                candidate = await roaster.roast(
                    message.content,
                    message.author.display_name,
                    context=f"#{message.channel.name}",
                    context_messages=context_lines,
                )
                if candidate and not find_blocked_terms(candidate, extra_terms=extra_terms):
                    joke = candidate
                    used_ai = True
            except Exception as e:
                logger.error(f"AI roast failed, falling back to static joke: {type(e).__name__}")
                joke = None

        if not joke:
            joke = self._pick_static_joke(distro, extra_terms=extra_terms)
            if not joke:
                logger.warning(f"All static {distro} fallback jokes blocked by deny-list; skipping reply")
                return

        # Re-check opt-out after any awaited LLM call so a mid-flight opt-out
        # suppresses the roast and rolls back the reserved cooldown slots.
        if is_roast_exempt(message.guild.id, user_id):
            if self.channel_cooldown_seconds > 0 and self._channel_roast_cooldowns.get(channel_id) == now_mono:
                if prev_chan_ts is None:
                    self._channel_roast_cooldowns.pop(channel_id, None)
                else:
                    self._channel_roast_cooldowns[channel_id] = prev_chan_ts
            if self.cooldown_seconds > 0 and self.recent_responses.get(cooldown_key) == current_time:
                if prev_user_ts is None:
                    self.recent_responses.pop(cooldown_key, None)
                else:
                    self.recent_responses[cooldown_key] = prev_user_ts
            return

        # Record the roast
        self._record_roast(user_id, message.author.name)

        # Create response with user mention and restrict pings to only the
        # triggering author so optional AI output can never ping @everyone or roles.
        response = format_roast_message(f"{message.author.mention} {joke}")
        allowed_mentions = discord.AllowedMentions(everyone=False, roles=False, users=[message.author])

        try:
            sent_msg = await message.channel.send(response, allowed_mentions=allowed_mentions)
            sent_mono = time.monotonic()
            self._track_roast_message(sent_msg, distro, message.channel.id, joke, sent_mono)
            self._record_bot_sent_context(message.channel.id, sent_msg, joke, sent_mono)
            mode = "AI" if used_ai else "classic"
            logger.info(
                f"Responded to {distro} mention by {message.author.name} in {message.guild.name} [{mode}] (Total roasts: {self.stats['total_roasts']})"
            )
        except discord.Forbidden:
            logger.warning(f"Missing permissions to send Arch banter in {message.channel.name}")
        except Exception as e:
            logger.error(f"Error sending Arch banter: {e}")

    def _total_jokes_available(self) -> int:
        """Count unique static jokes across all advertised distro banks."""
        return len(
            {
                *self.ARCH_JOKES,
                *self.HOUSE_JOKES,
                *self.ARCH_RARE_FALLBACKS,
                *self.NIX_JOKES,
                *self.NIX_RARE_FALLBACKS,
                *self.OMARCHY_JOKES,
                *self.OMARCHY_HOUSE_JOKES,
                *self.OMARCHY_RARE_FALLBACKS,
            }
        )

    @staticmethod
    def _format_cooldown(seconds: int, scope: str) -> str:
        if seconds % 60 == 0:
            mins = seconds // 60
            return f"{mins} minute{'s' if mins != 1 else ''} {scope}"
        return f"{seconds} second{'s' if seconds != 1 else ''} {scope}"

    @commands.hybrid_command(name="arch_banter_stats", description="Show Arch banter statistics")
    async def arch_banter_stats(self, ctx: commands.Context):
        """Show statistics about the Arch banter feature."""
        embed = discord.Embed(
            title="📊 Arch Banter Statistics",
            description="Keeping Arch users humble since 2025",
            color=0x1793D1,  # Arch Linux blue
        )

        embed.add_field(
            name="🎲 Total Jokes Available",
            value=f"{self._total_jokes_available()} unique roasts",
            inline=True,
        )

        if self.channel_cooldown_seconds <= 0 and self.cooldown_seconds <= 0:
            cooldown_value = "None"
        else:
            parts = []
            if self.channel_cooldown_seconds > 0:
                parts.append(self._format_cooldown(self.channel_cooldown_seconds, "per channel (all distros)"))
            if self.cooldown_seconds > 0:
                parts.append(self._format_cooldown(self.cooldown_seconds, "per user per distro"))
            cooldown_value = "\n".join(parts)
        embed.add_field(name="⏱️ Cooldown", value=cooldown_value, inline=True)

        embed.add_field(name="🔥 Total Roasts Delivered", value=f"{self.stats['total_roasts']} times", inline=True)

        embed.add_field(name="🎯 Triggers", value="Arch Linux, NixOS, and Omarchy mentions, BTW", inline=False)

        # Show first and last roast if available
        if self.stats["first_roast"]:
            first_date = datetime.fromisoformat(self.stats["first_roast"]).strftime("%Y-%m-%d")
            embed.add_field(name="📅 First Roast", value=first_date, inline=True)

        if self.stats["last_roast"]:
            last_date = datetime.fromisoformat(self.stats["last_roast"]).strftime("%Y-%m-%d %H:%M")
            embed.add_field(name="⏰ Last Roast", value=last_date, inline=True)

        embed.add_field(
            name="💡 Pro Tip",
            value="The bot is just joking! Arch is a great distro (but you still need to touch grass 🌱)",
            inline=False,
        )

        embed.set_footer(text="BTW, I use Python • Use !arch_leaderboard for the hall of shame")

        await ctx.send(embed=embed)

    @commands.hybrid_command(name="arch_leaderboard", description="Show the Arch user hall of shame")
    async def arch_leaderboard(self, ctx: commands.Context):
        """Display the leaderboard of most-roasted Arch users."""
        embed = discord.Embed(
            title="🏆 Arch User Hall of Shame",
            description="The most devoted Arch evangelists",
            color=0x1793D1,  # Arch Linux blue
        )

        if not self.stats["users"]:
            embed.description = "No Arch users have been roasted yet... surprising! 🤔"
            await ctx.send(embed=embed)
            return

        # Sort users by roast count
        sorted_users = sorted(self.stats["users"].items(), key=lambda x: x[1]["roast_count"], reverse=True)

        # Show top 10
        leaderboard_text = []
        medals = ["🥇", "🥈", "🥉"]

        for i, (user_id, data) in enumerate(sorted_users[:10], 1):
            medal = medals[i - 1] if i <= 3 else f"**{i}.**"
            username = data["username"]
            count = data["roast_count"]

            # Try to mention the user if they're in the server
            try:
                user = await self.bot.fetch_user(int(user_id))
                user_display = user.mention if user else username
            except:
                user_display = username

            leaderboard_text.append(f"{medal} {user_display} - **{count}** roast{'s' if count != 1 else ''}")

        embed.add_field(name="📊 Top Arch Users", value="\n".join(leaderboard_text), inline=False)

        embed.add_field(
            name="📈 Total Statistics",
            value=(
                f"**Total Roasts:** {self.stats['total_roasts']}\n"
                f"**Unique Victims:** {len(self.stats['users'])}\n"
                f"**Jokes Used:** {self._total_jokes_available()} available"
            ),
            inline=False,
        )

        embed.set_footer(text="BTW, they all use Arch • Wear your roasts with pride! 🌱")

        await ctx.send(embed=embed)

    @app_commands.command(
        name="roast_exemption",
        description="Opt out of (or back into) Penguin Overlord roasts",
    )
    @app_commands.guild_only()
    @app_commands.describe(
        action="What to do (defaults to toggling your current setting)",
        member="Moderator only: manage another server member's roast exemption",
    )
    @app_commands.choices(
        action=[
            app_commands.Choice(name="Toggle", value="toggle"),
            app_commands.Choice(name="Opt out (block roasts)", value="opt_out"),
            app_commands.Choice(name="Opt in (allow roasts)", value="opt_in"),
            app_commands.Choice(name="Status", value="status"),
        ]
    )
    async def roast_exemption(
        self,
        interaction: discord.Interaction,
        action: Optional[app_commands.Choice[str]] = None,
        member: Optional[discord.Member] = None,
    ):
        """Self-service per-server opt-out for all roasters."""
        no_mentions = discord.AllowedMentions.none()
        guild = getattr(interaction, "guild", None)
        if guild is None:
            await interaction.response.send_message(
                "This command can only be used inside a server.",
                ephemeral=True,
                allowed_mentions=no_mentions,
            )
            return

        if action is None:
            action_val = "toggle"
        elif isinstance(action, str):
            action_val = action
        else:
            action_val = getattr(action, "value", "")
        if action_val not in {"toggle", "opt_out", "opt_in", "status"}:
            await interaction.response.send_message(
                "Unknown action. Choose toggle, opt_out, opt_in, or status.",
                ephemeral=True,
                allowed_mentions=no_mentions,
            )
            return

        caller = interaction.user
        managing_other = member is not None and member.id != caller.id
        if managing_other:
            perms = getattr(caller, "guild_permissions", None)
            is_mod = bool(
                perms
                and (
                    getattr(perms, "moderate_members", False)
                    or getattr(perms, "manage_guild", False)
                    or getattr(perms, "administrator", False)
                )
            )
            if not is_mod:
                await interaction.response.send_message(
                    "Only moderators (Moderate Members, Manage Server, or Administrator) "
                    "can manage roast exemptions for another member.",
                    ephemeral=True,
                    allowed_mentions=no_mentions,
                )
                return
            member_guild = getattr(member, "guild", None)
            if getattr(member_guild, "id", None) != guild.id:
                await interaction.response.send_message(
                    "That member does not belong to this server.",
                    ephemeral=True,
                    allowed_mentions=no_mentions,
                )
                return

        target = member if member is not None else caller
        if getattr(target, "bot", False):
            await interaction.response.send_message(
                "Bot accounts are already ignored by all roasters and cannot be toggled.",
                ephemeral=True,
                allowed_mentions=no_mentions,
            )
            return

        coverage = "Arch, NixOS, and Omarchy roasts, direct reply comebacks, and Skid Detector"
        subject = f"{target.mention} is" if managing_other else "You are"

        if action_val == "status":
            exempt, healthy = get_roast_optout_status(guild.id, target.id)
            if not healthy:
                msg = (
                    "The roast opt-out registry is currently unavailable, so roasts are paused "
                    "(fail-closed) until a moderator restores it."
                )
            elif exempt:
                hint = (
                    "Run `/roast_exemption action:Opt in` with that member to re-enable them."
                    if managing_other
                    else "Run `/roast_exemption action:Opt in` to re-enable them."
                )
                msg = f"{subject} currently opted out of roasts in this server ({coverage}). {hint}"
            else:
                hint = (
                    "Run `/roast_exemption action:Opt out` with that member to disable them."
                    if managing_other
                    else "Run `/roast_exemption action:Opt out` to disable them."
                )
                msg = f"{subject} currently opted in to roasts in this server ({coverage}). {hint}"
            await interaction.response.send_message(msg, ephemeral=True, allowed_mentions=no_mentions)
            return

        if action_val == "opt_out":
            saved = set_roast_exempt(guild.id, target.id, True)
            new_state = True
        elif action_val == "opt_in":
            saved = set_roast_exempt(guild.id, target.id, False)
            new_state = False
        else:
            new_state, saved = toggle_roast_exempt(guild.id, target.id)

        if not saved:
            await interaction.response.send_message(
                "Could not save roast exemption right now. Please try again later or let a moderator know.",
                ephemeral=True,
                allowed_mentions=no_mentions,
            )
            return

        if new_state:
            hint = (
                "Run `/roast_exemption action:Opt in` with that member to opt them back in."
                if managing_other
                else "Run `/roast_exemption` anytime to opt back in."
            )
            msg = f"{subject} now opted out of roasts in this server ({coverage}). {hint}"
        else:
            msg = f"{subject} now opted back in to roasts in this server ({coverage})."

        await interaction.response.send_message(msg, ephemeral=True, allowed_mentions=no_mentions)


async def setup(bot):
    """Load the ArchBanter cog."""
    await bot.add_cog(ArchBanter(bot))
    logger.info("ArchBanter cog loaded")
