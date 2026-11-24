"""Feishu secure-input card: card send + the form-submit action through the real callback.

Local carry (5e7be463) re-port. The SDK is optional, so response types are stubbed and outbound
sends are captured. Verifies: masked password form structure, operator authorization on submit,
single-use state, empty-value rejection, and that the secret reaches tools.secure_input (writes
.env) but never appears in the settled card.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

if importlib.util.find_spec("lark_oapi") is None and "lark_oapi" not in sys.modules:
    _mod = MagicMock()
    for _name in ("lark_oapi", "lark_oapi.api.im.v1", "lark_oapi.api.contact.v3",
                  "lark_oapi.event", "lark_oapi.event.callback_type"):
        sys.modules.setdefault(_name, _mod)

from gateway.config import PlatformConfig
import plugins.platforms.feishu.adapter as feishu_module
from plugins.platforms.feishu.adapter import FeishuAdapter
from tools import secure_input as si

OP = "ou_operator"
CHAT = "ou_operator"  # secure-input cards are DMs addressed to the open_id


class _Resp:
    def __init__(self):
        self.card = None


class _Card:
    type = data = None


@pytest.fixture
def adapter(monkeypatch, tmp_path):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(feishu_module, "P2CardActionTriggerResponse", _Resp)
    monkeypatch.setattr(feishu_module, "CallBackCard", _Card)
    with si._lock:
        si._pending.clear()
        si._notify_callbacks.clear()
    a = FeishuAdapter(PlatformConfig(enabled=True))
    a._client = MagicMock()
    a._allowed_group_users = {OP}
    a._feishu_send_with_retry = AsyncMock(
        return_value=SimpleNamespace(success=lambda: True,
                                     data=SimpleNamespace(message_id="om_secure")))
    yield a


async def _send_card(a, request_id="req123"):
    result = await a.send_secure_input(
        operator_id=OP, session_key="sess", key_name="GITHUB_TOKEN",
        prompt="Paste your token", request_id=request_id)
    assert result.success
    card = json.loads(a._feishu_send_with_retry.call_args.kwargs["payload"])
    return card


def _submit_event(request_id, secret, open_id=OP):
    return SimpleNamespace(event=SimpleNamespace(
        token="tok", context=SimpleNamespace(open_chat_id=CHAT),
        operator=SimpleNamespace(open_id=open_id, user_id="", union_id=""),
        action=SimpleNamespace(
            tag="button",
            value={"hermes_secure_input_action": "submit", "request_id": request_id},
            form_value={"secure_value": secret})))


@pytest.mark.asyncio
async def test_card_uses_masked_password_form(adapter):
    card = await _send_card(adapter)
    form = card["elements"][1]
    assert form["tag"] == "form"
    field, button = form["elements"]
    assert field["input_type"] == "password" and field["name"] == "secure_value"
    assert button["action_type"] == "form_submit"
    assert button["value"]["hermes_secure_input_action"] == "submit"
    # State remembered keyed by request id for later validation.
    state = adapter._secure_input_state["req123"]
    assert state["operator_id"] == OP and state["key_name"] == "GITHUB_TOKEN"


@pytest.mark.asyncio
async def test_authorized_submit_resolves_and_writes_env_without_echoing_secret(adapter, monkeypatch):
    monkeypatch.setenv("HERMES_SESSION_KEY", "sess")
    adapter._loop = asyncio.get_running_loop()
    card = await _send_card(adapter)
    request_id = card["elements"][1]["elements"][1]["value"]["request_id"]
    # Park a pending waiter the way the agent thread would.
    import threading
    event = threading.Event()
    event._request_data = {"request_id": request_id, "key_name": "GITHUB_TOKEN",
                           "prompt": "p", "timeout_seconds": 30}
    event._outcome = "timeout"
    with si._lock:
        si._pending.setdefault("sess", {})[request_id] = event

    data = _submit_event(request_id, "ghp_supersecret")
    response = adapter._on_card_action_trigger(data)
    # Let the scheduled resolve coroutine run.
    for _ in range(5):
        await asyncio.sleep(0)

    settled = response.card.data
    body = json.dumps(settled)
    assert "ghp_supersecret" not in body           # secret never echoed into the card
    assert "GITHUB_TOKEN" in body                  # key name is fine to show
    assert event.is_set() and event._outcome == "ok"
    import os
    env_path = os.path.join(os.environ["HERMES_HOME"], ".env")
    assert "GITHUB_TOKEN=ghp_supersecret" in open(env_path).read()
    # Single-use: the adapter state was popped.
    assert request_id not in adapter._secure_input_state


@pytest.mark.asyncio
async def test_unauthorized_operator_submit_is_rejected(adapter):
    card = await _send_card(adapter, request_id="reqX")
    request_id = card["elements"][1]["elements"][1]["value"]["request_id"]
    data = _submit_event(request_id, "ghp_hacker", open_id="ou_stranger")
    response = adapter._on_card_action_trigger(data)
    # Rejected click returns no settled card and leaves state intact (still usable).
    assert response is None or response.card is None
    assert request_id in adapter._secure_input_state


@pytest.mark.asyncio
async def test_empty_submission_is_ignored(adapter):
    card = await _send_card(adapter, request_id="reqEmpty")
    request_id = card["elements"][1]["elements"][1]["value"]["request_id"]
    data = _submit_event(request_id, "")
    response = adapter._on_card_action_trigger(data)
    assert response is None or response.card is None
    assert request_id in adapter._secure_input_state


@pytest.mark.asyncio
async def test_unknown_request_id_is_ignored(adapter):
    data = _submit_event("does-not-exist", "x")
    response = adapter._on_card_action_trigger(data)
    assert response is None or response.card is None


@pytest.mark.asyncio
async def test_send_requires_operator_and_client(adapter):
    no_client = await FeishuAdapter.send_secure_input(
        adapter, operator_id="", session_key="s", key_name="K", prompt="p", request_id="r")
    assert not no_client.success and "operator id" in no_client.error
