# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Tests for the Arch/Nix banter cog and roaster personas."""

import types

import pytest

from cogs.arch_banter import ArchBanter, detect_distro
from tests.conftest import bot_with_config


@pytest.fixture
def banter(monkeypatch, tmp_path):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ARCH_BANTER_LLM", "false")
    cog = ArchBanter(bot=types.SimpleNamespace())
    cog.cooldown_seconds = 0
    return cog


def test_llm_switch_comes_from_the_bots_typed_config(monkeypatch, tmp_path):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ARCH_BANTER_LLM", "false")  # env says off
    cog = ArchBanter(bot=bot_with_config(ARCH_BANTER_LLM="true"))
    assert cog.llm_enabled is True


def make_message(content, user_id=1):
    sent = []
    sent_kwargs = []

    async def send(text, **kw):
        sent.append(text)
        sent_kwargs.append(kw)

    author = types.SimpleNamespace(
        id=user_id, bot=False, name=f"u{user_id}", display_name=f"u{user_id}", mention=f"<@{user_id}>"
    )
    message = types.SimpleNamespace(
        content=content,
        author=author,
        guild=types.SimpleNamespace(id=1, name="g"),
        channel=types.SimpleNamespace(id=2, name="general", send=send),
    )
    message.sent = sent
    message.sent_kwargs = sent_kwargs
    return message


async def test_arch_mention_gets_an_arch_joke(banter):
    msg = make_message("i use arch btw", user_id=10)
    await banter.on_message(msg)
    assert len(msg.sent) == 1
    joke = msg.sent[0].replace("<@10> ", "")
    assert joke in banter.ARCH_JOKES or joke in banter.HOUSE_JOKES


async def test_nix_mention_gets_a_nix_joke(banter):
    msg = make_message("rewrote my whole flake.nix again last night", user_id=11)
    await banter.on_message(msg)
    assert len(msg.sent) == 1
    joke = msg.sent[0].replace("<@11> ", "")
    assert joke in banter.NIX_JOKES


async def test_omarchy_mention_gets_an_omarchy_joke(banter):
    msg = make_message("just installed omarchy on my thinkpad", user_id=12)
    await banter.on_message(msg)
    assert len(msg.sent) == 1
    joke = msg.sent[0].replace("<@12> ", "")
    assert joke in banter.OMARCHY_JOKES or joke in banter.OMARCHY_HOUSE_JOKES or joke in banter.OMARCHY_RARE_FALLBACKS


async def test_omarchy_wins_over_arch_and_nix(banter):
    for i, text in enumerate(
        (
            "I switched to Omarchy on Arch",
            "Omarchy Arch Linux is my daily driver",
            "ran pacman -Syu on omarchy today",
            "migrating from NixOS to Omarchy",
        )
    ):
        msg = make_message(text, user_id=14 + i)
        await banter.on_message(msg)
        assert len(msg.sent) == 1, text
        joke = msg.sent[0].replace(f"<@{14 + i}> ", "")
        assert (
            joke in banter.OMARCHY_JOKES or joke in banter.OMARCHY_HOUSE_JOKES or joke in banter.OMARCHY_RARE_FALLBACKS
        ), text


async def test_omarchy_rare_fallback_fires_verbatim_even_with_llm_on(monkeypatch, tmp_path):
    import cogs.arch_banter as module

    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    cog = ArchBanter(bot=bot_with_config(ARCH_BANTER_LLM="true"))
    cog.cooldown_seconds = 0
    called = False

    async def fail_if_called(_distro="arch"):
        nonlocal called
        called = True
        raise AssertionError("LLM roaster should not be called on rare fallback spawn")

    monkeypatch.setattr(cog, "_get_roaster", fail_if_called)
    monkeypatch.setattr(module.random, "random", lambda: 0.0)
    msg = make_message("omarchy btw", user_id=50)
    await cog.on_message(msg)
    assert not called
    joke = msg.sent[0].replace("<@50> ", "")
    assert joke in cog.OMARCHY_RARE_FALLBACKS
    assert len(cog.OMARCHY_RARE_FALLBACKS) == 4


async def test_omarchy_house_joke_surfaces_on_its_rotation(banter, monkeypatch):
    import cogs.arch_banter as module

    rolls = iter([0.99, 0.0])  # skip rare_fallbacks (5%), hit house_jokes (12%)
    monkeypatch.setattr(module.random, "random", lambda: next(rolls))
    msg = make_message("omarchy btw", user_id=51)
    await banter.on_message(msg)
    joke = msg.sent[0].replace("<@51> ", "")
    assert joke in banter.OMARCHY_HOUSE_JOKES


async def test_omarchy_roaster_persona_exists():
    from ai.features.arch_roaster import (
        ArchRoaster,
        OMARCHY_ROAST_SYSTEM_PROMPT,
    )
    from ai.features.roast_loader import load_roast_data

    assert "{angles}" in OMARCHY_ROAST_SYSTEM_PROMPT
    assert any("Hyprland" in a for a in load_roast_data("omarchy").angles)
    assert "no-shower" not in OMARCHY_ROAST_SYSTEM_PROMPT

    class FakeManager:
        def __init__(self):
            self.calls = []

        async def generate(self, **kw):
            self.calls.append(kw)
            return "curled someone else's Hyprland rice straight into pacman 🍚"

    manager = FakeManager()
    roaster = ArchRoaster(manager, distro="omarchy")
    result = await roaster.roast("i switched to omarchy", "someone")
    assert result
    assert "Omarchy" in manager.calls[0]["prompt"]
    system = manager.calls[0]["system_prompt"]
    assert "Omarchy" in system and "{angles}" not in system
    assert any(a in system for a in load_roast_data("omarchy").angles)


async def test_nixos_and_home_manager_trigger(banter):
    for i, text in enumerate(
        (
            "finally installed NixOS on the laptop",
            "home-manager broke my shell again",
            "nix-shell -p makes me feel powerful",
        )
    ):
        msg = make_message(text, user_id=20 + i)
        await banter.on_message(msg)
        assert len(msg.sent) == 1, text


async def test_nix_slang_and_unix_do_not_trigger(banter):
    # 'nix' the verb and 'unix' the word must not summon the roaster
    for i, text in enumerate(
        (
            "lets nix that idea entirely",
            "unix philosophy is underrated",
            "the phoenix rises again",
        )
    ):
        msg = make_message(text, user_id=30 + i)
        await banter.on_message(msg)
        assert msg.sent == [], text


async def test_arch_wins_when_both_are_mentioned(banter):
    msg = make_message("migrating from arch linux to nixos this weekend", user_id=40)
    await banter.on_message(msg)
    assert len(msg.sent) == 1
    joke = msg.sent[0].replace("<@40> ", "")
    assert joke in banter.ARCH_JOKES or joke in banter.HOUSE_JOKES


async def test_house_joke_surfaces_on_its_rotation(banter, monkeypatch):
    import cogs.arch_banter as module

    monkeypatch.setattr(module.random, "random", lambda: 0.0)  # force the gag
    msg = make_message("arch is the best distro", user_id=50)
    await banter.on_message(msg)
    joke = msg.sent[0]
    assert "no-shower" in joke or "no-touch-grass" in joke or "touch-grass" in joke


def test_house_joke_chance_is_occasional_not_constant(banter):
    assert 0 < banter.HOUSE_JOKE_CHANCE <= 0.2


async def test_nix_roaster_persona_exists():
    from ai.features.arch_roaster import (
        ARCH_ROAST_SYSTEM_PROMPT,
        ArchRoaster,
        NIX_ROAST_SYSTEM_PROMPT,
    )
    from ai.features.roast_loader import load_roast_data

    # The stereotype list moved out of the prompt into the data file's
    # `angles`; the prompt template keeps a placeholder for the rotation.
    assert "{angles}" in NIX_ROAST_SYSTEM_PROMPT
    assert any("declarative" in a for a in load_roast_data("nix").angles)
    assert "no-shower" not in NIX_ROAST_SYSTEM_PROMPT  # the gag is Arch-only
    assert "no-shower" in ARCH_ROAST_SYSTEM_PROMPT  # ...and Arch has it

    class FakeManager:
        def __init__(self):
            self.calls = []

        async def generate(self, **kw):
            self.calls.append(kw)
            return "declared bankruptcy, declaratively ❄️"

    manager = FakeManager()
    roaster = ArchRoaster(manager, distro="nix")
    result = await roaster.roast("my flake broke", "someone")
    assert result
    assert "NixOS" in manager.calls[0]["prompt"]
    system = manager.calls[0]["system_prompt"]
    assert "NixOS users" in system and "{angles}" not in system
    assert any(a in system for a in load_roast_data("nix").angles)


# -- data-driven jokes ------------------------------------------------------


def test_joke_banks_come_from_the_shipped_data(banter):
    from ai.features.roast_loader import load_roast_data

    assert list(banter.ARCH_JOKES) == list(load_roast_data("arch").fallback_jokes)
    assert list(banter.NIX_JOKES) == list(load_roast_data("nix").fallback_jokes)
    assert list(banter.OMARCHY_JOKES) == list(load_roast_data("omarchy").fallback_jokes)
    assert list(banter.OMARCHY_RARE_FALLBACKS) == list(load_roast_data("omarchy").rare_fallbacks)
    assert len(banter.HOUSE_JOKES) == 3
    assert len(banter.OMARCHY_HOUSE_JOKES) == 5
    assert len(banter.OMARCHY_RARE_FALLBACKS) == 4
    assert (len(banter.ARCH_JOKES), len(banter.NIX_JOKES), len(banter.OMARCHY_JOKES)) == (150, 60, 85)
    assert banter.HOUSE_JOKE_CHANCE == 0.12
    assert banter.OMARCHY_HOUSE_JOKE_CHANCE == 0.12
    assert banter.RARE_FALLBACK_CHANCE == 0.05


def test_class_attributes_still_work_without_an_instance():
    assert len(ArchBanter.ARCH_JOKES) == 150 and len(ArchBanter.HOUSE_JOKES) == 3
    assert len(ArchBanter.OMARCHY_JOKES) == 85 and len(ArchBanter.OMARCHY_HOUSE_JOKES) == 5
    assert len(ArchBanter.OMARCHY_RARE_FALLBACKS) == 4
    assert ArchBanter.HOUSE_JOKE_CHANCE == 0.12
    assert ArchBanter.OMARCHY_HOUSE_JOKE_CHANCE == 0.12
    assert ArchBanter.RARE_FALLBACK_CHANCE == 0.05


def test_operator_override_dir_replaces_the_joke_bank(monkeypatch, tmp_path):
    import json
    from tests.unit.test_roast_data import good

    (tmp_path / "ov").mkdir()
    (tmp_path / "ov" / "nix.json").write_text(json.dumps(good(fallback_jokes=["override nix joke"])))
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    cog = ArchBanter(bot=bot_with_config(ARCH_BANTER_DATA_DIR=str(tmp_path / "ov")))
    assert list(cog.NIX_JOKES) == ["override nix joke"]
    assert len(cog.ARCH_JOKES) == 150  # no arch override: shipped
    assert len(cog.OMARCHY_JOKES) == 85  # no omarchy override: shipped


def test_operator_override_dir_replaces_omarchy_bank_and_house_jokes(monkeypatch, tmp_path):
    import json
    from tests.unit.test_roast_data import good

    (tmp_path / "ov").mkdir()
    (tmp_path / "ov" / "omarchy.json").write_text(
        json.dumps(good(fallback_jokes=["override omarchy joke"], house_jokes=KeyError))
    )
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    cog = ArchBanter(bot=bot_with_config(ARCH_BANTER_DATA_DIR=str(tmp_path / "ov")))
    assert list(cog.OMARCHY_JOKES) == ["override omarchy joke"]
    assert cog.OMARCHY_HOUSE_JOKES == []
    assert cog.OMARCHY_HOUSE_JOKE_CHANCE == 0.0
    assert cog.OMARCHY_RARE_FALLBACKS == []

    (tmp_path / "ov" / "omarchy.json").write_text(
        json.dumps(good(fallback_jokes=["override omarchy joke"], rare_fallbacks=["custom rare spawn"]))
    )
    cog2 = ArchBanter(bot=bot_with_config(ARCH_BANTER_DATA_DIR=str(tmp_path / "ov")))
    assert cog2.OMARCHY_RARE_FALLBACKS == ["custom rare spawn"]


def test_invalid_override_keeps_the_shipped_bank(monkeypatch, tmp_path):
    (tmp_path / "nix.json").write_text("{ not json")
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    cog = ArchBanter(bot=bot_with_config(ARCH_BANTER_DATA_DIR=str(tmp_path)))
    assert len(cog.NIX_JOKES) == 60


async def test_stats_embed_still_counts_jokes(banter):
    sent = []

    async def send(*args, **kw):
        sent.append(kw.get("embed"))

    ctx = types.SimpleNamespace(send=send)
    await banter.arch_banter_stats.callback(banter, ctx)
    values = [f.value for f in sent[0].fields]
    assert "150 unique roasts" in values


async def test_roaster_gets_the_cogs_data_and_settings(monkeypatch, tmp_path):
    import ai.manager as manager_module

    monkeypatch.setenv("DATA_DIR", str(tmp_path))

    async def fake_get_manager(_settings=None):
        return object()

    monkeypatch.setattr(manager_module, "get_ai_manager", fake_get_manager)
    cog = ArchBanter(
        bot=bot_with_config(ARCH_BANTER_LLM="true", ARCH_BANTER_ANGLES_PER_CALL="3", ARCH_BANTER_TEMPERATURE="0.7")
    )
    roaster = await cog._get_roaster("nix")
    assert roaster._settings.angles_per_call == 3 and roaster._settings.temperature == 0.7
    assert roaster._data.fallback_jokes == tuple(cog.NIX_JOKES)
    assert await cog._get_roaster("nix") is roaster


async def test_ai_none_falls_back_to_the_static_bank(monkeypatch, tmp_path):
    import ai.manager as manager_module

    monkeypatch.setenv("DATA_DIR", str(tmp_path))

    class DeadManager:
        async def generate(self, **kw):
            return None

    async def fake_get_manager(_settings=None):
        return DeadManager()

    monkeypatch.setattr(manager_module, "get_ai_manager", fake_get_manager)
    cog = ArchBanter(bot=bot_with_config(ARCH_BANTER_LLM="true"))
    cog.cooldown_seconds = 0
    msg = make_message("finally installed NixOS", user_id=60)
    await cog.on_message(msg)
    assert msg.sent[0].replace("<@60> ", "") in cog.NIX_JOKES


# -- trigger detection regression tests (issue #412) ------------------------


@pytest.mark.parametrize(
    "text",
    [
        # Everyday English yay / pacman / paru / aur false positives
        "yay!",
        "Yay, I passed!",
        "yay - so excited for the weekend!",
        "yay -- that worked on the first try",
        "yay -finally!",
        "yay -congrats!",
        "yay -so excited!",
        "yay -really?",
        "yay -cool!",
        "yay -Yes!",
        "yay -Great!",
        "yay -Fine!",
        "yay -Done!",
        "yay -True!",
        "yay -Ugh!",
        "playing pacman at the arcade tonight",
        "I still love classic Pacman",
        "pacman -classic arcade game",
        "pacman-style maze game",
        "pacman repoitories typo",
        "paru",
        "aur",
        "aura is strong today",
        "a dinosaur walked into a bar",
        # Architectural, anatomical, story, and CPU-architecture "arch is" / "on arch"
        "the arch is tall",
        "the arch is cool",
        "the stone arch is crumbling",
        "the stone arch is better than windows",
        "the triumphal arch is better than windows",
        "the arch is better than windows",
        "this arch is better than windows",
        "story arch is great",
        "the story arch is great btw",
        "my foot arch is sore after running",
        "my foot arch is rolling inward",
        "pressure on arch during long walks",
        "pain on arch needs better shoes",
        "the lights were on arch",
        "the hinges were on arch doors",
        "currently on arch diagrams",
        "still on arch reviews",
        "installed arch doors",
        "installing arch windows",
        "using arch designs",
        "using arch-specific flags",
        "using arch support in my running shoes",
        "i use arch supports for hiking",
        "depends on arch whether it compiles",
        "working on arch diagrams today",
        "the cpu arch is arm64 on linux",
        "our target arch is supported on debian",
        "running on arch x86_64",
        "running on arch arm64",
        "running on arch (arm64)",
        "running on arch=arm64",
        "running on arch: x86_64",
        "running on arch/arm64",
        "running on arch armv7l",
        "running on arch armv7hl",
        "running on arch powerpc",
        "running on arch wasm32",
        "we got a black arch for the party",
        "search for the march architecture document",
        # URLs (scheme-qualified and bare domains) containing Arch/Nix terms must not trigger
        "check https://example.com/yay/release",
        "docs at https://example.com/pacman/manual",
        "see https://archlinux.org/packages/extra/x86_64/vim/",
        "package page <https://aur.archlinux.org/packages/yay>",
        "read [the guide](https://wiki.archlinux.org/title/Pacman)",
        "manual link https://nixos.org/manual/nixpkgs/stable/",
        "https://en.wikipedia.org/wiki/Foo_(NixOS)",
        "https://en.wikipedia.org/wiki/Foo_(Manjaro)",
        "https://en.wikipedia.org/wiki/Foo_(archlinux)",
        "[link](https://en.wikipedia.org/wiki/Foo_(NixOS))",
        "https://example.com/?q=(archlinux)",
        "en.wikipedia.org/wiki/Foo_(NixOS)",
        "check www.archlinux.org for news",
        "browse nixos.org for packages",
        "see wiki.archlinux.org/title/Pacman",
        "www.example.com?query=archlinux",
        "archlinux.org#nixos",
        "archlinux.ai",
        "nixos.tech",
        "archlinux.online/packages",
        "archlinux.site/docs",
        "nixos.club/wiki",
        "archlinux.space/guide",
        "archlinux.store/merch",
        # Discord mentions, channels, timestamps, slash commands, custom emoji
        "<:yay:123456789012345678>",
        "<a:pacman:123456789012345678>",
        "<:archlinux:123456789012345678> <:nixos:987654321098765432>",
        "<:manjaro:123456789012345678>",
        "<@123456789012345678> <#987654321098765432> <t:1700000000:R>",
        "</arch-chroot:123456789012345678>",
        "</nixos:123456789012345678>",
        # Nix false positives
        "lets nix that idea entirely",
        "unix philosophy is underrated",
        "the phoenix rises again",
        # Omarchy URLs, bare domains, Discord markup, and substring false positives
        "https://omarchy.org",
        "https://omarchy.org/docs",
        "check <https://omarchy.org/install>",
        "read [the guide](https://omarchy.org/manual)",
        "omarchy.org",
        "www.omarchy.org/docs",
        "learn.omarchy.org/guide",
        "https://github.com/basecamp/omarchy",
        "github.com/basecamp/omarchy",
        "<:omarchy:123456789012345678>",
        "</omarchy:123456789012345678>",
        "foomarchy",
        "omarchyism",
        # Empty / whitespace
        "",
        "   ",
    ],
)
def test_detect_distro_false_positives_return_none(text):
    assert detect_distro(text) is None, f"Unexpected trigger for: {text!r}"


@pytest.mark.parametrize(
    "text",
    [
        # Explicit Arch mentions & tooling
        "i use arch btw",
        "I use Arch",
        "using arch on my thinkpad",
        "arch linux is neat",
        "archlinux broke my audio",
        "check the arch wiki",
        "rtfm on archwiki",
        "tried archinstall today",
        "had to arch-chroot from a live USB",
        "typical arch user energy",
        "arch users never stop talking about it",
        "how do I install arch on NVMe",
        "installed arch last weekend",
        # Legitimate "arch is" and "on arch" / "switched to arch"
        "arch is the best distro",
        "arch is a rolling release",
        "arch is my daily driver",
        "arch is bleeding edge",
        "arch is better than ubuntu",
        "arch is better than windows",
        "arch is a great os",
        "my Arch is a Linux distro",
        "the Arch is a Linux distro",
        "the arch is a rolling release",
        "the arch is my daily driver",
        "running on arch",
        "my laptop runs on Arch",
        "I'm on arch now",
        "I\u2019m on arch now",
        "We\u2019re on arch now",
        "I have been on arch for years",
        "I've been on arch since 2020",
        "still on arch after five years",
        "gaming on arch works great",
        "switched to arch yesterday",
        "migrating from arch to fedora",
        # Package manager CLI invocations (plain, lowercase, and backticked)
        "yay -S neofetch",
        "yay -s neofetch",
        "yay -Syu",
        "yay -syu",
        "yay -Sua",
        "yay -Sa pkg",
        "YAY -Sua",
        "YAY -Yc",
        "yay -R foo",
        "yay -Q",
        "pacman -S vim",
        "PACMAN -F vim",
        "pacman -Syu",
        "pacman -syu",
        "pacman -Rns firefox",
        "pacman -Qdt",
        "paru -S firefox",
        "paru -Syu",
        "paru -Sua",
        "run `yay -S neofetch` to install it",
        "just did `pacman -Syu` and Xorg died",
        "try `paru -S btop` instead",
        "sudo pacman -Syu",
        "edit /etc/pacman.conf to enable multilib",
        "check /var/log/pacman.log for errors",
        "run pacman-key --populate",
        "pacman repository is down",
        "installed with yay earlier",
        "installed via paru",
        # AUR in Arch/Linux context
        "grab it from the aur",
        "installed it from aur",
        "it is on aur already",
        "what aur helper do you recommend",
        "that aur package is flagged out of date",
        "aur repositories are down",
        "read the PKGBUILD before building",
        "ran makepkg -si",
        # Arch derivatives
        "manjaro held back packages again",
        "manjarno strikes again",
        "running artix without systemd",
        "endeavouros is pretty smooth",
        "installed cachyos on the desktop",
        "booted blackarch in a VM",
        # Real mention alongside a URL, mention, or < / > redirects still fires
        "<@123456789> i use arch btw https://example.com/foo",
        "https://example.org/`pacman -Syu`",
        "<https://example.com>archlinux",
        "[link](https://example.com)archlinux",
        "if a < b and i use arch and c > d",
        "pacman -Syu > /tmp/out.log",
        "pacman -S - < pkglist.txt",
    ],
)
def test_detect_distro_real_arch_triggers(text):
    assert detect_distro(text) == "arch", f"Expected 'arch' for: {text!r}"


@pytest.mark.parametrize(
    "text",
    [
        "finally installed NixOS on the laptop",
        "rewrote my flake.nix again",
        "editing configuration.nix",
        "nix flakes are cool",
        "opened a PR to nixpkgs",
        "home-manager broke my shell",
        "nix-shell -p python3",
        "ran `nix develop` in the repo",
        "nix-env -iA nixpkgs.ripgrep",
        "ran nix-collect-garbage -d",
        "i use nix btw",
        "running on nix",
    ],
)
def test_detect_distro_real_nix_triggers(text):
    assert detect_distro(text) == "nix", f"Expected 'nix' for: {text!r}"


def test_detect_distro_arch_wins_tie():
    assert detect_distro("migrating from arch linux to nixos") == "arch"


@pytest.mark.parametrize(
    "text",
    [
        "I run Omarchy",
        "installed omarchy",
        "omarchy btw",
        "OMARCHY",
        "I switched to Omarchy on Arch",
        "Omarchy Arch Linux",
        "pacman -Syu on Omarchy",
        "yay -S btop on omarchy",
        "migrating from nixos to omarchy",
        "ran omarchy-update and Hyprland restarted",
        "running _omarchy_ on Arch Linux",
        "installed __omarchy__ today",
        "<@123456789> i use omarchy https://omarchy.org",
        "tried `omarchy` on my thinkpad",
    ],
)
def test_detect_distro_real_omarchy_triggers(text):
    assert detect_distro(text) == "omarchy", f"Expected 'omarchy' for: {text!r}"


async def test_on_message_ignores_false_positives(banter):
    for i, text in enumerate(
        (
            "yay!",
            "Yay, I passed!",
            "playing pacman",
            "https://example.com/yay/pacman",
            "<:yay:123456789012345678>",
            "the arch is tall",
            "story arch is great",
            "foot arch is sore",
            "pressure on arch",
        )
    ):
        msg = make_message(text, user_id=100 + i)
        await banter.on_message(msg)
        assert msg.sent == [], f"False positive roast sent for: {text!r}"


async def test_on_message_restricts_allowed_mentions(banter):
    msg = make_message("i use arch btw", user_id=200)
    await banter.on_message(msg)
    assert len(msg.sent) == 1
    am = msg.sent_kwargs[0]["allowed_mentions"]
    assert am.everyone is False
    assert am.roles is False
    assert am.users == [msg.author]


async def test_on_message_ai_output_cannot_ping_everyone(monkeypatch, tmp_path):
    import ai.manager as manager_module

    monkeypatch.setenv("DATA_DIR", str(tmp_path))

    class PingyManager:
        async def generate(self, **kw):
            return "@everyone <@&999> touch grass"

    async def fake_get_manager(_settings=None):
        return PingyManager()

    monkeypatch.setattr(manager_module, "get_ai_manager", fake_get_manager)
    cog = ArchBanter(bot=bot_with_config(ARCH_BANTER_LLM="true"))
    cog.cooldown_seconds = 0
    msg = make_message("finally installed NixOS", user_id=201)
    await cog.on_message(msg)
    assert len(msg.sent) == 1
    am = msg.sent_kwargs[0]["allowed_mentions"]
    assert am.everyone is False
    assert am.roles is False
    assert am.users == [msg.author]


@pytest.mark.parametrize(
    "adversarial",
    [
        "a." * 2000,
        "a." * 1999 + ".foo",
        "www." * 1000,
        "https://example.com/" + "(" * 2000,
        "arch is " * 500,
    ],
)
def test_detect_distro_linear_time_on_4000_char_inputs(adversarial):
    import time

    start = time.monotonic()
    assert detect_distro(adversarial) is None
    elapsed = time.monotonic() - start
    assert elapsed < 0.1, f"detect_distro took {elapsed:.3f}s on 4000-char input"


async def test_override_fallback_blocks_deny_list_terms(monkeypatch, tmp_path):
    import json
    from tests.unit.test_roast_data import good

    (tmp_path / "ov").mkdir()
    (tmp_path / "ov" / "nix.json").write_text(json.dumps(good(fallback_jokes=["1488 📦"])))
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    cog = ArchBanter(bot=bot_with_config(ARCH_BANTER_DATA_DIR=str(tmp_path / "ov")))
    cog.cooldown_seconds = 0
    msg = make_message("finally installed NixOS", user_id=70)
    await cog.on_message(msg)
    assert msg.sent == []


async def test_omarchy_override_blocks_deny_list_terms(monkeypatch, tmp_path):
    import json
    import cogs.arch_banter as module
    from tests.unit.test_roast_data import good

    (tmp_path / "ov").mkdir()
    (tmp_path / "ov" / "omarchy.json").write_text(
        json.dumps(
            good(
                fallback_jokes=["1488 📦"],
                house_jokes={"chance": 1.0, "jokes": ["1488 🏠"]},
                rare_fallbacks=["1488 🏆"],
            )
        )
    )
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    # Force rare_fallbacks (0.0 < 0.05) and house_jokes (0.0 < 1.0) deterministically
    monkeypatch.setattr(module.random, "random", lambda: 0.0)
    cog = ArchBanter(bot=bot_with_config(ARCH_BANTER_DATA_DIR=str(tmp_path / "ov")))
    cog.cooldown_seconds = 0
    msg = make_message("just installed omarchy", user_id=71)
    await cog.on_message(msg)
    assert msg.sent == []


async def test_omarchy_unreadable_blocklist_fails_closed_without_calling_llm(monkeypatch, tmp_path):
    import os
    import cogs.arch_banter as module

    target = tmp_path / "real.txt"
    target.write_text("badterm\n")
    os.symlink(target, tmp_path / "blocklist.txt")
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    cog = ArchBanter(bot=bot_with_config(ARCH_BANTER_LLM="true"))
    cog.cooldown_seconds = 0

    called = False

    async def fail_if_called(_distro="arch"):
        nonlocal called
        called = True
        raise AssertionError("LLM must not be called when operator blocklist is unreadable")

    monkeypatch.setattr(cog, "_get_roaster", fail_if_called)
    monkeypatch.setattr(module.random, "random", lambda: 0.0)
    msg = make_message("omarchy btw", user_id=72)
    await cog.on_message(msg)
    assert msg.sent == []
    assert not called


async def test_omarchy_still_roasts_moderators(monkeypatch, tmp_path):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ARCH_BANTER_LLM", "false")
    cog = ArchBanter(bot=bot_with_config(MOD_IGNORE_MODERATORS="true", ARCH_BANTER_LLM="false"))
    cog.cooldown_seconds = 0

    msg = make_message("I switched to Omarchy on Arch", user_id=222)
    msg.author.guild_permissions = types.SimpleNamespace(moderate_members=True, administrator=True)
    await cog.on_message(msg)
    assert len(msg.sent) == 1
    joke = msg.sent[0].replace("<@222> ", "")
    assert joke in cog.OMARCHY_JOKES or joke in cog.OMARCHY_HOUSE_JOKES or joke in cog.OMARCHY_RARE_FALLBACKS
