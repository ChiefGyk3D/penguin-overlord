# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Unit tests for scripts/eval-moderation/reclassify_local.py and replay_labeled.py.

Uses synthetic fixtures only and injected fake runners (zero live models,
zero network calls, zero real user data).
"""

import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import stat
from types import SimpleNamespace

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
RECLASSIFY_SCRIPT = REPO_ROOT / "scripts" / "eval-moderation" / "reclassify_local.py"
REPLAY_SCRIPT = REPO_ROOT / "scripts" / "eval-moderation" / "replay_labeled.py"


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def rc():
    return _load_module("reclassify_local", RECLASSIFY_SCRIPT)


@pytest.fixture(scope="module")
def replay():
    return _load_module("replay_labeled", REPLAY_SCRIPT)


def _envelope(payload: dict, model: str = "gemma4:12b", call_id: str = "abc123def456") -> str:
    return json.dumps(
        {
            "call_id": call_id,
            "model": model,
            "response": json.dumps(payload),
        }
    )


def _sample_rows() -> list[dict]:
    return [
        {
            "id": 101,
            "username": "synth_user_alpha",
            "category": "hate_speech",
            "confidence": 0.9,
            "excerpt": "Synthetic benign banter about Linux distros.",
            "human_verdict": "false_positive",
            "corrected_category": None,
            "created_at": "2026-12-01T12:00:00Z",
        },
        {
            "id": 102,
            "username": "synth_user_beta",
            "category": "harassment",
            "confidence": 0.88,
            "excerpt": "Synthetic hostile message targeting a user.",
            "human_verdict": "confirmed",
            "corrected_category": "harassment",
            "created_at": "2026-12-01T12:05:00Z",
        },
        {
            "id": 103,
            "username": "synth_user_gamma",
            "category": "spam",
            "confidence": 0.72,
            "excerpt": "Synthetic unlabeled test message.",
            "human_verdict": None,
            "corrected_category": None,
            "created_at": "2026-12-01T12:10:00Z",
        },
    ]


# ---------------------------------------------------------------------------
# reclassify_local.py: strict contract & validation tests
# ---------------------------------------------------------------------------


def test_id_echo_mismatch_rejected_and_retried(rc):
    calls = []

    def fake_runner(model, prompt, material):
        calls.append(model)
        if len(calls) == 1:
            # Wrong echoed ID on attempt 1
            return rc.RunnerResult(
                0,
                _envelope({"id": 999, "verdict": "safe", "category": "safe", "reason": "wrong row"}),
                "",
            )
        return rc.RunnerResult(
            0,
            _envelope({"id": 101, "verdict": "safe", "category": "safe", "reason": "benign chat"}),
            "",
        )

    row = rc.normalize_row(_sample_rows()[0], 0)
    res = rc.classify_one_pass(row, "gemma4:12b", fake_runner, max_retries=1, busy_sleep_s=0.0)
    assert res["status"] == "ok"
    assert res["attempts"] == 2
    assert res["discrepancies"] == 1
    assert res["verdict"] == "safe"
    assert res["category"] == "safe"


def test_id_echo_mismatch_fails_closed_after_retry_exhausted(rc):
    def fake_runner(model, prompt, material):
        return rc.RunnerResult(
            0,
            _envelope({"id": 42, "verdict": "safe", "category": "safe", "reason": "wrong id"}),
            "",
        )

    row = rc.normalize_row(_sample_rows()[0], 0)
    res = rc.classify_one_pass(row, "gemma4:12b", fake_runner, max_retries=1, busy_sleep_s=0.0)
    assert res["status"] == "error"
    assert res["verdict"] is None
    assert res["category"] is None
    assert res["attempts"] == 2
    assert res["discrepancies"] == 2
    assert "id echo mismatch" in res["error"]


@pytest.mark.parametrize(
    "bad_payload,expected_substr",
    [
        ({"id": 101, "verdict": "unsafe", "category": "made_up_cat", "reason": "nope"}, "invalid category"),
        ({"id": 101, "verdict": "maybe", "category": "safe", "reason": "nope"}, "invalid verdict"),
        ({"id": 101, "verdict": "safe", "category": "hate_speech", "reason": "contradiction"}, "inconsistent"),
        ({"id": 101, "verdict": "unsafe", "category": "safe", "reason": "contradiction"}, "inconsistent"),
        ({"id": 101, "verdict": "safe", "category": "safe", "reason": ""}, "non-empty string"),
        ({"id": 101, "verdict": "safe", "category": "safe", "reason": "ok", "extra": 1}, "schema key mismatch"),
        ({"id": True, "verdict": "safe", "category": "safe", "reason": "bool id"}, "not an integer"),
    ],
)
def test_closed_contract_rejects_invalid_payloads(rc, bad_payload, expected_substr):
    raw = _envelope(bad_payload)
    with pytest.raises(rc.ResponseValidationError, match=expected_substr):
        rc.parse_and_validate_response(raw, expected_id=101, requested_model="gemma4:12b")


def test_duplicate_json_keys_rejected(rc):
    raw = '{"id": 101, "verdict": "safe", "verdict": "unsafe", "category": "safe", "reason": "dup"}'
    with pytest.raises(rc.ResponseValidationError, match="duplicate JSON key"):
        rc.parse_and_validate_response(raw, expected_id=101, requested_model="gemma4:12b")


def test_truncated_and_over_cap_exits_do_not_retry(rc):
    seen = []

    def trunc_runner(model, prompt, material):
        seen.append(model)
        return rc.RunnerResult(rc.EX_TRUNCATED, "", "prompt truncated")

    row = rc.normalize_row(_sample_rows()[0], 0)
    res = rc.classify_one_pass(row, "gemma4:12b", trunc_runner, max_retries=1, busy_sleep_s=0.0)
    assert res["status"] == "error"
    assert res["attempts"] == 1
    assert "truncated" in res["error"]
    assert len(seen) == 1


# ---------------------------------------------------------------------------
# reclassify_local.py: disagreements, 0600 permissions, anonymized stdout
# ---------------------------------------------------------------------------


def test_disagreement_detection_mod_vs_pass1_and_pass1_vs_pass2(rc, tmp_path, capsys):
    in_file = tmp_path / "infractions.json"
    in_file.write_text(json.dumps(_sample_rows()), encoding="utf-8")
    out_dir = tmp_path / "out"

    def fake_runner(model, prompt, material):
        # Extract id from RECORD_ID header
        row_id = int(material.splitlines()[0].split(":")[1].strip())
        if row_id == 101:
            # Mod said false_positive (safe); Pass 1 disagrees (unsafe), Pass 2 agrees with mod (safe)
            if model == "gemma4:12b":
                payload = {"id": 101, "verdict": "unsafe", "category": "hate_speech", "reason": "flagged"}
            else:
                payload = {"id": 101, "verdict": "safe", "category": "safe", "reason": "benign"}
        elif row_id == 102:
            # Mod said confirmed (harassment); both agree unsafe, Pass 2 differs on category
            if model == "gemma4:12b":
                payload = {"id": 102, "verdict": "unsafe", "category": "harassment", "reason": "hostile"}
            else:
                payload = {"id": 102, "verdict": "unsafe", "category": "hate_speech", "reason": "different cat"}
        else:
            # Unlabeled row 103: both agree safe
            payload = {"id": 103, "verdict": "safe", "category": "safe", "reason": "clean"}
        return rc.RunnerResult(0, _envelope(payload, model=model), "")

    code = rc.main(
        [
            "--json",
            str(in_file),
            "--out-dir",
            str(out_dir),
            "--pass1-model",
            "gemma4:12b",
            "--pass2-model",
            "qwen3.5:4b",
        ],
        runner=fake_runner,
    )
    assert code == 0

    stdout = capsys.readouterr().out
    # Anonymized stdout by default: zero usernames and zero raw excerpts
    assert "synth_user_alpha" not in stdout
    assert "synth_user_beta" not in stdout
    assert "synth_user_gamma" not in stdout
    assert "Synthetic benign banter" not in stdout
    assert "Synthetic hostile message" not in stdout
    assert "LOCAL-LLM: used - gemma4:12b, qwen3.5:4b" in stdout

    results_path = out_dir / "results.json"
    disagreements_path = out_dir / "disagreements.json"
    assert results_path.is_file()
    assert disagreements_path.is_file()

    # Verify strict 0600 permissions on both output files
    assert stat.S_IMODE(os.stat(results_path).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(disagreements_path).st_mode) == 0o600

    results_doc = json.loads(results_path.read_text(encoding="utf-8"))
    dis_doc = json.loads(disagreements_path.read_text(encoding="utf-8"))

    # Usernames are never persisted to output files
    assert "synth_user_alpha" not in results_path.read_text(encoding="utf-8")

    summary = results_doc["summary"]
    assert summary["total_rows"] == 3
    assert summary["pass1"]["against_moderator"]["tp"] == 1
    assert summary["pass1"]["against_moderator"]["fp"] == 1
    assert summary["pass1"]["against_moderator"]["precision"] == pytest.approx(0.5)
    assert summary["pass1"]["against_moderator"]["recall"] == pytest.approx(1.0)
    assert summary["pass2"]["against_moderator"]["tn"] == 1
    assert summary["pass2"]["against_moderator"]["tp"] == 1
    assert summary["pass2"]["against_moderator"]["precision"] == pytest.approx(1.0)

    dis_by_id = {r["id"]: r["disagreements"] for r in dis_doc["rows"]}
    assert set(dis_by_id.keys()) == {101, 102}
    assert "mod_vs_pass1_verdict" in dis_by_id[101]
    assert "pass1_vs_pass2_verdict" in dis_by_id[101]
    assert "pass1_vs_pass2_category" in dis_by_id[102]


def test_show_excerpts_prints_sanitized_excerpts_without_usernames(rc, tmp_path, capsys):
    in_file = tmp_path / "infractions.json"
    rows = _sample_rows()[:1]
    rows[0]["excerpt"] = "Line one\nLine two\x07secret"
    in_file.write_text(json.dumps(rows), encoding="utf-8")
    out_dir = tmp_path / "out"

    def fake_runner(model, prompt, material):
        return rc.RunnerResult(
            0,
            _envelope({"id": 101, "verdict": "unsafe", "category": "spam", "reason": "mismatch"}),
            "",
        )

    code = rc.main(
        ["--json", str(in_file), "--out-dir", str(out_dir), "--skip-pass2", "--show-excerpts"],
        runner=fake_runner,
    )
    assert code == 0
    stdout = capsys.readouterr().out
    assert "synth_user_alpha" not in stdout
    assert "Line one Line two secret" in stdout
    assert "\x07" not in stdout


def test_dry_run_smoke_on_json_and_sqlite_ro(rc, tmp_path, capsys):
    # JSON dry-run
    in_json = tmp_path / "dump.json"
    in_json.write_text(json.dumps(_sample_rows()), encoding="utf-8")
    out_json = tmp_path / "out_json"

    code = rc.main(["--json", str(in_json), "--out-dir", str(out_json), "--dry-run"])
    assert code == 0
    out = capsys.readouterr().out
    assert "DRY-RUN" in out
    assert "synth_user_alpha" not in out
    assert stat.S_IMODE(os.stat(out_json / "results.json").st_mode) == 0o600
    assert stat.S_IMODE(os.stat(out_json / "disagreements.json").st_mode) == 0o600

    # Read-only SQLite dry-run
    db_path = tmp_path / "mod.db"
    conn = sqlite3.connect(db_path)
    conn.execute(
        "CREATE TABLE mod_infractions ("
        "id INTEGER PRIMARY KEY, username TEXT, category TEXT, confidence REAL, "
        "excerpt TEXT, human_verdict TEXT, corrected_category TEXT, created_at TEXT)"
    )
    for r in _sample_rows():
        conn.execute(
            "INSERT INTO mod_infractions VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                r["id"],
                r["username"],
                r["category"],
                r["confidence"],
                r["excerpt"],
                r["human_verdict"],
                r["corrected_category"],
                r["created_at"],
            ),
        )
    conn.commit()
    conn.close()

    out_db = tmp_path / "out_db"
    code_db = rc.main(["--db", str(db_path), "--out-dir", str(out_db), "--dry-run", "--skip-pass2"])
    assert code_db == 0
    doc = json.loads((out_db / "results.json").read_text(encoding="utf-8"))
    assert doc["meta"]["dry_run"] is True
    assert doc["summary"]["total_rows"] == 3
    assert doc["summary"]["pass2"] is None


def test_symlink_input_refused(rc, tmp_path):
    real = tmp_path / "real.json"
    real.write_text(json.dumps(_sample_rows()), encoding="utf-8")
    link = tmp_path / "link.json"
    link.symlink_to(real)
    with pytest.raises(rc.InputValidationError):
        rc.load_rows_from_json(link)


def test_duplicate_row_ids_refused(rc, tmp_path):
    dup = _sample_rows()[:1] * 2
    bad = tmp_path / "dup.json"
    bad.write_text(json.dumps(dup), encoding="utf-8")
    with pytest.raises(rc.InputValidationError, match="duplicate row id"):
        rc.load_rows_from_json(bad)


def test_atomic_write_refuses_symlink_target(rc, tmp_path):
    target = tmp_path / "real.json"
    target.write_text("{}", encoding="utf-8")
    link = tmp_path / "results.json"
    link.symlink_to(target)
    with pytest.raises(OSError, match="symlink"):
        rc.atomic_write_json(link, {"ok": True})


def test_atomic_write_refuses_symlink_parent_dir(rc, tmp_path):
    real_dir = tmp_path / "real_dir"
    real_dir.mkdir()
    link_dir = tmp_path / "link_dir"
    link_dir.symlink_to(real_dir)
    with pytest.raises(OSError, match="symlinked directory"):
        rc.atomic_write_json(link_dir / "results.json", {"ok": True})


def test_cli_rejects_unbounded_timeout_or_flag_like_model(rc, tmp_path):
    in_file = tmp_path / "in.json"
    in_file.write_text(json.dumps(_sample_rows()), encoding="utf-8")
    with pytest.raises(SystemExit):
        rc.main(["--json", str(in_file), "--dry-run", "--timeout", "99999"])
    with pytest.raises(SystemExit):
        rc.main(["--json", str(in_file), "--dry-run", "--pass1-model", "--evil"])


# ---------------------------------------------------------------------------
# replay_labeled.py: synced AIModeration._scan_message behavior tests
# ---------------------------------------------------------------------------


def _replay_args(profile: str = "general", ignored_categories=()):
    from ai.features.profiles import get_profile

    return SimpleNamespace(
        min_length=6,
        min_confidence=0.7,
        alert_min_confidence=0.5,
        leniency_max_confidence=0.95,
        reclaimed_tiers={"member", "veteran", "trusted", "creator"},
        ignored_categories=set(ignored_categories),
        profile=profile,
        profile_obj=get_profile(profile),
    )


async def test_replay_scan_flags_prompt_injection_and_evasion_attack_markers(replay):
    from ai.features.moderation import ModerationResult

    class SafeAnalyzer:
        async def analyze(self, content, username):
            return ModerationResult(True, "safe", 0.9, "looks fine", "none")

        async def adjudicate(self, kind, content, username, note=""):
            return "uncertain"

    # Zero-width padding evasion marker on a safe model verdict -> prompt_injection
    res, why = await replay.scan(SafeAnalyzer(), "hello\u200bworld test", "tester", "member", _replay_args())
    assert res is not None
    assert why == "prompt_injection"
    assert "evasion: zero-width characters" in res.reason


async def test_replay_scan_cybersecurity_ip_address_and_security_topic(replay):
    from ai.features.moderation import ModerationResult

    class CyberAnalyzer:
        def __init__(self):
            self.adjudications = []

        async def analyze(self, content, username):
            if "doxxing works" in content:
                return ModerationResult(False, "doxxing", 0.85, "mentions doxxing", "review")
            return ModerationResult(True, "safe", 0.9, "safe", "none")

        async def adjudicate(self, kind, content, username, note=""):
            self.adjudications.append(kind)
            if kind == "security_topic":
                return "educational"
            if kind == "ip_address":
                return "technical"
            return "uncertain"

    args = _replay_args(profile="cybersecurity")
    analyzer = CyberAnalyzer()

    # Technical public IP in cybersecurity profile is suppressed without alert
    res_ip, why_ip = await replay.scan(
        analyzer, "Saw C2 traffic from 93.184.216.34 in firewall logs", "tester", "member", args
    )
    assert res_ip is None
    assert "technical IP" in why_ip

    # Personal IP attribution in cybersecurity profile still alerts
    res_pers, why_pers = await replay.scan(
        analyzer, "His home ip is 93.184.216.34 go hit him", "tester", "member", args
    )
    assert res_pers is not None
    assert why_pers == "pii_exposure"

    # Ambiguous public IP invokes ip_address adjudicator
    res_amb, why_amb = await replay.scan(analyzer, "Check out 45.33.32.156 when you can", "tester", "member", args)
    assert res_amb is None
    assert "ip_address" in analyzer.adjudications
    assert "technical IP" in why_amb

    # Educational security topic suppresses doxxing alert
    res_sec, why_sec = await replay.scan(
        analyzer, "Can someone explain how doxxing works in OSINT defense?", "tester", "member", args
    )
    assert res_sec is None
    assert why_sec == "educational security topic"
    assert "security_topic" in analyzer.adjudications


async def test_replay_scan_hobbyist_weapons_hobby_adjudicator(replay):
    from ai.features.moderation import ModerationResult

    class HobbyAnalyzer:
        def __init__(self):
            self.adjudications = []

        async def analyze(self, content, username):
            return ModerationResult(False, "violence", 0.85, "mentions rifle", "review")

        async def adjudicate(self, kind, content, username, note=""):
            self.adjudications.append(kind)
            return "hobby" if kind == "weapons_hobby" else "uncertain"

    args = _replay_args(profile="hobbyist")
    analyzer = HobbyAnalyzer()
    res, why = await replay.scan(
        analyzer, "Cleaning my competition rifle before the range match", "tester", "member", args
    )
    assert res is None
    assert why == "weapons/hobby context"
    assert "weapons_hobby" in analyzer.adjudications
