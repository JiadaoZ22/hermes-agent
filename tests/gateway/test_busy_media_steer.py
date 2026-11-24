"""Media-aware busy steer (local carry 6ead06d3 re-port).

A mid-run image/voice/file in STEER mode must reach the running agent without an interrupt:
- native-vision model -> a full multimodal user row via ``agent.steer_row`` (pixels kept);
- text-routed model -> a vision-analysis text steer;
- voice -> transcribed then steered;
- audio/video/document -> a saved-path nudge text steer;
- nothing steerable -> the event falls back to the per-session queue.
"""

from __future__ import annotations

import threading

import pytest

from gateway.config import GatewayConfig, Platform
from gateway.platforms.event import MessageEvent, MessageType
from gateway.run import GatewayRunner
from gateway.session import SessionSource


class _MediaAgent:
    """Records text steers and full rows; mimics the InterruptControl surface."""

    def __init__(self, *, with_steer_row=True):
        self.texts: list[str] = []
        self.rows: list[dict] = []
        self._active_children: list = []
        self._active_children_lock = threading.Lock()

    def steer(self, text):
        if not text or not text.strip():
            return False
        self.texts.append(text)
        return True

    if True:  # indented block keeps steer_row optional below via attribute deletion in tests
        def steer_row(self, row):
            if not isinstance(row, dict) or row.get("role") != "user" or not row.get("content"):
                return False
            self.rows.append(row)
            return True


def _source():
    return SessionSource(platform=Platform.FEISHU, chat_id="oc", user_id="ou", chat_type="group")


def _media_event(*, mtype, media_urls, media_types, text=""):
    return MessageEvent(
        text=text, message_type=mtype, source=_source(), message_id="m",
        media_urls=list(media_urls), media_types=list(media_types))


@pytest.fixture
def runner(tmp_path, monkeypatch):
    monkeypatch.setattr("gateway.run._hermes_home", tmp_path)
    r = GatewayRunner(config=GatewayConfig())
    r._session_state("key").turn.agent = None
    # No-op fold so a successful steer doesn't touch real turn bookkeeping.
    r._fold_into_running_turn = lambda agent, key, ev: None
    return r


@pytest.mark.asyncio
async def test_native_vision_image_steers_a_full_multimodal_row(runner, monkeypatch):
    agent = _MediaAgent()
    event = _media_event(mtype=MessageType.PHOTO, media_urls=["/cache/img.png"],
                         media_types=["image/png"], text="look at this")
    monkeypatch.setattr(runner, "_decide_image_input_mode",
                        lambda **kw: "native")

    def _fake_parts(caption, paths):
        return ([{"type": "text", "text": caption},
                 {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAA"}}], [])
    import agent.image_routing as ir
    monkeypatch.setattr(ir, "build_native_content_parts", _fake_parts)

    ok = await runner._hm_busy_steer(event, event.source, agent, "key")
    assert ok is True
    assert len(agent.rows) == 1
    row = agent.rows[0]
    assert row["role"] == "user" and row.get("display_kind") == "steer"
    assert any(p.get("type") == "image_url" for p in row["content"])
    # Caption was consumed into the multimodal row -> no separate text steer.
    assert agent.texts == []


@pytest.mark.asyncio
async def test_text_routed_image_becomes_vision_analysis_text_steer(runner, monkeypatch):
    agent = _MediaAgent()
    event = _media_event(mtype=MessageType.PHOTO, media_urls=["/cache/img.png"],
                         media_types=["image/png"], text="describe")
    monkeypatch.setattr(runner, "_decide_image_input_mode", lambda **kw: "text")

    async def _fake_vision(caption, paths):
        return "VISION DESCRIPTION: a chart"
    monkeypatch.setattr(runner, "_enrich_message_with_vision", _fake_vision)

    ok = await runner._hm_busy_steer(event, event.source, agent, "key")
    assert ok is True
    assert agent.rows == []
    assert any("VISION DESCRIPTION" in t for t in agent.texts)


@pytest.mark.asyncio
async def test_voice_is_transcribed_then_steered(runner, monkeypatch):
    agent = _MediaAgent()
    event = _media_event(mtype=MessageType.AUDIO, media_urls=["/cache/voice.ogg"],
                         media_types=["audio/ogg"])
    # classify routes STT-eligible audio into the voice bucket.
    monkeypatch.setattr(runner, "_classify_inbound_media",
                        lambda ev, pending_stt_prepared=False: ([], ["/cache/voice.ogg"], [], []))

    async def _fake_transcribe(text, paths, clip_memo=None):
        return "TRANSCRIBED: ship it", ["/cache/voice.ogg"]
    monkeypatch.setattr(runner, "_enrich_message_with_transcription", _fake_transcribe)

    ok = await runner._hm_busy_steer(event, event.source, agent, "key")
    assert ok is True
    assert any("TRANSCRIBED" in t for t in agent.texts)


@pytest.mark.asyncio
async def test_document_produces_saved_path_nudge(runner, monkeypatch):
    agent = _MediaAgent()
    event = _media_event(mtype=MessageType.DOCUMENT, media_urls=["/cache/report.pdf"],
                         media_types=["application/pdf"])
    monkeypatch.setattr(runner, "_classify_inbound_media",
                        lambda ev, pending_stt_prepared=False: ([], [], [], []))
    monkeypatch.setattr(runner, "_inbound_attachment_display_name",
                        staticmethod(lambda p, original_name="": ("report.pdf", "/agent/cache/report.pdf")))

    ok = await runner._hm_busy_steer(event, event.source, agent, "key")
    assert ok is True
    joined = "\n".join(agent.texts)
    assert "report.pdf" in joined and "/agent/cache/report.pdf" in joined
    assert "mid-run" in joined


@pytest.mark.asyncio
async def test_unsteerable_event_falls_back_to_queue(runner):
    # An agent with no steer/steer_row surface cannot accept anything -> queue, returns False.
    class _Dumb:
        _active_children: list = []
        _active_children_lock = threading.Lock()
    agent = _Dumb()
    queued = []
    runner._queue_or_replace_pending_event = lambda key, ev: queued.append((key, ev))
    event = _media_event(mtype=MessageType.TEXT, media_urls=[], media_types=[], text="hi")
    ok = await runner._hm_busy_steer(event, event.source, agent, "key")
    assert ok is False
    assert queued and queued[0][0] == "key"


@pytest.mark.asyncio
async def test_plain_text_steer_still_works_after_refactor(runner):
    agent = _MediaAgent()
    event = _media_event(mtype=MessageType.TEXT, media_urls=[], media_types=[], text="keep going")
    ok = await runner._hm_busy_steer(event, event.source, agent, "key")
    assert ok is True
    assert any("keep going" in t for t in agent.texts)
