#!/usr/bin/env python3
"""Zero-dependency Python 3.12 asyncio HTTP/SSE bridge for Antigravity CLI."""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from dataclasses import dataclass
import hmac
import json
import logging
import os
import signal
import time
from typing import Any
import urllib.error
import urllib.request

logging.basicConfig(
    level=os.environ.get("BRIDGE_LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
LOGGER = logging.getLogger("agy_bridge")

MAX_BODY_BYTES = 1024 * 1024
MAX_STDERR_BYTES = 32 * 1024
MAX_STDOUT_LINE_BYTES = 4 * 1024 * 1024
MAX_SESSIONS = 200
SESSION_TTL_SECONDS = 24 * 60 * 60
HEALTH_TIMEOUT_SECONDS = 5.0

REQUIRED_READ_TOOL = "homeassistant__GetLiveContext"
REQUIRED_WRITE_TOOLS = (
    "intent__HassTurnOn",
    "intent__HassTurnOff",
)
DISALLOWED_ADMIN_TOOLS = (
    "homeassistant__call_action",
)
DISALLOWED_ADMIN_PREFIXES = (
    "config__",
)


def is_disallowed_admin_tool(name: str) -> bool:
    """Return True if an MCP tool name belongs to an administrative toolset."""
    return name in DISALLOWED_ADMIN_TOOLS or any(
        name.startswith(prefix) for prefix in DISALLOWED_ADMIN_PREFIXES
    )


def default_mcp_config_path() -> str:
    """Return the exact global MCP config path that Antigravity CLI loads."""
    return os.path.join(os.path.expanduser("~"), ".gemini", "config", "mcp_config.json")


@dataclass
class BridgeConfig:
    """Runtime configuration for agy-bridge."""

    host: str
    port: int
    token: str
    agy_bin: str
    settings_path: str
    workspace: str
    mcp_config_path: str
    default_timeout: int = 90
    session_ttl: float = SESSION_TTL_SECONDS
    max_sessions: int = MAX_SESSIONS

    @classmethod
    def from_env(cls) -> BridgeConfig:
        token = os.environ.get("BRIDGE_TOKEN", "").strip()
        if not token:
            raise RuntimeError("BRIDGE_TOKEN environment variable is required")
        return cls(
            host=os.environ.get("BRIDGE_HOST", "127.0.0.1"),
            port=int(os.environ.get("BRIDGE_PORT", "8788")),
            token=token,
            agy_bin=os.environ.get("AGY_BIN", "/usr/local/bin/agy"),
            settings_path=os.environ.get(
                "AGY_SETTINGS_PATH",
                "/var/lib/agy-assist/agy-settings.json",
            ),
            workspace=os.environ.get(
                "AGY_WORKSPACE",
                "/var/lib/agy-assist/workspace",
            ),
            mcp_config_path=default_mcp_config_path(),
            default_timeout=int(os.environ.get("BRIDGE_DEFAULT_TIMEOUT", "90")),
        )


@dataclass
class SessionRecord:
    """In-memory session record for one HA conversation key."""

    state: str  # "active" | "retired_uncertain"
    agy_id: str | None
    completed_turns: int
    updated_at: float


class SessionStore:
    """In-memory LRU + TTL store with per-key asyncio locks."""

    def __init__(self, max_sessions: int = MAX_SESSIONS, ttl: float = SESSION_TTL_SECONDS) -> None:
        self._max_sessions = max_sessions
        self._ttl = ttl
        self._records: OrderedDict[tuple[str, str, str, str], SessionRecord] = OrderedDict()
        self._locks: dict[tuple[str, str, str, str], asyncio.Lock] = {}
        self._pin_counts: dict[tuple[str, str, str, str], int] = {}

    def pin(self, key: tuple[str, str, str, str]) -> None:
        self._pin_counts[key] = self._pin_counts.get(key, 0) + 1

    def unpin(self, key: tuple[str, str, str, str]) -> None:
        remaining = self._pin_counts.get(key, 0) - 1
        if remaining > 0:
            self._pin_counts[key] = remaining
        else:
            self._pin_counts.pop(key, None)

    def _is_pinned(self, key: tuple[str, str, str, str]) -> bool:
        if self._pin_counts.get(key, 0) > 0:
            return True
        lock = self._locks.get(key)
        return lock is not None and lock.locked()

    def lock_for(self, key: tuple[str, str, str, str]) -> asyncio.Lock:
        lock = self._locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[key] = lock
        return lock

    def _evict_expired(self, now: float) -> None:
        expired = [
            key
            for key, rec in self._records.items()
            if (now - rec.updated_at) > self._ttl and not self._is_pinned(key)
        ]
        for key in expired:
            self._records.pop(key, None)
            if not self._is_pinned(key):
                self._locks.pop(key, None)

    def get(self, key: tuple[str, str, str, str]) -> SessionRecord | None:
        now = time.monotonic()
        self._evict_expired(now)
        rec = self._records.get(key)
        if rec is None:
            return None
        self._records.move_to_end(key)
        return rec

    def put(self, key: tuple[str, str, str, str], record: SessionRecord) -> None:
        now = time.monotonic()
        self._evict_expired(now)
        self._records[key] = record
        self._records.move_to_end(key)
        if len(self._records) > self._max_sessions:
            evictable = [
                old_key
                for old_key in self._records
                if old_key != key and not self._is_pinned(old_key)
            ]
            to_drop = len(self._records) - self._max_sessions
            for old_key in evictable[:to_drop]:
                self._records.pop(old_key, None)
                self._locks.pop(old_key, None)


def _format_sse(payload: dict[str, Any]) -> bytes:
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n".encode("utf-8")


def _extract_mcp_jsonrpc_body(raw_body: str, content_type: str) -> dict[str, Any]:
    """Parse a JSON-RPC response from either application/json or text/event-stream."""
    if "text/event-stream" in content_type.lower():
        last_payload: dict[str, Any] | None = None
        for block in raw_body.replace("\r\n", "\n").split("\n\n"):
            data_lines = [
                line[5:].lstrip()
                for line in block.split("\n")
                if line.startswith("data:")
            ]
            if not data_lines:
                continue
            try:
                parsed = json.loads("\n".join(data_lines))
            except json.JSONDecodeError:
                continue
            if isinstance(parsed, dict):
                last_payload = parsed
        if last_payload is None:
            raise ValueError("Empty SSE response from MCP server")
        return last_payload
    parsed = json.loads(raw_body)
    if not isinstance(parsed, dict):
        raise ValueError("Unexpected non-object JSON response from MCP server")
    return parsed


def _probe_mcp_sync(
    server_url: str,
    headers: dict[str, str],
    timeout: float = HEALTH_TIMEOUT_SECONDS,
) -> list[str]:
    """Perform a read-only MCP Streamable HTTP initialize + tools/list probe."""

    def _post(payload: dict[str, Any], session_id: str | None) -> tuple[str | None, dict[str, Any]]:
        req_headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            **headers,
        }
        if session_id:
            req_headers["Mcp-Session-Id"] = session_id
        req = urllib.request.Request(
            server_url,
            data=json.dumps(payload).encode("utf-8"),
            headers=req_headers,
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            ctype = resp.headers.get("Content-Type", "application/json")
            sid = resp.headers.get("Mcp-Session-Id")
            body = resp.read().decode("utf-8", errors="replace")
            return sid, _extract_mcp_jsonrpc_body(body, ctype)

    sid, init_resp = _post(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {
                    "name": "agy-bridge-health",
                    "version": "0.1.0",
                },
            },
        },
        None,
    )
    if "error" in init_resp:
        raise RuntimeError("MCP initialize returned an error")

    _, list_resp = _post(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/list",
            "params": {},
        },
        sid,
    )
    if "error" in list_resp:
        raise RuntimeError("MCP tools/list returned an error")

    tools = list_resp.get("result", {}).get("tools", [])
    return [
        tool["name"]
        for tool in tools
        if isinstance(tool, dict) and isinstance(tool.get("name"), str)
    ]


def evaluate_mcp_config_and_tools(
    mcp_config: dict[str, Any],
    discovered_tools: list[str],
) -> dict[str, Any]:
    """Validate homeassistant MCP entry, tool filters, and eager flags."""
    servers = mcp_config.get("mcpServers")
    if not isinstance(servers, dict) or not isinstance(servers.get("homeassistant"), dict):
        return {
            "mcp_ok": False,
            "read_ready": False,
            "write_ready": False,
            "reason": "homeassistant MCP server not configured",
        }

    entry = servers["homeassistant"]
    if entry.get("disabled") is True:
        return {
            "mcp_ok": False,
            "read_ready": False,
            "write_ready": False,
            "reason": "homeassistant MCP server is disabled",
        }

    enabled_tools = entry.get("enabledTools")
    disabled_tools = set(entry.get("disabledTools") or [])
    tools_cfg = entry.get("tools") if isinstance(entry.get("tools"), dict) else {}

    if not isinstance(enabled_tools, list) or not enabled_tools:
        return {
            "mcp_ok": False,
            "read_ready": False,
            "write_ready": False,
            "reason": "homeassistant MCP enabledTools allowlist is required",
        }

    configured_admin = [
        name
        for name in enabled_tools
        if isinstance(name, str) and name not in disabled_tools and is_disallowed_admin_tool(name)
    ]
    if configured_admin:
        return {
            "mcp_ok": False,
            "read_ready": False,
            "write_ready": False,
            "reason": f"disallowed admin MCP tool(s) in enabledTools ({', '.join(configured_admin)})",
        }

    effective: list[str] = []
    for name in discovered_tools:
        if name not in enabled_tools:
            continue
        if name in disabled_tools:
            continue
        effective.append(name)

    def _is_ready(tool_name: str) -> bool:
        if tool_name not in effective:
            return False
        tcfg = tools_cfg.get(tool_name)
        return isinstance(tcfg, dict) and tcfg.get("eager") is True

    read_ready = _is_ready(REQUIRED_READ_TOOL)
    write_ready = any(_is_ready(name) for name in REQUIRED_WRITE_TOOLS)
    admin_exposed = [name for name in effective if is_disallowed_admin_tool(name)]

    reason: str | None = None
    if admin_exposed:
        reason = (
            f"disallowed admin MCP tool(s) exposed ({', '.join(admin_exposed)}); "
            "configure HA MCP with all_llm_apis=false and assist only"
        )
    elif not read_ready:
        reason = f"required read tool {REQUIRED_READ_TOOL} missing, filtered, or not eager"
    elif not write_ready:
        reason = (
            f"required write tool ({', '.join(REQUIRED_WRITE_TOOLS)}) "
            "missing, filtered, or not eager"
        )

    return {
        "mcp_ok": read_ready and write_ready and not admin_exposed,
        "read_ready": read_ready,
        "write_ready": write_ready,
        "tool_count": len(effective),
        **({"reason": reason} if reason else {}),
    }


def _pgid_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


async def kill_process_group(proc: asyncio.subprocess.Process, grace_sec: float = 2.0) -> None:
    """Deterministically terminate a subprocess and every descendant in its process group."""
    pgid = proc.pid
    try:
        os.killpg(pgid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    except PermissionError:
        if proc.returncode is None:
            try:
                proc.terminate()
            except ProcessLookupError:
                pass

    deadline = time.monotonic() + grace_sec
    if proc.returncode is None:
        try:
            await asyncio.wait_for(proc.wait(), timeout=grace_sec)
        except asyncio.TimeoutError:
            pass

    while _pgid_alive(pgid) and time.monotonic() < deadline:
        await asyncio.sleep(0.05)

    if _pgid_alive(pgid) or proc.returncode is None:
        try:
            os.killpg(pgid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except PermissionError:
            if proc.returncode is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass

    if proc.returncode is None:
        try:
            await asyncio.wait_for(proc.wait(), timeout=2.0)
        except asyncio.TimeoutError:
            pass

    # Close pipe transports so a backpressured/filled pipe cannot stall cleanup
    transport = getattr(proc, "_transport", None)
    if transport is not None:
        try:
            transport.close()
        except Exception:
            pass

    kill_deadline = time.monotonic() + 1.0
    while _pgid_alive(pgid) and time.monotonic() < kill_deadline:
        await asyncio.sleep(0.02)


class AgyBridgeServer:
    """Asyncio HTTP/1.1 + SSE server bridging Home Assistant to Antigravity CLI."""

    def __init__(self, config: BridgeConfig) -> None:
        self.config = config
        self.sessions = SessionStore(
            max_sessions=config.max_sessions,
            ttl=config.session_ttl,
        )

    def _is_authorized(self, headers: dict[str, str]) -> bool:
        auth = headers.get("authorization", "")
        if not auth.startswith("Bearer "):
            return False
        provided = auth[7:].strip()
        return hmac.compare_digest(provided, self.config.token)

    async def _send_json(
        self,
        writer: asyncio.StreamWriter,
        status: int,
        reason: str,
        payload: dict[str, Any],
    ) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        head = (
            f"HTTP/1.1 {status} {reason}\r\n"
            "Content-Type: application/json; charset=utf-8\r\n"
            f"Content-Length: {len(body)}\r\n"
            "Connection: close\r\n"
            "\r\n"
        ).encode("ascii")
        writer.write(head + body)
        await writer.drain()

    async def _start_sse(self, writer: asyncio.StreamWriter) -> None:
        head = (
            "HTTP/1.1 200 OK\r\n"
            "Content-Type: text/event-stream; charset=utf-8\r\n"
            "Cache-Control: no-cache\r\n"
            "Connection: close\r\n"
            "\r\n"
        ).encode("ascii")
        writer.write(head)
        await writer.drain()

    async def _check_agy_auth(self) -> tuple[bool, str | None]:
        try:
            proc = await asyncio.create_subprocess_exec(
                self.config.agy_bin,
                "login",
                "--status",
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
            )
        except OSError as err:
            return False, f"failed to spawn agy: {err.strerror or err}"

        try:
            _, stderr = await asyncio.wait_for(
                proc.communicate(),
                timeout=HEALTH_TIMEOUT_SECONDS,
            )
        except asyncio.TimeoutError:
            await kill_process_group(proc)
            return False, "agy login --status timed out"

        if proc.returncode != 0:
            msg = stderr.decode("utf-8", errors="replace").strip()[:200]
            return False, msg or "agy is not authenticated"
        return True, None

    def _validate_local_mcp_policy(self) -> str | None:
        """Fail-closed local check on mcp_config.json before dispatching a turn."""
        try:
            with open(self.config.mcp_config_path, "r", encoding="utf-8") as fh:
                mcp_config = json.load(fh)
        except (OSError, json.JSONDecodeError):
            return "unable to read MCP config file"
        servers = mcp_config.get("mcpServers") if isinstance(mcp_config, dict) else None
        ha_entry = servers.get("homeassistant") if isinstance(servers, dict) else None
        if not isinstance(ha_entry, dict):
            return "homeassistant MCP server not configured"
        if ha_entry.get("disabled") is True:
            return "homeassistant MCP server is disabled"
        enabled_tools = ha_entry.get("enabledTools")
        if not isinstance(enabled_tools, list) or not enabled_tools:
            return "homeassistant MCP enabledTools allowlist is required"
        disabled_tools = set(ha_entry.get("disabledTools") or [])
        for tool_name in enabled_tools:
            if not isinstance(tool_name, str):
                continue
            if tool_name in disabled_tools:
                continue
            if is_disallowed_admin_tool(tool_name):
                return f"disallowed admin tool {tool_name} configured in enabledTools"
        return None

    async def _handle_health(self, writer: asyncio.StreamWriter) -> None:
        auth_ok, auth_err = await self._check_agy_auth()
        if not auth_ok:
            await self._send_json(
                writer,
                503,
                "Service Unavailable",
                {
                    "ok": False,
                    "auth_ok": False,
                    "mcp_ok": False,
                    "read_ready": False,
                    "write_ready": False,
                    "reason": auth_err,
                },
            )
            return

        try:
            with open(self.config.mcp_config_path, "r", encoding="utf-8") as fh:
                mcp_config = json.load(fh)
        except (OSError, json.JSONDecodeError):
            await self._send_json(
                writer,
                503,
                "Service Unavailable",
                {
                    "ok": False,
                    "auth_ok": True,
                    "mcp_ok": False,
                    "read_ready": False,
                    "write_ready": False,
                    "reason": "unable to read MCP config file",
                },
            )
            return

        servers = mcp_config.get("mcpServers") if isinstance(mcp_config, dict) else None
        ha_entry = servers.get("homeassistant") if isinstance(servers, dict) else None
        if not isinstance(ha_entry, dict) or ha_entry.get("disabled") is True:
            result = evaluate_mcp_config_and_tools(
                mcp_config if isinstance(mcp_config, dict) else {},
                [],
            )
            await self._send_json(
                writer,
                503,
                "Service Unavailable",
                {"ok": False, "auth_ok": True, **result},
            )
            return

        server_url = ha_entry.get("serverUrl") or ha_entry.get("url")
        headers = ha_entry.get("headers") if isinstance(ha_entry.get("headers"), dict) else {}
        if not isinstance(server_url, str) or not server_url:
            await self._send_json(
                writer,
                503,
                "Service Unavailable",
                {
                    "ok": False,
                    "auth_ok": True,
                    "mcp_ok": False,
                    "read_ready": False,
                    "write_ready": False,
                    "reason": "homeassistant MCP serverUrl missing",
                },
            )
            return

        try:
            discovered = await asyncio.to_thread(
                _probe_mcp_sync,
                server_url,
                {str(k): str(v) for k, v in headers.items()},
                HEALTH_TIMEOUT_SECONDS,
            )
        except (urllib.error.URLError, TimeoutError, ValueError, RuntimeError, OSError):
            await self._send_json(
                writer,
                503,
                "Service Unavailable",
                {
                    "ok": False,
                    "auth_ok": True,
                    "mcp_ok": False,
                    "read_ready": False,
                    "write_ready": False,
                    "reason": "Home Assistant MCP endpoint probe failed",
                },
            )
            return

        eval_result = evaluate_mcp_config_and_tools(mcp_config, discovered)
        ok = bool(eval_result.get("mcp_ok"))
        status = 200 if ok else 503
        reason = "OK" if ok else "Service Unavailable"
        await self._send_json(
            writer,
            status,
            reason,
            {"ok": ok, "auth_ok": True, **eval_result},
        )

    def _build_prompt(
        self,
        *,
        is_new_session: bool,
        system_prompt: str,
        area_name: str | None,
        message: str,
    ) -> str:
        parts: list[str] = []
        if is_new_session and system_prompt.strip():
            parts.append(system_prompt.strip())
        if area_name and area_name.strip():
            parts.append(f"[Current room/area: {area_name.strip()}]")
        parts.append(message)
        return "\n\n".join(parts)

    def _build_agy_args(
        self,
        *,
        prompt: str,
        model: str | None,
        effort: str | None,
        agy_conversation_id: str | None,
    ) -> list[str]:
        args = [
            self.config.agy_bin,
            "--no-server",
            "--output-format",
            "stream-json",
            "--settings",
            self.config.settings_path,
            "--disable-slash-commands",
        ]
        if model:
            args.extend(["--model", model])
        if effort:
            args.extend(["--effort", effort])
        if agy_conversation_id:
            args.extend(["--conversation", agy_conversation_id])
        args.append(f"-p={prompt}")
        return args

    async def _handle_chat_stream(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        body: bytes,
        req_state: dict[str, bool],
    ) -> None:
        """Handle POST /v1/chat/stream, marking req_state['sse_started'] before writing SSE."""
        try:
            payload = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            await self._send_json(
                writer,
                400,
                "Bad Request",
                {"error": "invalid JSON body"},
            )
            return

        if not isinstance(payload, dict):
            await self._send_json(
                writer,
                400,
                "Bad Request",
                {"error": "JSON body must be an object"},
            )
            return

        entry_id = str(payload.get("entry_id") or "").strip()
        boot_nonce = str(payload.get("boot_nonce") or "").strip()
        caller_key = str(payload.get("caller_key") or "").strip()
        conversation_id = str(payload.get("conversation_id") or "").strip()
        message = payload.get("message")
        is_new_session = payload.get("is_new_session")
        expected_turn = payload.get("expected_turn")
        system_prompt = str(payload.get("system_prompt") or "")
        area_name = payload.get("area_name")
        model = str(payload.get("model") or "").strip() or None
        effort = str(payload.get("effort") or "").strip() or None
        timeout_val = payload.get("timeout", self.config.default_timeout)

        str_fields = [entry_id, boot_nonce, caller_key, conversation_id, system_prompt]
        if isinstance(message, str):
            str_fields.append(message)
        if isinstance(area_name, str):
            str_fields.append(area_name)
        if model:
            str_fields.append(model)
        if effort:
            str_fields.append(effort)

        if (
            not entry_id
            or not boot_nonce
            or not caller_key
            or not conversation_id
            or not isinstance(message, str)
            or not message.strip()
            or type(is_new_session) is not bool
            or type(expected_turn) is not int
            or expected_turn < 0
            or any("\x00" in val for val in str_fields)
        ):
            await self._send_json(
                writer,
                400,
                "Bad Request",
                {"error": "missing or invalid required fields"},
            )
            return

        try:
            timeout_sec = max(5.0, min(float(timeout_val), 300.0))
        except (TypeError, ValueError):
            timeout_sec = float(self.config.default_timeout)

        policy_err = self._validate_local_mcp_policy()
        if policy_err is not None:
            await self._send_json(
                writer,
                503,
                "Service Unavailable",
                {"error": policy_err},
            )
            return

        area_str = str(area_name).strip() if isinstance(area_name, str) and area_name.strip() else None
        session_key = (entry_id, boot_nonce, caller_key, conversation_id)

        req_state["sse_started"] = True
        await self._start_sse(writer)

        async def _watch_client_eof() -> bool:
            try:
                data = await reader.read(1)
                return data == b""
            except (ConnectionError, OSError):
                return True

        eof_task = asyncio.create_task(_watch_client_eof())
        self.sessions.pin(session_key)
        lock = self.sessions.lock_for(session_key)
        lock_task = asyncio.create_task(lock.acquire())
        lock_acquired = False

        try:
            done, _ = await asyncio.wait(
                {lock_task, eof_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            if eof_task in done and lock_task not in done:
                lock_task.cancel()
                try:
                    await lock_task
                except asyncio.CancelledError:
                    pass
                return
            lock_acquired = await lock_task
            if eof_task.done() or reader.at_eof() or writer.is_closing():
                return

            existing = self.sessions.get(session_key)
            resume_agy_id: str | None = None
            prev_turns = 0

            if is_new_session:
                if expected_turn != 0:
                    writer.write(
                        _format_sse(
                            {
                                "type": "error",
                                "code": "invalid_turn",
                                "message": "New session must have expected_turn 0.",
                            }
                        )
                    )
                    await writer.drain()
                    return
                if existing is not None:
                    code = (
                        "session_uncertain"
                        if existing.state == "retired_uncertain"
                        else "duplicate_session"
                    )
                    writer.write(
                        _format_sse(
                            {
                                "type": "error",
                                "code": code,
                                "message": (
                                    "Previous turn for this conversation may have already "
                                    "taken effect. Please verify and start a new conversation."
                                ),
                            }
                        )
                    )
                    await writer.drain()
                    return
                self.sessions.put(
                    session_key,
                    SessionRecord(
                        state="retired_uncertain",
                        agy_id=None,
                        completed_turns=0,
                        updated_at=time.monotonic(),
                    ),
                )
            else:
                if (
                    existing is None
                    or existing.state != "active"
                    or not existing.agy_id
                    or existing.completed_turns != expected_turn
                ):
                    self.sessions.put(
                        session_key,
                        SessionRecord(
                            state="retired_uncertain",
                            agy_id=None,
                            completed_turns=existing.completed_turns if existing else 0,
                            updated_at=time.monotonic(),
                        ),
                    )
                    writer.write(
                        _format_sse(
                            {
                                "type": "error",
                                "code": "session_uncertain",
                                "message": (
                                    "Previous turn outcome is uncertain and may have already "
                                    "applied. Please check device state and start a new conversation."
                                ),
                            }
                        )
                    )
                    await writer.drain()
                    return
                resume_agy_id = existing.agy_id
                prev_turns = existing.completed_turns
                # Pre-execution invalidation: mark uncertain BEFORE spawning resumed turn
                self.sessions.put(
                    session_key,
                    SessionRecord(
                        state="retired_uncertain",
                        agy_id=None,
                        completed_turns=prev_turns,
                        updated_at=time.monotonic(),
                    ),
                )

            prompt = self._build_prompt(
                is_new_session=is_new_session,
                system_prompt=system_prompt,
                area_name=area_str,
                message=message,
            )
            cmd = self._build_agy_args(
                prompt=prompt,
                model=model,
                effort=effort,
                agy_conversation_id=resume_agy_id,
            )

            await self._run_agy_turn(
                cmd=cmd,
                eof_task=eof_task,
                writer=writer,
                session_key=session_key,
                prev_turns=prev_turns,
                timeout_sec=timeout_sec,
            )
            return
        finally:
            if not eof_task.done():
                eof_task.cancel()
            await asyncio.gather(eof_task, return_exceptions=True)
            if lock_acquired:
                lock.release()
            self.sessions.unpin(session_key)

    async def _run_agy_turn(
        self,
        *,
        cmd: list[str],
        eof_task: asyncio.Task[bool],
        writer: asyncio.StreamWriter,
        session_key: tuple[str, str, str, str],
        prev_turns: int,
        timeout_sec: float,
    ) -> None:
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                cwd=self.config.workspace,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                limit=MAX_STDOUT_LINE_BYTES,
                start_new_session=True,
            )
        except OSError as err:
            writer.write(
                _format_sse(
                    {
                        "type": "error",
                        "code": "spawn_failed",
                        "message": f"Failed to start agy: {err.strerror or err}",
                    }
                )
            )
            await writer.drain()
            return

        assert proc.stdout is not None
        assert proc.stderr is not None

        stderr_chunks: list[bytes] = []
        stderr_size = 0
        captured_agy_id: str | None = None
        emitted_delta = False
        result_status: str | None = None
        result_error: str | None = None
        stream_error: str | None = None

        async def _drain_stderr() -> None:
            nonlocal stderr_size
            while True:
                chunk = await proc.stderr.read(4096)
                if not chunk:
                    break
                if stderr_size < MAX_STDERR_BYTES:
                    keep = chunk[: MAX_STDERR_BYTES - stderr_size]
                    stderr_chunks.append(keep)
                    stderr_size += len(keep)

        async def _stream_stdout() -> None:
            nonlocal captured_agy_id, emitted_delta, result_status, result_error, stream_error
            while True:
                try:
                    raw_line = await proc.stdout.readline()
                except ValueError:
                    stream_error = "agy output line exceeded maximum frame size"
                    return
                if not raw_line:
                    break
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(event, dict):
                    continue

                etype = event.get("event")
                if isinstance(event.get("conversation_id"), str) and event["conversation_id"]:
                    captured_agy_id = event["conversation_id"]

                if etype == "step_update":
                    su = event.get("step_update")
                    if not isinstance(su, dict):
                        continue
                    if isinstance(su.get("conversation_id"), str) and su["conversation_id"]:
                        captured_agy_id = su["conversation_id"]
                    if su.get("step_type") == "agent_response":
                        delta = su.get("text_delta")
                        if isinstance(delta, str) and delta:
                            writer.write(_format_sse({"type": "delta", "text": delta}))
                            await writer.drain()
                            emitted_delta = True
                elif etype == "result":
                    res = event.get("result")
                    if not isinstance(res, dict):
                        continue
                    if isinstance(res.get("conversation_id"), str) and res["conversation_id"]:
                        captured_agy_id = res["conversation_id"]
                    result_status = str(res.get("status") or "")
                    if isinstance(res.get("error"), str) and res["error"]:
                        result_error = res["error"]
                    if (
                        result_status == "SUCCESS"
                        and not emitted_delta
                        and isinstance(res.get("response"), str)
                        and res["response"]
                    ):
                        writer.write(_format_sse({"type": "delta", "text": res["response"]}))
                        await writer.drain()
                        emitted_delta = True

        async def _run_process_lifecycle() -> None:
            stderr_task = asyncio.create_task(_drain_stderr())
            try:
                await _stream_stdout()
                if stream_error is not None:
                    await kill_process_group(proc)
                    return
                await proc.wait()
                await stderr_task
            finally:
                if not stderr_task.done():
                    stderr_task.cancel()
                await asyncio.gather(stderr_task, return_exceptions=True)

        lifecycle_task = asyncio.create_task(_run_process_lifecycle())
        client_disconnected = False

        try:
            done, _ = await asyncio.wait(
                {lifecycle_task, eof_task},
                timeout=timeout_sec,
                return_when=asyncio.FIRST_COMPLETED,
            )

            if not done:
                lifecycle_task.cancel()
                await kill_process_group(proc)
                await asyncio.gather(lifecycle_task, return_exceptions=True)
                try:
                    writer.write(
                        _format_sse(
                            {
                                "type": "error",
                                "code": "timeout",
                                "message": "Antigravity turn timed out; any dispatched action may have applied.",
                            }
                        )
                    )
                    await writer.drain()
                except (ConnectionError, OSError):
                    pass
                return

            if eof_task in done and lifecycle_task not in done:
                client_disconnected = True
                lifecycle_task.cancel()
                await kill_process_group(proc)
                await asyncio.gather(lifecycle_task, return_exceptions=True)
                return

            await lifecycle_task
        except (ConnectionError, OSError):
            client_disconnected = True
            lifecycle_task.cancel()
            await kill_process_group(proc)
            await asyncio.gather(lifecycle_task, return_exceptions=True)
            return
        finally:
            if proc.returncode is None or _pgid_alive(proc.pid):
                await kill_process_group(proc)

        if client_disconnected:
            return

        if stream_error is not None:
            try:
                writer.write(
                    _format_sse(
                        {
                            "type": "error",
                            "code": "frame_too_large",
                            "message": stream_error,
                        }
                    )
                )
                await writer.drain()
            except (ConnectionError, OSError):
                pass
            return

        if proc.returncode == 0 and result_status == "SUCCESS" and captured_agy_id:
            new_turns = prev_turns + 1
            try:
                writer.write(
                    _format_sse(
                        {
                            "type": "done",
                            "agy_conversation_id": captured_agy_id,
                            "completed_turns": new_turns,
                        }
                    )
                )
                await writer.drain()
            except (ConnectionError, OSError):
                return

            self.sessions.put(
                session_key,
                SessionRecord(
                    state="active",
                    agy_id=captured_agy_id,
                    completed_turns=new_turns,
                    updated_at=time.monotonic(),
                ),
            )
            return

        stderr_text = b"".join(stderr_chunks).decode("utf-8", errors="replace").strip()
        err_msg = result_error or stderr_text[:200] or f"agy exited with status {proc.returncode}"
        try:
            writer.write(
                _format_sse(
                    {
                        "type": "error",
                        "code": "agy_failed",
                        "message": err_msg,
                    }
                )
            )
            await writer.drain()
        except (ConnectionError, OSError):
            pass

    async def handle_client(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        req_state = {"sse_started": False}
        try:
            try:
                raw_request_line = await asyncio.wait_for(reader.readline(), timeout=10.0)
            except asyncio.TimeoutError:
                return
            if not raw_request_line:
                return

            request_line = raw_request_line.decode("iso-8859-1", errors="replace").strip()
            parts = request_line.split(" ")
            if len(parts) < 2:
                await self._send_json(writer, 400, "Bad Request", {"error": "malformed request"})
                return
            method, target = parts[0].upper(), parts[1].split("?", 1)[0]

            headers: dict[str, str] = {}
            while True:
                line = await asyncio.wait_for(reader.readline(), timeout=10.0)
                if not line or line in (b"\r\n", b"\n"):
                    break
                decoded = line.decode("iso-8859-1", errors="replace").strip()
                if ":" in decoded:
                    k, v = decoded.split(":", 1)
                    headers[k.strip().lower()] = v.strip()

            if not self._is_authorized(headers):
                await self._send_json(writer, 401, "Unauthorized", {"error": "unauthorized"})
                return

            if method == "GET" and target == "/health":
                await self._handle_health(writer)
                return

            if method == "POST" and target == "/v1/chat/stream":
                try:
                    content_length = int(headers.get("content-length", "0"))
                except ValueError:
                    await self._send_json(
                        writer,
                        400,
                        "Bad Request",
                        {"error": "invalid Content-Length"},
                    )
                    return
                if content_length <= 0 or content_length > MAX_BODY_BYTES:
                    await self._send_json(
                        writer,
                        413 if content_length > MAX_BODY_BYTES else 400,
                        "Payload Too Large" if content_length > MAX_BODY_BYTES else "Bad Request",
                        {"error": "invalid request body size"},
                    )
                    return
                body = await asyncio.wait_for(reader.readexactly(content_length), timeout=15.0)
                await self._handle_chat_stream(reader, writer, body, req_state)
                return

            await self._send_json(writer, 404, "Not Found", {"error": "not found"})
        except (asyncio.IncompleteReadError, ConnectionError, OSError):
            pass
        except Exception:
            LOGGER.exception("Unhandled error in agy-bridge request handler")
            try:
                if req_state["sse_started"]:
                    writer.write(
                        _format_sse(
                            {
                                "type": "error",
                                "code": "internal_error",
                                "message": "internal server error",
                            }
                        )
                    )
                    await writer.drain()
                else:
                    await self._send_json(
                        writer,
                        500,
                        "Internal Server Error",
                        {"error": "internal server error"},
                    )
            except (ConnectionError, OSError):
                pass
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except (ConnectionError, OSError):
                pass


async def _serve(config: BridgeConfig) -> None:
    app = AgyBridgeServer(config)
    server = await asyncio.start_server(app.handle_client, config.host, config.port)
    LOGGER.info("agy-bridge listening on %s:%s", config.host, config.port)
    async with server:
        await server.serve_forever()


def main() -> None:
    config = BridgeConfig.from_env()
    asyncio.run(_serve(config))


if __name__ == "__main__":
    main()
