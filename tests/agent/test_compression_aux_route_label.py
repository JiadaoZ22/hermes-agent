"""Carry c3914c58 (re-ported): compression error labels name the aux route actually used.

``ContextCompressor._call_summary_llm`` builds a user-facing ``where`` label. Before the
carry it read ``self.provider`` / ``self.summary_model`` unconditionally, so an ``auto``
route that resolved to an auxiliary summary model mislabeled an aux-route failure (empty
body / truncation) as the MAIN model. The label must prefer the resolved ``_aux_route``
that ``call_llm`` writes into ``route_info`` and only fall back to ``self.*``.
"""

from __future__ import annotations

import pytest

from agent.context_compressor import ContextCompressor


def _bare_compressor() -> ContextCompressor:
    # object.__new__ avoids the heavyweight __init__; the method under test only reads a
    # handful of attributes and calls the module-level call_llm.
    cc = object.__new__(ContextCompressor)
    cc.api_mode = "openai"
    cc.provider = "openai"          # the MAIN (chat) provider
    cc.model = "main-model"
    cc.summary_model = None         # auto route: the aux model is chosen per-call
    cc.base_url = "https://main.invalid/v1"
    cc.api_key = "test-key"
    cc._summary_failure_cooldown_until = 0.0
    cc._last_summary_aux_model = None
    return cc


def _stub_call_llm(content: str = "   ", finish_reason: str = "stop"):
    """Return a call_llm replacement that writes the resolved aux route into the
    ``route_info`` kwarg the method actually reads (mirrors real call_llm)."""

    def _call(**kwargs):
        route_info = kwargs["route_info"]
        route_info.clear()
        route_info.update({"provider": "aux-provider", "model": "aux-summary-model"})
        return {
            "choices": [
                {
                    "message": {"role": "assistant", "content": content},
                    "finish_reason": finish_reason,
                }
            ]
        }

    return _call


def _no_route_call_llm(content: str = "  "):
    """call_llm replacement that leaves route_info empty (legacy/edge path)."""

    def _call(**kwargs):
        kwargs["route_info"].clear()
        return {
            "choices": [
                {"message": {"role": "assistant", "content": content},
                 "finish_reason": "stop"}
            ]
        }

    return _call


def test_empty_content_error_names_aux_route_not_main(monkeypatch):
    import agent.context_compressor as mod

    cc = _bare_compressor()

    monkeypatch.setattr(mod, "call_llm", _stub_call_llm(content="   "))

    with pytest.raises(RuntimeError) as exc:
        cc._call_summary_llm(
            [{"role": "user", "content": "turn"}], prompt_started_at=0.0
        )

    message = str(exc.value)
    assert "provider=aux-provider" in message
    assert "model=aux-summary-model" in message
    # The main provider/model must not appear in the attribution once an aux route resolved.
    assert "provider=openai " not in message
    assert "main-model" not in message


def test_truncation_error_names_aux_route(monkeypatch):
    import agent.context_compressor as mod

    cc = _bare_compressor()
    monkeypatch.setattr(
        mod,
        "call_llm",
        _stub_call_llm(content="partial summary body", finish_reason="length"),
    )

    with pytest.raises(RuntimeError) as exc:
        cc._call_summary_llm(
            [{"role": "user", "content": "turn"}], prompt_started_at=0.0
        )

    assert "aux-provider" in str(exc.value)
    assert "aux-summary-model" in str(exc.value)


def test_label_falls_back_to_self_when_route_unresolved(monkeypatch):
    import agent.context_compressor as mod

    cc = _bare_compressor()
    monkeypatch.setattr(mod, "call_llm", _no_route_call_llm(content="  "))

    with pytest.raises(RuntimeError) as exc:
        cc._call_summary_llm(
            [{"role": "user", "content": "turn"}], prompt_started_at=0.0
        )

    message = str(exc.value)
    assert "provider=openai" in message
    assert "main-model" in message
