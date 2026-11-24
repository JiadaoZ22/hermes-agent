"""Feishu admission: un-@'d media inside an established thread session is admitted.

Local carry d344624. With the mention gate on, group text still requires @-mention, but a
non-text message (image/file/audio) dropped into a chat+thread the bot already has an
established session with must bypass the gate so it reaches download + the agent. Both ids
must match; matching chat alone must never admit into an unrelated group.
"""

from __future__ import annotations

from types import SimpleNamespace

from tests.gateway.feishu_helpers import make_adapter_skeleton, make_sender


def _group_media_message(*, chat_id="oc_group", thread_id="omt_thread", raw_type="image"):
    return SimpleNamespace(
        message_id="om_media", chat_type="group", chat_id=chat_id,
        message_type=raw_type, raw_type=raw_type, thread_id=thread_id, root_id=thread_id,
        mentions=[], content="",
    )


def _group_text_message(*, chat_id="oc_group", thread_id="omt_thread"):
    return SimpleNamespace(
        message_id="om_text", chat_type="group", chat_id=chat_id,
        message_type="text", raw_type="text", thread_id=thread_id, root_id=thread_id,
        mentions=[], content="hello",
    )


def _open_adapter():
    adapter = make_adapter_skeleton(group_policy="open", require_mention=True)
    adapter._mentions_self = lambda _m: False  # nothing @-mentions the bot in these cases
    adapter._allow_group_message = lambda *a, **k: True
    return adapter


def test_media_admitted_when_active_session_lock_matches_chat_and_thread():
    adapter = _open_adapter()
    suffix = "oc_group:omt_thread"
    # Simulate a live turn lock whose key carries the chat:thread suffix under a profile prefix.
    adapter._active_sessions = {f"agent:main:{suffix}": object()}
    sender = make_sender()
    assert adapter._admit(sender, _group_media_message()) is None


def test_media_admitted_via_runner_durable_session_cache_when_idle():
    adapter = _open_adapter()
    adapter._active_sessions = {}  # no live turn — the bot is idle
    runner = SimpleNamespace(_session_sources={
        "feishu:main:oc_group:omt_thread": SimpleNamespace()})
    adapter.gateway_runner = runner
    sender = make_sender()
    assert adapter._admit(sender, _group_media_message()) is None


def test_text_stays_mention_gated_even_in_active_thread():
    adapter = _open_adapter()
    adapter._active_sessions = {"agent:main:oc_group:omt_thread": object()}
    sender = make_sender()
    assert adapter._admit(sender, _group_text_message()) == "group_policy_rejected"


def test_media_in_unrelated_thread_is_rejected():
    adapter = _open_adapter()
    # Active session exists for a DIFFERENT thread in the same chat.
    adapter._active_sessions = {"agent:main:oc_group:omt_other": object()}
    sender = make_sender()
    assert adapter._admit(sender, _group_media_message(thread_id="omt_thread")) == "group_policy_rejected"


def test_media_chat_only_match_never_admits():
    adapter = _open_adapter()
    # Key contains the chat_id but not this thread id — suffix match must require BOTH.
    adapter._active_sessions = {"agent:main:oc_group:omt_different": object()}
    sender = make_sender()
    assert adapter._admit(sender, _group_media_message(thread_id="omt_thread")) == "group_policy_rejected"


def test_media_without_thread_id_is_rejected():
    adapter = _open_adapter()
    adapter._active_sessions = {"agent:main:oc_group:omt_thread": object()}
    msg = _group_media_message(thread_id="")
    msg.root_id = ""
    sender = make_sender()
    assert adapter._admit(sender, msg) == "group_policy_rejected"


def test_helper_requires_both_chat_and_thread():
    adapter = _open_adapter()
    assert adapter._has_active_session_for_thread("", "omt_thread") is False
    assert adapter._has_active_session_for_thread("oc_group", "") is False
