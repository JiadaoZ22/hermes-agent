"""Feishu masked secure-input card: password form -> .env, the secret never enters LLM context.

Local carry (v0.22.1 5e7be463) re-ported onto the v0.23.3 card-action framework. Mixed into
``FeishuAdapter``. The agent thread blocks in ``tools.secure_input.handle_request_secure_input``;
the turn runner calls :meth:`send_secure_input` to DM a one-time password form card to the
operator; the card-action callback reads ``action.form_value``, hands the value to the registry
(which writes HERMES_HOME/.env and wakes the agent), and settles the card inline. Every click
passes the same operator authorization as an approval card via ``validate_card_action``.
"""

from __future__ import annotations

import json
import logging
from typing import Any, Optional

from gateway.platforms.base import SendResult

from .cards import validate_card_action

logger = logging.getLogger(__name__)


class FeishuSecureInputMixin:
    """Masked secret-collection card for ``FeishuAdapter`` (needs its card/send helpers)."""

    def _init_secure_input_state(self) -> None:
        # request_id -> {session_key, key_name, message_id, chat_id, operator_id}
        self._secure_input_state: dict[str, dict[str, str]] = {}

    @staticmethod
    def _build_secure_input_card(*, prompt: str, key_name: str, request_id: str) -> dict[str, Any]:
        """Card with a form: one masked password field + submit button. On submit the value
        arrives in ``action.form_value`` (never a normal chat message); the button's own
        ``value`` carries the routing marker + request_id."""
        body = (
            f"{prompt}\n\n"
            f"🔒 The value is masked (•••), stored in the Hermes `.env` as "
            f"`{key_name}`, and is never shown to the agent."
        )
        return {
            "config": {"wide_screen_mode": True},
            "header": {
                "title": {"content": "🔐 Secure Input Required", "tag": "plain_text"},
                "template": "blue",
            },
            "elements": [
                {"tag": "markdown", "content": body},
                {
                    "tag": "form",
                    "name": f"form_{request_id[:12]}",
                    "elements": [
                        {
                            "tag": "input",
                            "name": "secure_value",
                            "input_type": "password",
                            "required": True,
                            "placeholder": {"tag": "plain_text", "content": "Enter the secret here"},
                            "label": {"tag": "plain_text", "content": f"{key_name}:"},
                            "label_position": "top",
                            "max_length": 4096,
                            "width": "default",
                        },
                        {
                            "tag": "button",
                            "name": f"submit_{request_id[:12]}",
                            "action_type": "form_submit",
                            "text": {"tag": "plain_text", "content": "✅ Submit Securely"},
                            "type": "primary",
                            "value": {
                                "hermes_secure_input_action": "submit",
                                "request_id": request_id,
                            },
                        },
                    ],
                },
            ],
        }

    async def send_secure_input(
        self, *, operator_id: str, session_key: str, key_name: str, prompt: str, request_id: str,
    ) -> SendResult:
        """DM a one-time masked-input card to the operator and remember its state so the
        submit callback can be validated against the intended operator."""
        if not self._client:
            return SendResult(success=False, error="Not connected")
        if not operator_id:
            return SendResult(success=False, error="No operator id to deliver the secure-input card to")
        try:
            card = self._build_secure_input_card(prompt=prompt, key_name=key_name, request_id=request_id)
            # operator_id is an open_id (ou_…): the send path routes ou_ prefixes as open_id DMs.
            response = await self._feishu_send_with_retry(
                chat_id=operator_id, msg_type="interactive",
                payload=json.dumps(card, ensure_ascii=False), reply_to=None, metadata=None,
            )
            result = self._finalize_send_result(response, "send_secure_input failed")
            if result.success:
                self._secure_input_state[request_id] = {
                    "session_key": session_key,
                    "key_name": key_name,
                    "message_id": result.message_id or "",
                    "chat_id": operator_id,
                    "operator_id": operator_id,
                }
            return result
        except Exception as exc:  # pragma: no cover - network failure surface
            logger.warning("[Feishu] send_secure_input failed: %s", exc)
            return SendResult(success=False, error=str(exc))

    def _handle_secure_input_card_action(
        self, *, event: Any, action_value: dict[str, Any], loop: Any,
    ) -> Any:
        """Validate the submitter against the card's intended operator, read the masked value
        from ``form_value``, and hand it to the secure-input registry (writes .env). The raw
        secret is read here on the loop thread and never routed as a synthetic message."""
        action = getattr(event, "action", None)
        request_id = str(action_value.get("request_id", "") or "")
        if not request_id:
            logger.debug("[Feishu] Secure-input action missing request_id, ignoring")
            return self._card_response()
        state = self._secure_input_state.get(request_id)
        if not state:
            logger.debug("[Feishu] Secure-input card %s already resolved or unknown", request_id)
            return self._card_response()

        # Same operator/chat authorization gate as an approval or update-prompt card.
        checked = validate_card_action(
            self, event=event, state=state, label="secure input", ident=request_id)
        if checked is None:
            return self._card_response()
        open_id, _chat_id, user_name, _user_id, _union_id = checked

        form_value = getattr(action, "form_value", None) or {}
        secret = form_value.get("secure_value") if isinstance(form_value, dict) else None
        secret = str(secret or "")
        if not secret:
            logger.debug("[Feishu] Secure-input card %s submitted empty", request_id)
            return self._card_response()

        session_key = str(state.get("session_key", "") or "")
        key_name = str(state.get("key_name", "") or "")
        # Pop adapter state now: the card is single-use regardless of registry outcome.
        self._secure_input_state.pop(request_id, None)

        coro = self._resolve_secure_input(
            session_key=session_key, request_id=request_id, secret=secret,
            key_name=key_name, operator_open_id=open_id,
        )
        if not self._submit_on_loop(loop, coro):
            return self._card_response()
        from plugins.platforms.feishu.adapter import _card
        return self._card_response(
            _card("✅ Secure Input Received", "green",
                  f"🔐 Secret saved as `{key_name}` to the Hermes `.env`. "
                  f"It was never shown to the agent.\n\n— by {user_name}")
        )

    async def _resolve_secure_input(
        self, *, session_key: str, request_id: str, secret: str,
        key_name: str, operator_open_id: str,
    ) -> None:
        """Hand the submitted secret to the registry (persists .env, wakes the agent thread)."""
        try:
            from tools.secure_input import resolve_secure_input
            outcome = resolve_secure_input(session_key, request_id, secret)
            logger.info(
                "[Feishu] Secure-input resolved for session %s key=%s operator=%s outcome=%s",
                session_key, key_name, operator_open_id, outcome,
            )
        except Exception as exc:  # pragma: no cover - registry failure surface
            logger.error("[Feishu] Failed to resolve secure input: %s", exc, exc_info=True)

    async def resolve_feishu_open_id(self, source: Any) -> str:
        """Return the operator's app-scoped open_id (ou_…) for a turn source.

        ``source.user_id`` may be a tenant user_id (u_…) or already an open_id (ou_…);
        ``source.user_id_alt`` is the union_id (on_…). Resolves via the contact API when
        needed and returns "" on failure (caller fails closed)."""
        if not self._client:
            return ""
        user_id = str(getattr(source, "user_id", "") or "")
        alt_id = str(getattr(source, "user_id_alt", "") or "")
        if user_id.startswith("ou_"):
            return user_id
        identifier, id_type = "", ""
        if user_id:
            identifier = user_id
            id_type = "user_id"
        elif alt_id.startswith("on_"):
            identifier, id_type = alt_id, "union_id"
        if not identifier:
            return ""
        try:
            from lark_oapi.api.contact.v3 import GetUserRequest
            request = GetUserRequest.builder().user_id(identifier).user_id_type(id_type).build()
            response = await self._run_blocking(self._client.contact.v3.user.get, request)
            if not self._response_succeeded(response):
                return ""
            user = getattr(getattr(response, "data", None), "user", None)
            return str(getattr(user, "open_id", "") or "")
        except Exception:
            logger.debug("[Feishu] resolve_feishu_open_id failed for %s", identifier, exc_info=True)
            return ""
