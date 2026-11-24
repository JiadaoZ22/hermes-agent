"""Tests for /recall — one-message stop + deny-approvals + same-session rewind.

The durable turn-lease primitives themselves (holder-read, force-release, dead-pid
reclamation) are covered in
``tests/persistence_sqlite/authority/test_turn_lease_force_release.py``. These tests pin the
runner-level ordering: deny parked approvals -> hard interrupt -> lease-settled rewind, plus
the idle path and the wedged-lease backstop. The store behind the real ``AsyncSessionStore``
is a MagicMock with synchronous return values (the facade offloads them via to_thread).
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from gateway.config import GatewayConfig, Platform, PlatformConfig
from gateway.platforms.event import MessageEvent
from gateway.session import AsyncSessionStore, SessionSource


def _source() -> SessionSource:
    return SessionSource(platform=Platform.TELEGRAM, user_id="u1", chat_id="c1",
                         user_name="tester", chat_type="dm")


def _event(text: str = "/recall") -> MessageEvent:
    return MessageEvent(text=text, source=_source(), message_id="m1")


def _runner(holder: str | None = None):
    from gateway.run import GatewayRunner
    runner = object.__new__(GatewayRunner)
    runner.config = GatewayConfig(
        platforms={Platform.TELEGRAM: PlatformConfig(enabled=True, token="x")})
    store = MagicMock()
    entry = SimpleNamespace(session_id="sid-1", last_prompt_tokens=10)
    store.get_or_create_session.return_value = entry
    store.turn_lease_holder.return_value = holder
    store.force_release_turn_lease.return_value = False
    store.rewind_session.return_value = {
        "turns_undone": 1, "rewound_count": 2, "target_text": "bad prompt"}
    runner.session_store = store
    runner._async_session_store = AsyncSessionStore(store)
    runner._interrupt_and_clear_session = AsyncMock()
    runner._evict_cached_agent = MagicMock()
    runner._session_key_for_source = lambda _src: "quick-key"
    return runner, store


def _clear_approvals():
    from tools import approval as mod
    mod._gateway_queues.clear()
    mod._gateway_notify_cbs.clear()


def _park_approval(session_key: str):
    from tools.approval import _gateway_queues
    from tools.approval_gateway_wait import _ApprovalEntry
    entry = _ApprovalEntry({"command": "rm -rf /"})
    _gateway_queues.setdefault(session_key, []).append(entry)
    return entry


def test_recall_count_parsing():
    from gateway.run import GatewayRunner
    assert GatewayRunner._recall_count(_event("/recall")) == 1
    assert GatewayRunner._recall_count(_event("/recall 3")) == 3
    # Negative/zero clamp to 1; non-integer returns a localized error string.
    assert GatewayRunner._recall_count(_event("/recall 0")) == 1
    bad = GatewayRunner._recall_count(_event("/recall abc"))
    assert isinstance(bad, str) and "Invalid count" in bad


@pytest.mark.asyncio
async def test_busy_recall_denies_interrupts_then_rewinds():
    _clear_approvals()
    runner, store = _runner()
    parked = _park_approval("quick-key")
    result = await runner._busy_recall_command(_event(), "quick-key", _source())

    assert parked.event.is_set() and parked.result == "deny"
    runner._interrupt_and_clear_session.assert_awaited_once()
    kwargs = runner._interrupt_and_clear_session.await_args.kwargs
    assert kwargs["invalidation_reason"] == "recall_command"
    store.rewind_session.assert_called_once_with("sid-1", 1)
    store.force_release_turn_lease.assert_not_called()
    text = result.text if hasattr(result, "text") else str(result)
    assert "recall" in text.lower() or "Recalled" in text


@pytest.mark.asyncio
async def test_busy_recall_invalid_count_aborts_before_interrupt():
    _clear_approvals()
    runner, store = _runner()
    bad = await runner._busy_recall_command(_event("/recall abc"), "quick-key", _source())
    text = bad.text if hasattr(bad, "text") else str(bad)
    assert "Invalid count" in text
    runner._interrupt_and_clear_session.assert_not_awaited()
    store.rewind_session.assert_not_called()

    await runner._busy_recall_command(_event("/recall 3"), "quick-key", _source())
    store.rewind_session.assert_called_with("sid-1", 3)


@pytest.mark.asyncio
async def test_idle_recall_rewinds_without_interrupt_and_clears_stale_approval():
    _clear_approvals()
    runner, store = _runner()
    parked = _park_approval("quick-key")
    result = await runner._handle_recall_command(_event())

    runner._interrupt_and_clear_session.assert_not_awaited()
    assert parked.event.is_set() and parked.result == "deny"
    store.rewind_session.assert_called_once_with("sid-1", 1)
    text = result if isinstance(result, str) else str(result)
    assert "Recalled" in text


@pytest.mark.asyncio
async def test_busy_recall_force_releases_wedged_lease_then_rewinds(monkeypatch):
    _clear_approvals()
    runner, store = _runner(holder="pid=1:turn=x")  # lease stays held through the grace window
    from gateway.run import GatewayRunner
    monkeypatch.setattr(GatewayRunner, "_RECALL_LEASE_GRACE_S", 0.05, raising=False)
    await runner._busy_recall_command(_event(), "quick-key", _source())
    store.force_release_turn_lease.assert_called_once_with("sid-1")
    store.rewind_session.assert_called_once_with("sid-1", 1)


@pytest.mark.asyncio
async def test_idle_recall_nothing_to_rewind():
    _clear_approvals()
    runner, store = _runner()
    store.rewind_session.return_value = None
    result = await runner._handle_recall_command(_event())
    assert "Nothing to undo" in result
