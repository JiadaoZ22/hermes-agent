"""Unit tests for the deletion-fence plugin's turn-provenance policy.

The plugin ships in the hyphenated directory ``plugins/deletion-fence/`` (not a valid
Python module name), so it is loaded from its file path like the security-guidance plugin
tests do. The hook functions are then called directly — the same callables ``register``
wires to the lifecycle — asserting the directive the plugin returns; the platform turns an
``action: approve`` directive into the human-approval gate.
"""

from __future__ import annotations

import importlib.util
import sys
import types
from pathlib import Path

import pytest


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _load_plugin(monkeypatch):
    """Fresh module load with the kill switches cleared so state never leaks."""
    monkeypatch.delenv("DELETION_FENCE_DISABLE", raising=False)
    monkeypatch.delenv("DELETION_FENCE_DRY_RUN", raising=False)
    plugin_dir = _repo_root() / "plugins" / "deletion-fence"
    mod_name = "hermes_plugins.deletion_fence_under_test"
    if "hermes_plugins" not in sys.modules:
        ns = types.ModuleType("hermes_plugins")
        ns.__path__ = []
        sys.modules["hermes_plugins"] = ns
    spec = importlib.util.spec_from_file_location(
        mod_name,
        plugin_dir / "__init__.py",
        submodule_search_locations=[str(plugin_dir)],
    )
    mod = importlib.util.module_from_spec(spec)
    mod.__package__ = mod_name
    mod.__path__ = [str(plugin_dir)]
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


TURN = "sess-1:task-1:abc12345"
OTHER_TURN = "sess-1:task-2:zz999999"


def test_delete_of_file_created_this_turn_is_allowed(tmp_path, monkeypatch):
    fence = _load_plugin(monkeypatch)
    f = tmp_path / "made_by_agent.txt"
    # post hook only records; the real file must exist for the existence check.
    f.write_text("x")
    fence._on_post_tool_call("write_file", {"path": str(f)}, turn_id=TURN)
    assert fence._on_pre_tool_call("delete_file", {"path": str(f)}, turn_id=TURN) is None


def test_delete_of_pre_existing_file_escalates(tmp_path, monkeypatch):
    fence = _load_plugin(monkeypatch)
    f = tmp_path / "user_data.txt"
    f.write_text("important")  # existed before the turn; agent never created it
    directive = fence._on_pre_tool_call("delete_file", {"path": str(f)}, turn_id=TURN)
    assert directive is not None
    assert directive["action"] == "approve"
    assert "deletion-fence" in directive["message"]
    assert str(f) in directive["message"]
    assert directive["rule_key"].startswith("deletion-fence:")


def test_file_created_in_a_different_turn_is_not_owned(tmp_path, monkeypatch):
    fence = _load_plugin(monkeypatch)
    f = tmp_path / "earlier.txt"
    f.write_text("x")
    fence._on_post_tool_call("write_file", {"path": str(f)}, turn_id=OTHER_TURN)
    directive = fence._on_pre_tool_call("delete_file", {"path": str(f)}, turn_id=TURN)
    assert directive is not None and directive["action"] == "approve"


def test_deleting_missing_file_does_not_escalate(tmp_path, monkeypatch):
    fence = _load_plugin(monkeypatch)
    gone = tmp_path / "already_gone.txt"
    assert fence._on_pre_tool_call("delete_file", {"path": str(gone)}, turn_id=TURN) is None


def test_terminal_rm_of_pre_existing_file_escalates(tmp_path, monkeypatch):
    fence = _load_plugin(monkeypatch)
    f = tmp_path / "report.csv"
    f.write_text("rows")
    directive = fence._on_pre_tool_call("terminal", {"command": f"rm {f}"}, turn_id=TURN)
    assert directive is not None and directive["action"] == "approve"


def test_terminal_rm_of_turn_created_file_allowed(tmp_path, monkeypatch):
    fence = _load_plugin(monkeypatch)
    f = tmp_path / "scratch.tmp"
    f.write_text("x")
    fence._on_post_tool_call("terminal", {"command": f"touch {f}"}, turn_id=TURN)
    assert fence._on_pre_tool_call(
        "terminal", {"command": f"rm {f}"}, turn_id=TURN
    ) is None


def test_terminal_rm_with_unresolvable_relative_path_escalates(tmp_path, monkeypatch):
    fence = _load_plugin(monkeypatch)
    directive = fence._on_pre_tool_call(
        "terminal", {"command": "rm -f relative_file.txt"}, turn_id=TURN
    )
    assert directive is not None and directive["action"] == "approve"


def test_shutil_rmtree_is_detected(tmp_path, monkeypatch):
    fence = _load_plugin(monkeypatch)
    d = tmp_path / "tree"
    d.mkdir()
    directive = fence._on_pre_tool_call(
        "terminal", {"command": f"python -c 'import shutil; shutil.rmtree(\"{d}\")'"},
        turn_id=TURN,
    )
    assert directive is not None and directive["action"] == "approve"


def test_non_delete_tools_pass_through(tmp_path, monkeypatch):
    fence = _load_plugin(monkeypatch)
    assert fence._on_pre_tool_call(
        "write_file", {"path": str(tmp_path / "a")}, turn_id=TURN
    ) is None
    assert fence._on_pre_tool_call(
        "terminal", {"command": "ls -la /tmp"}, turn_id=TURN
    ) is None


def test_disable_kill_switch(tmp_path, monkeypatch):
    fence = _load_plugin(monkeypatch)
    monkeypatch.setenv("DELETION_FENCE_DISABLE", "1")
    f = tmp_path / "user_data.txt"
    f.write_text("x")
    assert fence._on_pre_tool_call("delete_file", {"path": str(f)}, turn_id=TURN) is None


def test_dry_run_logs_but_allows(tmp_path, monkeypatch):
    fence = _load_plugin(monkeypatch)
    monkeypatch.setenv("DELETION_FENCE_DRY_RUN", "1")
    f = tmp_path / "user_data.txt"
    f.write_text("x")
    assert fence._on_pre_tool_call("delete_file", {"path": str(f)}, turn_id=TURN) is None


def test_session_end_clears_turn_provenance(tmp_path, monkeypatch):
    fence = _load_plugin(monkeypatch)
    f = tmp_path / "ephemeral.txt"
    f.write_text("x")
    fence._on_post_tool_call("write_file", {"path": str(f)}, turn_id=TURN)
    fence._on_session_end(session_id="sess-1")
    directive = fence._on_pre_tool_call("delete_file", {"path": str(f)}, turn_id=TURN)
    assert directive is not None and directive["action"] == "approve"


def test_register_wires_three_hooks():
    # Load without the autouse env assumptions; kill switches default off.
    plugin_dir = _repo_root() / "plugins" / "deletion-fence"
    spec = importlib.util.spec_from_file_location(
        "hermes_plugins.deletion_fence_register", plugin_dir / "__init__.py",
        submodule_search_locations=[str(plugin_dir)],
    )
    assert spec is not None and spec.loader is not None
    fence = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fence)

    calls: list[str] = []

    class _Ctx:
        def register_hook(self, name, fn):
            calls.append(name)

    fence.register(_Ctx())
    assert calls == ["pre_tool_call", "post_tool_call", "on_session_end"]
