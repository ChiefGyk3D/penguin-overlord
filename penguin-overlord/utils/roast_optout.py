# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Offline, per-guild persistent roast opt-out store and shared roast footer.

Stores numeric guild and user IDs only (never usernames or other PII) inside
DATA_DIR (e.g. /app/data/roast_optout.json) via utils.state's atomic JSON
persistence (temp file + fsync + os.replace + parent directory fsync) so opt-out
state stays offline and survives container restarts and host reboots.

All roasters (Arch/NixOS/Omarchy banter, direct reply comebacks, and Skid
Detector) check this store before firing or consuming cooldowns.
"""

from __future__ import annotations

import logging
import os
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from utils.state import load_json_state, save_json_state, state_path

logger = logging.getLogger(__name__)

ROAST_OPTOUT_FILENAME = "roast_optout.json"
ROAST_EXEMPTION_FOOTER = "\n-# Not feeling the roasts? Use /roast_exemption to opt out."
DISCORD_MESSAGE_MAX_LEN = 2000
_MISSING = object()


def format_roast_message(body: str, footer: str = ROAST_EXEMPTION_FOOTER) -> str:
    """Append the opt-out subtext footer while keeping length <= 2000 chars."""
    max_body = DISCORD_MESSAGE_MAX_LEN - len(footer)
    if max_body <= 0:
        return footer[:DISCORD_MESSAGE_MAX_LEN]
    if len(body) > max_body:
        if max_body > 3:
            body = body[: max_body - 3].rstrip() + "..."
        else:
            body = body[:max_body]
    return f"{body}{footer}"


def _validate_id(value: int, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{name} must be a positive integer")
    return value


def _fsync_directory(directory: Path) -> None:
    """Best-effort fsync of the parent directory after os.replace for reboot durability."""
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    try:
        fd = os.open(directory, flags)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _quarantine_corrupt(target: Path, reason: str) -> None:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
    quarantine = target.with_name(f"{target.name}.corrupt-{stamp}")
    try:
        os.replace(target, quarantine)
        logger.error(
            "Roast opt-out file %s is corrupt (%s); preserved as %s and falling back to empty set",
            target,
            reason,
            quarantine,
        )
    except OSError:
        logger.error(
            "Roast opt-out file %s is corrupt (%s) and could not be quarantined",
            target,
            reason,
        )


class RoastOptOutStore:
    """Thread-safe, in-memory cached per-guild roast opt-out registry."""

    def __init__(self, filename: str = ROAST_OPTOUT_FILENAME):
        self._filename = filename
        self._lock = threading.Lock()
        self._loaded_path: Optional[Path] = None
        self._guilds: dict[int, set[int]] = {}

    def _resolve_path(self, path: Optional[Path]) -> Path:
        if path is not None:
            return Path(path)
        return state_path(self._filename)

    def _ensure_loaded_locked(self, target: Path) -> None:
        if self._loaded_path == target:
            return

        if target.is_symlink():
            logger.error("Refusing to load roast opt-outs from symlink %s", target)
            self._guilds = {}
            self._loaded_path = None
            return

        raw = load_json_state(target, default=_MISSING)
        parsed: dict[int, set[int]] = {}
        if raw is not _MISSING:
            if not isinstance(raw, dict) or not isinstance(raw.get("guilds"), dict):
                _quarantine_corrupt(target, "expected object with 'guilds' mapping")
            else:
                for gid_str, uids in raw["guilds"].items():
                    if not isinstance(gid_str, str) or not gid_str.isascii() or not gid_str.isdigit():
                        logger.warning("Ignoring malformed guild key in %s", target)
                        continue
                    try:
                        gid = int(gid_str)
                    except ValueError:
                        logger.warning("Ignoring malformed guild key in %s", target)
                        continue
                    if gid <= 0 or not isinstance(uids, list):
                        logger.warning("Ignoring malformed guild entry in %s", target)
                        continue
                    valid_uids: set[int] = set()
                    for uid in uids:
                        if isinstance(uid, bool) or not isinstance(uid, int) or uid <= 0:
                            logger.warning("Ignoring malformed user id in %s", target)
                            continue
                        valid_uids.add(uid)
                    if valid_uids:
                        parsed.setdefault(gid, set()).update(valid_uids)

        self._guilds = parsed
        self._loaded_path = target

    def _persist_locked(self, target: Path, candidate: dict[int, set[int]]) -> bool:
        if target.is_symlink():
            logger.error("Refusing to write roast opt-outs to symlink %s", target)
            return False
        payload = {"guilds": {str(gid): sorted(uids) for gid, uids in sorted(candidate.items()) if uids}}
        if not save_json_state(target, payload):
            return False
        _fsync_directory(target.parent)
        return True

    def is_exempt(self, guild_id: int, user_id: int, *, path: Optional[Path] = None) -> bool:
        gid = _validate_id(guild_id, "guild_id")
        uid = _validate_id(user_id, "user_id")
        target = self._resolve_path(path)
        with self._lock:
            self._ensure_loaded_locked(target)
            return uid in self._guilds.get(gid, ())

    def set_exempt(
        self,
        guild_id: int,
        user_id: int,
        exempt: bool,
        *,
        path: Optional[Path] = None,
    ) -> bool:
        gid = _validate_id(guild_id, "guild_id")
        uid = _validate_id(user_id, "user_id")
        desired = bool(exempt)
        target = self._resolve_path(path)
        with self._lock:
            self._ensure_loaded_locked(target)
            if target.is_symlink():
                logger.error("Refusing to update roast opt-outs backed by symlink %s", target)
                return False
            current = uid in self._guilds.get(gid, ())
            if current == desired:
                return True
            candidate = {g: set(u) for g, u in self._guilds.items()}
            if desired:
                candidate.setdefault(gid, set()).add(uid)
            else:
                guild_set = candidate.get(gid)
                if guild_set is not None:
                    guild_set.discard(uid)
                    if not guild_set:
                        candidate.pop(gid, None)
            if not self._persist_locked(target, candidate):
                return False
            self._guilds = candidate
            return True

    def toggle_exempt(
        self,
        guild_id: int,
        user_id: int,
        *,
        path: Optional[Path] = None,
    ) -> tuple[bool, bool]:
        gid = _validate_id(guild_id, "guild_id")
        uid = _validate_id(user_id, "user_id")
        target = self._resolve_path(path)
        with self._lock:
            self._ensure_loaded_locked(target)
            old_state = uid in self._guilds.get(gid, ())
            if target.is_symlink():
                logger.error("Refusing to toggle roast opt-outs backed by symlink %s", target)
                return old_state, False
            desired = not old_state
            candidate = {g: set(u) for g, u in self._guilds.items()}
            if desired:
                candidate.setdefault(gid, set()).add(uid)
            else:
                guild_set = candidate.get(gid)
                if guild_set is not None:
                    guild_set.discard(uid)
                    if not guild_set:
                        candidate.pop(gid, None)
            if not self._persist_locked(target, candidate):
                return old_state, False
            self._guilds = candidate
            return desired, True

    def reset_cache(self) -> None:
        with self._lock:
            self._loaded_path = None
            self._guilds = {}


_DEFAULT_STORE = RoastOptOutStore()


def is_roast_exempt(guild_id: int, user_id: int, *, path: Optional[Path] = None) -> bool:
    """Return True if *user_id* has opted out of roasts in *guild_id*."""
    return _DEFAULT_STORE.is_exempt(guild_id, user_id, path=path)


def set_roast_exempt(
    guild_id: int,
    user_id: int,
    exempt: bool,
    *,
    path: Optional[Path] = None,
) -> bool:
    """Persist opt-out (*exempt=True*) or opt-in (*exempt=False*). Returns True on save."""
    return _DEFAULT_STORE.set_exempt(guild_id, user_id, exempt, path=path)


def toggle_roast_exempt(
    guild_id: int,
    user_id: int,
    *,
    path: Optional[Path] = None,
) -> tuple[bool, bool]:
    """Toggle opt-out state atomically. Returns ``(current_state, saved)``."""
    return _DEFAULT_STORE.toggle_exempt(guild_id, user_id, path=path)


def reset_roast_optout_cache() -> None:
    """Clear the in-memory opt-out cache (intended for tests)."""
    _DEFAULT_STORE.reset_cache()
