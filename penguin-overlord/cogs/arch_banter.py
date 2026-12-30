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
from datetime import datetime
from typing import Optional

import discord
from discord.ext import commands

from ai.features.roast_loader import DISTROS, load_roast_data
from ai.guardrails import OperatorListError, _load_operator_blocklist, find_blocked_terms
from utils.config import section_config
from utils.state import load_json_state, save_json_state, state_path

logger = logging.getLogger(__name__)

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
        # Track recent responses to avoid spam (user_id: timestamp)
        self.recent_responses = {}
        self.cooldown_seconds = 300  # 5 minutes between jokes per user

        # Track recently used jokes to avoid repetition (keep last 20)
        self.recent_jokes = []
        self.max_recent_jokes = 20

        # Optional AI-generated roasts (requires AI_ENABLED + AI_ROASTING_ENABLED
        # too); the static joke list below is always the fallback.
        banter = section_config(bot, "banter")
        self.llm_enabled = banter.arch_llm
        self._roaster = None

        # Roast data: shipped files, each replaced wholesale by a valid
        # override file in ARCH_BANTER_DATA_DIR (invalid ones are logged and
        # ignored). Joke banks and the AI roaster both read from this.
        self._roast_data = {d: load_roast_data(d, banter.roast_data_dir) for d in DISTROS}
        self.ARCH_JOKES = list(self._roast_data["arch"].fallback_jokes)
        self.NIX_JOKES = list(self._roast_data["nix"].fallback_jokes)
        self.OMARCHY_JOKES = list(self._roast_data["omarchy"].fallback_jokes)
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

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        """Listen for Arch Linux mentions and respond with banter."""

        # Ignore bot messages
        if message.author.bot:
            return

        # Ignore DMs
        if not message.guild:
            return

        distro = detect_distro(message.content)
        if distro is None:
            return

        # Check cooldown for this user
        import time

        current_time = time.time()
        user_id = message.author.id

        if user_id in self.recent_responses:
            last_response_time = self.recent_responses[user_id]
            if current_time - last_response_time < self.cooldown_seconds:
                # Still in cooldown, don't respond
                return

        # Update cooldown tracker
        self.recent_responses[user_id] = current_time

        # The house joke surfaces on its own rotation - "once in a while",
        # even when the AI path is on and would otherwise always answer.
        joke = None
        used_ai = False
        unloaded = object()
        extra_terms = unloaded

        def _get_extra_terms():
            nonlocal extra_terms
            if extra_terms is unloaded:
                try:
                    extra_terms = _load_operator_blocklist()
                except OperatorListError as err:
                    logger.error(f"Operator blocklist error in banter cog: {err}")
                    extra_terms = None
            return extra_terms

        # Rare spawns fire verbatim on a low chance (without LLM truncation),
        # falling through cleanly when absent (e.g. arch.json / nix.json).
        rare_fallbacks = self.OMARCHY_RARE_FALLBACKS if distro == "omarchy" else self._roast_data[distro].rare_fallbacks
        if rare_fallbacks and random.random() < self.RARE_FALLBACK_CHANCE:
            loaded_terms = _get_extra_terms()
            if loaded_terms is None:
                logger.warning("Operator blocklist unreadable; skipping rare fallback")
                return
            candidates = list(rare_fallbacks)
            random.shuffle(candidates)
            for candidate in candidates:
                if not find_blocked_terms(candidate, extra_terms=loaded_terms):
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
                loaded_terms = _get_extra_terms()
                if loaded_terms is None:
                    logger.warning("Operator blocklist unreadable; skipping house joke")
                    return
                candidates = list(house_jokes)
                random.shuffle(candidates)
                for candidate in candidates:
                    if not find_blocked_terms(candidate, extra_terms=loaded_terms):
                        joke = candidate
                        break

        # Try an AI-generated roast (opt-in); the static list is the fallback
        roaster = None if joke else await self._get_roaster(distro)
        if roaster:
            try:
                joke = await roaster.roast(
                    message.content,
                    message.author.display_name,
                    context=f"#{message.channel.name}",
                )
                used_ai = joke is not None
            except Exception as e:
                logger.error(f"AI roast failed, falling back to static joke: {type(e).__name__}")
                joke = None

        if not joke:
            loaded_terms = _get_extra_terms()
            if loaded_terms is None:
                logger.warning("Operator blocklist unreadable; skipping static banter reply")
                return
            joke_banks = {
                "arch": self.ARCH_JOKES,
                "nix": self.NIX_JOKES,
                "omarchy": self.OMARCHY_JOKES,
            }
            jokes = joke_banks[distro]
            # Pick a random joke that hasn't been used recently
            available_jokes = [j for j in jokes if j not in self.recent_jokes]

            # If we've used most jokes recently, reset the recent list
            if len(available_jokes) < 10:
                self.recent_jokes = []
                available_jokes = list(jokes)

            random.shuffle(available_jokes)
            for candidate in available_jokes[:16]:
                if not find_blocked_terms(candidate, extra_terms=loaded_terms):
                    joke = candidate
                    break
            if not joke:
                logger.warning(f"All static {distro} fallback jokes blocked by deny-list; skipping reply")
                return

            # Track this joke as recently used
            self.recent_jokes.append(joke)
            if len(self.recent_jokes) > self.max_recent_jokes:
                self.recent_jokes.pop(0)  # Remove oldest

        # Record the roast
        self._record_roast(user_id, message.author.name)

        # Create response with user mention and restrict pings to only the
        # triggering author so optional AI output can never ping @everyone or roles.
        response = f"{message.author.mention} {joke}"
        allowed_mentions = discord.AllowedMentions(everyone=False, roles=False, users=[message.author])

        try:
            await message.channel.send(response, allowed_mentions=allowed_mentions)
            mode = "AI" if used_ai else "classic"
            logger.info(
                f"Responded to {distro} mention by {message.author.name} in {message.guild.name} [{mode}] (Total roasts: {self.stats['total_roasts']})"
            )
        except discord.Forbidden:
            logger.warning(f"Missing permissions to send Arch banter in {message.channel.name}")
        except Exception as e:
            logger.error(f"Error sending Arch banter: {e}")

    @commands.hybrid_command(name="arch_banter_stats", description="Show Arch banter statistics")
    async def arch_banter_stats(self, ctx: commands.Context):
        """Show statistics about the Arch banter feature."""
        embed = discord.Embed(
            title="📊 Arch Banter Statistics",
            description="Keeping Arch users humble since 2025",
            color=0x1793D1,  # Arch Linux blue
        )

        embed.add_field(name="🎲 Total Jokes Available", value=f"{len(self.ARCH_JOKES)} unique roasts", inline=True)

        embed.add_field(name="⏱️ Cooldown", value=f"{self.cooldown_seconds // 60} minutes per user", inline=True)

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
                f"**Jokes Used:** {len(self.ARCH_JOKES)} available"
            ),
            inline=False,
        )

        embed.set_footer(text="BTW, they all use Arch • Wear your roasts with pride! 🌱")

        await ctx.send(embed=embed)


async def setup(bot):
    """Load the ArchBanter cog."""
    await bot.add_cog(ArchBanter(bot))
    logger.info("ArchBanter cog loaded")
