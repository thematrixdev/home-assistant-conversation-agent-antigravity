"""Conversation entity for Antigravity CLI bridge."""

from __future__ import annotations

import codecs
from collections import OrderedDict
from collections.abc import AsyncGenerator
from dataclasses import dataclass
import json
import logging
from typing import Any, Literal

import aiohttp

from homeassistant.components import conversation
from homeassistant.components.conversation import (
    ChatLog,
    ConversationEntity,
    ConversationEntityFeature,
    ConversationInput,
    ConversationResult,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import (
    area_registry as ar,
    device_registry as dr,
    entity_registry as er,
    intent,
)
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.util import MATCH_ALL

from . import AgyConfigEntry
from .const import (
    CONF_ALLOW_LOCAL_SATELLITES,
    CONF_API_TOKEN,
    CONF_BASE_URL,
    CONF_EFFORT,
    CONF_MODEL,
    CONF_REQUIRE_ADMIN,
    CONF_SYSTEM_PROMPT,
    CONF_TIMEOUT,
    DEFAULT_ALLOW_LOCAL_SATELLITES,
    DEFAULT_EFFORT,
    DEFAULT_MODEL,
    DEFAULT_NAME,
    DEFAULT_REQUIRE_ADMIN,
    DEFAULT_SYSTEM_PROMPT,
    DEFAULT_TIMEOUT,
    MAX_TRACKED_SESSIONS,
)

LOGGER = logging.getLogger(__name__)

ERROR_UNAUTHORIZED = "You are not authorized to use this conversation agent."
ERROR_UNCERTAIN = (
    "The previous command may have already taken effect. "
    "Please check the device state and start a new conversation before retrying."
)
ERROR_UNAVAILABLE = (
    "Unable to complete the request. If a device action was started, "
    "please check its state before retrying."
)


@dataclass
class _SessionState:
    state: str  # "pending" | "active" | "uncertain"
    turns: int


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: AgyConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up Antigravity conversation entity."""
    async_add_entities([AgyConversationEntity(config_entry)])


def parse_sse_events(raw_buffer: str) -> tuple[list[dict[str, Any]], str]:
    """Parse complete blank-line-delimited SSE events from a UTF-8 text buffer.

    Returns (parsed_events, remaining_buffer). Raises HomeAssistantError on
    malformed JSON in any complete event.
    """
    normalized = raw_buffer.replace("\r\n", "\n")
    events: list[dict[str, Any]] = []
    while "\n\n" in normalized:
        block, normalized = normalized.split("\n\n", 1)
        data_lines: list[str] = []
        for line in block.split("\n"):
            if line.startswith(":"):
                continue
            if line.startswith("data:"):
                data_lines.append(line[5:].lstrip())
        if not data_lines:
            continue
        raw_json = "\n".join(data_lines)
        try:
            parsed = json.loads(raw_json)
        except json.JSONDecodeError as err:
            raise HomeAssistantError(f"Malformed SSE JSON event: {err}") from err
        if not isinstance(parsed, dict):
            raise HomeAssistantError("SSE event payload must be a JSON object")
        events.append(parsed)
    return events, normalized


async def _single_assistant_stream(
    text: str,
) -> AsyncGenerator[conversation.AssistantContentDeltaDict]:
    yield {"role": "assistant"}
    yield {"content": text}


class AgyConversationEntity(ConversationEntity):
    """Home Assistant ConversationEntity backed by local agy-bridge."""

    _attr_has_entity_name = True
    _attr_name = DEFAULT_NAME
    _attr_supported_features = ConversationEntityFeature.CONTROL
    _attr_supports_streaming = False

    def __init__(self, config_entry: AgyConfigEntry) -> None:
        self._entry = config_entry
        self._attr_unique_id = config_entry.entry_id
        self._sessions: OrderedDict[tuple[str, str], _SessionState] = OrderedDict()

    @property
    def supported_languages(self) -> list[str] | Literal["*"]:
        """Return supported languages."""
        return MATCH_ALL

    def _cfg(self, key: str, default: Any = None) -> Any:
        if key in self._entry.options:
            return self._entry.options[key]
        return self._entry.data.get(key, default)

    def _set_session(self, key: tuple[str, str], state: _SessionState) -> None:
        self._sessions[key] = state
        self._sessions.move_to_end(key)
        while len(self._sessions) > MAX_TRACKED_SESSIONS:
            self._sessions.popitem(last=False)

    def _error_result(
        self,
        user_input: ConversationInput,
        chat_log: ChatLog,
        message: str,
    ) -> ConversationResult:
        response = intent.IntentResponse(language=user_input.language)
        response.async_set_error(intent.IntentResponseErrorCode.UNKNOWN, message)
        return ConversationResult(
            response=response,
            conversation_id=chat_log.conversation_id,
        )

    async def _authorize_caller(self, user_input: ConversationInput) -> str | None:
        """Authorize caller and return stable caller_key, or None if denied."""
        user_id = user_input.context.user_id if user_input.context else None
        if user_id:
            user = await self.hass.auth.async_get_user(user_id)
            if user is None or not user.is_active:
                return None
            if self._cfg(CONF_REQUIRE_ADMIN, DEFAULT_REQUIRE_ADMIN) and not user.is_admin:
                return None
            return f"user:{user.id}"

        if not self._cfg(CONF_ALLOW_LOCAL_SATELLITES, DEFAULT_ALLOW_LOCAL_SATELLITES):
            return None
        if user_input.satellite_id:
            return f"satellite:{user_input.satellite_id}"
        if user_input.device_id:
            return f"device:{user_input.device_id}"
        return None

    def _resolve_area_name(self, user_input: ConversationInput) -> str | None:
        """Resolve room area: satellite entity registry first, then device registry."""
        area_reg = ar.async_get(self.hass)
        device_id = user_input.device_id

        if user_input.satellite_id:
            ent_reg = er.async_get(self.hass)
            entity_entry = ent_reg.async_get(user_input.satellite_id)
            if entity_entry is not None:
                if entity_entry.area_id:
                    area = area_reg.async_get_area(entity_entry.area_id)
                    if area is not None:
                        return area.name
                if entity_entry.device_id:
                    device_id = entity_entry.device_id

        if device_id:
            dev_reg = dr.async_get(self.hass)
            device_entry = dev_reg.async_get(device_id)
            if device_entry is not None and device_entry.area_id:
                area = area_reg.async_get_area(device_entry.area_id)
                if area is not None:
                    return area.name

        return None

    async def _call_bridge(
        self,
        payload: dict[str, Any],
        timeout_sec: int,
    ) -> tuple[str, int]:
        """Call agy-bridge SSE endpoint, buffering deltas until verified `done`."""
        base_url = str(self._cfg(CONF_BASE_URL, "")).rstrip("/")
        api_token = str(self._cfg(CONF_API_TOKEN, ""))
        url = f"{base_url}/v1/chat/stream"
        headers = {
            "Authorization": f"Bearer {api_token}",
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
        }
        session = async_get_clientsession(self.hass)
        decoder = codecs.getincrementaldecoder("utf-8")("strict")
        text_buffer = ""
        deltas: list[str] = []
        received_done = False
        completed_turns = 0

        try:
            async with session.post(
                url,
                json=payload,
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=timeout_sec + 5),
            ) as resp:
                if resp.status == 401:
                    raise HomeAssistantError("Bridge authentication failed")
                if resp.status != 200:
                    raise HomeAssistantError(f"Bridge returned HTTP {resp.status}")

                async for chunk in resp.content.iter_any():
                    if not chunk:
                        continue
                    try:
                        text_buffer += decoder.decode(chunk, final=False)
                    except UnicodeDecodeError as err:
                        raise HomeAssistantError(f"Invalid UTF-8 in SSE stream: {err}") from err
                    events, text_buffer = parse_sse_events(text_buffer)
                    for event in events:
                        etype = event.get("type")
                        if etype == "delta":
                            piece = event.get("text")
                            if isinstance(piece, str):
                                deltas.append(piece)
                        elif etype == "done":
                            turns = event.get("completed_turns")
                            if not isinstance(turns, int) or turns < 1:
                                raise HomeAssistantError("Invalid completed_turns in done event")
                            received_done = True
                            completed_turns = turns
                        elif etype == "error":
                            code = str(event.get("code") or "bridge_error")
                            msg = str(event.get("message") or "Bridge error")
                            raise HomeAssistantError(f"{code}: {msg}")

                try:
                    text_buffer += decoder.decode(b"", final=True)
                except UnicodeDecodeError as err:
                    raise HomeAssistantError(f"Truncated UTF-8 in SSE stream: {err}") from err
                if text_buffer:
                    events, text_buffer = parse_sse_events(text_buffer)
                    for event in events:
                        etype = event.get("type")
                        if etype == "delta":
                            piece = event.get("text")
                            if isinstance(piece, str):
                                deltas.append(piece)
                        elif etype == "done":
                            turns = event.get("completed_turns")
                            if not isinstance(turns, int) or turns < 1:
                                raise HomeAssistantError("Invalid completed_turns in done event")
                            received_done = True
                            completed_turns = turns
                        elif etype == "error":
                            code = str(event.get("code") or "bridge_error")
                            msg = str(event.get("message") or "Bridge error")
                            raise HomeAssistantError(f"{code}: {msg}")
        except HomeAssistantError:
            raise
        except (aiohttp.ClientError, TimeoutError) as err:
            raise HomeAssistantError(f"Bridge connection error: {err}") from err

        if not received_done:
            raise HomeAssistantError("Bridge stream ended before terminal done event")

        return "".join(deltas).strip(), completed_turns

    async def _async_handle_message(
        self,
        user_input: ConversationInput,
        chat_log: ChatLog,
    ) -> ConversationResult:
        """Process a conversation turn via agy-bridge."""
        caller_key = await self._authorize_caller(user_input)
        if caller_key is None:
            return self._error_result(user_input, chat_log, ERROR_UNAUTHORIZED)

        session_key = (caller_key, chat_log.conversation_id)
        existing = self._sessions.get(session_key)

        if existing is not None and existing.state in ("pending", "uncertain"):
            return self._error_result(user_input, chat_log, ERROR_UNCERTAIN)

        if existing is None:
            is_new_session = True
            expected_turn = 0
            # Record pending BEFORE dispatching turn 0
            self._set_session(session_key, _SessionState(state="pending", turns=0))
        else:
            is_new_session = False
            expected_turn = existing.turns
            self._set_session(
                session_key,
                _SessionState(state="pending", turns=expected_turn),
            )

        base_prompt = str(self._cfg(CONF_SYSTEM_PROMPT, DEFAULT_SYSTEM_PROMPT) or "")
        if user_input.extra_system_prompt:
            base_prompt = (
                f"{base_prompt}\n\n{user_input.extra_system_prompt}".strip()
                if base_prompt
                else user_input.extra_system_prompt
            )

        timeout_sec = int(self._cfg(CONF_TIMEOUT, DEFAULT_TIMEOUT))
        payload: dict[str, Any] = {
            "entry_id": self._entry.entry_id,
            "boot_nonce": self._entry.runtime_data.boot_nonce,
            "caller_key": caller_key,
            "conversation_id": chat_log.conversation_id,
            "is_new_session": is_new_session,
            "expected_turn": expected_turn,
            "area_name": self._resolve_area_name(user_input),
            "message": user_input.text,
            "system_prompt": base_prompt,
            "model": str(self._cfg(CONF_MODEL, DEFAULT_MODEL)),
            "effort": str(self._cfg(CONF_EFFORT, DEFAULT_EFFORT)),
            "timeout": timeout_sec,
        }

        try:
            reply_text, completed_turns = await self._call_bridge(payload, timeout_sec)
        except HomeAssistantError as err:
            LOGGER.warning("agy-bridge turn failed for %s: %s", chat_log.conversation_id, err)
            self._set_session(
                session_key,
                _SessionState(state="uncertain", turns=expected_turn),
            )
            msg = ERROR_UNCERTAIN if "session_uncertain" in str(err) else ERROR_UNAVAILABLE
            return self._error_result(user_input, chat_log, msg)
        except BaseException:
            # Ensure cancelled turns (including turn 0) stay marked uncertain
            self._set_session(
                session_key,
                _SessionState(state="uncertain", turns=expected_turn),
            )
            raise

        # Exhaust ChatLog delta stream atomically only after `done` is verified
        _ = [
            content
            async for content in chat_log.async_add_delta_content_stream(
                self.entity_id,
                _single_assistant_stream(reply_text),
            )
        ]
        self._set_session(
            session_key,
            _SessionState(state="active", turns=completed_turns),
        )
        return conversation.async_get_result_from_chat_log(user_input, chat_log)
