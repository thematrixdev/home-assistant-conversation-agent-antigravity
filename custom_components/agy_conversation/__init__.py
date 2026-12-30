"""The Antigravity Conversation integration."""

from __future__ import annotations

from dataclasses import dataclass
import secrets

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant

PLATFORMS: list[Platform] = [Platform.CONVERSATION]


@dataclass
class AgyRuntimeData:
    """Runtime data stored on the config entry."""

    boot_nonce: str


type AgyConfigEntry = ConfigEntry[AgyRuntimeData]


async def async_setup_entry(hass: HomeAssistant, entry: AgyConfigEntry) -> bool:
    """Set up Antigravity Conversation from a config entry."""
    entry.runtime_data = AgyRuntimeData(boot_nonce=secrets.token_hex(16))
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: AgyConfigEntry) -> bool:
    """Unload a config entry."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def _async_update_listener(hass: HomeAssistant, entry: AgyConfigEntry) -> None:
    """Reload integration when options are updated."""
    await hass.config_entries.async_reload(entry.entry_id)
