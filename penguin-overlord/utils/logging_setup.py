# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""One logging configuration for every entry point.

The bot and the five one-shot runners each used to call `basicConfig`
themselves, at different levels (news_runner defaulted to DEBUG), and
`bot.run()` additionally installed discord.py's own root handler on top —
so every `discord.*` record was emitted twice. This module replaces all of
that with a single `configure_logging()` call.

Rotation is handled in two places, deliberately:

- **Container (normal deployment):** the Docker json-file driver rotates,
  configured on the `docker run` in the systemd unit and in
  docker-compose.yml. Logs stay in `docker logs` / journald where the rest
  of the host's logs are.
- **Bare metal or when you want a file:** set `LOG_FILE` and a
  `RotatingFileHandler` takes over the same rotation job in-process.

Never both by accident: a file handler is added only when `LOG_FILE` is
set, and stdout logging always stays on so `docker logs` is never empty.
"""

from collections.abc import Mapping
import logging
import logging.handlers
from pathlib import Path
import threading
import traceback
from urllib.parse import quote

from utils.config import LoggingConfig, load_logging_config

# Third-party loggers that are useful at WARNING and pure noise at INFO.
# httpx logs a line per request: with two model calls per scanned message
# that buried the bot's own records in the moderation logs.
_NOISY = {
    'httpx': logging.WARNING,
    'httpcore': logging.WARNING,
    'urllib3': logging.WARNING,
    'aiohttp.access': logging.WARNING,
    'asyncio': logging.WARNING,
    'discord.http': logging.WARNING,
    'discord.state': logging.WARNING,
    'websockets': logging.WARNING,
}

_FORMAT = '%(asctime)s %(levelname)-8s %(name)s: %(message)s'
_DATEFMT = '%Y-%m-%d %H:%M:%S'

# Marks the handlers this module owns, so repeat calls replace their own
# work instead of stacking duplicates on top of it.
_OWNED = '_penguin_logging'

# Minimum secret length registered for redaction so short tokens or common
# words can never corrupt ordinary log output.
MIN_REDACTED_SECRET_LEN = 8

_redaction_lock = threading.Lock()
_redacted_secrets: dict[str, str] = {}
_redacted_pairs: tuple[tuple[str, str], ...] = ()


def _rebuild_redacted_pairs_unlocked() -> None:
    global _redacted_pairs
    _redacted_pairs = tuple(
        sorted(_redacted_secrets.items(), key=lambda kv: len(kv[0]), reverse=True)
    )


def register_redacted_secret(secret: str, placeholder: str) -> bool:
    """Register a secret string to be scrubbed from all log output.

    Thread-safe. Ignores non-strings and values shorter than
    MIN_REDACTED_SECRET_LEN. Also registers a URL-encoded copy when encoding
    changes the string, so query-string or header leaks are still redacted.
    """
    if not isinstance(secret, str) or not isinstance(placeholder, str):
        return False
    if len(secret) < MIN_REDACTED_SECRET_LEN or not placeholder:
        return False
    encoded = quote(secret, safe='')
    with _redaction_lock:
        _redacted_secrets[secret] = placeholder
        if encoded != secret and len(encoded) >= MIN_REDACTED_SECRET_LEN:
            _redacted_secrets[encoded] = placeholder
        _rebuild_redacted_pairs_unlocked()
    return True


def clear_redacted_secrets() -> None:
    """Clear all registered redaction secrets (primarily for tests)."""
    with _redaction_lock:
        _redacted_secrets.clear()
        _rebuild_redacted_pairs_unlocked()


def _scrub_text(text: str, pairs: tuple[tuple[str, str], ...]) -> str:
    for secret, placeholder in pairs:
        if secret in text:
            text = text.replace(secret, placeholder)
    return text


def _contains_any_secret(text: str, pairs: tuple[tuple[str, str], ...]) -> bool:
    return any(secret in text for secret, _ in pairs)


def _scrub_obj(obj, pairs: tuple[tuple[str, str], ...]):
    if isinstance(obj, str):
        return _scrub_text(obj, pairs)
    if isinstance(obj, tuple):
        return tuple(_scrub_obj(item, pairs) for item in obj)
    if isinstance(obj, list):
        return [_scrub_obj(item, pairs) for item in obj]
    if isinstance(obj, Mapping):
        return {
            _scrub_obj(k, pairs): _scrub_obj(v, pairs)
            for k, v in obj.items()
        }
    try:
        as_str = str(obj)
    except Exception:
        as_str = ''
    if as_str and _contains_any_secret(as_str, pairs):
        return _scrub_text(as_str, pairs)
    try:
        as_repr = repr(obj)
    except Exception:
        as_repr = ''
    if as_repr and _contains_any_secret(as_repr, pairs):
        return _scrub_text(as_repr, pairs)
    return obj


class SecretRedactionFilter(logging.Filter):
    """Thread-safe logging filter that scrubs registered secrets in place."""

    def filter(self, record: logging.LogRecord) -> bool:
        with _redaction_lock:
            pairs = _redacted_pairs
        if not pairs:
            return True

        try:
            formatted = record.getMessage()
        except Exception:
            record.msg = _scrub_obj(record.msg, pairs)
            if record.args:
                record.args = _scrub_obj(record.args, pairs)
        else:
            scrubbed = _scrub_text(formatted, pairs)
            if scrubbed != formatted:
                record.msg = scrubbed
                record.args = None
            elif isinstance(record.args, Mapping):
                # Scrub unreferenced mapping entries so structured handlers cannot leak them.
                record.args = _scrub_obj(record.args, pairs)

        has_exc_info = (
            isinstance(record.exc_info, tuple)
            and len(record.exc_info) == 3
            and record.exc_info[0] is not None
        )
        if isinstance(record.exc_text, str) and record.exc_text:
            scrubbed_exc_text = _scrub_text(record.exc_text, pairs)
            if scrubbed_exc_text != record.exc_text:
                record.exc_text = scrubbed_exc_text
                record.exc_info = None
            elif has_exc_info:
                try:
                    raw_exc = ''.join(traceback.format_exception(*record.exc_info))
                except Exception:
                    raw_exc = ''
                if raw_exc and _contains_any_secret(raw_exc, pairs):
                    record.exc_info = None
        elif has_exc_info:
            try:
                formatted_exc = ''.join(traceback.format_exception(*record.exc_info)).rstrip('\n')
            except Exception:
                formatted_exc = None
            if formatted_exc:
                scrubbed_exc = _scrub_text(formatted_exc, pairs)
                if scrubbed_exc != formatted_exc:
                    record.exc_text = scrubbed_exc
                    record.exc_info = None

        if isinstance(record.stack_info, str) and record.stack_info:
            record.stack_info = _scrub_text(record.stack_info, pairs)

        return True

def configure_logging(component: str = 'penguin', *, level: int = None,
                      settings: LoggingConfig = None) -> logging.Logger:
    """Install stdout logging (plus a rotating file when LOG_FILE is set).

    Env (parsed by utils.config; see LoggingConfig):
        LOG_LEVEL     root level, default INFO (DEBUG/INFO/WARNING/...)
        LOG_FILE      path to also write to; enables in-process rotation
        LOG_MAX_BYTES rotate at this size, default 10 MB
        LOG_BACKUPS   keep this many rotated files, default 5

    `settings` is normally omitted: this runs before load_config() so the
    config error itself has somewhere to go, and load_logging_config()
    falls back to defaults for anything malformed (load_config() then
    reports the bad value properly). Pass `settings` to reuse a loaded
    Config instead.

    Returns the component's logger. Safe to call more than once.
    """
    if settings is None:
        settings = load_logging_config()

    root = logging.getLogger()
    for handler in [h for h in root.handlers if getattr(h, _OWNED, False)]:
        root.removeHandler(handler)
        handler.close()

    root.setLevel(level if level is not None else settings.level)
    formatter = logging.Formatter(_FORMAT, datefmt=_DATEFMT)
    redactor = SecretRedactionFilter()

    stream = logging.StreamHandler()
    stream.setFormatter(formatter)
    stream.addFilter(redactor)
    setattr(stream, _OWNED, True)
    root.addHandler(stream)

    log_file = settings.file
    if log_file:
        try:
            Path(log_file).parent.mkdir(parents=True, exist_ok=True)
            file_handler = logging.handlers.RotatingFileHandler(
                log_file,
                maxBytes=settings.max_bytes,
                backupCount=settings.backups,
                encoding='utf-8',
            )
            file_handler.setFormatter(formatter)
            file_handler.addFilter(redactor)
            setattr(file_handler, _OWNED, True)
            root.addHandler(file_handler)
        except OSError as e:
            # An unwritable LOG_FILE must never stop the bot from starting;
            # stdout logging is already in place to carry the complaint.
            root.warning('LOG_FILE %s is not writable (%s) — stdout only', log_file, e)

    for name, noisy_level in _NOISY.items():
        logging.getLogger(name).setLevel(noisy_level)

    return logging.getLogger(component)


def describe_logging() -> str:
    """One-line summary for the startup banner."""
    root = logging.getLogger()
    sinks = ['stdout']
    for handler in root.handlers:
        if isinstance(handler, logging.handlers.RotatingFileHandler):
            sinks.append(f'{handler.baseFilename} '
                         f'(rotate {handler.maxBytes // (1024 * 1024)}MB x{handler.backupCount})')
    return f"level={logging.getLevelName(root.level)} sinks={', '.join(sinks)}"
