"""Secure masked secret collection via the platform's interactive card (e.g. Feishu).

Local carry (v0.22.1 5e7be463) re-ported onto v0.23.3. Unlike ``input()``, the secret never
passes through the LLM context: the agent thread registers a pending request and blocks; the
gateway turn runner sends a masked-input card to the operator; the platform card callback
collects the value, writes it to the Hermes ``.env``, and wakes this thread. The agent only
ever sees the confirmation that the key was stored, never the value.
"""

from __future__ import annotations

import logging
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Optional

from hermes_constants import get_hermes_home
from tools.approval_human_wait import activity_heartbeat, human_wait_window
from tools.interrupt import is_interrupted
from tools.registry import registry

logger = logging.getLogger(__name__)

# session_key -> {request_id -> event}
_pending: dict[str, dict[str, threading.Event]] = {}
# session_key -> notify callback(request_data) provided by the turn runner (bridges sync->async)
_notify_callbacks: dict[str, Callable[[dict], None]] = {}
_lock = threading.Lock()

_MIN_TIMEOUT = 30
_MAX_TIMEOUT = 900


def register_secure_input_notify(session_key: str, callback: Callable[[dict], None]) -> None:
    """Register the gateway callback that delivers the secure-input card to the operator."""
    with _lock:
        _notify_callbacks[session_key] = callback


def unregister_secure_input_notify(session_key: str) -> None:
    with _lock:
        _notify_callbacks.pop(session_key, None)
        _pending.pop(session_key, None)


def _write_env_value(key_name: str, value: str) -> Path:
    """Upsert KEY_NAME=... in HERMES_HOME/.env (0600), never logging the value."""
    env_path = get_hermes_home() / ".env"
    env_path.parent.mkdir(parents=True, exist_ok=True)
    lines: list[str] = []
    replaced = False
    if env_path.exists():
        for raw in env_path.read_text(encoding="utf-8").splitlines():
            if raw.strip().startswith(f"{key_name}="):
                lines.append(f"{key_name}={value}")
                replaced = True
            else:
                lines.append(raw)
    if not replaced:
        if lines and lines[-1].strip():
            lines.append("")
        lines.append(f"{key_name}={value}")
    env_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    try:
        env_path.chmod(0o600)
    except OSError:
        pass
    return env_path


def resolve_secure_input(session_key: str, request_id: str, value: str) -> str:
    """Called by the platform card callback with the collected secret. Writes .env and wakes
    the waiting agent thread. Returns a short, value-free outcome string for the logs."""
    with _lock:
        event = (_pending.get(session_key) or {}).get(request_id)
    if event is None:
        logger.warning("[SecureInput] no pending request %s for session %s", request_id, session_key)
        return "not_found"
    request_data = getattr(event, "_request_data", None) or {}
    key_name = str(request_data.get("key_name", "") or "")
    if not key_name:
        return "invalid_key"
    try:
        env_path = _write_env_value(key_name, value)
    except Exception as exc:  # pragma: no cover - filesystem failure path
        logger.error("[SecureInput] failed to write .env for key %s: %s", key_name, exc)
        with _lock:
            evt = (_pending.get(session_key) or {}).pop(request_id, None)
        if evt is not None:
            evt._outcome = "error"  # type: ignore[attr-defined]
            evt.set()
        return "error"
    with _lock:
        evt = (_pending.get(session_key) or {}).pop(request_id, None)
    if evt is not None:
        evt._outcome = "ok"  # type: ignore[attr-defined]
        evt.set()
    logger.info("[SecureInput] stored key %s in %s (request %s)", key_name, env_path.name, request_id)
    return "ok"


def _normalize_timeout(timeout_seconds: Any) -> int:
    try:
        timeout = int(timeout_seconds)
    except (TypeError, ValueError):
        timeout = 300
    return max(_MIN_TIMEOUT, min(_MAX_TIMEOUT, timeout))


def handle_request_secure_input(**kwargs: Any) -> str:
    """Block while the operator submits a secret through the masked card; persist it to .env."""
    key_name = str(kwargs.get("key_name", "") or "").strip()
    prompt = str(kwargs.get("prompt", "") or "").strip() or f"Please provide the value for {key_name}."
    timeout_seconds = _normalize_timeout(kwargs.get("timeout_seconds", 300))
    if not key_name or not all(c.isalnum() or c == "_" for c in key_name) or not key_name[0].isalpha():
        return "Error: key_name must start with a letter and contain only letters, digits, or underscores."

    from tools.approval_context import get_current_session_key
    session_key = get_current_session_key()
    if not session_key:
        return ("Error: secure input requires an interactive gateway session with a registered "
                "platform card surface. No active session key was found.")
    with _lock:
        notify = _notify_callbacks.get(session_key)
    if notify is None:
        return ("Error: the active platform does not support masked secure-input cards, or no "
                "gateway notify callback is registered. Ask the user to provide the secret "
                "out-of-band instead.")

    request_id = uuid.uuid4().hex
    event = threading.Event()
    event._request_data = {  # type: ignore[attr-defined]
        "request_id": request_id, "key_name": key_name, "prompt": prompt,
        "timeout_seconds": timeout_seconds,
    }
    event._outcome = "timeout"  # type: ignore[attr-defined]
    with _lock:
        _pending.setdefault(session_key, {})[request_id] = event

    request_data = dict(event._request_data)  # type: ignore[attr-defined]
    try:
        try:
            notify(request_data)
        except Exception as exc:
            logger.warning("[SecureInput] notify callback failed: %s", exc)
            with _lock:
                (_pending.get(session_key) or {}).pop(request_id, None)
            return f"Error: secure-input card could not be delivered: {exc}"

        deadline = time.monotonic() + timeout_seconds
        with human_wait_window(session_key):
            while True:
                if is_interrupted():
                    with _lock:
                        (_pending.get(session_key) or {}).pop(request_id, None)
                    return "Error: secure input was interrupted."
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    with _lock:
                        (_pending.get(session_key) or {}).pop(request_id, None)
                    return (f"Error: timed out after {timeout_seconds}s waiting for the operator to "
                            f"submit {key_name}.")
                if event.wait(timeout=min(1.0, remaining)):
                    break
                activity_heartbeat(f"waiting for secure input {key_name}")
        outcome = getattr(event, "_outcome", "ok")
        if outcome == "ok":
            return f"Secret for {key_name} was securely collected and written to the Hermes .env."
        return f"Error: secure input for {key_name} failed ({outcome})."
    finally:
        with _lock:
            (_pending.get(session_key) or {}).pop(request_id, None)


schema = {
    "name": "request_secure_input",
    "description": (
        "Request a secret (password, API key, token) from the user via a MASKED interactive input "
        "card. The value is written directly to the Hermes .env and is NEVER shown to the agent or "
        "stored in chat/LLM context — only a confirmation is returned. Use this instead of asking "
        "the user to paste secrets into chat. In a non-interactive context it returns an error "
        "instead of blocking. key_name becomes the .env variable name (e.g. GITHUB_TOKEN)."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "key_name": {
                "type": "string",
                "description": "The environment variable name to store the secret under (letters, digits, underscore; must start with a letter).",
            },
            "prompt": {
                "type": "string",
                "description": "Human-readable instruction shown above the masked input, e.g. 'Paste your GitHub personal access token'.",
            },
            "timeout_seconds": {
                "type": "integer",
                "description": "How long to wait for the user before timing out (30-900, default 300).",
                "default": 300,
            },
        },
        "required": ["key_name"],
    },
}

registry.register(
    name="request_secure_input",
    toolset="feishu",
    schema=schema,
    handler=handle_request_secure_input,
    check_fn=None,
    requires_env=[],
    description="Collect a secret via a masked platform card straight into .env, never through the LLM",
    emoji="🔐",
)
