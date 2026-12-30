"""Regression tests for standalone news runner and feed-check paths."""

import json
import runpy
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import news_runner


def test_runner_uses_configured_data_dir_outside_checkout(monkeypatch, tmp_path):
    data_dir = tmp_path / "configured-data"
    data_dir.mkdir()
    outside_dir = tmp_path / "unrelated-working-directory"
    outside_dir.mkdir()

    config = {
        "tech": {
            "enabled": True,
            "channel_id": 123456789012345678,
            "concurrency_limit": 2,
            "sources": {},
        }
    }
    (data_dir / "news_config.json").write_text(
        json.dumps(config), encoding="utf-8"
    )

    monkeypatch.setenv("DATA_DIR", str(data_dir))
    monkeypatch.chdir(outside_dir)

    created = {}

    class FakeFetcher:
        def __init__(self, cache_file):
            created["cache_file"] = cache_file

        def set_concurrency_limit(self, limit):
            created["concurrency_limit"] = limit

    monkeypatch.setattr(news_runner, "OptimizedNewsFetcher", FakeFetcher)
    settings = SimpleNamespace(
        news=SimpleNamespace(channel_id=lambda _category: None)
    )

    runner = news_runner.StandaloneNewsRunner("tech", settings)

    assert runner.config == config
    assert created["cache_file"] == str(data_dir / "feed_cache_tech.json")
    assert created["concurrency_limit"] == 2
    assert not (outside_dir / "data").exists()


def test_runner_creates_cache_directory(monkeypatch, tmp_path):
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    config_path = config_dir / "news_config.json"
    config_path.write_text(
        json.dumps({"vendor_alerts": {"enabled": True, "concurrency_limit": 3}}),
        encoding="utf-8",
    )
    cache_path = tmp_path / "new-cache-directory" / "feed_cache_vendor_alerts.json"

    def fake_state_path(filename):
        return config_path if filename == "news_config.json" else cache_path

    monkeypatch.setattr(news_runner, "state_path", fake_state_path)

    created = {}

    class FakeFetcher:
        def __init__(self, cache_file):
            created["cache_file"] = cache_file

        def set_concurrency_limit(self, _limit):
            pass

    monkeypatch.setattr(news_runner, "OptimizedNewsFetcher", FakeFetcher)
    settings = SimpleNamespace(
        news=SimpleNamespace(channel_id=lambda _category: None)
    )

    runner = news_runner.StandaloneNewsRunner("vendor_alerts", settings)

    assert runner.config["vendor_alerts"]["enabled"] is True
    assert created["cache_file"] == str(cache_path)
    assert cache_path.parent.is_dir()

def test_xray_feed_check_bootstraps_from_an_unrelated_cwd(monkeypatch, tmp_path):
    repo_root = Path(__file__).resolve().parents[2]
    script = repo_root / "scripts" / "feed-check" / "test_xray_chart.py"
    expected_bot_root = repo_root / "penguin-overlord"
    monkeypatch.chdir(tmp_path)

    namespace = runpy.run_path(str(script))

    assert namespace["BOT_ROOT"] == expected_bot_root
    assert str(expected_bot_root) in sys.path


def test_vendor_alerts_feed_check_runs_from_an_unrelated_cwd(tmp_path):
    repo_root = Path(__file__).resolve().parents[2]
    script = repo_root / "scripts" / "feed-check" / "test_vendor_alerts_integration.py"
    result = subprocess.run(
        [sys.executable, str(script)],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stdout + result.stderr
