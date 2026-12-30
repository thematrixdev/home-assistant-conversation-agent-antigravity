"""Unit tests for custom_components/agy_conversation."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from pathlib import Path
import sys
import types
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

# Install lightweight Home Assistant module stubs so tests run locally without HA installed.
REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def _install_ha_stubs() -> None:
    if "homeassistant" in sys.modules:
        return

    ha = types.ModuleType("homeassistant")
    components = types.ModuleType("homeassistant.components")
    conv_mod = types.ModuleType("homeassistant.components.conversation")
    config_entries_mod = types.ModuleType("homeassistant.config_entries")
    const_mod = types.ModuleType("homeassistant.const")
    core_mod = types.ModuleType("homeassistant.core")
    exc_mod = types.ModuleType("homeassistant.exceptions")
    helpers_mod = types.ModuleType("homeassistant.helpers")
    aiohttp_mod = types.ModuleType("homeassistant.helpers.aiohttp_client")
    ar_mod = types.ModuleType("homeassistant.helpers.area_registry")
    dr_mod = types.ModuleType("homeassistant.helpers.device_registry")
    er_mod = types.ModuleType("homeassistant.helpers.entity_registry")
    ep_mod = types.ModuleType("homeassistant.helpers.entity_platform")
    intent_mod = types.ModuleType("homeassistant.helpers.intent")
    selector_mod = types.ModuleType("homeassistant.helpers.selector")
    util_mod = types.ModuleType("homeassistant.util")

    class HomeAssistantError(Exception):
        pass

    class Platform:
        CONVERSATION = "conversation"

    class ConversationEntityFeature:
        CONTROL = 1

    class ConversationEntity:
        entity_id = "conversation.antigravity_conversation"

    @dataclass
    class ConversationInput:
        text: str
        context: Any
        conversation_id: str | None
        device_id: str | None = None
        satellite_id: str | None = None
        language: str = "en"
        agent_id: str = "conversation.antigravity_conversation"
        extra_system_prompt: str | None = None

    @dataclass
    class ConversationResult:
        response: Any
        conversation_id: str | None

    class IntentResponseErrorCode:
        UNKNOWN = "unknown"

    class IntentResponse:
        def __init__(self, language: str) -> None:
            self.language = language
            self.speech: dict[str, Any] = {}
            self.error_code: str | None = None
            self.error_message: str | None = None

        def async_set_speech(self, speech: str) -> None:
            self.speech = {"plain": {"speech": speech}}

        def async_set_error(self, code: str, message: str) -> None:
            self.error_code = code
            self.error_message = message

    class ChatLog:
        def __init__(self, conversation_id: str) -> None:
            self.conversation_id = conversation_id
            self.committed: list[tuple[str, str]] = []

        async def async_add_delta_content_stream(self, agent_id: str, stream: Any):
            chunks: list[str] = []
            async for delta in stream:
                if "content" in delta:
                    chunks.append(delta["content"])
            text = "".join(chunks)
            self.committed.append((agent_id, text))
            yield {"agent_id": agent_id, "content": text}

    def async_get_result_from_chat_log(user_input: ConversationInput, chat_log: ChatLog) -> ConversationResult:
        resp = IntentResponse(language=user_input.language)
        if not chat_log.committed:
            raise RuntimeError("No assistant content committed to chat_log")
        resp.async_set_speech(chat_log.committed[-1][1])
        return ConversationResult(response=resp, conversation_id=chat_log.conversation_id)

    class ConfigEntry:
        def __class_getitem__(cls, item: Any) -> Any:
            return cls

    class ConfigFlow:
        def __init_subclass__(cls, **kwargs: Any) -> None:
            return None

    class OptionsFlow:
        pass

    conv_mod.ChatLog = ChatLog
    conv_mod.ConversationEntity = ConversationEntity
    conv_mod.ConversationEntityFeature = ConversationEntityFeature
    conv_mod.ConversationInput = ConversationInput
    conv_mod.ConversationResult = ConversationResult
    conv_mod.AssistantContentDeltaDict = dict
    conv_mod.async_get_result_from_chat_log = async_get_result_from_chat_log

    config_entries_mod.ConfigEntry = ConfigEntry
    config_entries_mod.ConfigFlow = ConfigFlow
    config_entries_mod.ConfigFlowResult = dict
    config_entries_mod.OptionsFlow = OptionsFlow

    const_mod.Platform = Platform
    const_mod.MATCH_ALL = "*"
    core_mod.HomeAssistant = object
    core_mod.callback = lambda fn: fn
    exc_mod.HomeAssistantError = HomeAssistantError
    ep_mod.AddConfigEntryEntitiesCallback = Any
    intent_mod.IntentResponse = IntentResponse
    intent_mod.IntentResponseErrorCode = IntentResponseErrorCode

    aiohttp_mod.async_get_clientsession = MagicMock()
    ar_mod.async_get = MagicMock()
    dr_mod.async_get = MagicMock()
    er_mod.async_get = MagicMock()

    for name in (
        "BooleanSelector",
        "NumberSelector",
        "NumberSelectorConfig",
        "NumberSelectorMode",
        "SelectSelector",
        "SelectSelectorConfig",
        "SelectSelectorMode",
        "TextSelector",
        "TextSelectorConfig",
        "TextSelectorType",
    ):
        setattr(selector_mod, name, MagicMock())

    components.conversation = conv_mod
    helpers_mod.aiohttp_client = aiohttp_mod
    helpers_mod.area_registry = ar_mod
    helpers_mod.device_registry = dr_mod
    helpers_mod.entity_registry = er_mod
    helpers_mod.entity_platform = ep_mod
    helpers_mod.intent = intent_mod
    helpers_mod.selector = selector_mod

    for mod_name, mod_obj in {
        "homeassistant": ha,
        "homeassistant.components": components,
        "homeassistant.components.conversation": conv_mod,
        "homeassistant.config_entries": config_entries_mod,
        "homeassistant.const": const_mod,
        "homeassistant.core": core_mod,
        "homeassistant.exceptions": exc_mod,
        "homeassistant.helpers": helpers_mod,
        "homeassistant.helpers.aiohttp_client": aiohttp_mod,
        "homeassistant.helpers.area_registry": ar_mod,
        "homeassistant.helpers.device_registry": dr_mod,
        "homeassistant.helpers.entity_registry": er_mod,
        "homeassistant.helpers.entity_platform": ep_mod,
        "homeassistant.helpers.intent": intent_mod,
        "homeassistant.helpers.selector": selector_mod,
        "homeassistant.util": util_mod,
    }.items():
        sys.modules[mod_name] = mod_obj


_install_ha_stubs()

from homeassistant.components.conversation import ChatLog, ConversationInput  # noqa: E402
from homeassistant.exceptions import HomeAssistantError  # noqa: E402
from homeassistant.helpers import (  # noqa: E402
    aiohttp_client,
    area_registry as ar,
    device_registry as dr,
    entity_registry as er,
)

from custom_components.agy_conversation import (  # noqa: E402
    AgyRuntimeData,
    async_setup_entry,
    async_unload_entry,
)
from custom_components.agy_conversation.config_flow import validate_bridge_health  # noqa: E402
from custom_components.agy_conversation.conversation import (  # noqa: E402
    AgyConversationEntity,
    ERROR_UNAUTHORIZED,
    ERROR_UNCERTAIN,
    parse_sse_events,
)


def _make_entry(**overrides: Any) -> MagicMock:
    entry = MagicMock()
    entry.entry_id = "entry-1"
    entry.data = {
        "base_url": "http://127.0.0.1:8788",
        "api_token": "tok",
        "model": "gemini-helium",
        "effort": "low",
        "timeout": 30,
        "require_admin": True,
        "allow_local_satellites": True,
        "system_prompt": "Be concise.",
        **overrides,
    }
    entry.options = {}
    entry.runtime_data = AgyRuntimeData(boot_nonce="boot-1")
    return entry


class _FakeStreamResp:
    def __init__(self, status: int, chunks: list[bytes]) -> None:
        self.status = status
        self._chunks = chunks
        self.content = self

    async def iter_any(self):
        for c in self._chunks:
            yield c

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args: Any):
        return False


def test_parse_sse_events_strict_framing() -> None:
    events, rem = parse_sse_events('data: {"type":"delta","text":"你"}\r\n\r\ndata: {"type":"do')
    assert events == [{"type": "delta", "text": "你"}]
    assert rem == 'data: {"type":"do'

    with pytest.raises(HomeAssistantError):
        parse_sse_events("data: {bad json\n\n")


def test_caller_authorization_matrix() -> None:
    asyncio.run(_test_caller_authorization_matrix())


async def _test_caller_authorization_matrix() -> None:
    entity = AgyConversationEntity(_make_entry())
    hass = MagicMock()
    entity.hass = hass

    admin_user = MagicMock(id="u1", is_active=True, is_admin=True)
    normal_user = MagicMock(id="u2", is_active=True, is_admin=False)
    inactive_user = MagicMock(id="u3", is_active=False, is_admin=True)

    async def _get_user(uid: str):
        return {"u1": admin_user, "u2": normal_user, "u3": inactive_user}.get(uid)

    hass.auth.async_get_user = _get_user

    assert await entity._authorize_caller(ConversationInput("hi", MagicMock(user_id="u1"), "c1")) == "user:u1"
    assert await entity._authorize_caller(ConversationInput("hi", MagicMock(user_id="u2"), "c1")) is None
    assert await entity._authorize_caller(ConversationInput("hi", MagicMock(user_id="u3"), "c1")) is None
    assert (
        await entity._authorize_caller(
            ConversationInput("hi", MagicMock(user_id=None), "c1", satellite_id="assist_satellite.s1")
        )
        == "satellite:assist_satellite.s1"
    )
    assert await entity._authorize_caller(ConversationInput("hi", MagicMock(user_id=None), "c1")) is None


def test_area_resolution_satellite_entity_beats_device() -> None:
    entity = AgyConversationEntity(_make_entry())
    entity.hass = MagicMock()

    ar.async_get.return_value.async_get_area.side_effect = lambda aid: {
        "area_living": MagicMock(name="Living Room"),
        "area_kitchen": MagicMock(name="Kitchen"),
    }.get(aid)
    # Fix MagicMock(name=...) attribute
    living = MagicMock()
    living.name = "客廳"
    kitchen = MagicMock()
    kitchen.name = "廚房"
    ar.async_get.return_value.async_get_area.side_effect = lambda aid: {
        "area_living": living,
        "area_kitchen": kitchen,
    }.get(aid)

    er.async_get.return_value.async_get.return_value = MagicMock(area_id="area_living", device_id="dev1")
    dr.async_get.return_value.async_get.return_value = MagicMock(area_id="area_kitchen")

    resolved = entity._resolve_area_name(
        ConversationInput("關燈", MagicMock(user_id=None), "c1", device_id="dev1", satellite_id="assist_satellite.s1")
    )
    assert resolved == "客廳"

    # Fallback to device area when entity has no area_id
    er.async_get.return_value.async_get.return_value = MagicMock(area_id=None, device_id="dev1")
    resolved2 = entity._resolve_area_name(
        ConversationInput("關燈", MagicMock(user_id=None), "c1", device_id="dev1", satellite_id="assist_satellite.s1")
    )
    assert resolved2 == "廚房"


def test_eof_before_done_does_not_commit_and_marks_uncertain() -> None:
    asyncio.run(_test_eof_before_done_does_not_commit_and_marks_uncertain())


async def _test_eof_before_done_does_not_commit_and_marks_uncertain() -> None:
    entity = AgyConversationEntity(_make_entry())
    hass = MagicMock()
    hass.auth.async_get_user = AsyncMock(return_value=MagicMock(id="u1", is_active=True, is_admin=True))
    entity.hass = hass
    ar.async_get.return_value.async_get_area.return_value = None
    er.async_get.return_value.async_get.return_value = None
    dr.async_get.return_value.async_get.return_value = None

    # Split multi-byte UTF-8 across chunks, then EOF without `done`
    partial = 'data: {"type":"delta","text":"好嘅，開咗"}\n\n'.encode("utf-8")
    session = MagicMock()
    session.post = MagicMock(return_value=_FakeStreamResp(200, [partial[:20], partial[20:]]))
    aiohttp_client.async_get_clientsession.return_value = session

    chat_log = ChatLog("conv-eof")
    res = await entity._async_handle_message(
        ConversationInput("開燈", MagicMock(user_id="u1"), "conv-eof"),
        chat_log,
    )
    assert chat_log.committed == []
    assert res.response.error_code == "unknown"

    # Next turn on the same conversation_id must NOT call bridge again and returns ERROR_UNCERTAIN
    session.post.reset_mock()
    res2 = await entity._async_handle_message(
        ConversationInput("再試", MagicMock(user_id="u1"), "conv-eof"),
        chat_log,
    )
    assert session.post.call_count == 0
    assert res2.response.error_message == ERROR_UNCERTAIN


def test_successful_turn_commits_atomically_with_entity_id() -> None:
    asyncio.run(_test_successful_turn_commits_atomically_with_entity_id())


async def _test_successful_turn_commits_atomically_with_entity_id() -> None:
    entity = AgyConversationEntity(_make_entry())
    hass = MagicMock()
    hass.auth.async_get_user = AsyncMock(return_value=MagicMock(id="u1", is_active=True, is_admin=True))
    entity.hass = hass
    er.async_get.return_value.async_get.return_value = None
    dr.async_get.return_value.async_get.return_value = None

    raw = (
        'data: {"type":"delta","text":"客廳而家"}\n\n'
        'data: {"type":"delta","text":"二十四度。"}\n\n'
        'data: {"type":"done","agy_conversation_id":"a1","completed_turns":1}\n\n'
    ).encode("utf-8")
    session = MagicMock()
    session.post = MagicMock(return_value=_FakeStreamResp(200, [raw[:25], raw[25:]]))
    aiohttp_client.async_get_clientsession.return_value = session

    chat_log = ChatLog("conv-ok")
    res = await entity._async_handle_message(
        ConversationInput("客廳幾度", MagicMock(user_id="u1"), "conv-ok"),
        chat_log,
    )
    assert chat_log.committed == [("conversation.antigravity_conversation", "客廳而家二十四度。")]
    assert res.response.speech["plain"]["speech"] == "客廳而家二十四度。"


def test_setup_unload_and_health_validation() -> None:
    asyncio.run(_test_setup_unload_and_health_validation())


async def _test_setup_unload_and_health_validation() -> None:
    hass = MagicMock()
    hass.config_entries.async_forward_entry_setups = AsyncMock()
    hass.config_entries.async_unload_platforms = AsyncMock(return_value=True)
    entry = _make_entry()

    assert await async_setup_entry(hass, entry) is True
    assert entry.runtime_data.boot_nonce
    entry.async_on_unload.assert_called_once()
    assert await async_unload_entry(hass, entry) is True

    # Health validation: 200 ok + read/write ready
    ok_resp = MagicMock(status=200)
    ok_resp.json = AsyncMock(return_value={"ok": True, "read_ready": True, "write_ready": True})
    ok_ctx = MagicMock()
    ok_ctx.__aenter__ = AsyncMock(return_value=ok_resp)
    ok_ctx.__aexit__ = AsyncMock(return_value=False)
    aiohttp_client.async_get_clientsession.return_value.get = MagicMock(return_value=ok_ctx)
    assert await validate_bridge_health(hass, "http://127.0.0.1:8788", "tok") is None

    # Health validation: 503 not ready
    bad_resp = MagicMock(status=503)
    bad_resp.json = AsyncMock(return_value={"ok": False, "read_ready": True, "write_ready": False})
    bad_ctx = MagicMock()
    bad_ctx.__aenter__ = AsyncMock(return_value=bad_resp)
    bad_ctx.__aexit__ = AsyncMock(return_value=False)
    aiohttp_client.async_get_clientsession.return_value.get = MagicMock(return_value=bad_ctx)
    assert await validate_bridge_health(hass, "http://127.0.0.1:8788", "tok") == "not_ready"


def test_done_validation_rejects_bad_turn_missing_id_and_trailing_data() -> None:
    asyncio.run(_test_done_validation_rejects_bad_turn_missing_id_and_trailing_data())


async def _test_done_validation_rejects_bad_turn_missing_id_and_trailing_data() -> None:
    entity = AgyConversationEntity(_make_entry())
    hass = MagicMock()
    hass.auth.async_get_user = AsyncMock(return_value=MagicMock(id="u1", is_active=True, is_admin=True))
    entity.hass = hass
    er.async_get.return_value.async_get.return_value = None
    dr.async_get.return_value.async_get.return_value = None

    bad_streams = [
        # Missing agy_conversation_id
        b'data: {"type":"delta","text":"hi"}\n\ndata: {"type":"done","completed_turns":1}\n\n',
        # Wrong completed_turns (expected 1, got 9)
        b'data: {"type":"delta","text":"hi"}\n\ndata: {"type":"done","agy_conversation_id":"a1","completed_turns":9}\n\n',
        # Delta after done
        b'data: {"type":"delta","text":"hi"}\n\ndata: {"type":"done","agy_conversation_id":"a1","completed_turns":1}\n\ndata: {"type":"delta","text":" extra"}\n\n',
        # Truncated trailing frame after done
        b'data: {"type":"delta","text":"hi"}\n\ndata: {"type":"done","agy_conversation_id":"a1","completed_turns":1}\n\ndata: {"type":"trunc',
    ]

    for idx, raw in enumerate(bad_streams):
        session = MagicMock()
        session.post = MagicMock(return_value=_FakeStreamResp(200, [raw]))
        aiohttp_client.async_get_clientsession.return_value = session
        chat_log = ChatLog(f"conv-bad-{idx}")
        res = await entity._async_handle_message(
            ConversationInput("hi", MagicMock(user_id="u1"), f"conv-bad-{idx}"),
            chat_log,
        )
        assert chat_log.committed == []
        assert res.response.error_code == "unknown"
