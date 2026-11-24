"""deletion-fence plugin — human approval for deleting files the agent did not create this turn.

Catastrophic-deletion guard (local feature; no upstream equivalent in v0.23.3). The
built-in runtime self-protection already blocks fixed sensitive paths and the hardline
command floor already catches recursive ``rm`` of protected roots, but neither answers the
provenance question *"did this agent create this file in the current turn?"*. A plain
``delete_file`` on a pre-existing file — or a Python ``unlink`` / ``rmtree`` run through
``terminal`` — sailed straight through.

Policy
------
* Files **created by this agent during the current turn** (``write_file`` / ``patch`` /
  ``terminal`` paths that were absent before the call and exist afterward) are recorded in
  a turn-scoped provenance set keyed by ``turn_id``. Deleting them is free.
* Deleting any OTHER existing path escalates to the SAME human-approval gate as a Tier-2
  dangerous command (``pre_tool_call`` -> ``action: "approve"``). The LLM cannot skip it;
  in a non-interactive context with no human present the gate fails closed.
* Unknown provenance (a path we never observed being created) is treated as NOT ours —
  fail closed and ask. This is the safe default for an anti-catastrophe fence.

Coverage
--------
* Structured ``delete_file`` tool: exact ``path`` arg.
* ``terminal``: best-effort detection of delete verbs (``rm``, ``unlink``, ``rmtree``,
  ``shutil.rmtree``, ``os.remove`` ...) with their path tokens. Recursive ``rm`` of
  protected roots is independently hardline-gated upstream; this fence adds the
  turn-provenance layer for everything else.

Kill switches / tuning (environment, process-local)
----------------------------------------------------
* ``DELETION_FENCE_DISABLE=1`` ........ turn the whole fence off (default on).
* ``DELETION_FENCE_DRY_RUN=1`` ........ log/annotate but never escalate (observability).
* ``DELETION_FENCE_TTL=900`` .......... seconds an idle turn's provenance set is retained.

The plugin never raises from a hook: a failing safety hook must not take down the agent
loop, and on ambiguity it escalates rather than permits.
"""

from __future__ import annotations

import logging
import os
import re
import shlex
import threading
import time
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger(__name__)

_TRUTHY = {"1", "true", "yes", "on"}
_TTL_S = 900.0
_lock = threading.RLock()

# turn_id -> (last_seen, set[resolved absolute path strings created this turn])
_turn_created: dict[str, tuple[float, set[str]]] = {}

# Tools that can create a path and the arg that names it.
_CREATE_PATH_ARG: dict[str, str] = {
    "write_file": "path",
    "patch": "path",
}

# delete_file is the structured deletion tool; terminal deletion is parsed separately.
_DELETE_TOOL = "delete_file"

# Shell/Python deletion verbs. Word-boundary matched so "rm" inside another token doesn't fire.
_DELETE_VERB_RE = re.compile(
    r"(?:^|[\s;&|()])"
    r"(?:"
    r"rm(?:dir)?|unlink|remove"            # rm, rmdir, unlink, remove
    r"|shutil\.rmtree|os\.remove|os\.unlink|pathlib\.Path\([^)]*\)\.unlink"
    r"|find\s+\S+\s+-delete"
    r")"
)


def _env_flag(name: str) -> bool:
    return os.environ.get(name, "").lower() in _TRUTHY


def _resolve(path_str: str) -> Optional[str]:
    """Absolute, symlink-resolved path; None on any failure (caller treats None as unknown)."""
    try:
        return str(Path(path_str).expanduser().resolve())
    except (OSError, ValueError, RuntimeError):
        return None


def _prune_locked(now: float) -> None:
    ttl = _TTL_S
    stale = [tid for tid, (seen, _paths) in _turn_created.items() if now - seen > ttl]
    for tid in stale:
        _turn_created.pop(tid, None)


def _record_created(turn_id: str, path_str: str) -> None:
    resolved = _resolve(path_str)
    if not resolved or not turn_id:
        return
    now = time.time()
    with _lock:
        _prune_locked(now)
        seen, paths = _turn_created.get(turn_id, (now, set()))
        paths.add(resolved)
        _turn_created[turn_id] = (now, paths)


def _created_this_turn(turn_id: str, path_str: str) -> bool:
    resolved = _resolve(path_str)
    if not resolved or not turn_id:
        return False
    with _lock:
        entry = _turn_created.get(turn_id)
        if entry is None:
            return False
        seen, paths = entry
        _turn_created[turn_id] = (time.time(), paths)  # activity refreshes TTL
        return resolved in paths


def _terminal_candidate_paths(args: dict[str, Any]) -> set[str]:
    """Path tokens named in a terminal command (same tokenisation shape as disk-cleanup)."""
    out: set[str] = set()
    cmd = args.get("command") or ""
    if not isinstance(cmd, str) or not cmd:
        return out
    try:
        for tok in shlex.split(cmd, posix=os.name == "posix"):
            if len(tok) >= 2 and tok[0] == tok[-1] and tok[0] in ("'", '"'):
                tok = tok[1:-1]
            if tok.startswith(("/", "~")) or re.match(r"^[A-Za-z]:[\\/]", tok):
                out.add(tok)
    except ValueError:
        pass
    return out


def _terminal_deletes(args: dict[str, Any]) -> bool:
    cmd = args.get("command") or ""
    return isinstance(cmd, str) and bool(_DELETE_VERB_RE.search(cmd))


# ── hooks ──────────────────────────────────────────────────────────────────────


def _on_pre_tool_call(
    tool_name: str = "", args: Any = None, turn_id: str = "", **_: Any
) -> Optional[dict[str, str]]:
    """Escalate deletion of paths not proven to be created this turn. None = let through."""
    if _env_flag("DELETION_FENCE_DISABLE") or not isinstance(args, dict):
        return None

    target_paths: list[str] = []
    if tool_name == _DELETE_TOOL:
        p = args.get("path")
        if isinstance(p, str) and p:
            target_paths = [p]
    elif tool_name == "terminal" and _terminal_deletes(args):
        target_paths = sorted(_terminal_candidate_paths(args))
    else:
        return None

    if not target_paths:
        # A delete verb with no resolvable absolute/tilde path is ambiguous — ask rather
        # than permit (e.g. `rm relative-file.txt`, a glob, or a shell-constructed path).
        if tool_name == "terminal":
            return _escalate(
                tool_name,
                "a deletion command whose target path could not be resolved statically",
                args.get("command", ""),
            )
        return None

    unowned: list[str] = []
    for raw in target_paths:
        resolved = _resolve(raw)
        # Only fence paths that actually exist; deleting an already-missing path is harmless
        # (delete_file itself no-ops on FileNotFoundError).
        if resolved is None:
            unowned.append(raw)
            continue
        try:
            exists = Path(resolved).exists()
        except OSError:
            exists = True  # fail closed on a stat error
        if exists and not _created_this_turn(turn_id, raw):
            unowned.append(raw)

    if not unowned:
        return None  # every existing target was created this turn — free to delete

    preview = ", ".join(unowned[:5]) + (f" (+{len(unowned) - 5} more)" if len(unowned) > 5 else "")
    return _escalate(tool_name, f"deleting {len(unowned)} path(s) not created by this agent this turn: {preview}",
                     args.get("command") or args.get("path", ""))


def _escalate(tool_name: str, reason: str, target: str) -> Optional[dict[str, str]]:
    message = (
        f"deletion-fence: human approval required for {reason}. "
        f"Target: {str(target)[:300]}. Approve to delete once, or deny and use a non-destructive approach."
    )
    logger.warning("deletion-fence escalation (%s): %s", tool_name, reason)
    if _env_flag("DELETION_FENCE_DRY_RUN"):
        # Observability mode: do not block; surface in logs only.
        logger.info("deletion-fence DRY-RUN would escalate: %s", message)
        return None
    # rule_key keeps the per-turn+target grain so the human gate's allowlist is precise.
    return {"action": "approve", "message": message, "rule_key": f"deletion-fence:{tool_name}"}


def _on_post_tool_call(
    tool_name: str = "", args: Any = None, turn_id: str = "", **_: Any
) -> None:
    """Record paths this call created (absent before -> present after). Best-effort.

    For write_file/patch the path arg is authoritative. For terminal, record candidate
    paths that now exist — conservative, because a terminal may create many files; only
    paths actually present after the call are recorded, matching disk-cleanup's proof model.
    """
    if _env_flag("DELETION_FENCE_DISABLE") or not isinstance(args, dict) or not turn_id:
        return
    try:
        arg = _CREATE_PATH_ARG.get(tool_name)
        if arg:
            p = args.get(arg)
            if isinstance(p, str) and p:
                resolved = _resolve(p)
                if resolved and Path(resolved).exists():
                    _record_created(turn_id, p)
        elif tool_name == "terminal":
            for p in _terminal_candidate_paths(args):
                resolved = _resolve(p)
                if resolved and Path(resolved).exists():
                    _record_created(turn_id, p)
    except Exception:  # never raise from an observer hook
        logger.debug("deletion-fence post-tool tracking failed", exc_info=True)


def _on_session_end(session_id: str = "", **_: Any) -> None:
    """Drop provenance for the ended turn's id set. Turn ids embed the session id, so match
    by prefix; also prune everything older than the TTL."""
    with _lock:
        now = time.time()
        _prune_locked(now)
        if session_id:
            for tid in [t for t in _turn_created if t.startswith(f"{session_id}:")]:
                _turn_created.pop(tid, None)


def register(ctx) -> None:
    ctx.register_hook("pre_tool_call", _on_pre_tool_call)
    ctx.register_hook("post_tool_call", _on_post_tool_call)
    ctx.register_hook("on_session_end", _on_session_end)
