"""``hermes workspace`` — inspect and choose the agent working-data (workspace) root.

The workspace root is a *build/setup-time* location choice. When
``HERMES_WORKSPACE_ROOT`` points at a directory, every relocatable knowledge/output
directory (sessions, memories, skills, cron, logs, cache, plugins, kanban, platforms,
backups, images, telemetry, state, hooks, ...) resolves under it. The control home
(``HERMES_HOME``) keeps only secret/runtime state that must stay on a filesystem which
supports ownership and 0600 permissions: ``.env``, ``config.yaml``, the coordination
SQLite DBs, sockets/locks and pairing data.

Unset/blank => the legacy single-home layout, byte-identical to before this feature.
"""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path
from typing import Optional

from hermes_constants import (
    WORKSPACE_RELOCATABLE_DIRS,
    get_data_dir,
    get_hermes_home,
    get_workspace_root,
)


def _relocatable_sorted() -> list[str]:
    return sorted(WORKSPACE_RELOCATABLE_DIRS)


def cmd_workspace(args) -> int:
    action = getattr(args, "workspace_action", "status")

    if action == "set":
        return _set(args)
    if action == "unset":
        return _unset(args)
    if action == "migrate":
        return _migrate(args)
    if action == "status":
        return _status(args)
    # No action => default to status (argparse marks required unless handled).
    return _status(args)


def _env_path() -> Path:
    return get_hermes_home() / ".env"


def _read_env_lines(path: Path) -> list[str]:
    if not path.exists():
        return []
    return path.read_text(encoding="utf-8").splitlines()


def _write_env(path: Path, lines: list[str]) -> None:
    text = "\n".join(lines)
    if lines and not text.endswith("\n"):
        text += "\n"
    path.write_text(text, encoding="utf-8")
    try:
        path.chmod(0o600)
    except OSError:
        pass


def _persist(root: Optional[str]) -> None:
    """Write/remove HERMES_WORKSPACE_ROOT in HERMES_HOME/.env (0600, never stdout)."""
    path = _env_path()
    lines = _read_env_lines(path)
    key = "HERMES_WORKSPACE_ROOT"
    kept = [ln for ln in lines if not ln.startswith(key + "=")]
    if root:
        kept.append(f"{key}={root}")
    path.parent.mkdir(parents=True, exist_ok=True)
    _write_env(path, kept)


def _set(args) -> int:
    raw: str = args.path
    root = Path(os.path.expanduser(raw)).resolve()
    try:
        root.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        print(f"workspace set: cannot create {root}: {exc}")
        return 1
    if not os.access(root, os.W_OK):
        print(f"workspace set: {root} is not writable by this user")
        return 1
    _persist(str(root))
    if getattr(args, "json", False):
        print(json.dumps({"workspace_root": str(root), "env_file": str(_env_path())}, indent=2))
        return 0
    print(f"Workspace root set to: {root}")
    print(f"Persisted in      : {_env_path()} (HERMES_WORKSPACE_ROOT)")
    print("Restart Hermes (and any gateway service) for the new location to take effect.")
    if not getattr(args, "yes", False):
        print("Tip: existing data is not moved automatically. Run "
              "`hermes workspace migrate` to relocate current working data into the root.")
    return 0


def _unset(args) -> int:
    _persist(None)
    if getattr(args, "json", False):
        print(json.dumps({"workspace_root": None, "legacy_layout": True}, indent=2))
        return 0
    print("HERMES_WORKSPACE_ROOT removed; Hermes now uses the legacy single-home layout "
          "after restart.")
    return 0


def _migrate(args) -> int:
    """Move existing relocatable dirs from HERMES_HOME into the workspace root.

    Dry-run by default (repo convention); ``--apply`` performs the moves. Refuses to run
    unless a workspace root is configured. A source that is already a symlink (the prior
    split-layout install) is reported and skipped so a native migration never follows or
    clobbers an existing link. A destination that already exists is skipped, never merged
    blindly, so no data is overwritten.
    """
    apply = bool(getattr(args, "apply", False))
    root = get_workspace_root()
    home = get_hermes_home()
    if root is None:
        print("workspace migrate: no HERMES_WORKSPACE_ROOT set. "
              "Run `hermes workspace set <PATH>` first.")
        return 2
    root.mkdir(parents=True, exist_ok=True)

    plan: list[tuple[str, Path, Path, str]] = []
    for name in _relocatable_sorted():
        src = home / name
        dst = root / name
        if not src.exists() and not src.is_symlink():
            continue  # nothing to move
        if src.is_symlink():
            plan.append((name, src, dst, "symlink-skip"))
        elif dst.exists():
            plan.append((name, src, dst, "dest-exists-skip"))
        else:
            plan.append((name, src, dst, "move"))

    movable = [p for p in plan if p[3] == "move"]
    if getattr(args, "json", False):
        print(json.dumps({
            "workspace_root": str(root),
            "hermes_home": str(home),
            "apply": apply,
            "plan": [{"name": n, "src": str(s), "dst": str(d), "action": a} for n, s, d, a in plan],
        }, indent=2))
    else:
        mode = "APPLY" if apply else "DRY RUN"
        print(f"workspace migrate [{mode}]  home={home}  root={root}")
        if not plan:
            print("No relocatable data found under HERMES_HOME — nothing to move.")
        for name, src, dst, action in plan:
            if action == "move":
                print(f"  MOVE   {name:<22} {src} -> {dst}")
            else:
                print(f"  SKIP   {name:<22} ({action})")
        if not apply and movable:
            print(f"\n{len(movable)} dir(s) would move. Re-run with --apply to perform the moves, "
                  "then restart Hermes.")

    if not apply:
        return 0
    moved = 0
    for name, src, dst, action in plan:
        if action != "move":
            continue
        shutil.move(str(src), str(dst))
        moved += 1
    if not getattr(args, "json", False):
        print(f"\nMoved {moved} dir(s) into {root}. Restart Hermes (and any gateway service).")
    return 0


def _status(args) -> int:
    root = get_workspace_root()
    home = get_hermes_home()
    sample = {name: str(get_data_dir(name)) for name in _relocatable_sorted()[:6]}
    if getattr(args, "json", False):
        payload = {
            "hermes_home": str(home),
            "workspace_root": str(root) if root is not None else None,
            "legacy_layout": root is None,
            "relocatable_dirs": _relocatable_sorted(),
            "resolved_sample": sample,
        }
        print(json.dumps(payload, indent=2))
        return 0
    print("Hermes workspace status")
    print("=" * 56)
    print(f"HERMES_HOME (control/secret state) : {home}")
    if root is None:
        print("HERMES_WORKSPACE_ROOT             : (unset — legacy single-home layout)")
        print("Working data resolves under HERMES_HOME.")
    else:
        print(f"HERMES_WORKSPACE_ROOT             : {root}")
        print("Relocatable working data resolves under the workspace root;")
        print("control/secret state stays in HERMES_HOME.")
    print()
    print("Relocatable directories:")
    for name in _relocatable_sorted():
        print(f"  - {name:<22} -> {get_data_dir(name)}")
    return 0
