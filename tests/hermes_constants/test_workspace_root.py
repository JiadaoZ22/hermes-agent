"""Tests for the native workspace-root (data-dir) resolver.

A user can choose where the agent's working *data* lives at build/setup time via
``HERMES_WORKSPACE_ROOT`` (or the ``storage.workspace_root`` config the launcher
exports). Control/secret state stays under ``HERMES_HOME``; relocatable knowledge
and output directories resolve under the workspace root. When the workspace root
is unset, every path is byte-identical to the legacy ``get_hermes_home()/<name>``
layout, so existing installs and the whole test suite are unaffected.
"""
from __future__ import annotations

import os
from pathlib import Path

import pytest

import hermes_constants as C


# The directories the split layout is allowed to relocate. Anything not in this
# set must keep resolving under HERMES_HOME (control/secret/runtime material).
RELOCATABLE = {
    "sessions", "memories", "cron", "logs", "cache", "plugins", "skills",
    "kanban", "platforms", "backups", "images", "image_cache", "audio_cache",
    "telemetry", "pending_messages", "state", "hooks", "gateway",
    "terminal-sessions", "source-checks", "plugin-update-checks", "installs",
    "tools",
}

# Must NEVER leave the control home, regardless of a workspace root.
CONTROL_ONLY = {
    ".env", "config.yaml", "state.db", "projects.db", "kanban.db",
    "install_id", "log_hash_salt", "SOUL.md", "runtime", "pairing",
}


@pytest.fixture
def isolated(monkeypatch, tmp_path):
    home = tmp_path / "home"
    ws = tmp_path / "workspace"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    # No workspace by default: pure legacy behavior.
    monkeypatch.delenv("HERMES_WORKSPACE_ROOT", raising=False)
    C.reset_workspace_root_cache()
    yield home, ws
    C.reset_workspace_root_cache()


def test_no_workspace_root_matches_legacy_layout(isolated):
    home, _ = isolated
    for name in RELOCATABLE:
        assert C.get_data_dir(name) == home / name


def test_workspace_root_relocates_data_dirs(isolated):
    home, ws = isolated
    os.environ["HERMES_WORKSPACE_ROOT"] = str(ws)
    C.reset_workspace_root_cache()
    for name in RELOCATABLE:
        assert C.get_data_dir(name) == ws / name


def test_control_only_paths_never_relocate(isolated):
    home, ws = isolated
    os.environ["HERMES_WORKSPACE_ROOT"] = str(ws)
    C.reset_workspace_root_cache()
    # A control path joined via the home resolver stays in home even if a caller
    # asks for it through the generic joiner: unknown names default to home.
    for name in CONTROL_ONLY:
        assert C.get_data_dir(name) == home / name


def test_workspace_root_expands_user_and_vars(monkeypatch, tmp_path):
    home = tmp_path / "home"; home.mkdir()
    ws_parent = tmp_path / "wsroot"
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("MY_WS", str(ws_parent))
    monkeypatch.setenv("HERMES_WORKSPACE_ROOT", "$MY_WS/agent")
    C.reset_workspace_root_cache()
    assert C.get_data_dir("sessions") == ws_parent / "agent" / "sessions"


def test_workspace_root_cached_and_resettable(isolated):
    home, ws = isolated
    os.environ["HERMES_WORKSPACE_ROOT"] = str(ws)
    C.reset_workspace_root_cache()
    first = C.get_data_dir("cache")
    second = C.get_data_dir("cache")
    assert first == second  # same resolved root (root itself is memoized)
    # Pointing the env elsewhere only takes effect after the documented reset.
    os.environ["HERMES_WORKSPACE_ROOT"] = str(ws / "moved")
    assert C.get_data_dir("cache") == ws / "cache"
    C.reset_workspace_root_cache()
    assert C.get_data_dir("cache") == ws / "moved" / "cache"


def test_get_data_dir_supports_nested_subpath(isolated):
    home, ws = isolated
    os.environ["HERMES_WORKSPACE_ROOT"] = str(ws)
    C.reset_workspace_root_cache()
    assert C.get_data_dir("cache", "scratch", "x") == ws / "cache" / "scratch" / "x"
    # legacy nested join still works without a workspace
    C.reset_workspace_root_cache()
    del os.environ["HERMES_WORKSPACE_ROOT"]
    C.reset_workspace_root_cache()
    assert C.get_data_dir("logs", "curator") == home / "logs" / "curator"


def test_empty_workspace_root_is_treated_as_unset(isolated):
    home, _ = isolated
    os.environ["HERMES_WORKSPACE_ROOT"] = "   "
    C.reset_workspace_root_cache()
    assert C.get_data_dir("sessions") == home / "sessions"


def test_workspace_active_flag(isolated):
    home, ws = isolated
    C.reset_workspace_root_cache()
    assert C.workspace_root_active() is False
    os.environ["HERMES_WORKSPACE_ROOT"] = str(ws)
    C.reset_workspace_root_cache()
    assert C.workspace_root_active() is True
    assert C.get_workspace_root() == ws


def test_profile_override_wins_over_workspace_root(isolated, tmp_path):
    """A context-local profile override must keep that profile's data under its own home.

    Regression guard: with a workspace root set, get_data_dir used to anchor every
    relocatable dir at the shared root, which would merge multiplex/routed profiles'
    sessions, memories and cron into one place and break profile isolation (#4707).
    """
    home, ws = isolated
    os.environ["HERMES_WORKSPACE_ROOT"] = str(ws)
    C.reset_workspace_root_cache()

    # Default process home -> workspace root, as before.
    assert C.get_data_dir("sessions") == ws / "sessions"

    # Bind a routed profile home via the real context-local override mechanism.
    profile_home = tmp_path / "routed-profile-home"
    profile_home.mkdir()
    token = C.set_hermes_home_override(profile_home)
    try:
        # The override wins: relocatable data resolves under the profile's own home,
        # never the launch profile's workspace root.
        assert C.get_hermes_home_override() == str(profile_home)
        assert C.get_data_dir("sessions") == profile_home / "sessions"
        assert C.get_data_dir("cron", "jobs.json") == profile_home / "cron" / "jobs.json"
        # And it does not leak into the workspace root.
        assert not str(C.get_data_dir("sessions")).startswith(str(ws))
    finally:
        C.reset_hermes_home_override(token)

    # Override cleared -> workspace root applies again.
    assert C.get_hermes_home_override() is None
    assert C.get_data_dir("sessions") == ws / "sessions"
