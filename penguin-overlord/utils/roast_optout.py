# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Offline, per-guild persistent roast opt-out store and shared roast footer.

Stores numeric guild and user IDs only (never usernames or other PII) inside
DATA_DIR (e.g. /app/data/roast_optout.json) via utils.state's atomic JSON
persistence (temp file + fsync + os.replace + parent directory fsync) so opt-out
state stays offline and survives container restarts and host reboots.

Fails closed: if the opt-out store file is a symlink, unreadable, corrupt JSON,
or contains malformed entries, is_roast_exempt() returns True (pausing roasts
so previously opted-out members are never targeted) and writes are refused
until a valid file is restored at the configured path.

All roasters (Arch/NixOS/Omarchy banter, direct reply comebacks, and Skid
Detector) check this store before firing or consuming cooldowns.
"""

from __future__ import annotations

import errno
import json
import logging
import os
import stat
import threading
from pathlib import Path
from typing import Optional

from utils.state import quarantine_corrupt_file, save_json_state, state_path

logger = logging.getLogger(__name__)

ROAST_OPTOUT_FILENAME = "roast_optout.json"
ROAST_EXEMPTION_FOOTER = "\n-# Not feeling the roasts? Use /roast_exemption to opt out."
DISCORD_MESSAGE_MAX_LEN = 2000
_MAX_OPTOUT_BYTES = 1024 * 1024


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


def _fsync_directory(directory: Path) -> bool:
    """Fsync parent directory after os.replace for reboot durability."""
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    try:
        fd = os.open(directory, flags)
    except OSError as e:
        logger.error("Failed to open directory %s for fsync: %s", directory, e)
        return False
    try:
        os.fsync(fd)
        return True
    except OSError as e:
        logger.error("Failed to fsync directory %s after saving opt-out state: %s", directory, e)
        return False
    finally:
        os.close(fd)


def _quarantine_and_log(
    target: Path,
    reason: str,
    *,
    expected_identity: Optional[tuple[int, int]] = None,
) -> None:
    quarantine = quarantine_corrupt_file(target, expected_identity=expected_identity)
    if quarantine is not None:
        logger.error(
            "Roast opt-out file %s is corrupt (%s); preserved as %s and failing closed until restored",
            target,
            reason,
            quarantine,
        )
    else:
        logger.error(
            "Roast opt-out file %s is corrupt (%s) and could not be quarantined; failing closed",
            target,
            reason,
        )


def _parse_strict_payload(raw: object) -> Optional[dict[int, set[int]]]:
    """Strictly validate opt-out JSON payload; return None on any malformed entry."""
    if not isinstance(raw, dict):
        return None
    guilds_raw = raw.get("guilds")
    if not isinstance(guilds_raw, dict):
        return None

    parsed: dict[int, set[int]] = {}
    for gid_str, uids in guilds_raw.items():
        if not isinstance(gid_str, str) or not gid_str.isascii() or not gid_str.isdigit():
            return None
        try:
            gid = int(gid_str)
        except ValueError:
            return None
        if gid <= 0 or not isinstance(uids, list):
            return None
        valid_uids: set[int] = set()
        for uid in uids:
            if isinstance(uid, bool) or not isinstance(uid, int) or uid <= 0:
                return None
            valid_uids.add(uid)
        if valid_uids:
            parsed.setdefault(gid, set()).update(valid_uids)
    return parsed


class RoastOptOutStore:
    """Thread-safe, fail-closed, in-memory cached per-guild roast opt-out registry."""

    def __init__(self, filename: str = ROAST_OPTOUT_FILENAME):
        self._filename = filename
        self._lock = threading.Lock()
        self._loaded_path: Optional[Path] = None
        self._loaded_stat: Optional[tuple[int, int, int, int]] = None
        self._failed_path: Optional[Path] = None
        self._guilds: dict[int, set[int]] = {}

    def _resolve_path(self, path: Optional[Path]) -> Path:
        if path is not None:
            return Path(path)
        return state_path(self._filename)

    @staticmethod
    def _stat_signature(st: os.stat_result) -> tuple[int, int, int, int]:
        return (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size)

    def _ensure_loaded_locked(self, target: Path) -> bool:
        """Load *target* into memory if needed. Returns True if healthy, False to fail closed."""
        if self._loaded_path == target:
            try:
                cur_st = os.lstat(target)
            except FileNotFoundError:
                if self._loaded_stat is None:
                    return True
                self._loaded_path = None
                self._loaded_stat = None
            except OSError:
                self._loaded_path = None
                self._loaded_stat = None
            else:
                if (
                    self._loaded_stat is not None
                    and stat.S_ISREG(cur_st.st_mode)
                    and self._stat_signature(cur_st) == self._loaded_stat
                ):
                    return True
                self._loaded_path = None
                self._loaded_stat = None

        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(target, flags)
        except FileNotFoundError:
            # If a previous corrupt file at this path was quarantined, remain
            # failed-closed until an operator restores a valid file here.
            if self._failed_path == target:
                return False
            self._guilds = {}
            self._loaded_path = target
            self._loaded_stat = None
            return True
        except OSError as e:
            self._guilds = {}
            self._loaded_path = None
            self._loaded_stat = None
            self._failed_path = target
            if e.errno == errno.ELOOP:
                logger.error("Refusing to load roast opt-outs from symlink %s; failing closed", target)
            else:
                logger.error("Failed to open roast opt-out file %s (%s); failing closed", target, e)
            return False

        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                logger.error("Refusing to load roast opt-outs from non-regular file %s; failing closed", target)
                self._guilds = {}
                self._loaded_path = None
                self._loaded_stat = None
                self._failed_path = target
                return False
            if st.st_size > _MAX_OPTOUT_BYTES:
                logger.error("Roast opt-out file %s exceeds %d-byte cap; failing closed", target, _MAX_OPTOUT_BYTES)
                self._guilds = {}
                self._loaded_path = None
                self._loaded_stat = None
                self._failed_path = target
                return False
            with os.fdopen(fd, "rb") as f:
                fd = -1
                data_bytes = f.read(_MAX_OPTOUT_BYTES + 1)
        except OSError as e:
            logger.error("Failed to read roast opt-out file %s (%s); failing closed", target, e)
            self._guilds = {}
            self._loaded_path = None
            self._loaded_stat = None
            self._failed_path = target
            return False
        finally:
            if fd >= 0:
                os.close(fd)

        file_identity = (st.st_dev, st.st_ino)
        if len(data_bytes) > _MAX_OPTOUT_BYTES:
            logger.error(
                "Roast opt-out file %s exceeded %d-byte cap during read; failing closed", target, _MAX_OPTOUT_BYTES
            )
            self._guilds = {}
            self._loaded_path = None
            self._loaded_stat = None
            self._failed_path = target
            return False

        try:
            raw = json.loads(data_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as e:
            _quarantine_and_log(target, str(e), expected_identity=file_identity)
            self._guilds = {}
            self._loaded_path = None
            self._loaded_stat = None
            self._failed_path = target
            return False

        parsed = _parse_strict_payload(raw)
        if parsed is None:
            _quarantine_and_log(
                target,
                "expected object with 'guilds' mapping of numeric IDs",
                expected_identity=file_identity,
            )
            self._guilds = {}
            self._loaded_path = None
            self._loaded_stat = None
            self._failed_path = target
            return False

        self._guilds = parsed
        self._loaded_path = target
        self._loaded_stat = self._stat_signature(st)
        self._failed_path = None
        return True

    def _persist_locked(self, target: Path, candidate: dict[int, set[int]]) -> bool:
        if target.is_symlink():
            logger.error("Refusing to write roast opt-outs to symlink %s", target)
            return False
        payload = {"guilds": {str(gid): sorted(uids) for gid, uids in sorted(candidate.items()) if uids}}
        if not save_json_state(target, payload):
            return False
        if not _fsync_directory(target.parent):
            self._loaded_path = None
            self._loaded_stat = None
            return False
        try:
            st = os.lstat(target)
        except OSError:
            self._loaded_path = None
            self._loaded_stat = None
            return False
        if not stat.S_ISREG(st.st_mode):
            self._loaded_path = None
            self._loaded_stat = None
            return False
        self._loaded_path = target
        self._loaded_stat = self._stat_signature(st)
        self._failed_path = None
        return True

    def status_for(self, guild_id: int, user_id: int, *, path: Optional[Path] = None) -> tuple[bool, bool]:
        """Return ``(is_exempt, store_healthy)``. Fails closed as ``(True, False)``."""
        gid = _validate_id(guild_id, "guild_id")
        uid = _validate_id(user_id, "user_id")
        target = self._resolve_path(path)
        with self._lock:
            if not self._ensure_loaded_locked(target):
                return True, False
            return uid in self._guilds.get(gid, ()), True

    def is_exempt(self, guild_id: int, user_id: int, *, path: Optional[Path] = None) -> bool:
        exempt, _healthy = self.status_for(guild_id, user_id, path=path)
        return exempt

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
            if not self._ensure_loaded_locked(target):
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
            if not self._ensure_loaded_locked(target):
                return True, False
            old_state = uid in self._guilds.get(gid, ())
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
            self._loaded_stat = None
            self._failed_path = None
            self._guilds = {}


_DEFAULT_STORE = RoastOptOutStore()


def get_roast_optout_status(guild_id: int, user_id: int, *, path: Optional[Path] = None) -> tuple[bool, bool]:
    """Return ``(is_exempt, store_healthy)``. Fails closed as ``(True, False)``."""
    return _DEFAULT_STORE.status_for(guild_id, user_id, path=path)


def is_roast_exempt(guild_id: int, user_id: int, *, path: Optional[Path] = None) -> bool:
    """Return True if *user_id* has opted out of roasts in *guild_id* (fails closed)."""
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
