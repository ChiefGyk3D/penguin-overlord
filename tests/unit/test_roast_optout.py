# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Tests for offline per-guild roast opt-out store and /roast_exemption."""

import json
import os
import types

import pytest
from discord import app_commands

from cogs.arch_banter import ArchBanter
from cogs.skid_detector import SkidDetector
from tests.conftest import bot_with_config
from utils import roast_optout as mod
from utils.roast_optout import (
    DISCORD_MESSAGE_MAX_LEN,
    ROAST_EXEMPTION_FOOTER,
    ROAST_OPTOUT_FILENAME,
    RoastOptOutStore,
    format_roast_message,
    get_roast_optout_status,
    is_roast_exempt,
    reset_roast_optout_cache,
    set_roast_exempt,
    toggle_roast_exempt,
)


@pytest.fixture(autouse=True)
def _clean_optout_cache(monkeypatch, tmp_path):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    reset_roast_optout_cache()
    yield
    reset_roast_optout_cache()


def _make_interaction(
    user_id: int = 100,
    guild_id: int | None = 1000,
    *,
    bot: bool = False,
    moderate_members: bool = False,
    manage_guild: bool = False,
    administrator: bool = False,
):
    sent = []

    async def send_message(content, **kwargs):
        sent.append((content, kwargs))

    perms = types.SimpleNamespace(
        moderate_members=moderate_members,
        manage_guild=manage_guild,
        administrator=administrator,
    )
    guild = types.SimpleNamespace(id=guild_id) if guild_id is not None else None
    user = types.SimpleNamespace(
        id=user_id,
        bot=bot,
        mention=f"<@{user_id}>",
        guild=guild,
        guild_permissions=perms,
    )
    interaction = types.SimpleNamespace(
        guild=guild,
        user=user,
        response=types.SimpleNamespace(send_message=send_message),
    )
    interaction.sent = sent
    return interaction


def _make_member(user_id: int, guild_id: int = 1000, *, bot: bool = False):
    return types.SimpleNamespace(
        id=user_id,
        bot=bot,
        mention=f"<@{user_id}>",
        guild=types.SimpleNamespace(id=guild_id),
    )


def _make_banter_message(content, user_id, *, guild_id=1, channel_id=2, message_id=None, reference=None, send_id=None):
    sent = []
    next_id = [send_id]

    async def send(text, **kw):
        sent.append((text, kw))
        if next_id[0] is not None:
            mid = next_id[0]
            next_id[0] += 1
            return types.SimpleNamespace(id=mid, content=text)
        return None

    author = types.SimpleNamespace(
        id=user_id,
        bot=False,
        name=f"u{user_id}",
        display_name=f"u{user_id}",
        mention=f"<@{user_id}>",
    )
    msg = types.SimpleNamespace(
        id=message_id,
        content=content,
        author=author,
        guild=types.SimpleNamespace(id=guild_id, name="g"),
        channel=types.SimpleNamespace(id=channel_id, name="general", send=send),
        reference=reference,
        mentions=[],
        role_mentions=[],
        channel_mentions=[],
    )
    msg.sent = sent
    return msg


def _make_skid_message(content, user_id, *, guild_id=1):
    replies = []

    async def reply(text, **kw):
        replies.append((text, kw))

    author = types.SimpleNamespace(id=user_id, bot=False, mention=f"<@{user_id}>", display_name=f"u{user_id}")
    msg = types.SimpleNamespace(
        content=content,
        author=author,
        reply=reply,
        guild=types.SimpleNamespace(id=guild_id),
    )
    msg.replies = replies
    return msg


# -- Persistent offline store tests ------------------------------------------


def test_store_persists_across_reload_isolates_guilds_and_stores_no_pii(tmp_path):
    path = tmp_path / ROAST_OPTOUT_FILENAME

    assert is_roast_exempt(111, 42, path=path) is False
    assert set_roast_exempt(111, 42, True, path=path) is True
    assert set_roast_exempt(111, 99, True, path=path) is True
    assert set_roast_exempt(222, 42, True, path=path) is True

    # Reload from scratch via cache reset
    reset_roast_optout_cache()
    assert is_roast_exempt(111, 42, path=path) is True
    assert is_roast_exempt(111, 99, path=path) is True
    assert is_roast_exempt(222, 42, path=path) is True
    assert is_roast_exempt(222, 99, path=path) is False
    assert is_roast_exempt(333, 42, path=path) is False

    # Inspect raw JSON: strictly {"guilds": {"<id>": [<int>, ...]}} with zero PII
    raw = json.loads(path.read_text(encoding="utf-8"))
    assert raw == {"guilds": {"111": [42, 99], "222": [42]}}

    # Opting back in removes empty guild keys cleanly
    assert set_roast_exempt(222, 42, False, path=path) is True
    reset_roast_optout_cache()
    assert is_roast_exempt(222, 42, path=path) is False
    assert is_roast_exempt(111, 42, path=path) is True
    raw_after = json.loads(path.read_text(encoding="utf-8"))
    assert raw_after == {"guilds": {"111": [42, 99]}}


def test_toggle_persists_and_flips_state(tmp_path):
    path = tmp_path / ROAST_OPTOUT_FILENAME

    state1, saved1 = toggle_roast_exempt(500, 77, path=path)
    assert (state1, saved1) == (True, True)
    assert is_roast_exempt(500, 77, path=path) is True

    reset_roast_optout_cache()
    state2, saved2 = toggle_roast_exempt(500, 77, path=path)
    assert (state2, saved2) == (False, True)
    assert is_roast_exempt(500, 77, path=path) is False


def test_save_failure_returns_false_and_keeps_in_memory_state_unchanged(monkeypatch, tmp_path):
    path = tmp_path / ROAST_OPTOUT_FILENAME
    store = RoastOptOutStore()

    monkeypatch.setattr(mod, "save_json_state", lambda _p, _d: False)
    assert store.set_exempt(10, 20, True, path=path) is False
    assert store.is_exempt(10, 20, path=path) is False

    state, saved = store.toggle_exempt(10, 20, path=path)
    assert (state, saved) == (False, False)
    assert store.is_exempt(10, 20, path=path) is False


def test_dir_fsync_failure_returns_false(monkeypatch, tmp_path):
    path = tmp_path / ROAST_OPTOUT_FILENAME
    store = RoastOptOutStore()

    monkeypatch.setattr(mod, "_fsync_directory", lambda _d: False)
    assert store.set_exempt(10, 20, True, path=path) is False


def test_corrupt_json_wrong_schema_and_malformed_entries_fail_closed_and_recover_on_restore(tmp_path, caplog):
    path = tmp_path / ROAST_OPTOUT_FILENAME
    path.write_text("{not valid json", encoding="utf-8")

    # Corrupt JSON -> forensic snapshot written, corrupt file left in place, fails closed
    with caplog.at_level("ERROR"):
        assert get_roast_optout_status(10, 42, path=path) == (True, False)
    assert is_roast_exempt(10, 42, path=path) is True
    assert set_roast_exempt(10, 42, False, path=path) is False
    assert toggle_roast_exempt(10, 42, path=path) == (True, False)
    assert path.exists()  # stays in place so restarts also fail closed
    snapshots = list(tmp_path.glob(f"{ROAST_OPTOUT_FILENAME}.corrupt-*"))
    assert len(snapshots) == 1  # repeated checks do not spam duplicate snapshots
    assert snapshots[0].read_text(encoding="utf-8") == "{not valid json"

    # Simulated restart before restore STILL fails closed
    reset_roast_optout_cache()
    assert get_roast_optout_status(10, 42, path=path) == (True, False)

    # Unlinking the corrupt file before copying a valid replacement MUST stay fail-closed!
    path.unlink()
    assert get_roast_optout_status(10, 42, path=path) == (True, False)
    assert set_roast_exempt(10, 42, False, path=path) is False

    # Operator restores a valid file at the same path -> immediately recovers without restart!
    path.write_text('{"guilds": {"10": [42]}}', encoding="utf-8")
    assert get_roast_optout_status(10, 42, path=path) == (True, True)
    assert get_roast_optout_status(10, 99, path=path) == (False, True)

    # Valid JSON but wrong top-level schema -> fail-closed
    path.write_text('{"guilds": "wrong-type"}', encoding="utf-8")
    assert get_roast_optout_status(10, 42, path=path) == (True, False)

    # Literal JSON null -> fail-closed
    path.write_text("null", encoding="utf-8")
    assert get_roast_optout_status(10, 42, path=path) == (True, False)

    # Malformed user entry (string "42" instead of int) -> fail-closed (never silently drop user 42!)
    path.write_text('{"guilds": {"10": ["42"]}}', encoding="utf-8")
    assert get_roast_optout_status(10, 42, path=path) == (True, False)

    # Non-ASCII superscript digit guild key -> fail-closed without raising ValueError
    path.write_text('{"guilds": {"\u00b2": [1]}}', encoding="utf-8")
    assert get_roast_optout_status(2, 1, path=path) == (True, False)


def test_fifo_target_fails_closed_without_blocking(tmp_path):
    if not hasattr(os, "mkfifo"):
        pytest.skip("mkfifo not supported on this platform")
    fifo = tmp_path / ROAST_OPTOUT_FILENAME
    os.mkfifo(fifo)

    # Must return immediately via O_NONBLOCK and fail closed (never block event loop)
    assert get_roast_optout_status(10, 42, path=fifo) == (True, False)
    assert set_roast_exempt(10, 42, False, path=fifo) is False
    assert toggle_roast_exempt(10, 42, path=fifo) == (True, False)


def test_symlink_target_fails_closed_and_recovers_after_operator_restores_real_file(tmp_path):
    real = tmp_path / "real.json"
    real.write_text('{"guilds": {"10": [20]}}', encoding="utf-8")
    link = tmp_path / ROAST_OPTOUT_FILENAME
    os.symlink(real, link)

    # Symlink -> fails closed (is_exempt=True, writes refused)
    assert get_roast_optout_status(10, 20, path=link) == (True, False)
    assert get_roast_optout_status(10, 99, path=link) == (True, False)
    assert set_roast_exempt(10, 20, False, path=link) is False
    assert toggle_roast_exempt(10, 20, path=link) == (True, False)

    # Once an operator replaces the symlink with a real file, reads reload it cleanly
    link.unlink()
    link.write_text('{"guilds": {"10": [20]}}', encoding="utf-8")
    assert get_roast_optout_status(10, 20, path=link) == (True, True)
    assert get_roast_optout_status(10, 99, path=link) == (False, True)


def test_cached_store_revalidates_on_external_replacement_without_cache_reset(tmp_path):
    path = tmp_path / ROAST_OPTOUT_FILENAME

    # 1. Start with missing file (cached as empty)
    assert get_roast_optout_status(10, 42, path=path) == (False, True)

    # 2. Externally create valid file with user 42 -> detected immediately without cache reset
    path.write_text('{"guilds": {"10": [42]}}', encoding="utf-8")
    assert get_roast_optout_status(10, 42, path=path) == (True, True)
    assert get_roast_optout_status(10, 99, path=path) == (False, True)

    # 3. Replace cached valid file with a symlink -> immediately fails closed!
    real = tmp_path / "other.json"
    real.write_text('{"guilds": {}}', encoding="utf-8")
    path.unlink()
    os.symlink(real, path)
    assert get_roast_optout_status(10, 42, path=path) == (True, False)
    assert get_roast_optout_status(10, 99, path=path) == (True, False)

    # 4. Replace symlink with corrupt file -> forensic snapshot written and fails closed!
    path.unlink()
    path.write_text("{corrupt", encoding="utf-8")
    assert get_roast_optout_status(10, 42, path=path) == (True, False)
    assert path.exists()

    # 5. Restore valid file -> immediately recovers with updated opt-outs!
    path.write_text('{"guilds": {"10": [42, 77]}}', encoding="utf-8")
    assert get_roast_optout_status(10, 77, path=path) == (True, True)
    assert get_roast_optout_status(10, 99, path=path) == (False, True)


@pytest.mark.parametrize("bad_id", [0, -5, True, False, "123", None])
def test_invalid_ids_raise_value_error(bad_id, tmp_path):
    path = tmp_path / ROAST_OPTOUT_FILENAME
    with pytest.raises(ValueError):
        is_roast_exempt(bad_id, 1, path=path)
    with pytest.raises(ValueError):
        set_roast_exempt(1, bad_id, True, path=path)


def test_format_roast_message_appends_footer_and_caps_at_2000_chars():
    short = format_roast_message("<@1> nice rice")
    assert short == f"<@1> nice rice{ROAST_EXEMPTION_FOOTER}"
    assert "\u2014" not in ROAST_EXEMPTION_FOOTER
    assert "\u2013" not in ROAST_EXEMPTION_FOOTER

    huge = format_roast_message("<@1> " + ("a" * 2500))
    assert len(huge) <= DISCORD_MESSAGE_MAX_LEN
    assert huge.endswith(ROAST_EXEMPTION_FOOTER)
    assert "..." in huge


# -- Reboot persistence across fresh cog instances ---------------------------


async def test_opt_out_persists_offline_across_simulated_reboots(monkeypatch, tmp_path):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setattr("cogs.arch_banter.random.random", lambda: 0.99)
    guild_id = 7777
    user_id = 8888

    # Before reboot: user runs /roast_exemption action:opt_out on initial cog instance
    cog_before = ArchBanter(bot=bot_with_config(ARCH_BANTER_LLM="false"))
    ix_out = _make_interaction(user_id=user_id, guild_id=guild_id)
    await cog_before.roast_exemption.callback(
        cog_before, ix_out, action=app_commands.Choice(name="Opt out", value="opt_out")
    )
    persisted_file = tmp_path / ROAST_OPTOUT_FILENAME
    assert persisted_file.is_file()
    assert json.loads(persisted_file.read_text(encoding="utf-8")) == {"guilds": {str(guild_id): [user_id]}}

    # Simulate full bot/host reboot: wipe in-memory cache and construct brand-new cogs
    reset_roast_optout_cache()
    banter_after = ArchBanter(
        bot=bot_with_config(
            ARCH_BANTER_LLM="false",
            ARCH_BANTER_COOLDOWN_SECONDS="0",
            ARCH_BANTER_CHANNEL_COOLDOWN_SECONDS="0",
            ARCH_BANTER_COMEBACK_CHANCE="1.0",
            ARCH_BANTER_COMEBACK_USER_COOLDOWN_SECONDS="0",
            ARCH_BANTER_COMEBACK_CHANNEL_COOLDOWN_SECONDS="0",
        )
    )
    skid_after = SkidDetector(
        bot=bot_with_config(
            SKID_DETECTOR_ENABLED="true",
            SKID_FIRE_CHANCE="1.0",
            SKID_COOLDOWN_SECONDS="180",
        )
    )

    # Track a bot roast in channel 55 so we can also verify comeback skipping after reboot
    banter_after._track_roast_message(types.SimpleNamespace(id=9901), "arch", 55, "old roast", 100.0)
    monkeypatch.setattr("cogs.arch_banter.time.monotonic", lambda: 105.0)

    # Opted-out user stays exempt for Arch, NixOS, Omarchy, comebacks, and Skid Detector
    for text in ("i use arch btw", "finally installed NixOS", "switched to omarchy"):
        m = _make_banter_message(text, user_id=user_id, guild_id=guild_id, channel_id=55)
        await banter_after.on_message(m)
        assert m.sent == []

    m_cb = _make_banter_message(
        "hey!",
        user_id=user_id,
        guild_id=guild_id,
        channel_id=55,
        reference=types.SimpleNamespace(message_id=9901, channel_id=55, type=None),
    )
    await banter_after.on_message(m_cb)
    assert m_cb.sent == []

    m_skid = _make_skid_message("teach me to hack", user_id=user_id, guild_id=guild_id)
    await skid_after.on_message(m_skid)
    assert m_skid.replies == []
    assert user_id not in skid_after._last

    # Opt back in, simulate a SECOND reboot, and verify all roasters fire again
    ix_in = _make_interaction(user_id=user_id, guild_id=guild_id)
    await banter_after.roast_exemption.callback(
        banter_after, ix_in, action=app_commands.Choice(name="Opt in", value="opt_in")
    )
    reset_roast_optout_cache()
    banter_reboot2 = ArchBanter(
        bot=bot_with_config(
            ARCH_BANTER_LLM="false",
            ARCH_BANTER_COOLDOWN_SECONDS="0",
            ARCH_BANTER_CHANNEL_COOLDOWN_SECONDS="0",
            ARCH_BANTER_COMEBACK_CHANCE="1.0",
            ARCH_BANTER_COMEBACK_USER_COOLDOWN_SECONDS="0",
            ARCH_BANTER_COMEBACK_CHANNEL_COOLDOWN_SECONDS="0",
        )
    )
    skid_reboot2 = SkidDetector(
        bot=bot_with_config(
            SKID_DETECTOR_ENABLED="true",
            SKID_FIRE_CHANCE="1.0",
            SKID_COOLDOWN_SECONDS="0",
        )
    )

    for text in ("i use arch btw", "finally installed NixOS", "switched to omarchy"):
        m = _make_banter_message(text, user_id=user_id, guild_id=guild_id, channel_id=55, send_id=9910)
        await banter_reboot2.on_message(m)
        assert len(m.sent) == 1
        assert m.sent[0][0].endswith(ROAST_EXEMPTION_FOOTER)

    m_cb2 = _make_banter_message(
        "oh come on",
        user_id=user_id,
        guild_id=guild_id,
        channel_id=55,
        reference=types.SimpleNamespace(message_id=9910, channel_id=55, type=None),
    )
    await banter_reboot2.on_message(m_cb2)
    assert len(m_cb2.sent) == 1
    assert m_cb2.sent[0][0].endswith(ROAST_EXEMPTION_FOOTER)

    m_skid2 = _make_skid_message("teach me to hack", user_id=user_id, guild_id=guild_id)
    await skid_reboot2.on_message(m_skid2)
    assert len(m_skid2.replies) == 1
    assert m_skid2.replies[0][0].endswith(ROAST_EXEMPTION_FOOTER)


# -- /roast_exemption slash command tests ------------------------------------


async def test_slash_roast_exemption_toggle_opt_out_opt_in_and_status(tmp_path):
    cog = ArchBanter(bot=types.SimpleNamespace())

    # Default (no action) toggles opt-in -> opt-out
    ix1 = _make_interaction(user_id=501, guild_id=9001)
    await cog.roast_exemption.callback(cog, ix1)
    assert len(ix1.sent) == 1
    text1, kw1 = ix1.sent[0]
    assert kw1["ephemeral"] is True
    assert "opted out" in text1.lower()
    assert "Skid Detector" in text1
    assert is_roast_exempt(9001, 501) is True

    # Status reports opted out
    ix_stat = _make_interaction(user_id=501, guild_id=9001)
    await cog.roast_exemption.callback(cog, ix_stat, action=app_commands.Choice(name="Status", value="status"))
    text_s, kw_s = ix_stat.sent[0]
    assert kw_s["ephemeral"] is True
    assert "currently opted out" in text_s.lower()

    # Explicit opt_in re-enables roasts
    ix_in = _make_interaction(user_id=501, guild_id=9001)
    await cog.roast_exemption.callback(cog, ix_in, action=app_commands.Choice(name="Opt in", value="opt_in"))
    text_in, kw_in = ix_in.sent[0]
    assert kw_in["ephemeral"] is True
    assert "opted back in" in text_in.lower()
    assert is_roast_exempt(9001, 501) is False

    # Explicit opt_out disables again
    ix_out = _make_interaction(user_id=501, guild_id=9001)
    await cog.roast_exemption.callback(cog, ix_out, action=app_commands.Choice(name="Opt out", value="opt_out"))
    text_out, kw_out = ix_out.sent[0]
    assert kw_out["ephemeral"] is True
    assert "opted out" in text_out.lower()
    assert is_roast_exempt(9001, 501) is True


async def test_slash_roast_exemption_restricts_member_param_to_moderators():
    cog = ArchBanter(bot=types.SimpleNamespace())
    target = _make_member(user_id=602, guild_id=9002)

    # Non-mod cannot opt out or inspect another member
    for act in ("toggle", "opt_out", "status"):
        non_mod = _make_interaction(user_id=601, guild_id=9002)
        await cog.roast_exemption.callback(cog, non_mod, action=app_commands.Choice(name=act, value=act), member=target)
        text, kw = non_mod.sent[0]
        assert kw["ephemeral"] is True
        assert "moderator" in text.lower()
        assert is_roast_exempt(9002, 602) is False

    # Mod with moderate_members CAN opt out another member
    mod_ix = _make_interaction(user_id=600, guild_id=9002, moderate_members=True)
    await cog.roast_exemption.callback(
        cog, mod_ix, action=app_commands.Choice(name="Opt out", value="opt_out"), member=target
    )
    text_m, kw_m = mod_ix.sent[0]
    assert kw_m["ephemeral"] is True
    assert "<@602>" in text_m
    assert is_roast_exempt(9002, 602) is True

    # Mod with manage_guild CAN opt that member back in
    mod_ix2 = _make_interaction(user_id=603, guild_id=9002, manage_guild=True)
    await cog.roast_exemption.callback(
        cog, mod_ix2, action=app_commands.Choice(name="Opt in", value="opt_in"), member=target
    )
    assert is_roast_exempt(9002, 602) is False

    # Mod with administrator CAN toggle
    mod_ix3 = _make_interaction(user_id=604, guild_id=9002, administrator=True)
    await cog.roast_exemption.callback(cog, mod_ix3, member=target)
    assert is_roast_exempt(9002, 602) is True


async def test_slash_roast_exemption_rejects_bots_dms_and_reports_save_failure(monkeypatch):
    cog = ArchBanter(bot=types.SimpleNamespace())

    # Bot target rejected cleanly
    mod_ix = _make_interaction(user_id=700, guild_id=9003, administrator=True)
    bot_member = _make_member(user_id=701, guild_id=9003, bot=True)
    await cog.roast_exemption.callback(cog, mod_ix, member=bot_member)
    text_b, kw_b = mod_ix.sent[0]
    assert kw_b["ephemeral"] is True
    assert "bot" in text_b.lower()
    assert is_roast_exempt(9003, 701) is False

    # DM rejected cleanly
    dm_ix = _make_interaction(user_id=702, guild_id=None)
    await cog.roast_exemption.callback(cog, dm_ix)
    assert dm_ix.sent[0][1]["ephemeral"] is True
    assert "server" in dm_ix.sent[0][0].lower()

    # Failed save never tells the user it succeeded
    monkeypatch.setattr(mod, "save_json_state", lambda _p, _d: False)
    fail_ix = _make_interaction(user_id=703, guild_id=9003)
    await cog.roast_exemption.callback(cog, fail_ix, action=app_commands.Choice(name="Opt out", value="opt_out"))
    text_f, kw_f = fail_ix.sent[0]
    assert kw_f["ephemeral"] is True
    assert "could not save" in text_f.lower()
    assert is_roast_exempt(9003, 703) is False


async def test_slash_roast_exemption_rejects_cross_guild_and_guildless_member():
    cog = ArchBanter(bot=types.SimpleNamespace())

    mod_ix = _make_interaction(user_id=710, guild_id=9004, administrator=True)
    wrong_guild_member = _make_member(user_id=711, guild_id=9999)
    await cog.roast_exemption.callback(cog, mod_ix, member=wrong_guild_member)
    assert mod_ix.sent[0][1]["ephemeral"] is True
    assert "does not belong" in mod_ix.sent[0][0].lower()
    assert is_roast_exempt(9004, 711) is False

    mod_ix2 = _make_interaction(user_id=710, guild_id=9004, administrator=True)
    guildless_user = types.SimpleNamespace(id=712, bot=False, mention="<@712>", guild=None)
    await cog.roast_exemption.callback(cog, mod_ix2, member=guildless_user)
    assert mod_ix2.sent[0][1]["ephemeral"] is True
    assert "does not belong" in mod_ix2.sent[0][0].lower()
    assert is_roast_exempt(9004, 712) is False


async def test_mid_flight_opt_out_suppresses_roast_and_rolls_back_cooldowns(monkeypatch, tmp_path):
    import asyncio

    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    reset_roast_optout_cache()
    cog = ArchBanter(
        bot=bot_with_config(
            ARCH_BANTER_LLM="true",
            ARCH_BANTER_STATIC_CHANCE="0.0",
            ARCH_BANTER_COOLDOWN_SECONDS="180",
            ARCH_BANTER_CHANNEL_COOLDOWN_SECONDS="300",
        )
    )
    monkeypatch.setattr("cogs.arch_banter.random.random", lambda: 0.99)
    gate = asyncio.Event()

    class SlowRoaster:
        async def roast(self, *_args, **_kwargs):
            await gate.wait()
            return "too late burn 🔥"

    async def fake_get_roaster(_distro="arch"):
        return SlowRoaster()

    monkeypatch.setattr(cog, "_get_roaster", fake_get_roaster)
    msg = _make_banter_message("i use arch btw", user_id=720, guild_id=9005, channel_id=60)
    task = asyncio.create_task(cog.on_message(msg))
    await asyncio.sleep(0)
    assert set_roast_exempt(9005, 720, True) is True
    gate.set()
    await task
    assert msg.sent == []
    # Both channel cooldown and per-user cooldown were rolled back!
    assert 60 not in cog._channel_roast_cooldowns
    assert (720, "arch") not in cog.recent_responses

    # Mid-flight opt-out in SkidDetector also suppresses reply and rolls back self._last
    skid = SkidDetector(
        bot=bot_with_config(
            SKID_DETECTOR_ENABLED="true",
            SKID_FIRE_CHANCE="1.0",
            SKID_COOLDOWN_SECONDS="180",
        )
    )
    skid_gate = asyncio.Event()

    async def slow_verdict(_msg):
        await skid_gate.wait()
        return "🚨 **SKID DETECTOR** 🚨\nslow verdict"

    monkeypatch.setattr(skid, "_verdict", slow_verdict)
    m_skid = _make_skid_message("teach me to hack", user_id=721, guild_id=9005)
    t_skid = asyncio.create_task(skid.on_message(m_skid))
    await asyncio.sleep(0)
    assert set_roast_exempt(9005, 721, True) is True
    skid_gate.set()
    await t_skid
    assert m_skid.replies == []
    assert 721 not in skid._last

    # Mid-flight opt-out during an awaited comeback rolls back comeback cooldowns too
    cb_cog = ArchBanter(
        bot=bot_with_config(
            ARCH_BANTER_LLM="true",
            ARCH_BANTER_COMEBACK_CHANCE="1.0",
            ARCH_BANTER_COMEBACK_USER_COOLDOWN_SECONDS="300",
            ARCH_BANTER_COMEBACK_CHANNEL_COOLDOWN_SECONDS="60",
        )
    )
    cb_cog._track_roast_message(types.SimpleNamespace(id=9988), "arch", 61, "old roast", 100.0)
    monkeypatch.setattr("cogs.arch_banter.time.monotonic", lambda: 105.0)
    cb_gate = asyncio.Event()

    class SlowComebackRoaster:
        async def comeback(self, *_args, **_kwargs):
            await cb_gate.wait()
            return "too late comeback 🔥"

    async def fake_cb_roaster(_distro="arch"):
        return SlowComebackRoaster()

    monkeypatch.setattr(cb_cog, "_get_roaster", fake_cb_roaster)
    m_cb = _make_banter_message(
        "hey!",
        user_id=722,
        guild_id=9005,
        channel_id=61,
        reference=types.SimpleNamespace(message_id=9988, channel_id=61, type=None),
    )
    t_cb = asyncio.create_task(cb_cog.on_message(m_cb))
    await asyncio.sleep(0)
    assert set_roast_exempt(9005, 722, True) is True
    cb_gate.set()
    await t_cb
    assert m_cb.sent == []
    assert 722 not in cb_cog._comeback_user_cooldowns
    assert 61 not in cb_cog._comeback_channel_cooldowns


async def test_slash_roast_exemption_status_reports_fail_closed_when_store_corrupt(tmp_path):
    path = tmp_path / ROAST_OPTOUT_FILENAME
    path.write_text("{broken", encoding="utf-8")
    cog = ArchBanter(bot=types.SimpleNamespace())
    ix = _make_interaction(user_id=730, guild_id=9006)
    await cog.roast_exemption.callback(cog, ix, action=app_commands.Choice(name="Status", value="status"))
    text, kw = ix.sent[0]
    assert kw["ephemeral"] is True
    assert "fail-closed" in text.lower()
