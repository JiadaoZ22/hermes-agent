"""Turn-lease holder-read and force-release primitives backing the /recall hard abort.

The coordination repository already had acquire/refresh/release; the /recall command (local
carry d22bb98) additionally needs to (a) read WHO currently holds a conversation's live turn
lease so it can wait for a just-stopped turn, and (b) force-delete the row after interrupt +
grace wait, self-fencing so a killed turn's late flush no longer matches a lease.
"""

from __future__ import annotations

import os

import pytest

from persistence import SessionId
from persistence.conversation.sessions import NewSession


@pytest.fixture
def session_store(backend, scope_a):
    store = backend.open(scope_a)
    sid = SessionId("recall-lease")
    store.sessions.create(NewSession(session_id=sid, source="cli"))
    return store, sid


def test_holder_read_reports_live_holder(session_store):
    store, sid = session_store
    assert store.coordination.try_acquire_turn_lease(
        session_id=sid, holder="pid=111:turn=aaa", ttl_seconds=300.0
    )
    assert store.coordination.get_turn_lease_holder(session_id=sid) == "pid=111:turn=aaa"


def test_holder_read_none_when_no_lease(session_store):
    store, sid = session_store
    assert store.coordination.get_turn_lease_holder(session_id=sid) is None


def test_holder_read_none_for_expired_lease(session_store, monkeypatch):
    store, sid = session_store
    import persistence.sqlite.authority.coordination as coord_mod

    assert store.coordination.try_acquire_turn_lease(
        session_id=sid, holder="pid=222:turn=bbb", ttl_seconds=300.0
    )
    # Freeze "now" past the 300s TTL: an expired row is not a live holder.
    real_time = coord_mod.time.time()
    monkeypatch.setattr(coord_mod.time, "time", lambda: real_time + 1000.0)
    assert store.coordination.get_turn_lease_holder(session_id=sid) is None


def test_holder_read_none_for_dead_pid_holder(session_store, monkeypatch):
    store, sid = session_store
    assert store.coordination.try_acquire_turn_lease(
        session_id=sid, holder="pid=222:turn=bbb", ttl_seconds=300.0
    )
    # Simulate the holder process being provably dead.
    monkeypatch.setattr(
        "persistence.sqlite.authority.coordination.holder_process_is_dead",
        lambda holder: True,
    )
    assert store.coordination.get_turn_lease_holder(session_id=sid) is None


def test_force_release_removes_row_regardless_of_holder(session_store):
    store, sid = session_store
    assert store.coordination.try_acquire_turn_lease(
        session_id=sid, holder="pid=333:turn=ccc", ttl_seconds=300.0
    )
    # A different caller (the abort path) force-releases without knowing the holder.
    assert store.coordination.force_release_turn_lease(session_id=sid) is True
    assert store.coordination.get_turn_lease_holder(session_id=sid) is None
    # Idempotent: a second force-release removes nothing.
    assert store.coordination.force_release_turn_lease(session_id=sid) is False


def test_force_release_empty_id_is_noop(session_store):
    store, _sid = session_store
    assert store.coordination.force_release_turn_lease(session_id=SessionId("")) is False


def test_force_release_allows_reacquire_by_another_holder(session_store):
    store, sid = session_store
    assert store.coordination.try_acquire_turn_lease(
        session_id=sid, holder="pid=444:turn=old", ttl_seconds=300.0
    )
    assert store.coordination.force_release_turn_lease(session_id=sid) is True
    assert store.coordination.try_acquire_turn_lease(
        session_id=sid, holder="pid=555:turn=new", ttl_seconds=300.0
    )
    assert store.coordination.get_turn_lease_holder(session_id=sid) == "pid=555:turn=new"
