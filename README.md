# Antigravity Conversation for Home Assistant

A Home Assistant Assist **Conversation Agent** (`agy_conversation`) backed by [Antigravity CLI (`agy`)](https://antigravity.google/docs/cli/reference) and Home Assistant's built-in **Model Context Protocol (MCP) Server** (`/api/mcp`).

## Features

- **Home Assistant Marketplace (HACS) installable** (`hacs.json` + `custom_components/agy_conversation/`).
- **Read & Write Home Assistant Control**: Connects `agy` directly to Home Assistant's built-in MCP Server (`assist` LLM API) with eager tool loading.
- **Least-Privilege Execution**: Runs `agy` under a dedicated non-sudo system user (`agy-assist`) with `read_file(*)`, `write_file(*)`, `command(*)`, and browser tools denied, allowing only `mcp(homeassistant/*)`.
- **Safe Session & Turn Semantics**:
  - Atomic response commit (buffers SSE deltas until verified `done` so TTS never speaks partial text on mid-turn errors).
  - Isolated per-turn `agy --no-server` process groups with concurrent client-disconnect detection and `killpg` cleanup.
  - Session-bound conversation mapping with fail-closed uncertainty handling across turns.
  - Satellite entity-registry-first room area resolution for room-relative voice commands.
  - Caller authorization (`require_admin` for API/UI users, local Assist satellite support).

---

## Architecture

```text
Home Assistant Assist
  └─ custom_components/agy_conversation (ConversationEntity)
       │  POST http://127.0.0.1:8788/v1/chat/stream (Bearer token)
       ▼
  agy-bridge (zero-dependency Python 3.12 asyncio daemon, User=agy-assist)
       │  agy --no-server --output-format stream-json --settings agy-settings.json
       ▼
  Home Assistant built-in MCP Server (http://127.0.0.1:8123/api/mcp)
```

---

## Installation

### 1. Install the Integration via Home Assistant Marketplace

1. In Home Assistant (**Settings → Marketplace**), add this repository URL as a custom repository:
   `https://github.com/thematrixdev/home-assistant-conversation-agent-antigravity`
2. Install **Antigravity Conversation** and restart Home Assistant.

### 2. Enable Home Assistant's Built-in MCP Server

1. Go to **Settings → Devices & services → Add integration → Model Context Protocol Server** (or **Settings → System → AI** in Home Assistant `2026.11+`).
2. Open the MCP Server integration options: ensure **Read-only** is **disabled** (read + write Assist tools are required by `/health`), and disable **Require administrator** if using a dedicated non-admin token.
3. Copy the **Device control (Assist)** MCP endpoint URL (`http://127.0.0.1:8123/api/mcp/assist` on Home Assistant `2026.11+`, or `/api/mcp` when configured strictly for `assist` with `all_llm_apis=false`).
4. Create a dedicated **non-admin** Long-Lived Access Token in Home Assistant.

### 3. Install `agy` and `agy-bridge` on the Home Assistant Host

1. Install Antigravity CLI to `/usr/local/bin/agy`:
   ```bash
   curl -fsSL https://antigravity.google/cli/install.sh | bash
   sudo install -m 755 ~/.local/bin/agy /usr/local/bin/agy
   ```
2. Create a dedicated unprivileged user `agy-assist`:
   ```bash
   sudo useradd --system --home-dir /var/lib/agy-assist --create-home --shell /usr/sbin/nologin agy-assist
   sudo chmod 700 /var/lib/agy-assist
   ```
3. Sign in once as `agy-assist`:
   ```bash
   sudo -u agy-assist -H /usr/local/bin/agy login --no-browser
   ```
4. Provision `/var/lib/agy-assist/.gemini/config/mcp_config.json` (`chmod 0600`, owned `agy-assist:agy-assist`) with `serverUrl: "http://127.0.0.1:8123/api/mcp/assist"`, your `Authorization: Bearer <HA_TOKEN>` header, an explicit `enabledTools` allowlist of your Assist tools, and `"eager": true` for those tools (including `homeassistant__GetLiveContext`, `intent__HassTurnOn`, and `intent__HassTurnOff`). Never pass the bearer token on a command line.
5. Install the bridge files from `bridge/`:
   - Copy `bridge/agy_bridge.py` to `/opt/agy-bridge/agy_bridge.py`.
   - Copy `bridge/agy-settings.json` to `/var/lib/agy-assist/agy-settings.json` (`root:agy-assist`, `0640`).
   - Copy `bridge/workspace/GEMINI.md` to `/var/lib/agy-assist/workspace/GEMINI.md` (`root:agy-assist`, `0750` dir / `0640` file).
   - Create `/etc/agy-bridge/env` (`root:agy-assist`, `0640`) containing:
     ```env
     BRIDGE_HOST=127.0.0.1
     BRIDGE_PORT=8788
     BRIDGE_TOKEN=<32-byte-random-hex>
     AGY_BIN=/usr/local/bin/agy
     AGY_SETTINGS_PATH=/var/lib/agy-assist/agy-settings.json
     AGY_WORKSPACE=/var/lib/agy-assist/workspace
     ```
   - Install `bridge/systemd/agy-bridge.service` to `/etc/systemd/system/agy-bridge.service`, then run:
     ```bash
     sudo systemctl daemon-reload
     sudo systemctl enable --now agy-bridge.service
     ```

### 4. Configure in Home Assistant

1. Go to **Settings → Devices & services → Add integration → Antigravity Conversation**.
2. Enter `http://127.0.0.1:8788`, your `BRIDGE_TOKEN`, preferred model (e.g. `gemini-helium`), effort (`low`), and system prompt.
3. Select **Antigravity Conversation** in **Settings → Voice assistants**.

---

## Running Tests

```bash
pytest -q
```
