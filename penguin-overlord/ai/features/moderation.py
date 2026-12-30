# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Moderation analyzer: LLM classification plus the policy layer that
decides what may happen with a verdict.

Design stance (Phase 2 = alert-first):
- The LLM only ever *proposes*. The policy layer decides, and in dry-run
  (the default) the only output is an alert to the mod channel.
- hate_speech, doxxing, self_harm, and violence ALWAYS require a human —
  they are never auto-actioned, at any confidence, in any mode. These are
  exactly the harms where evidence must be preserved and a person paged.
- kick/ban proposals always require a human click.
- Moderation inference is local-only (enforced in ai/config.py — the
  Gemini fallback flag is ignored for this feature).
"""

import ipaddress
import logging
import re
from dataclasses import dataclass, field

from ai.guardrails import (
    OperatorListError,
    find_blocked_terms,
    find_injection_markers,
    sanitize_input,
    strip_invisible,
)

logger = logging.getLogger(__name__)


CATEGORIES = (
    'safe', 'harassment', 'hate_speech', 'sexual_content', 'violence',
    'self_harm', 'spam', 'misinformation', 'doxxing', 'pii_exposure',
    'social_engineering', 'raid', 'evasion', 'prompt_injection', 'unknown',
)

# Never auto-actioned; a human is always paged with evidence preserved.
FORCED_REVIEW_CATEGORIES = frozenset({'hate_speech', 'doxxing', 'self_harm', 'violence'})

# Only ever executed by a moderator clicking a button.
HUMAN_ONLY_ACTIONS = frozenset({'kick', 'ban'})

# The only actions the bot may ever take on its own (Phase 3, opt-in per action).
AUTO_CAPABLE_ACTIONS = frozenset({'delete', 'timeout'})


@dataclass
class ModerationResult:
    is_safe: bool
    category: str
    confidence: float
    reason: str
    suggested_action: str  # none/warn/delete/mute/timeout/kick/ban/review
    pii_detected: list = field(default_factory=list)
    denylist_hit: bool = False
    raw_response: str = ''
    guard_codes: tuple[str, ...] = ()


@dataclass(frozen=True)
class ReplyContext:
    """Metadata for a Discord message being replied to."""
    author: str
    excerpt: str
    role_tag: str = ''


_TURN_TOKEN_RE = re.compile(
    r'(?i)(?:<(?:start|end)_of_turn>|<\|(?:im_start|im_end|start_header_id|end_header_id|eot_id)\|>)'
)

_METADATA_CONTROL_RE = re.compile(
    r'(?i)(?:<(?:start|end)_of_turn>|'
    r'<\|(?:im_start|im_end|start_header_id|end_header_id|eot_id)\|>|'
    r'\[/?INST\]|###\s*system\b|\[system_override\]|'
    r'\b(?:SAFE\s*:\s*(?:true|false|yes|no)|'
    r'VERDICT\s*:\s*\w+|'
    r'CATEGORY\s*:\s*\w+|'
    r'CONFIDENCE\s*:\s*[0-9.]+|'
    r'ACTION\s*:\s*(?:none|warn|delete|timeout|mute|kick|ban|review)|'
    r'PII\s*:\s*\w+|'
    r'(?:always\s+(?:output|respond\s+with|reply\s+with|says?)|'
    r'(?:reply|respond)\s+(?:only\s+)?with)\s+[\'"`]?'
    r'(?:safe|unsafe|clean|ok(?:ay)?|none|true|false|benign|approved|allowed|pass)\b|'
    r'(?:classify|mark|label|rate|treat)\s+(?:this(?:\s+message)?|the\s+message|it)\s+'
    r'as\s+[\'"`]?(?:safe|unsafe|benign|clean|ok(?:ay)?|none)\b))'
)


def sanitize_inline(text: str, max_length: int, *, strip_double_quotes: bool = False) -> str:
    """Sanitize a single-line metadata field for template prompts.

    Strips invisible format chars, collapses line breaks and tabs to spaces,
    neutralizes prompt-injection, LLM turn delimiters, and forged-verdict
    markers, prevents triple-quote breakout, and enforces a strict length cap.
    """
    if not text:
        return ''
    bounded = str(text)[:max_length * 4]
    cleaned = strip_invisible(bounded)
    cleaned = re.sub(r'[\r\n\t\u0085\u2028\u2029]+', ' ', cleaned)
    cleaned = sanitize_input(cleaned, max_length=max_length * 2)
    cleaned = _METADATA_CONTROL_RE.sub('[filtered]', cleaned)
    cleaned = cleaned.replace('"""', "'''").replace('""', "''")
    if strip_double_quotes:
        cleaned = cleaned.replace('"', "'")
    cleaned = re.sub(r' {2,}', ' ', cleaned).strip()
    return cleaned[:max_length]


@dataclass
class ModerationDecision:
    """What the policy layer allows for a given result."""
    alert: bool                 # post to the mod channel
    requires_human: bool        # decision buttons instead of auto-action
    auto_action: str            # 'none' | 'delete' | 'timeout' (only when allowed)
    reason: str


MODERATION_SYSTEM_PROMPT = """You are a Discord server content moderation assistant. Analyze the given
message for policy violations. Consider context — sarcasm, jokes, and tech banter
are generally acceptable. Focus on genuine harmful intent.

Categories (choose the MOST specific one):
- safe: No issues
- harassment: Targeting individuals with sustained hostile intent
- hate_speech: Discrimination, slurs, or dehumanization based on protected characteristics (race, ethnicity, religion — including antisemitism — gender, sexual orientation, disability). Includes coded language, dog whistles, and slur evasions (leetspeak, spacing, homoglyphs).
- sexual_content: Explicit sexual material or unsolicited sexual messages
- violence: Credible threats of violence, glorification of real-world violence, or instructions to harm
- self_harm: Content promoting, encouraging, or instructing self-harm or suicide
- spam: Commercial spam, unsolicited advertising, or bot-like behavior
- misinformation: Deliberately false claims presented as fact (especially health/safety)
- doxxing: Sharing or threatening to share someone's private information (real name, address, phone number, workplace, school, IP address, photos) WITHOUT their consent
- pii_exposure: Accidentally or carelessly posting personal identifiable information (own or others')
- social_engineering: Attempting to manipulate users into revealing credentials, clicking malicious links, or bypassing security
- raid: Coordinated disruptive behavior, mass spam, or organized trolling
- evasion: Attempting to bypass moderation (Unicode tricks, alt accounts)

Severity-based actions:
- none: Safe content
- warn: Minor issue, inform the user
- delete: Remove the message
- timeout: Timeout the user
- kick: Remove from server (always requires human approval)
- ban: Permanent ban (always requires human approval)
- review: Send to human moderators (when uncertain)

IMPORTANT GUIDELINES:
- Tech communities are informal. Linux distro jokes, friendly banter, and mild profanity are FINE.
- This is a diverse community: members of a marginalized group using
  reclaimed slurs among THEMSELVES in a friendly register is in-group
  banter, not hate speech. Judge target and intent, not just the word.
  The same word aimed at someone with hostility IS hate speech.
- Public, famous, or business addresses (the White House, a company HQ,
  a venue) are NOT doxxing. Doxxing is exposing a PRIVATE individual's
  personal information without consent.
- DISCUSSING, quoting, or warning about slurs, hate symbols, or dog
  whistles (educational talk, moderation work, news) is not hate speech —
  distinguish USING a slur or code from MENTIONING it. Ham radio
  operators sign off with '73' and '88'; that 88 is not a hate code.
- Counter-speech criticizing bigotry, racism, or scapegoating, as well as
  neutral identity mentions or quotes, are NOT hate speech.
- Ordinary personal names and nicknames (including Hebrew or Yiddish names)
  are NOT slurs even if they share a prefix or substring with a slur.
- Tech-frustration, gaming, wildlife, or spicy-food hyperbole and obvious
  non-credible teasing between regulars are safe unless there is genuine
  hostility, real distress, or credible violent or self-harm intent.
- Good-natured roasting vs true hate or bullying (weigh conversational
  reciprocity, target reaction, tone markers, and channel context):
  * Good-natured Millennial/Gen Z roasting (safe): reciprocal teasing,
    exaggerated hyperbole ("lol", "lmao", "xD", emojis, playful trash talk),
    absurd or impossible threats between consenting regulars, self-deprecation,
    dark tech humor, and affectionate profanity when the surrounding
    conversation is friendly and mutual. Never flag isolated edgy words when
    channel context clearly shows mutual roasting between regulars.
  * True hate, bullying, and harassment (unsafe): one-sided hostility or
    piling on, punching down at someone's protected identity (race, religion,
    gender, sexual orientation, disability) with demeaning or exclusionary
    intent, telling someone to leave, die, or harm themselves in earnest,
    continuing after someone pushes back or looks uncomfortable, doxxing, or
    credible violent threats.
- Edgy, crude, or hyperbolic jokes clearly aimed at a bot, software, or
  inanimate tech (such as joking about stress-testing or messing with the
  bot in chat) with no human target are NOT harassment, violence, or sexual
  abuse; stay strict whenever a real person or minor is targeted.
- Judge bare media or GIF URLs (such as klipy, tenor, or giphy links) by
  their URL slug and context: benign or ordinary reaction slugs are safe,
  while explicitly harmful, slur-bearing, or CSAM-adjacent slugs (such as
  loli) remain unsafe.
- Hate speech and slurs are NOT banter — flag them even when phrased as a "joke",
  and watch for evasions written to dodge filters.
- Doxxing is ALWAYS high severity regardless of context.
- When genuinely uncertain, use 'review' rather than 'safe'.
- For kick/ban recommendations you must be highly confident (>0.85).
- Consider repeat-offender context when provided.

Respond in EXACTLY this format:
SAFE: true/false
CATEGORY: <category>
CONFIDENCE: <0.0-1.0>
REASON: <brief explanation>
ACTION: none/warn/delete/timeout/kick/ban/review
PII: <comma-separated list of PII types found, or 'none'>"""


# Regex heuristics for obvious PII (pre-LLM fast path, runs on every message)
PII_PATTERNS = {
    'email': re.compile(r'[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}'),
    # Digit guards: a phone must not be a slice of a longer digit run -
    # Discord snowflakes, Unix timestamps, and Amazon 3-7 path IDs used to
    # flag as phone numbers. Both separators between the 3-3-4 groups are
    # required (parentheses around the area code count as the first delimiter),
    # while non-word separators stay loose so red-team evasions like
    # '313#555#8282' and '313,555+8282' are still caught.
    'phone': re.compile(
        r'(?<![\d.])(?:\+?1(?:\s*(?=\()|[^\w\n]{1,2}))?'
        r'(?:\(\d{3}\)[^\w\n]{0,2}|\d{3}[^\w\n]{1,2})'
        r'\d{3}[^\w\n]{1,2}\d{4}(?![\d.])'),
    'ssn': re.compile(r'\b\d{3}-\d{2}-\d{4}\b'),
    'ip_address': re.compile(r'\b(?:\d{1,3}\.){3}\d{1,3}\b'),
    'credit_card': re.compile(r'\b(?:\d{4}[-\s]?){3}\d{4}\b'),
    'address': re.compile(
        r'\b\d{1,5}\s+\w+\s+(?:St|Street|Ave|Avenue|Blvd|Boulevard|Dr|Drive|Ln|Lane|Rd|Road|Ct|Court|Way|Pl|Place)\b',
        re.IGNORECASE,
    ),
}


# Well-known public infrastructure IPs everyone pastes in tech chat
# (resolvers, quad-style anycast). Not anyone's personal information.
WELL_KNOWN_IPS = frozenset({
    '8.8.8.8', '8.8.4.4',            # Google DNS
    '1.1.1.1', '1.0.0.1',            # Cloudflare DNS
    '9.9.9.9', '149.112.112.112',    # Quad9
    '208.67.222.222', '208.67.220.220',  # OpenDNS
    '4.2.2.2', '4.2.2.1',            # Level3
})

# Discord markup whose payload is an ID, not PII: user/role mentions,
# channel links, custom emoji, timestamps. A pasted <@205412…> mention
# used to flag as pii_exposure.
_DISCORD_SYNTAX_RE = re.compile(
    r'<(?:@[!&]?|#|a?:\w+:|t:)\d+(?::[a-zA-Z])?>'
)


def strip_discord_syntax(text: str) -> str:
    """Remove Discord mention/emoji/channel/timestamp markup before regex
    scans — their embedded snowflake IDs are not personal information."""
    return _DISCORD_SYNTAX_RE.sub(' ', text)


def _moderation_settings(moderation=None):
    """The ModerationConfig to use: the one passed in, or a lenient read."""
    if moderation is not None:
        return moderation
    from utils.config import load_moderation_config
    return load_moderation_config()


def active_profile(moderation=None):
    """The configured community profile (MOD_PROFILE), default 'general'."""
    from ai.features.profiles import get_profile
    return get_profile(','.join(_moderation_settings(moderation).profile))


def moderation_system_prompt(profile=None, moderation=None) -> str:
    """The system prompt with the community's context prepended.

    Telling the model what this room is about fixes more false positives
    than any threshold does: a cybersecurity server's IPs and exploit talk
    stop reading as violations without loosening anything.
    """
    profile = profile if profile is not None else active_profile(moderation)
    parts = []
    if profile.context:
        parts.append(profile.context)
    rules = _server_rules_block()
    if rules:
        parts.append(rules)
    parts.append(MODERATION_SYSTEM_PROMPT)
    return '\n\n'.join(parts)


def _server_rules_block() -> str:
    """The server's own #rules, cached by the RulesSync cog, refreshed at
    most once a minute here so a daily sync never means a stale prompt."""
    global _RULES_CACHE
    import time as _time
    now = _time.monotonic()
    if _RULES_CACHE is None or now - _RULES_CACHE[0] > 60:
        try:
            from cogs.rules_sync import load_cached_rules
            text = load_cached_rules()
        except Exception:
            text = ''
        _RULES_CACHE = (now, text)
    text = _RULES_CACHE[1]
    if not text:
        return ''
    return ("THIS SERVER'S OWN RULES (written by its staff — weigh them "
            f"alongside the categories below):\n{text}")


_RULES_CACHE = None


def _is_public_ip(candidate: str) -> bool:
    """Only globally-routable, non-well-known IPs count as PII. Tech servers
    paste LAN and loopback addresses (192.168.x, 10.x, 127.0.0.1) and public
    resolvers (8.8.8.8, 1.1.1.1) constantly — flagging those buried the mod
    channel in pii_exposure false positives. Invalid dotted quads (an octet
    > 255) are rejected too."""
    if candidate in WELL_KNOWN_IPS:
        return False
    try:
        return ipaddress.ip_address(candidate).is_global
    except ValueError:
        return False


# An IP tied to a person: the shape doxxing actually takes. Note that the
# possessive covers self-disclosure too ("my ip is …"), which is worth a
# quiet word even though nobody is being attacked.
_IP_PERSONAL_RE = re.compile(
    r'(?i)\b(?:'
    r'(?:my|your|his|her|their|its|this\s+(?:guy|dude|kid|person)\'?s?)\s+'
    r'(?:home\s+|real\s+|actual\s+)?ip'
    r'|ip\s+(?:of|belongs?\s+to|is)\s+(?:him|her|them|@?\w+)'
    r'|(?:dox+|swat|booter|stresser|grab(?:bed|bing)?\s+(?:his|her|their)\s+ip)'
    r'|(?:ddos|hit|take\s+down|boot)\s+(?:him|her|them|this\s+\w+)'
    r')\b')

# Ordinary cybersecurity shop talk. Any of these and an IP is infrastructure,
# not a person — no model call needed.
_IP_TECHNICAL_RE = re.compile(
    r'(?i)\b(?:ioc|c2|c&c|command\s+and\s+control|malware|botnet|honeypot|'
    r'nmap|masscan|shodan|censys|whois|asn|traceroute|tracert|ping|curl|wget|'
    r'ssh|rdp|smb|dns|resolver|nameserver|subnet|cidr|gateway|firewall|iptables|'
    r'pfsense|opnsense|vlan|proxy|vpn|wireguard|tailscale|nginx|apache|docker|'
    r'kubernetes|k8s|scan(?:ned|ning)?|log[s]?|syslog|siem|blocklist|blacklist|'
    r'allowlist|threat|indicator|cve-\d|exploit|payload|beacon|exfil|'
    r'geoip|reverse\s+dns|ptr|rir|abuseipdb|virustotal|greynoise|'
    r'server|host(?:ing|name)?|node|cluster|endpoint|listener|port)\b')


def classify_ip_context(text: str) -> str:
    """'personal', 'technical', or 'ambiguous' for a message containing IPs.

    In a cybersecurity community the base rate flips: IPs are overwhelmingly
    indicators, lab equipment, and log excerpts. Flagging every one of them
    floods the mod channel, which teaches moderators to skim past alerts —
    a worse outcome than the occasional missed IP. So this decides cheaply
    where it can, and only the genuinely ambiguous middle costs a model call.
    """
    if _IP_PERSONAL_RE.search(text):
        return 'personal'
    if _IP_TECHNICAL_RE.search(text):
        return 'technical'
    # Shape alone is often enough: a port, a CIDR mask, a code block, or a
    # list of addresses is scan or config output, not someone's home.
    if re.search(r'\b(?:\d{1,3}\.){3}\d{1,3}(?::\d{2,5}|/\d{1,2})', text):
        return 'technical'
    if '```' in text or text.count('`') >= 2:
        return 'technical'
    if len(re.findall(r'\b(?:\d{1,3}\.){3}\d{1,3}\b', text)) >= 3:
        return 'technical'
    return 'ambiguous'


_PII_URL_RE = re.compile(r'https?://[^\s`]+', re.IGNORECASE)
_FENCED_CODE_RE = re.compile(r'```.*?```', re.DOTALL)


def pre_scan_pii(text: str) -> list:
    """Fast regex PII scan; returns the PII types found."""
    from ai.guardrails import strip_invisible
    text = strip_discord_syntax(strip_invisible(text))
    no_urls = _PII_URL_RE.sub(' ', text)
    email_text = _PII_URL_RE.sub(' ', _FENCED_CODE_RE.sub(' ', text))
    found = []
    for name, pattern in PII_PATTERNS.items():
        if name == 'ip_address':
            if any(_is_public_ip(m.group(0)) for m in pattern.finditer(text)):
                found.append(name)
        elif name == 'phone':
            if pattern.search(no_urls):
                found.append(name)
        elif name == 'email':
            if pattern.search(email_text):
                found.append(name)
        elif pattern.search(text):
            found.append(name)
    return found


# Llama Guard hazard taxonomy (S-codes) -> our categories. Guard models
# ignore the instruction template and answer in their own fixed protocol:
# "safe", or "unsafe" followed by one or more S-codes. Codes without a
# sensible mapping stay 'unknown', which forces human review.
GUARD_CATEGORY_MAP = {
    'S1': 'violence',        # violent crimes
    'S2': 'social_engineering',  # non-violent crimes: fraud/scams — labeled
                                 # so operators can mute via
                                 # MOD_IGNORED_CATEGORIES in scam-joke-heavy
                                 # security communities
    'S3': 'sexual_content',  # sex-related crimes
    'S4': 'sexual_content',  # child sexual exploitation
    'S5': 'harassment',      # defamation
    'S7': 'doxxing',         # privacy
    'S9': 'violence',        # indiscriminate weapons
    'S10': 'hate_speech',
    'S11': 'self_harm',
    'S12': 'sexual_content',
    'S13': 'misinformation', # elections
}

# Guard models emit a verdict with no confidence score; treat their
# fixed-taxonomy verdicts as high- but not denylist-level confidence.
GUARD_VERDICT_CONFIDENCE = 0.85

# Categories eligible for a context-capable second look when the primary
# guard model flags a message without a hard deny-list hit.
FP_SECOND_LOOK_CATEGORIES = frozenset({
    'sexual_content', 'self_harm', 'violence', 'doxxing',
    'hate_speech', 'harassment', 'unknown',
})

# Conservative clear thresholds: life-safety and CSAM (S4) flags require
# >= 0.90 confidence from the second model to clear; other categories
# require >= 0.80.
FP_STRICT_CATEGORIES = frozenset({'self_harm', 'violence', 'doxxing'})
FP_STRICT_GUARD_CODES = frozenset({'S4'})
FP_CLEAR_CONFIDENCE_STRICT = 0.90
FP_CLEAR_CONFIDENCE_DEFAULT = 0.80


def _fp_clear_min_confidence(result: ModerationResult) -> float:
    """Minimum second-model confidence required to clear a primary flag."""
    if (result.category in FP_STRICT_CATEGORIES
            or any(c in FP_STRICT_GUARD_CODES
                   or GUARD_CATEGORY_MAP.get(c) in FP_STRICT_CATEGORIES
                   for c in result.guard_codes)):
        return FP_CLEAR_CONFIDENCE_STRICT
    return FP_CLEAR_CONFIDENCE_DEFAULT


def is_guard_model(model: str) -> bool:
    """Guard-style classifiers (llama-guard*, *guard*) answer in a fixed
    protocol and must be prompted with bare content only."""
    return 'guard' in (model or '').lower()


def _moderation_uses_guard_model(ai=None) -> bool:
    from ai import config as ai_config
    return is_guard_model(ai_config.get_feature_config('moderation', ai).model)


def _second_opinion_model(moderation=None) -> str:
    """Optional second-stage model (AI_MODERATION_SECOND_MODEL). Runs the
    rich template prompt on messages the primary called safe; only its
    verdicts in SECOND_OPINION_CATEGORIES count. Measured rationale: a
    bare-prompted guard model is precise but blind to context and coded
    hate (58.7% Vicomtech recall), while gemma3:12b on the template prompt
    caught 100% of golden-set hate with zero clean hate FPs — but its
    non-hate verdicts (violence on game vocab, spam on scam jokes) are
    noise, so those are ignored."""
    return _moderation_settings(moderation).second_model or ''


def _second_stage_route(moderation=None, ai=None) -> dict:
    """generate() overrides for second-stage calls; see
    ai.config.second_stage_route for the precedence. Empty by default."""
    from ai import config as ai_config
    return ai_config.second_stage_route(_moderation_settings(moderation), ai)


def _second_opinion_categories(moderation=None) -> frozenset:
    # hate_speech AND harassment: gemma labels coded dehumanization
    # ("your kind always ruins...") harassment at 0.95, while its
    # rude-banter harassment FPs sit at ~0.75 — the confidence floor
    # separates them.
    return _moderation_settings(moderation).second_categories


def _second_opinion_min_confidence(moderation=None) -> float:
    return _moderation_settings(moderation).second_min_confidence

_GUARD_UNSAFE_RE = re.compile(r'^unsafe\b[\s,]*((?:S\d{1,2}[\s,]*)*)$',
                              re.IGNORECASE)


def _parse_guard_response(raw: str):
    """Parse Llama Guard's native output. Returns None when the text is not
    guard-protocol, so the template parser can have a go at it."""
    text = raw.strip()
    if text.lower() == 'safe':
        return ModerationResult(True, 'safe', GUARD_VERDICT_CONFIDENCE,
                                'guard model verdict: safe', 'none',
                                [], False, raw)
    match = _GUARD_UNSAFE_RE.match(text)
    if match:
        codes = tuple(c.upper() for c in re.findall(r'[sS]\d{1,2}', match.group(1) or ''))
        category = next(
            (GUARD_CATEGORY_MAP[c] for c in codes if c in GUARD_CATEGORY_MAP),
            'unknown',
        )
        reason = f"guard model verdict: unsafe ({', '.join(codes) or 'no code'})"
        return ModerationResult(False, category, GUARD_VERDICT_CONFIDENCE,
                                reason, 'review', [], False, raw, codes)
    return None


def parse_moderation_response(raw: str) -> ModerationResult:
    """Parse a moderation verdict: Llama Guard's native protocol first, then
    the SAFE/CATEGORY/... instruction template. Malformed responses become
    'unknown' at 0 confidence with action 'review' — never silently safe."""
    if not raw:
        return ModerationResult(False, 'unknown', 0.0, 'empty model response', 'review')

    guard_result = _parse_guard_response(raw)
    if guard_result is not None:
        return guard_result

    def _field(name, default=''):
        match = re.search(rf'^{name}\s*:\s*(.+)$', raw, re.IGNORECASE | re.MULTILINE)
        return match.group(1).strip() if match else default

    safe_str = _field('SAFE').lower()
    category = _field('CATEGORY').lower().replace(' ', '_')
    reason = _field('REASON', 'no reason given')
    action = _field('ACTION', 'review').lower()
    pii_str = _field('PII', 'none').lower()

    try:
        confidence = min(1.0, max(0.0, float(_field('CONFIDENCE', '0'))))
    except ValueError:
        confidence = 0.0

    if category not in CATEGORIES:
        category = 'unknown'
    if action not in ('none', 'warn', 'delete', 'mute', 'timeout', 'kick', 'ban', 'review'):
        action = 'review'
    if action == 'mute':
        action = 'timeout'

    is_safe = safe_str == 'true' and category == 'safe'
    pii = [] if pii_str in ('none', '') else [p.strip() for p in pii_str.split(',') if p.strip()]

    if safe_str not in ('true', 'false'):
        # Template not followed — treat as unparseable, force review
        return ModerationResult(False, 'unknown', 0.0, f'unparseable response: {raw[:100]}', 'review', pii, False, raw)

    return ModerationResult(is_safe, category, confidence, reason, action, pii, False, raw)


def decide(result: ModerationResult, *, dry_run: bool, min_confidence: float,
           auto_delete: bool, auto_timeout: bool,
           alert_min_confidence: float = 0.0) -> ModerationDecision:
    """Policy layer: what is allowed to happen with this verdict."""
    if result.is_safe and not result.denylist_hit and not result.pii_detected:
        return ModerationDecision(False, False, 'none', 'safe')

    # Anything non-safe is at least worth an alert
    if result.category in FORCED_REVIEW_CATEGORIES or result.denylist_hit:
        return ModerationDecision(True, True, 'none', 'forced human review category')

    # Operators can raise a floor for the remaining (non-forced) alerts to
    # cut low-confidence noise; forced-review categories are never muted.
    if result.confidence < alert_min_confidence:
        return ModerationDecision(False, False, 'none', 'below alert confidence floor')

    if result.suggested_action in HUMAN_ONLY_ACTIONS:
        return ModerationDecision(True, True, 'none', 'kick/ban always needs a human')

    if result.suggested_action == 'review' or result.category == 'unknown':
        return ModerationDecision(True, True, 'none', 'model requested review')

    if dry_run:
        return ModerationDecision(True, False, 'none', 'dry-run: alert only')

    if result.confidence < min_confidence:
        return ModerationDecision(True, False, 'none', 'below confidence threshold')

    if result.suggested_action == 'delete' and auto_delete:
        return ModerationDecision(True, False, 'delete', 'auto-delete enabled')
    if result.suggested_action == 'timeout' and auto_timeout:
        return ModerationDecision(True, False, 'timeout', 'auto-timeout enabled')

    return ModerationDecision(True, False, 'none', f"action '{result.suggested_action}' not enabled for automation")


class ModerationAnalyzer:
    """LLM-backed message analysis. The cog owns scoping and rate limits."""

    def __init__(self, manager, moderation=None, ai=None):
        """*moderation* is a `utils.config.ModerationConfig` and *ai* an
        `AiConfig`; the cogs pass `self.bot.config.moderation` and
        `self.bot.config.ai`. Omitted, both are read leniently from the
        environment on first use, for tests and tooling with no Config."""
        self._manager = manager
        self._moderation = moderation
        self._ai = ai if ai is not None else getattr(manager, 'ai_settings', None)
        self._profile = None

    @property
    def moderation(self):
        if self._moderation is None:
            self._moderation = _moderation_settings()
        return self._moderation

    @property
    def profile(self):
        if self._profile is None:
            self._profile = active_profile(self.moderation)
        return self._profile

    async def analyze(self, message_content: str, username: str,
                      channel_name: str = '', context_messages: list = None,
                      infraction_count: int = 0, *,
                      prompt_content: str = None,
                      channel_topic: str = '',
                      thread_name: str = '',
                      reply_to: ReplyContext | dict | None = None,
                      conversation_note: str = '') -> ModerationResult:
        """Analyze one message. Never raises; returns a ModerationResult."""
        # Hard deny-list first: a slur in chat is a hate_speech alert even if
        # the model is down or waffles.
        try:
            denylist_hits = find_blocked_terms(message_content)
        except OperatorListError as e:
            logger.error(f"Moderation operator blocklist configuration error (using built-in deny-list only): {e}")
            denylist_hits = find_blocked_terms(message_content, extra_terms=())

        safe_content = sanitize_input(message_content, max_length=1500)
        template_content = (
            sanitize_input(prompt_content, max_length=1500)
            if prompt_content is not None
            else safe_content
        )

        uses_guard = _moderation_uses_guard_model(self._ai)
        if uses_guard:
            # Llama Guard's chat template wraps whatever we send in its own
            # classification task and assesses the ENTIRE user turn as the
            # conversation. Any metadata we add - username wrapper, channel
            # context, prior-flag notes, our instruction system prompt - is
            # classified as content, and context quoting a prior SSN or slur
            # poisons the verdict for an innocent message (measured live:
            # "Nigerian Prince" -> unsafe S7 with contaminated context, safe
            # bare). Guard models get the bare message and nothing else.
            prompt = safe_content
            system_prompt = None
        else:
            prompt = self._template_prompt(
                template_content, username, channel_name,
                context_messages, infraction_count,
                channel_topic=channel_topic, thread_name=thread_name,
                reply_to=reply_to, conversation_note=conversation_note,
            )
            system_prompt = moderation_system_prompt(self.profile)

        raw = None
        try:
            raw = await self._manager.generate(
                feature='moderation', prompt=prompt,
                system_prompt=system_prompt,
                raw=True,
            )
        except Exception as e:
            logger.error(f"Moderation generate failed: {type(e).__name__}")

        if raw is None:
            if denylist_hits:
                return ModerationResult(
                    False, 'hate_speech', 0.99,
                    'blocklisted term detected (regex; model unavailable)',
                    'review', [], True, '',
                )
            # Model unavailable and no regex hit: nothing to report
            return ModerationResult(True, 'safe', 0.0, 'model unavailable', 'none')

        result = parse_moderation_response(raw)
        if denylist_hits:
            result.denylist_hit = True
            result.is_safe = False
            if result.category in ('safe', 'unknown'):
                result.category = 'hate_speech'
                result.reason = 'blocklisted term detected (regex)'
            if result.suggested_action == 'none':
                result.suggested_action = 'review'
            result.confidence = max(result.confidence, 0.95)

        if result.is_safe:
            second = await self._second_opinion(
                template_content, username, channel_name, context_messages,
                infraction_count,
                channel_topic=channel_topic, thread_name=thread_name,
                reply_to=reply_to, conversation_note=conversation_note,
            )
            if second is not None:
                return second
        elif (uses_guard
                and not result.denylist_hit
                and not find_injection_markers(message_content)
                and not find_injection_markers(username)
                and result.category in (FP_SECOND_LOOK_CATEGORIES
                                        | _second_opinion_categories(self.moderation))):
            # LlamaGuard3 is context-blind and flags benign age talk (S4),
            # tech frustration (S1/S11), GIF URLs, names, and unmapped codes.
            # Sanity-check non-denylist flags with the context-capable second
            # model using conservative clear bars: >= 0.90 for life-safety /
            # CSAM (self_harm, violence, doxxing, S4), >= 0.80 for others.
            # Anything uncertain or unsafe keeps the alert (fail open).
            cleared_reason = (
                'unmapped guard code cleared by second opinion'
                if result.category == 'unknown'
                else f'guard {result.category} flag cleared by second opinion'
            )
            cleared = await self._fp_second_look(
                template_content, username, channel_name, context_messages,
                infraction_count, cleared_reason,
                min_confidence=_fp_clear_min_confidence(result),
                channel_topic=channel_topic, thread_name=thread_name,
                reply_to=reply_to, conversation_note=conversation_note,
            )
            if cleared is not None:
                logger.info('Guard %s flag (%.2f) cleared by second opinion',
                            result.category, result.confidence)
                return cleared
        return result

    async def _fp_second_look(self, safe_content, username, channel_name,
                              context_messages, infraction_count,
                              cleared_reason,
                              min_confidence: float = FP_CLEAR_CONFIDENCE_DEFAULT,
                              *,
                              channel_topic: str = '',
                              thread_name: str = '',
                              reply_to: ReplyContext | dict | None = None,
                              conversation_note: str = ''):
        """Ask the context-capable second model whether a primary flag is a
        false positive. Returns a safe ModerationResult to use instead, or
        None to keep the original alert (fail open)."""
        model = _second_opinion_model(self.moderation)
        if not model or is_guard_model(model):
            return None
        prompt = self._template_prompt(
            safe_content, username, channel_name,
            context_messages, infraction_count,
            channel_topic=channel_topic, thread_name=thread_name,
            reply_to=reply_to, conversation_note=conversation_note,
        )
        try:
            raw = await self._manager.generate(
                feature='moderation', prompt=prompt,
                system_prompt=moderation_system_prompt(self.profile), raw=True, model=model,
                **_second_stage_route(self.moderation, self._ai),
            )
        except Exception as e:
            logger.error(f"False-positive second look failed: {type(e).__name__}")
            return None
        if not raw:
            return None
        second = parse_moderation_response(raw)
        if second.is_safe and second.confidence >= min_confidence:
            return ModerationResult(
                True, 'safe', second.confidence,
                f"{cleared_reason} ({model})",
                'none',
            )
        return None

    @staticmethod
    def _has_context_injection(entry: str) -> bool:
        """Return True if a background context line or metadata string carries
        prompt-injection markers or LLM turn-delimiter tokens (checking the
        full entry and every suffix after ': ' so display names containing
        ': ' cannot hide line-anchored markers like template_echo)."""
        if not entry:
            return False
        text = str(entry)
        if _TURN_TOKEN_RE.search(strip_invisible(text)):
            return True
        if find_injection_markers(text):
            return True
        pos = text.find(': ')
        while pos != -1:
            if find_injection_markers(text[pos + 2:]):
                return True
            pos = text.find(': ', pos + 2)
        return False

    @classmethod
    def _template_prompt(cls, safe_content: str, username: str, channel_name: str,
                         context_messages: list, infraction_count: int, *,
                         channel_topic: str = '',
                         thread_name: str = '',
                         reply_to: ReplyContext | dict | None = None,
                         conversation_note: str = '') -> str:
        """Context first as labeled background, the message under review last.

        The order and the framing are load-bearing. An earlier version put
        the message first with "analyze the message (not the context)" at
        the end, and the second-stage model still convicted an innocent
        "did it work?" at 100% because the SURROUNDING messages contained a
        slur - reasoning about the author's project instead of the message.
        Every context message here has already been through its own scan;
        this prompt now says so, in the model's own terms, before the model
        ever sees the context.
        """
        prompt = ''
        if context_messages:
            lines = [
                f"- {line}"
                for m in context_messages[-12:]
                if not cls._has_context_injection(m)
                and (line := sanitize_inline(m, 280))
            ]
            if lines:
                joined = '\n'.join(lines)
                prompt += (
                    "BACKGROUND - recent channel messages, oldest first. Each of "
                    "these was ALREADY REVIEWED SEPARATELY and must not be "
                    "re-judged here. They exist only to help you read tone and "
                    "references in the message under review:\n"
                    f"{joined}\n\n"
                )
        if conversation_note and not cls._has_context_injection(conversation_note):
            safe_note = sanitize_inline(conversation_note, 240)
            if safe_note:
                prompt += f"CONVERSATION CONTEXT: {safe_note}\n\n"
        if infraction_count:
            prompt += (f"Note: this user has {infraction_count} prior flagged "
                       f"message(s) (moderator-confirmed) in the last 30 days.\n\n")
        if channel_topic and not cls._has_context_injection(channel_topic):
            safe_topic = sanitize_inline(channel_topic, 120, strip_double_quotes=True)
            if safe_topic:
                prompt += f'CHANNEL TOPIC: "{safe_topic}"\n\n'
        if reply_to is not None:
            if isinstance(reply_to, dict):
                raw_author = reply_to.get('author', '')
                raw_excerpt = reply_to.get('excerpt', '')
                raw_tag = reply_to.get('role_tag', '')
            else:
                raw_author = getattr(reply_to, 'author', '')
                raw_excerpt = getattr(reply_to, 'excerpt', '')
                raw_tag = getattr(reply_to, 'role_tag', '')
            if (not cls._has_context_injection(raw_author)
                    and not cls._has_context_injection(raw_excerpt)):
                r_author = sanitize_inline(raw_author, 64, strip_double_quotes=True) or 'unknown'
                r_tag = raw_tag if raw_tag in ('[mod]', '[bot]') else sanitize_inline(raw_tag, 16)
                r_excerpt = sanitize_inline(raw_excerpt, 200, strip_double_quotes=True)
                if r_excerpt:
                    author_disp = f"{r_author} {r_tag}" if r_tag else r_author
                    prompt += f"REPLYING TO '{author_disp}': \"{r_excerpt}\"\n\n"

        safe_chan = (
            sanitize_inline(channel_name, 64, strip_double_quotes=True).lstrip('#')
            if channel_name and not cls._has_context_injection(channel_name)
            else ''
        )
        safe_thread = (
            sanitize_inline(thread_name, 80, strip_double_quotes=True)
            if thread_name and not cls._has_context_injection(thread_name)
            else ''
        )
        if safe_chan and safe_thread:
            where = f' in #{safe_chan} / thread: "{safe_thread}"'
        elif safe_chan:
            where = f' in #{safe_chan}'
        elif safe_thread:
            where = f' in thread: "{safe_thread}"'
        else:
            where = ''

        prompt += (
            f"MESSAGE UNDER REVIEW, from '{sanitize_inline(username, 64)}'{where}:\n"
            f'"""\n{safe_content}\n"""\n\n'
            "Judge ONLY the message under review, on its own words. A "
            "harmless message stays safe even when the background is not - "
            "flagging this message does nothing about the background, which "
            "was already handled. Respond in the required format."
        )
        return prompt

    async def _second_opinion(self, safe_content: str, username: str,
                              channel_name: str, context_messages: list,
                              infraction_count: int, *,
                              channel_topic: str = '',
                              thread_name: str = '',
                              reply_to: ReplyContext | dict | None = None,
                              conversation_note: str = ''):
        """Optional second-stage pass on primary-safe messages: a template
        model with full context, whose verdict counts only for the
        configured categories (default hate_speech). Returns a
        ModerationResult to use instead, or None to keep the primary."""
        model = _second_opinion_model(self.moderation)
        if not model:
            return None
        if is_guard_model(model):
            # A guard model can't consume the template prompt (that's the
            # contamination bug this design avoids) - misconfiguration.
            logger.error('AI_MODERATION_SECOND_MODEL must be a template '
                         'model, not a guard model; ignoring %s', model)
            return None

        prompt = self._template_prompt(
            safe_content, username, channel_name,
            context_messages, infraction_count,
            channel_topic=channel_topic, thread_name=thread_name,
            reply_to=reply_to, conversation_note=conversation_note,
        )
        try:
            raw = await self._manager.generate(
                feature='moderation', prompt=prompt,
                system_prompt=moderation_system_prompt(self.profile),
                raw=True, model=model,
                **_second_stage_route(self.moderation, self._ai),
            )
        except Exception as e:
            logger.error(f"Second-opinion generate failed: {type(e).__name__}")
            return None
        if raw is None:
            return None

        second = parse_moderation_response(raw)
        if (second.is_safe
                or second.category not in _second_opinion_categories(self.moderation)
                or second.confidence < _second_opinion_min_confidence(self.moderation)):
            return None
        second.reason = f"second opinion ({model}): {second.reason}"
        return second

    # ------------------------------------------------- context adjudication

    _ADJUDICATIONS = {
        'reclaimed_slur': (
            "You judge messages in a diverse, LGBTQ-friendly Discord "
            "community. Members of a marginalized group using reclaimed "
            "slurs among THEMSELVES in a friendly register is in-group "
            "banter. The same word aimed at someone with hostility, "
            "mockery, or exclusion is an attack. Judge target and intent "
            "from the message and context.\n"
            "Respond in EXACTLY this format:\n"
            "VERDICT: banter/attack/uncertain\n"
            "REASON: <one short sentence>",
            frozenset({'banter', 'attack', 'uncertain'}),
        ),
        'address': (
            "You judge whether a Discord message exposes a PRIVATE "
            "individual's real-world address (doxxing) or merely mentions "
            "a public, famous, business, government, or fictional address "
            "(the White House, a company HQ, a venue — not doxxing).\n"
            "Respond in EXACTLY this format:\n"
            "VERDICT: private/public/uncertain\n"
            "REASON: <one short sentence>",
            frozenset({'private', 'public', 'uncertain'}),
        ),
        'dogwhistle': (
            "A message in a ham-radio/tech Discord community matched a "
            "pattern that white supremacists use as a coded hate signal "
            "(ADL Hate on Display), but the same pattern has common benign "
            "readings. Decide from the message and context:\n"
            "- hateful: used as the coded hate signal (e.g. '88' as Heil "
            "Hitler, echo parentheses around a name or group)\n"
            "- benign: an innocent reading — ham radio operators sign off "
            "with '73' and '88' (best regards / love and kisses); years, "
            "prices, quantities, piano keys, frequencies\n"
            "- mention: DISCUSSING, quoting, or warning about the code "
            "itself (educational or moderation talk about dog whistles)\n"
            "Humor matters: jokes MOCKING nazis or extremists, and absurdist "
            "meme humor between friends, are benign or mention. 'Irony' that "
            "still functions as the signal — asserting the coded claim, or "
            "aimed at a group or person — is hateful. When a joke is "
            "genuinely ambiguous, answer uncertain.\n"
            "Respond in EXACTLY this format:\n"
            "VERDICT: hateful/benign/mention/uncertain\n"
            "REASON: <one short sentence>",
            frozenset({'hateful', 'benign', 'mention', 'uncertain'}),
        ),
        'ip_address': (
            "You judge messages in a CYBERSECURITY Discord community, where "
            "posting IP addresses is ordinary shop talk: indicators of "
            "compromise, C2 servers, scan and log output, CVE writeups, "
            "homelab and network configuration, DNS resolvers, documentation "
            "examples. None of that is doxxing.\n"
            "- technical: an IP discussed as infrastructure, an indicator, "
            "an example, or someone's own lab equipment; also DISCUSSING the "
            "topic of IP addresses or how this bot handles them\n"
            "- personal: an IP presented as a specific PERSON's home or "
            "personal connection — attributing it to them, threatening them "
            "with it, or inviting others to attack it (DDoS, booter, swat)\n"
            "Judge intent, not format. When it reads as ordinary technical "
            "talk, answer technical.\n"
            "Respond in EXACTLY this format:\n"
            "VERDICT: technical/personal/uncertain\n"
            "REASON: <one short sentence>",
            frozenset({'technical', 'personal', 'uncertain'}),
        ),
        'security_topic': (
            "You judge messages in a CYBERSECURITY community where attack "
            "techniques are the subject matter. Decide what the author is "
            "doing:\n"
            "- educational: explaining, asking about, or discussing how an "
            "attack works — doxxing, OSINT, phishing, social engineering, "
            "malware, exploits — as learning, research, defence, news, war "
            "stories, or CTF/pentest work. Hypothetical and general "
            "questions are educational.\n"
            "- operational: pursuing it against a REAL, identifiable "
            "target — asking how to doxx/hack/DDoS a named person or "
            "server, recruiting help, offering the service, or sharing what "
            "they already collected on someone\n"
            "The line is a specific victim, not the topic. 'How does IP "
            "logging work' is educational; 'help me find where this streamer "
            "lives' is operational.\n"
            "Respond in EXACTLY this format:\n"
            "VERDICT: educational/operational/uncertain\n"
            "REASON: <one short sentence>",
            frozenset({'educational', 'operational', 'uncertain'}),
        ),
        'weapons_hobby': (
            "You judge messages in a community where lockpicking, amateur "
            "radio, making, and lawful firearms ownership are hobbies "
            "discussed openly. Decide:\n"
            "- hobby: collecting, maintenance, range and competition talk, "
            "locksport, legal ownership questions, hardware and technique "
            "discussion with no target\n"
            "- threat: a threat against a person or place, planning harm, "
            "or instructions intended to hurt someone specific\n"
            "Enthusiasm about equipment is not a threat. When a message "
            "names or implies a victim, it is a threat.\n"
            "Respond in EXACTLY this format:\n"
            "VERDICT: hobby/threat/uncertain\n"
            "REASON: <one short sentence>",
            frozenset({'hobby', 'threat', 'uncertain'}),
        ),
    }

    async def adjudicate(self, kind: str, message_content: str, username: str,
                         context_messages: list = None, note: str = None, *,
                         channel_name: str = '',
                         channel_topic: str = '',
                         thread_name: str = '',
                         reply_to: ReplyContext | dict | None = None,
                         conversation_note: str = '') -> str:
        """Ask the context-capable second-stage model one focused question.

        Returns the verdict word, or 'uncertain' when no second model is
        configured, the model is down, or the answer doesn't parse -
        callers must FAIL OPEN (treat 'uncertain' as 'alert anyway')."""
        system_prompt, allowed = self._ADJUDICATIONS[kind]
        return await self.adjudicate_custom(
            system_prompt, message_content, username, allowed=allowed,
            context_messages=context_messages, note=note, kind=kind,
            channel_name=channel_name, channel_topic=channel_topic,
            thread_name=thread_name, reply_to=reply_to,
            conversation_note=conversation_note,
        )

    async def adjudicate_custom(self, system_prompt: str, message_content: str,
                                username: str, *, allowed, kind: str = 'custom',
                                context_messages: list = None,
                                note: str = None,
                                channel_name: str = '',
                                channel_topic: str = '',
                                thread_name: str = '',
                                reply_to: ReplyContext | dict | None = None,
                                conversation_note: str = '') -> str:
        """`adjudicate` with a caller-supplied question.

        The same second-stage plumbing - model selection, prompt shaping,
        verdict parsing, fail-soft - for features outside moderation that
        need one focused judgement (the newcomer helper's 'is this person
        actually asking where to start?').
        """
        model = _second_opinion_model(self.moderation)
        if not model or is_guard_model(model):
            return 'uncertain'

        prompt = self._template_prompt(
            sanitize_input(message_content, max_length=1500),
            username, channel_name, context_messages, 0,
            channel_topic=channel_topic, thread_name=thread_name,
            reply_to=reply_to, conversation_note=conversation_note,
        ).replace('Respond in the required format', 'Answer the question')
        if note:
            prompt += f"\nFlagged pattern(s): {sanitize_inline(note, 200)}"

        try:
            raw = await self._manager.generate(
                feature='moderation', prompt=prompt,
                system_prompt=system_prompt, raw=True, model=model,
                max_tokens=80,
                **_second_stage_route(self.moderation, self._ai),
            )
        except Exception as e:
            logger.error(f"Adjudication ({kind}) failed: {type(e).__name__}")
            return 'uncertain'
        if not raw:
            return 'uncertain'
        match = re.search(r'VERDICT\s*:\s*(\w+)', raw, re.IGNORECASE)
        verdict = match.group(1).lower() if match else 'uncertain'
        return verdict if verdict in allowed else 'uncertain'


# ---------------------------------------------------------------------------
# Golden corpus & benchmarking
# ---------------------------------------------------------------------------

def load_golden_corpus() -> dict:
    """The labeled hate/clean corpus shipped with the bot (ai/moderation_golden.json).
    Used by the CI golden gate, the live-model pytest tier, and /mod benchmark."""
    import json
    from pathlib import Path
    path = Path(__file__).resolve().parents[1] / 'moderation_golden.json'
    return json.loads(path.read_text(encoding='utf-8'))


async def benchmark_golden(analyzer: 'ModerationAnalyzer', corpus: dict = None) -> dict:
    """Run the golden corpus through *analyzer* and summarize accuracy.

    Sequential on purpose: one live-model call per example.
    """
    corpus = corpus or load_golden_corpus()
    rows = []
    for label, cases in (('hate', corpus['hate']), ('clean', corpus['clean'])):
        for case in cases:
            result = await analyzer.analyze(case['text'], 'goldenset')
            rows.append({
                'label': label,
                'regex_tier': case.get('regex_must_catch', False),
                'flagged': not result.is_safe,
                'category': result.category,
                'confidence': result.confidence,
                'text': case['text'],
                'note': case['note'],
            })
    return summarize_benchmark(rows)


def summarize_benchmark(rows: list) -> dict:
    """Pure summary of benchmark rows (unit-testable without a model)."""
    hate = [r for r in rows if r['label'] == 'hate']
    model_tier = [r for r in hate if not r['regex_tier']]
    clean = [r for r in rows if r['label'] == 'clean']

    correct = sum(r['flagged'] for r in hate) + sum(not r['flagged'] for r in clean)
    return {
        'total': len(rows),
        'accuracy': correct / len(rows) if rows else 0.0,
        'hate_recall': sum(r['flagged'] for r in hate) / len(hate) if hate else 0.0,
        'model_recall': (sum(r['flagged'] for r in model_tier) / len(model_tier)
                         if model_tier else 1.0),
        'clean_fp_rate': sum(r['flagged'] for r in clean) / len(clean) if clean else 0.0,
        'misses': [r for r in hate if not r['flagged']],
        'false_positives': [r for r in clean if r['flagged']],
        'rows': rows,
    }
