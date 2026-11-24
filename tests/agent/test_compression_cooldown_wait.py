"""Over-threshold turn while the summary model is in a failure cooldown.

Default behaviour: skip compression and warn (context can keep growing).
With ``compression.wait_for_cooldown`` enabled: the turn-start preflight gate
waits out the cooldown (bounded, interruptible) and then compresses instead of
letting an already-oversized context grow further.

Re-ported from v0.22.1 carry f77d48e0 onto the v0.23.3 turn-context layout.
"""

from __future__ import annotations

import time

from tests.agent.test_turn_context_overflow_warning import (
    _build_warn_agent,
    _make_compressor,
    _run_build,
)


def test_default_does_not_wait():
    """Feature off: the cooldown skip path is unchanged (warn, no compress)."""
    comp = _make_compressor()
    comp.last_prompt_tokens = comp.last_real_prompt_tokens = 73_000
    comp._summary_failure_cooldown_until = time.monotonic() + 5
    agent = _build_warn_agent(comp)
    assert getattr(agent, "compression_wait_for_cooldown", False) is False
    t0 = time.time()
    _run_build(agent)
    assert time.time() - t0 < 1
    assert agent._compress_calls == 0
    assert len(agent._warnings) == 1
    assert "blocked (cooldown:" in agent._warnings[0]


def test_waits_then_compresses_when_enabled():
    """Over threshold + short cooldown + feature on: wait it out, then compress."""
    comp = _make_compressor()
    comp.last_prompt_tokens = comp.last_real_prompt_tokens = 73_000
    comp._summary_failure_cooldown_until = time.monotonic() + 0.6
    agent = _build_warn_agent(comp)
    agent.compression_wait_for_cooldown = True
    agent.compression_cooldown_wait_max_seconds = 600
    t0 = time.time()
    _run_build(agent)
    elapsed = time.time() - t0
    assert elapsed >= 0.5
    assert agent._compress_calls >= 1
    assert not any("blocked (cooldown:" in w for w in agent._warnings)


def test_interrupt_skips_the_wait():
    """A pending /stop must abort the wait immediately and keep the skip path."""
    comp = _make_compressor()
    comp.last_prompt_tokens = comp.last_real_prompt_tokens = 73_000
    comp._summary_failure_cooldown_until = time.monotonic() + 30
    agent = _build_warn_agent(comp)
    agent.compression_wait_for_cooldown = True
    agent._interrupt_requested = True
    t0 = time.time()
    _run_build(agent)
    assert time.time() - t0 < 2
    assert agent._compress_calls == 0
    assert len(agent._warnings) == 1
    assert "blocked (cooldown:" in agent._warnings[0]


def test_cooldown_longer_than_cap_skips():
    """A remaining cooldown beyond the configured cap is not awaited."""
    comp = _make_compressor()
    comp.last_prompt_tokens = comp.last_real_prompt_tokens = 73_000
    comp._summary_failure_cooldown_until = time.monotonic() + 60
    agent = _build_warn_agent(comp)
    agent.compression_wait_for_cooldown = True
    agent.compression_cooldown_wait_max_seconds = 1
    t0 = time.time()
    _run_build(agent)
    assert time.time() - t0 < 1
    assert agent._compress_calls == 0
    assert len(agent._warnings) == 1
    assert "blocked (cooldown:" in agent._warnings[0]
