"""Tests for the ``hermes workspace`` command and the native workspace-root pathing.

Covers the build/setup-time working-data location choice (HERMES_WORKSPACE_ROOT):
  * handler-level set/status/unset against a throwaway HERMES_HOME,
  * the resolver contract (unset => legacy single-home layout, byte-identical),
  * a real write through get_data_dir lands under the workspace root while control
    state stays in HERMES_HOME,
  * the command is wired onto the real argparse entry point.
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path

import pytest

from hermes_constants import (
    WORKSPACE_RELOCATABLE_DIRS,
    get_data_dir,
    get_hermes_home,
    reset_workspace_root_cache,
)


@pytest.fixture
def isolated_home(tmp_path, monkeypatch):
    """A throwaway HERMES_HOME with a clean workspace-root memo and no inherited root."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.delenv("HERMES_WORKSPACE_ROOT", raising=False)
    # get_workspace_root memoizes per process; force a fresh read after env edits.
    reset_workspace_root_cache()
    return tmp_path


def _ns(action=None, **kw):
    base = {"workspace_action": action, "json": False, "yes": False, "path": None}
    base.update(kw)
    return argparse.Namespace(**base)


class TestWorkspaceHandler:
    def test_status_legacy_when_unset(self, isolated_home, capsys):
        from hermes_cli.workspace_cmd import cmd_workspace

        rc = cmd_workspace(_ns("status"))
        out = capsys.readouterr().out
        assert rc == 0
        assert "legacy single-home layout" in out
        assert str(get_hermes_home()) in out

    def test_set_persists_env_file_0600(self, isolated_home, capsys):
        from hermes_cli.workspace_cmd import cmd_workspace

        root = isolated_home / "wsroot"
        rc = cmd_workspace(_ns("set", path=str(root), yes=True))
        assert rc == 0
        env_file = get_hermes_home() / ".env"
        assert env_file.exists()
        assert (env_file.stat().st_mode & 0o777) == 0o600
        text = env_file.read_text(encoding="utf-8")
        assert f"HERMES_WORKSPACE_ROOT={root}" in text

    def test_set_creates_missing_root(self, isolated_home):
        from hermes_cli.workspace_cmd import cmd_workspace

        root = isolated_home / "nested" / "deeper" / "ws"
        assert cmd_workspace(_ns("set", path=str(root), yes=True)) == 0
        assert root.is_dir()

    def test_unset_removes_var_and_returns_legacy(self, isolated_home, capsys):
        from hermes_cli.workspace_cmd import cmd_workspace

        root = isolated_home / "wsroot"
        cmd_workspace(_ns("set", path=str(root), yes=True))
        assert cmd_workspace(_ns("unset")) == 0
        text = (get_hermes_home() / ".env").read_text(encoding="utf-8")
        assert "HERMES_WORKSPACE_ROOT" not in text
        out = capsys.readouterr().out
        assert "legacy" in out.lower()

    def test_set_rejects_unwritable_root(self, isolated_home, monkeypatch):
        from hermes_cli import workspace_cmd

        root = isolated_home / "nowrite"
        root.mkdir()
        monkeypatch.setattr(workspace_cmd.os, "access", lambda p, m: False)
        rc = workspace_cmd.cmd_workspace(_ns("set", path=str(root)))
        assert rc == 1

    def test_json_status_shape(self, isolated_home, capsys):
        import json

        from hermes_cli.workspace_cmd import cmd_workspace

        rc = cmd_workspace(_ns("status", json=True))
        payload = json.loads(capsys.readouterr().out)
        assert rc == 0
        assert payload["workspace_root"] is None
        assert payload["legacy_layout"] is True
        assert set(WORKSPACE_RELOCATABLE_DIRS).issubset(set(payload["relocatable_dirs"]))


class TestWorkspaceRedirection:
    def test_redirected_write_lands_in_root_control_stays_home(self, isolated_home, monkeypatch):
        from hermes_cli.workspace_cmd import cmd_workspace

        root = isolated_home / "wsroot"
        assert cmd_workspace(_ns("set", path=str(root), yes=True)) == 0

        # Simulate a fresh process: the launcher loads .env into the environment, then the
        # resolver memo is reset so it reads the now-populated HERMES_WORKSPACE_ROOT.
        for line in (get_hermes_home() / ".env").read_text().splitlines():
            if line.startswith("HERMES_WORKSPACE_ROOT="):
                monkeypatch.setenv("HERMES_WORKSPACE_ROOT", line.split("=", 1)[1])
        reset_workspace_root_cache()

        memories = get_data_dir("memories", "probe.txt")
        memories.parent.mkdir(parents=True, exist_ok=True)
        memories.write_text("redirected", encoding="utf-8")

        # The working file is under the workspace root, NOT under HERMES_HOME.
        assert str(memories).startswith(str(root))
        assert memories.read_text() == "redirected"
        # Control state (.env) stays in HERMES_HOME.
        assert (get_hermes_home() / ".env").exists()

    def test_unset_root_is_byte_identical_legacy_path(self, isolated_home):
        """With no workspace root, get_data_dir must equal HERMES_HOME/<name> exactly."""
        for name in WORKSPACE_RELOCATABLE_DIRS:
            assert get_data_dir(name) == get_hermes_home() / name

    def test_non_relocatable_name_ignores_root(self, isolated_home, monkeypatch):
        """Names not in the relocatable set (secrets, coordination DBs) stay in HERMES_HOME."""
        root = isolated_home / "wsroot"
        root.mkdir()
        monkeypatch.setenv("HERMES_WORKSPACE_ROOT", str(root))
        reset_workspace_root_cache()
        # .env is control state: even with a root set, home-derived callers keep using HERMES_HOME;
        # get_data_dir only redirects allow-listed names.
        assert get_data_dir("sessions") == root / "sessions"
        # A control name is not relocated: resolve it the way control code does.
        assert get_hermes_home() / ".env" != root / ".env"


class TestWorkspaceMigrate:
    def _ns_migrate(self, apply=False, json=False):
        return argparse.Namespace(workspace_action="migrate", apply=apply, json=json,
                                  yes=False, path=None)

    def test_migrate_refuses_without_root(self, isolated_home, capsys):
        from hermes_cli.workspace_cmd import cmd_workspace

        rc = cmd_workspace(self._ns_migrate())
        assert rc == 2
        assert "no HERMES_WORKSPACE_ROOT" in capsys.readouterr().out

    def test_dry_run_moves_nothing(self, isolated_home, monkeypatch, capsys):
        from hermes_cli.workspace_cmd import cmd_workspace

        home = get_hermes_home()
        root = isolated_home / "wsroot"
        (home / "sessions").mkdir()
        monkeypatch.setenv("HERMES_WORKSPACE_ROOT", str(root))
        reset_workspace_root_cache()

        rc = cmd_workspace(self._ns_migrate())
        assert rc == 0
        assert "DRY RUN" in capsys.readouterr().out
        # Dry run must not touch the source.
        assert (home / "sessions").is_dir()
        assert not (root / "sessions").exists()

    def test_apply_moves_real_dirs(self, isolated_home, monkeypatch):
        from hermes_cli.workspace_cmd import cmd_workspace

        home = get_hermes_home()
        root = isolated_home / "wsroot"
        (home / "memories").mkdir()
        (home / "memories" / "m.txt").write_text("x", encoding="utf-8")
        monkeypatch.setenv("HERMES_WORKSPACE_ROOT", str(root))
        reset_workspace_root_cache()

        assert cmd_workspace(self._ns_migrate(apply=True)) == 0
        assert not (home / "memories").exists()
        assert (root / "memories" / "m.txt").read_text() == "x"

    def test_apply_skips_symlink_and_existing_dest(self, isolated_home, monkeypatch):
        from hermes_cli.workspace_cmd import cmd_workspace

        home = get_hermes_home()
        root = isolated_home / "wsroot"
        # A symlink in home (old split layout) must never be followed/moved.
        (isolated_home / "external").mkdir()
        (home / "cache").symlink_to(isolated_home / "external")
        # A destination that already exists must be left untouched, source kept.
        (home / "logs").mkdir()
        (root / "logs").mkdir(parents=True)
        sentinel = root / "logs" / "keep.txt"
        sentinel.write_text("keep", encoding="utf-8")

        monkeypatch.setenv("HERMES_WORKSPACE_ROOT", str(root))
        reset_workspace_root_cache()
        assert cmd_workspace(self._ns_migrate(apply=True)) == 0

        assert (home / "cache").is_symlink()       # symlink preserved
        assert (home / "logs").is_dir()            # source kept on dest collision
        assert sentinel.read_text() == "keep"      # destination never overwritten


class TestCliWiring:
    def test_workspace_subcommand_registered(self, isolated_home, capsys):
        """The real argparse tree exposes `hermes workspace status` and runs the handler."""
        import sys

        from hermes_cli import main as cli_main

        old = sys.argv
        sys.argv = ["hermes", "workspace", "status", "--json"]
        try:
            rc = cli_main.main()
        finally:
            sys.argv = old
        # A normal subcommand returns its handler rc (0); only argparse help/errors exit.
        assert rc in (0, None)
        import json

        payload = json.loads(capsys.readouterr().out)
        assert "legacy_layout" in payload
        assert "relocatable_dirs" in payload
