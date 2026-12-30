# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Tests for utils/logging_setup.py.

Logging is shared by six entry points, so the failure modes worth pinning
are the ones that are invisible until you read a week of logs: duplicated
records, a level that silently ignores the environment, and a file handler
that grows without bound.
"""

import io
import logging
import logging.handlers

import pytest

from utils.logging_setup import (
    SecretRedactionFilter,
    clear_redacted_secrets,
    configure_logging,
    describe_logging,
    register_redacted_secret,
)


@pytest.fixture(autouse=True)
def restore_root_logging():
    root = logging.getLogger()
    saved = list(root.handlers), root.level
    yield
    for handler in list(root.handlers):
        root.removeHandler(handler)
    for handler in saved[0]:
        root.addHandler(handler)
    root.setLevel(saved[1])


def _owned(root):
    return [h for h in root.handlers if getattr(h, '_penguin_logging', False)]


def test_configures_stdout_at_info_by_default(monkeypatch):
    monkeypatch.delenv('LOG_LEVEL', raising=False)
    monkeypatch.delenv('LOG_FILE', raising=False)
    logger = configure_logging('bot')

    root = logging.getLogger()
    assert root.level == logging.INFO
    assert len(_owned(root)) == 1
    assert logger.name == 'bot'


def test_repeat_calls_do_not_duplicate_handlers(monkeypatch):
    monkeypatch.delenv('LOG_FILE', raising=False)
    configure_logging('bot')
    configure_logging('bot')
    configure_logging('news_runner')
    # Every record would otherwise be emitted once per call — which is the
    # bug that made discord.py's own handler double the bot's output.
    assert len(_owned(logging.getLogger())) == 1


def test_level_comes_from_environment(monkeypatch):
    monkeypatch.setenv('LOG_LEVEL', 'debug')
    configure_logging('bot')
    assert logging.getLogger().level == logging.DEBUG


def test_nonsense_level_falls_back_to_info(monkeypatch):
    monkeypatch.setenv('LOG_LEVEL', 'chatty')
    configure_logging('bot')
    assert logging.getLogger().level == logging.INFO


def test_explicit_level_beats_environment(monkeypatch):
    monkeypatch.setenv('LOG_LEVEL', 'WARNING')
    configure_logging('news_runner', level=logging.DEBUG)
    assert logging.getLogger().level == logging.DEBUG


def test_noisy_third_party_loggers_are_quieted(monkeypatch):
    monkeypatch.delenv('LOG_FILE', raising=False)
    configure_logging('bot')
    # httpx logs a line per request; two model calls per scanned message
    # buried the moderation records underneath them.
    assert logging.getLogger('httpx').level == logging.WARNING
    assert logging.getLogger('discord.http').level == logging.WARNING


def test_log_file_gets_a_rotating_handler(monkeypatch, tmp_path):
    target = tmp_path / 'logs' / 'bot.log'
    monkeypatch.setenv('LOG_FILE', str(target))
    monkeypatch.setenv('LOG_MAX_BYTES', '2048')
    monkeypatch.setenv('LOG_BACKUPS', '3')
    configure_logging('bot')

    handlers = [h for h in _owned(logging.getLogger())
                if isinstance(h, logging.handlers.RotatingFileHandler)]
    assert len(handlers) == 1
    assert handlers[0].maxBytes == 2048
    assert handlers[0].backupCount == 3
    assert target.parent.exists()
    # stdout logging survives alongside it, so `docker logs` is never empty
    assert len(_owned(logging.getLogger())) == 2


def test_rotation_actually_caps_the_file(monkeypatch, tmp_path):
    target = tmp_path / 'bot.log'
    monkeypatch.setenv('LOG_FILE', str(target))
    monkeypatch.setenv('LOG_MAX_BYTES', '1024')
    monkeypatch.setenv('LOG_BACKUPS', '2')
    logger = configure_logging('bot')

    for i in range(200):
        logger.info('a padded line to force rotation %03d %s', i, 'x' * 60)

    rotated = sorted(p.name for p in tmp_path.iterdir())
    assert rotated == ['bot.log', 'bot.log.1', 'bot.log.2']
    for path in tmp_path.iterdir():
        assert path.stat().st_size < 4096, path


def test_unwritable_log_file_does_not_stop_startup(monkeypatch, tmp_path):
    blocker = tmp_path / 'not-a-dir'
    blocker.write_text('')
    monkeypatch.setenv('LOG_FILE', str(blocker / 'bot.log'))
    logger = configure_logging('bot')

    assert logger.name == 'bot'
    assert len(_owned(logging.getLogger())) == 1  # stdout only, still running


def test_describe_logging_names_the_sinks(monkeypatch, tmp_path):
    monkeypatch.setenv('LOG_FILE', str(tmp_path / 'bot.log'))
    monkeypatch.setenv('LOG_MAX_BYTES', str(5 * 1024 * 1024))
    monkeypatch.setenv('LOG_BACKUPS', '4')
    configure_logging('bot')

    summary = describe_logging()
    assert 'level=INFO' in summary
    assert 'stdout' in summary
    assert 'rotate 5MB x4' in summary


# -- SecretRedactionFilter --------------------------------------------------

def test_redaction_filter_scrubs_msg_args_and_tracebacks(monkeypatch, tmp_path):
    clear_redacted_secrets()
    try:
        dummy_value = 'dummy-redaction-sample-999'
        placeholder = '[API_KEY:deadbeef]'
        assert register_redacted_secret(dummy_value, placeholder) is True
        # Short strings (< 8 chars) are refused so normal words are never scrubbed.
        assert register_redacted_secret('short77', '[API_KEY:nope]') is False

        log_path = tmp_path / 'redacted.log'
        monkeypatch.setenv('LOG_FILE', str(log_path))
        logger = configure_logging('test.redaction', level=logging.DEBUG)

        # Attach a StringIO stream handler with the filter to capture stream output too.
        buf = io.StringIO()
        stream_handlers = [
            h for h in _owned(logging.getLogger())
            if isinstance(h, logging.StreamHandler)
            and not isinstance(h, logging.handlers.RotatingFileHandler)
        ]
        assert len(stream_handlers) == 1
        stream_handlers[0].stream = buf

        # Direct string message
        logger.error('direct sample: %s', dummy_value)
        # Pre-formatted string message
        logger.error(f'inline sample: {dummy_value}')
        # %-style args (tuple)
        logger.warning('arg sample: %s count=%d', dummy_value, 42)
        # %-style mapping args
        logger.info('mapping sample: %(k)s', {'k': dummy_value})
        # Non-string object msg (exception passed directly)
        logger.error(RuntimeError(f'obj sample {dummy_value}'))
        # Exception traceback containing the dummy value
        try:
            raise ValueError(f'boom with {dummy_value}')
        except ValueError:
            logger.exception('request failed')

        for handler in _owned(logging.getLogger()):
            handler.flush()

        file_text = log_path.read_text(encoding='utf-8')
        stream_text = buf.getvalue()
        for output in (file_text, stream_text):
            assert dummy_value not in output
            assert output.count(placeholder) >= 6
            assert 'short77' not in output
    finally:
        clear_redacted_secrets()


def test_redaction_filter_handles_malformed_format_args_and_non_strings():
    clear_redacted_secrets()
    try:
        secret = 'another-secret-value-1234'
        register_redacted_secret(secret, '[API_KEY:12345678]')
        flt = SecretRedactionFilter()

        # Mismatched format string + args (including non-string Exception objects) must scrub safely.
        weird = logging.LogRecord(
            'test', logging.ERROR, __file__, 1, 'bad %d %s',
            (secret, ValueError(f'inner {secret}'), {'nested': secret}, object()), None
        )
        assert flt.filter(weird) is True
        assert secret not in repr(weird.args)

        # Non-string record.msg paired with mismatched args (raises TypeError in getMessage()).
        weird_msg = logging.LogRecord(
            'test', logging.ERROR, __file__, 1, RuntimeError(f'msg {secret}'), ('extra',), None
        )
        assert flt.filter(weird_msg) is True
        assert secret not in repr(weird_msg.msg)

        # Unreferenced mapping keys in record.args are scrubbed even when formatted output is clean.
        unreferenced = logging.LogRecord(
            'test', logging.INFO, __file__, 1, 'ok %(safe)s',
            {'safe': 'hello', 'hidden': secret}, None
        )
        assert flt.filter(unreferenced) is True
        assert secret not in repr(unreferenced.args)

        # Pre-populated exc_text alongside exc_info clears exc_info when secret is present.
        try:
            raise ValueError(f'exc {secret}')
        except ValueError:
            import sys
            exc_info = sys.exc_info()
        with_both = logging.LogRecord(
            'test', logging.ERROR, __file__, 1, 'ok', (), exc_info
        )
        with_both.exc_text = f'Traceback: {secret}'
        with_both.stack_info = f'Stack: {secret}'
        assert flt.filter(with_both) is True
        assert secret not in with_both.exc_text
        assert secret not in with_both.stack_info
        assert with_both.exc_info is None
        assert '[API_KEY:12345678]' in with_both.exc_text
        assert '[API_KEY:12345678]' in with_both.stack_info

        # URL-encoded variant and literal % across two filter passes stay safe.
        special_secret = 'key+with/chars=999'
        register_redacted_secret(special_secret, '[API_KEY:87654321]')
        pct_rec = logging.LogRecord(
            'test', logging.WARNING, __file__, 1,
            '100%% leak %s and key%2Bwith%2Fchars%3D999', (special_secret,), None
        )
        assert flt.filter(pct_rec) is True
        assert flt.filter(pct_rec) is True  # idempotent second handler pass
        msg = pct_rec.getMessage()
        assert special_secret not in msg
        assert 'key%2Bwith' not in msg
        assert msg.count('[API_KEY:87654321]') == 2
        assert '100%' in msg
    finally:
        clear_redacted_secrets()
