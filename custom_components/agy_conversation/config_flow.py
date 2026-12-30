"""Config flow for Antigravity Conversation integration."""

from __future__ import annotations

import logging
from typing import Any

import aiohttp
import voluptuous as vol

from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    BooleanSelector,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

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
    DEFAULT_BASE_URL,
    DEFAULT_EFFORT,
    DEFAULT_MODEL,
    DEFAULT_NAME,
    DEFAULT_REQUIRE_ADMIN,
    DEFAULT_SYSTEM_PROMPT,
    DEFAULT_TIMEOUT,
    DOMAIN,
    EFFORT_OPTIONS,
)

LOGGER = logging.getLogger(__name__)


async def validate_bridge_health(
    hass: HomeAssistant,
    base_url: str,
    api_token: str,
) -> str | None:
    """Validate connectivity, auth, and read/write MCP readiness via GET /health.

    Returns an error key string on failure, or None on success.
    """
    url = f"{base_url.rstrip('/')}/health"
    headers = {"Authorization": f"Bearer {api_token}"}
    session = async_get_clientsession(hass)
    try:
        async with session.get(
            url,
            headers=headers,
            timeout=aiohttp.ClientTimeout(total=10),
        ) as resp:
            if resp.status == 401:
                return "invalid_auth"
            try:
                data = await resp.json(content_type=None)
            except (ValueError, aiohttp.ContentTypeError):
                return "cannot_connect"
            if resp.status != 200:
                return "not_ready"
            if not (
                isinstance(data, dict)
                and data.get("ok") is True
                and data.get("read_ready") is True
                and data.get("write_ready") is True
            ):
                return "not_ready"
    except (aiohttp.ClientError, TimeoutError):
        return "cannot_connect"
    except Exception:
        LOGGER.exception("Unexpected error validating Antigravity bridge health")
        return "unknown"
    return None


def _build_schema(defaults: dict[str, Any]) -> vol.Schema:
    return vol.Schema(
        {
            vol.Required(
                CONF_BASE_URL,
                default=defaults.get(CONF_BASE_URL, DEFAULT_BASE_URL),
            ): TextSelector(TextSelectorConfig(type=TextSelectorType.URL)),
            vol.Required(
                CONF_API_TOKEN,
                default=defaults.get(CONF_API_TOKEN, ""),
            ): TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD)),
            vol.Required(
                CONF_MODEL,
                default=defaults.get(CONF_MODEL, DEFAULT_MODEL),
            ): TextSelector(TextSelectorConfig(type=TextSelectorType.TEXT)),
            vol.Required(
                CONF_EFFORT,
                default=defaults.get(CONF_EFFORT, DEFAULT_EFFORT),
            ): SelectSelector(
                SelectSelectorConfig(
                    options=EFFORT_OPTIONS,
                    mode=SelectSelectorMode.DROPDOWN,
                )
            ),
            vol.Required(
                CONF_TIMEOUT,
                default=defaults.get(CONF_TIMEOUT, DEFAULT_TIMEOUT),
            ): NumberSelector(
                NumberSelectorConfig(
                    min=10,
                    max=300,
                    step=1,
                    mode=NumberSelectorMode.BOX,
                )
            ),
            vol.Required(
                CONF_REQUIRE_ADMIN,
                default=defaults.get(CONF_REQUIRE_ADMIN, DEFAULT_REQUIRE_ADMIN),
            ): BooleanSelector(),
            vol.Required(
                CONF_ALLOW_LOCAL_SATELLITES,
                default=defaults.get(
                    CONF_ALLOW_LOCAL_SATELLITES,
                    DEFAULT_ALLOW_LOCAL_SATELLITES,
                ),
            ): BooleanSelector(),
            vol.Optional(
                CONF_SYSTEM_PROMPT,
                default=defaults.get(CONF_SYSTEM_PROMPT, DEFAULT_SYSTEM_PROMPT),
            ): TextSelector(TextSelectorConfig(multiline=True)),
        }
    )


class AgyConversationConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Antigravity Conversation."""

    VERSION = 1

    async def async_step_user(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> ConfigFlowResult:
        """Handle the initial configuration step."""
        errors: dict[str, str] = {}
        if user_input is not None:
            base_url = user_input[CONF_BASE_URL].strip().rstrip("/")
            api_token = user_input[CONF_API_TOKEN].strip()
            await self.async_set_unique_id(base_url)
            self._abort_if_unique_id_configured()

            err = await validate_bridge_health(self.hass, base_url, api_token)
            if err is None:
                data = {
                    **user_input,
                    CONF_BASE_URL: base_url,
                    CONF_API_TOKEN: api_token,
                    CONF_TIMEOUT: int(user_input[CONF_TIMEOUT]),
                }
                return self.async_create_entry(title=DEFAULT_NAME, data=data)
            errors["base"] = err

        return self.async_show_form(
            step_id="user",
            data_schema=_build_schema(user_input or {}),
            errors=errors,
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        """Return the options flow."""
        return AgyConversationOptionsFlow()


class AgyConversationOptionsFlow(OptionsFlow):
    """Handle options flow for Antigravity Conversation."""

    async def async_step_init(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> ConfigFlowResult:
        """Manage the options."""
        errors: dict[str, str] = {}
        current = {**self.config_entry.data, **self.config_entry.options}
        if user_input is not None:
            base_url = user_input[CONF_BASE_URL].strip().rstrip("/")
            api_token = user_input[CONF_API_TOKEN].strip()
            err = await validate_bridge_health(self.hass, base_url, api_token)
            if err is None:
                return self.async_create_entry(
                    title="",
                    data={
                        **user_input,
                        CONF_BASE_URL: base_url,
                        CONF_API_TOKEN: api_token,
                        CONF_TIMEOUT: int(user_input[CONF_TIMEOUT]),
                    },
                )
            errors["base"] = err

        return self.async_show_form(
            step_id="init",
            data_schema=_build_schema(user_input or current),
            errors=errors,
        )
