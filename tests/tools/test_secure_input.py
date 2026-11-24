"""Unit tests for the masked secure-input registry/tool (local carry 5e7be463 re-port).

Covers .env upsert + 0600 perms, value never entering the return string, timeout clamping,
key validation, missing session/callback fail-closed, and the resolve->wake round trip.
"""

from __future__ import annotations

import os
import threading
import time
from pathlib import Path

import pytest

from tools import secure_input as si
from tools.approval_context import reset_current_session_key, set_current_session_key


@pytest.fixture
def hermes_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    # get_hermes_home reads the env var; clear any context override.
    return home


@pytest.fixture(autouse=True)
def _clean_registry():
    with si._lock:
        si._pending.clear()
        si._notify_callbacks.clear()
    yield
    with si._lock:
        si._pending.clear()
        si._notify_callbacks.clear()


def test_write_env_creates_chmods_and_upserts(hermes_home):
    p1 = si._write_env_value("GITHUB_TOKEN", "secret-abc")
    assert p1 == hermes_home / ".env"
    text = p1.read_text()
    assert "GITHUB_TOKEN=secret-abc" in text
    assert (p1.stat().st_mode & 0o777) == 0o600
    # Upsert replaces, never duplicates.
    si._write_env_value("GITHUB_TOKEN", "rotated")
    text = p1.read_text()
    assert text.count("GITHUB_TOKEN=") == 1
    assert "GITHUB_TOKEN=rotated" in text and "secret-abc" not in text
    # A second key appends without clobbering the first.
    si._write_env_value("OTHER_KEY", "x")
    assert "GITHUB_TOKEN=rotated" in p1.read_text()
    assert "OTHER_KEY=x" in p1.read_text()


def test_timeout_clamped_to_bounds():
    assert si._normalize_timeout(1) == si._MIN_TIMEOUT
    assert si._normalize_timeout(99999) == si._MAX_TIMEOUT
    assert si._normalize_timeout("not-an-int") == 300
    assert si._normalize_timeout(120) == 120


@pytest.mark.parametrize("bad", ["", "1LEADING_DIGIT", "HAS-DASH", "has space", "DOT.KEY"])
def test_invalid_key_names_rejected_without_blocking(bad):
    out = si.handle_request_secure_input(key_name=bad, prompt="p", timeout_seconds=30)
    assert out.startswith("Error: key_name")


def test_no_session_key_fails_closed(hermes_home):
    reset_current_session_key.__self__ if False else None  # no-op reference
    # No current session context -> get_current_session_key returns the default sentinel, which
    # has no registered notifier; either path must return an error, never block.
    out = si.handle_request_secure_input(key_name="MY_SECRET", timeout_seconds=30)
    assert out.startswith("Error")


def test_notify_failure_returns_error_and_cleans_up(hermes_home):
    token = set_current_session_key("sess-notify-fail")
    try:
        def boom(_data):
            raise RuntimeError("card delivery down")
        si.register_secure_input_notify("sess-notify-fail", boom)
        out = si.handle_request_secure_input(key_name="MY_SECRET", timeout_seconds=30)
        assert out.startswith("Error: secure-input card could not be delivered")
        assert not si._pending.get("sess-notify-fail")  # pending request cleaned up
    finally:
        si.unregister_secure_input_notify("sess-notify-fail")
        reset_current_session_key(token)


def test_full_round_trip_blocks_then_wakes_and_writes_env(hermes_home, monkeypatch):
    session_key = "sess-roundtrip"
    # contextvars don't cross a plain threading.Thread boundary; the worker resolves its session
    # through the HERMES_SESSION_KEY env fallback (exactly how a real gateway worker thread does).
    monkeypatch.setenv("HERMES_SESSION_KEY", session_key)
    captured = {}

    def notify(data):
        captured.update(data)

    si.register_secure_input_notify(session_key, notify)
    result = {}

    def worker():
        result["out"] = si.handle_request_secure_input(
            key_name="API_KEY", prompt="paste it", timeout_seconds=30)

    t = threading.Thread(target=worker)
    t.start()
    # Wait until the agent thread has delivered the card request to the notify callback.
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and not captured:
        time.sleep(0.01)
    assert captured["key_name"] == "API_KEY" and captured["request_id"]
    request_id = captured["request_id"]
    assert si._pending[session_key][request_id] is not None

    outcome = si.resolve_secure_input(session_key, request_id, "s3cr3t-value")
    assert outcome == "ok"
    t.join(timeout=5)
    assert not t.is_alive()
    assert "securely collected" in result["out"]
    # The confirmation must never contain the secret value.
    assert "s3cr3t-value" not in result["out"]
    env_text = (hermes_home / ".env").read_text()
    assert "API_KEY=s3cr3t-value" in env_text
    si.unregister_secure_input_notify(session_key)


def test_resolve_unknown_request_returns_not_found(hermes_home):
    assert si.resolve_secure_input("nope", "deadbeef", "v") == "not_found"


def test_unregister_clears_pending(hermes_home):
    si.register_secure_input_notify("s", lambda d: None)
    with si._lock:
        si._pending.setdefault("s", {"r": threading.Event()})
    si.unregister_secure_input_notify("s")
    assert "s" not in si._notify_callbacks and "s" not in si._pending
