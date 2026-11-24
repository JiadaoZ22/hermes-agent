"""Feishu Topic-thread media delivery: the 99992402 reply-fallback generalized to all media.

``message.create`` rejects ``receive_id_type=thread_id``; the adapter must resend a bare
image/file/audio message via ``message.reply`` anchored to a real ``om_`` message, then fall
back to the parent chat when no anchor exists. Upstream had this only for audio; local carry
d97597d extracts it into ``_retry_media_send_in_thread`` and wires image + file sends too.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from plugins.platforms.feishu.adapter import FeishuAdapter


def _adapter():
    adapter = object.__new__(FeishuAdapter)
    calls: list[dict] = []

    async def _send(chat_id, msg_type, payload, reply_to, metadata):
        calls.append({"chat_id": chat_id, "msg_type": msg_type, "reply_to": reply_to,
                      "metadata": metadata})
        # Succeed once a real om_ anchor is supplied; the bare thread_id send is the caller's
        # (already-failed) first attempt, not part of this helper.
        return SimpleNamespace(code=0 if reply_to else 99992402)

    async def _fetch(thread_id):
        return "om_anchor" if thread_id == "omt_good" else None

    adapter._feishu_send_with_retry = _send
    adapter._fetch_last_message_in_thread = _fetch
    adapter._response_succeeded = lambda resp: getattr(resp, "code", None) == 0
    adapter._calls = calls
    return adapter


@pytest.mark.asyncio
async def test_retry_uses_reply_anchor_from_metadata():
    adapter = _adapter()
    metadata = {"thread_id": "omt_good", "reply_to_message_id": "om_explicit"}
    resp = await adapter._retry_media_send_in_thread(
        metadata=metadata, chat_id="oc_1",
        key_payload={"image_key": "img_x"}, msg_type="image")
    assert resp.code == 0
    # The explicit reply_to_message_id is used directly (no fetch), routed via reply API.
    assert adapter._calls == [{
        "chat_id": "oc_1", "msg_type": "image", "reply_to": "om_explicit", "metadata": metadata}]


@pytest.mark.asyncio
async def test_retry_fetches_anchor_when_not_supplied():
    adapter = _adapter()
    metadata = {"thread_id": "omt_good"}
    resp = await adapter._retry_media_send_in_thread(
        metadata=metadata, chat_id="oc_1",
        key_payload={"file_key": "f_x"}, msg_type="file")
    assert resp.code == 0
    assert adapter._calls[0]["reply_to"] == "om_anchor"


@pytest.mark.asyncio
async def test_retry_falls_back_to_parent_chat_without_anchor():
    adapter = _adapter()
    metadata = {"thread_id": "omt_orphan"}  # _fetch returns None

    # Make even the reply step fail so the chat-root fallback path is exercised.
    async def _always_fail(chat_id, msg_type, payload, reply_to, metadata):
        adapter._calls.append({"reply_to": reply_to, "metadata": metadata})
        return SimpleNamespace(code=99992402)
    adapter._feishu_send_with_retry = _always_fail

    resp = await adapter._retry_media_send_in_thread(
        metadata=metadata, chat_id="oc_1",
        key_payload={"file_key": "f_x"}, msg_type="audio")
    # Last attempt is the parent-chat send: reply_to None and metadata stripped.
    last = adapter._calls[-1]
    assert last["reply_to"] is None and last["metadata"] is None
    assert resp.code == 99992402  # caller surfaces the failure via _finalize_send_result


@pytest.mark.asyncio
async def test_image_send_invokes_thread_retry_on_99992402(tmp_path, monkeypatch):
    """End-to-end through send_image_file: a thread 99992402 triggers the shared helper."""
    adapter = _adapter()

    async def _direct(fn, *a, **k):
        return fn(*a, **k)
    monkeypatch.setattr(
        "plugins.platforms.feishu.adapter.asyncio.to_thread", _direct)

    # Minimal upload chain: _client.im.v1.image.create -> response carrying image_key.
    class _ImageAPI:
        def create(self, request):
            return SimpleNamespace(data=SimpleNamespace(image_key="img_123"))
    adapter._client = SimpleNamespace(
        im=SimpleNamespace(v1=SimpleNamespace(image=_ImageAPI())))
    adapter._domain_name = ""
    image = tmp_path / "pic.png"
    image.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 32)

    adapter._build_image_upload_body = lambda **k: SimpleNamespace()
    adapter._build_image_upload_request = lambda body: SimpleNamespace()
    # Bypass the SDK envelope shape: pretend the upload yielded a usable image_key.
    adapter._extract_response_field = lambda resp, field: "img_123"

    async def _send_uploaded_key(**kwargs):
        return SimpleNamespace(code=99992402)
    adapter._send_uploaded_key = _send_uploaded_key

    # The helper should now rescue the send via the reply anchor.
    metadata = {"thread_id": "omt_good"}
    result = await adapter.send_image_file("oc_1", str(image), metadata=metadata)
    assert result.success
    assert adapter._calls and adapter._calls[0]["reply_to"] == "om_anchor"
