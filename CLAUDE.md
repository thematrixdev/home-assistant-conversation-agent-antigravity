# CLAUDE.md

Standalone public Home Assistant Marketplace (HACS) repository for **Antigravity Conversation** (`agy_conversation`) and its companion local HTTP/SSE bridge (`bridge/agy_bridge.py`).

## Security & Public Repo Rules
- This is a **public GitHub repository**. Never commit hostnames, private LAN IPs, Home Assistant tokens, bridge tokens, or personal entity names.
- Never pass bearer tokens in CLI arguments during provisioning; write `/var/lib/agy-assist/.gemini/config/mcp_config.json` directly with `chmod 0600`.

## Layout
- `hacs.json` — Home Assistant Marketplace (HACS) manifest (`homeassistant >= 2026.11.0`).
- `custom_components/agy_conversation/` — Home Assistant `ConversationEntity` integration.
- `bridge/` — Zero-dependency Python 3.12 `asyncio` HTTP/SSE bridge, permission policy (`agy-settings.json`), workspace instructions, and systemd unit.
- `tests/` — Unit tests for both the bridge and the HA integration.

## Verification
```bash
pytest -q
```
