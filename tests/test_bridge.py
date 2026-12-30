"""Unit tests for bridge/agy_bridge.py."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import stat
import sys
import textwrap
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bridge"))

import agy_bridge  # noqa: E402

LIVE_HA_2026_12_TOOLS = [
    "assist_satellite__broadcast",
    "calendar__get_events",
    "climate__HassClimateSetTemperature",
    "homeassistant__GetLiveContext",
    "intent__HassTurnOn",
    "intent__HassTurnOff",
    "intent__HassCancelAllTimers",
    "llm__GetDateTime",
]


def _make_fake_agy(tmp_path: Path, script_body: str) -> Path:
    path = tmp_path / "fake_agy"
    path.write_text("#!/usr/bin/env python3\n" + textwrap.dedent(script_body), encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return path


def _make_mcp_config(
    tmp_path: Path,
    server_url: str,
    *,
    disabled: bool = False,
    enabled_tools: list[str] | None = None,
    eager_tools: list[str] | None = None,
    disabled_tools: list[str] | None = None,
) -> Path:
    if eager_tools is None:
        eager_tools = list(LIVE_HA_2026_12_TOOLS)
    if enabled_tools is None:
        enabled_tools = list(LIVE_HA_2026_12_TOOLS)
    cfg = {
        "mcpServers": {
            "homeassistant": {
                "serverUrl": server_url,
                "headers": {"Authorization": "Bearer test-ha-token"},
                "disabled": disabled,
                "enabledTools": enabled_tools,
                "disabledTools": disabled_tools or [],
                "tools": {name: {"eager": True} for name in eager_tools},
            }
        }
    }
    path = tmp_path / "mcp_config.json"
    path.write_text(json.dumps(cfg), encoding="utf-8")
    return path


class _FakeMcpServer:
    def __init__(self, tools: list[str], expected_auth: str = "Bearer test-ha-token") -> None:
        self.tools = tools
        self.expected_auth = expected_auth
        self._server: HTTPServer | None = None
        self._thread: threading.Thread | None = None

    def __enter__(self) -> str:
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                return

            def do_POST(self) -> None:
                if self.headers.get("Authorization") != parent.expected_auth:
                    self.send_response(401)
                    self.end_headers()
                    return
                length = int(self.headers.get("Content-Length", "0"))
                req = json.loads(self.rfile.read(length).decode("utf-8"))
                method = req.get("method")
                if method == "initialize":
                    body = {"jsonrpc": "2.0", "id": req["id"], "result": {"protocolVersion": "2025-03-26"}}
                elif method == "tools/list":
                    body = {
                        "jsonrpc": "2.0",
                        "id": req["id"],
                        "result": {"tools": [{"name": n} for n in parent.tools]},
                    }
                else:
                    body = {"jsonrpc": "2.0", "id": req["id"], "error": {"code": -32601, "message": "unknown"}}
                raw = json.dumps(body).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        self._server = HTTPServer(("127.0.0.1", 0), Handler)
        port = self._server.server_address[1]
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return f"http://127.0.0.1:{port}/api/mcp"

    def __exit__(self, *args: Any) -> None:
        if self._server:
            self._server.shutdown()
            self._server.server_close()


async def _start_bridge(config: agy_bridge.BridgeConfig) -> tuple[asyncio.Server, int, agy_bridge.AgyBridgeServer]:
    app = agy_bridge.AgyBridgeServer(config)
    server = await asyncio.start_server(app.handle_client, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    return server, port, app


async def _http_request(
    port: int,
    method: str,
    path: str,
    *,
    token: str | None = "secret-token",
    body: dict[str, Any] | None = None,
) -> tuple[int, bytes]:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    try:
        raw_body = json.dumps(body).encode("utf-8") if body is not None else b""
        hdrs = [f"{method} {path} HTTP/1.1", "Host: 127.0.0.1"]
        if token is not None:
            hdrs.append(f"Authorization: Bearer {token}")
        if body is not None:
            hdrs.append("Content-Type: application/json")
            hdrs.append(f"Content-Length: {len(raw_body)}")
        hdrs.append("Connection: close")
        writer.write(("\r\n".join(hdrs) + "\r\n\r\n").encode("ascii") + raw_body)
        await writer.drain()

        status_line = (await reader.readline()).decode("ascii")
        status_code = int(status_line.split(" ")[1])
        while True:
            line = await reader.readline()
            if not line or line in (b"\r\n", b"\n"):
                break
        resp_body = await reader.read()
        return status_code, resp_body
    finally:
        writer.close()
        await writer.wait_closed()


def _parse_sse(raw: bytes) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for block in raw.decode("utf-8").split("\n\n"):
        lines = [ln[5:].lstrip() for ln in block.split("\n") if ln.startswith("data:")]
        if lines:
            events.append(json.loads("\n".join(lines)))
    return events


def test_auth_required_on_all_endpoints(tmp_path: Path) -> None:
    asyncio.run(_test_auth_required_on_all_endpoints(tmp_path))


async def _test_auth_required_on_all_endpoints(tmp_path: Path) -> None:
    fake_agy = _make_fake_agy(tmp_path, "import sys; sys.exit(0)")
    mcp_cfg = _make_mcp_config(tmp_path, "http://127.0.0.1:1/api/mcp")
    cfg = agy_bridge.BridgeConfig(
        host="127.0.0.1",
        port=0,
        token="secret-token",
        agy_bin=str(fake_agy),
        settings_path=str(tmp_path / "settings.json"),
        workspace=str(tmp_path),
        mcp_config_path=str(mcp_cfg),
    )
    server, port, _ = await _start_bridge(cfg)
    try:
        status, _ = await _http_request(port, "GET", "/health", token="wrong")
        assert status == 401
        status, _ = await _http_request(port, "POST", "/v1/chat/stream", token=None, body={})
        assert status == 401
    finally:
        server.close()
        await server.wait_closed()


def test_health_read_write_and_eager_checks(tmp_path: Path) -> None:
    asyncio.run(_test_health_read_write_and_eager_checks(tmp_path))


async def _test_health_read_write_and_eager_checks(tmp_path: Path) -> None:
    fake_agy = _make_fake_agy(tmp_path, "import sys; sys.exit(0)")
    with _FakeMcpServer(LIVE_HA_2026_12_TOOLS) as mcp_url:
        # 1. Healthy: all tools eager
        mcp_cfg = _make_mcp_config(tmp_path, mcp_url)
        cfg = agy_bridge.BridgeConfig(
            host="127.0.0.1",
            port=0,
            token="secret-token",
            agy_bin=str(fake_agy),
            settings_path=str(tmp_path / "settings.json"),
            workspace=str(tmp_path),
            mcp_config_path=str(mcp_cfg),
        )
        server, port, _ = await _start_bridge(cfg)
        try:
            status, body = await _http_request(port, "GET", "/health")
            data = json.loads(body)
            assert status == 200
            assert data["ok"] is True
            assert data["read_ready"] is True
            assert data["write_ready"] is True
            assert data["tool_count"] == len(LIVE_HA_2026_12_TOOLS)
        finally:
            server.close()
            await server.wait_closed()

        # 2. Missing eager flag on required read tool -> 503
        mcp_cfg_no_eager = _make_mcp_config(
            tmp_path,
            mcp_url,
            eager_tools=["intent__HassTurnOn", "intent__HassTurnOff"],
        )
        cfg.mcp_config_path = str(mcp_cfg_no_eager)
        server, port, _ = await _start_bridge(cfg)
        try:
            status, body = await _http_request(port, "GET", "/health")
            data = json.loads(body)
            assert status == 503
            assert data["ok"] is False
            assert data["read_ready"] is False
        finally:
            server.close()
            await server.wait_closed()

        # 3. Write tools disabled in mcp_config -> 503
        mcp_cfg_ro = _make_mcp_config(
            tmp_path,
            mcp_url,
            disabled_tools=["intent__HassTurnOn", "intent__HassTurnOff"],
        )
        cfg.mcp_config_path = str(mcp_cfg_ro)
        server, port, _ = await _start_bridge(cfg)
        try:
            status, body = await _http_request(port, "GET", "/health")
            data = json.loads(body)
            assert status == 503
            assert data["write_ready"] is False
        finally:
            server.close()
            await server.wait_closed()

        # 4. Server disabled -> 503
        mcp_cfg_disabled = _make_mcp_config(tmp_path, mcp_url, disabled=True)
        cfg.mcp_config_path = str(mcp_cfg_disabled)
        server, port, _ = await _start_bridge(cfg)
        try:
            status, body = await _http_request(port, "GET", "/health")
            assert status == 503
        finally:
            server.close()
            await server.wait_closed()

    # 5. Admin-only homeassistant__call_action in enabledTools -> 503 fail closed
    with _FakeMcpServer([*LIVE_HA_2026_12_TOOLS, "homeassistant__call_action"]) as admin_mcp_url:
        mcp_cfg_admin = _make_mcp_config(
            tmp_path,
            admin_mcp_url,
            enabled_tools=[*LIVE_HA_2026_12_TOOLS, "homeassistant__call_action"],
        )
        cfg.mcp_config_path = str(mcp_cfg_admin)
        server, port, _ = await _start_bridge(cfg)
        try:
            status, body = await _http_request(port, "GET", "/health")
            data = json.loads(body)
            assert status == 503
            assert data["ok"] is False
            assert "admin" in data["reason"]
        finally:
            server.close()
            await server.wait_closed()


def test_chat_stream_multiturn_and_area_injection(tmp_path: Path) -> None:
    asyncio.run(_test_chat_stream_multiturn_and_area_injection(tmp_path))


async def _test_chat_stream_multiturn_and_area_injection(tmp_path: Path) -> None:
    log_file = tmp_path / "invocations.jsonl"
    fake_agy = _make_fake_agy(
        tmp_path,
        f"""
        import json, sys
        args = sys.argv[1:]
        with open({str(log_file)!r}, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(args) + "\\n")
        conv = "agy-conv-1"
        if "--conversation" in args:
            conv = args[args.index("--conversation") + 1]
        print(json.dumps({{"event": "init", "conversation_id": conv}}), flush=True)
        print(json.dumps({{"event": "step_update", "step_update": {{"conversation_id": conv, "step_type": "agent_response", "text_delta": "好的，"}}}}), flush=True)
        print(json.dumps({{"event": "step_update", "step_update": {{"conversation_id": conv, "step_type": "agent_response", "text_delta": "已開燈。"}}}}), flush=True)
        print(json.dumps({{"event": "result", "result": {{"conversation_id": conv, "status": "SUCCESS", "response": "好的，已開燈。"}}}}), flush=True)
        """,
    )
    mcp_cfg = _make_mcp_config(tmp_path, "http://127.0.0.1:1/api/mcp")
    cfg = agy_bridge.BridgeConfig(
        host="127.0.0.1",
        port=0,
        token="secret-token",
        agy_bin=str(fake_agy),
        settings_path=str(tmp_path / "settings.json"),
        workspace=str(tmp_path),
        mcp_config_path=str(mcp_cfg),
    )
    server, port, _ = await _start_bridge(cfg)
    try:
        base_req = {
            "entry_id": "entry1",
            "boot_nonce": "nonce1",
            "caller_key": "satellite:assist_satellite.living",
            "conversation_id": "conv-a",
            "is_new_session": True,
            "expected_turn": 0,
            "area_name": "客廳",
            "message": "開燈",
            "system_prompt": "Be concise.",
            "model": "gemini-helium",
            "effort": "low",
        }
        status, body = await _http_request(port, "POST", "/v1/chat/stream", body=base_req)
        assert status == 200
        events = _parse_sse(body)
        assert [e["text"] for e in events if e["type"] == "delta"] == ["好的，", "已開燈。"]
        done_ev = [e for e in events if e["type"] == "done"][0]
        assert done_ev["completed_turns"] == 1
        assert done_ev["agy_conversation_id"] == "agy-conv-1"

        # Follow-up turn resumes agy-conv-1
        follow_req = {
            **base_req,
            "is_new_session": False,
            "expected_turn": 1,
            "message": "再暗啲",
        }
        status, body = await _http_request(port, "POST", "/v1/chat/stream", body=follow_req)
        assert status == 200
        events2 = _parse_sse(body)
        done_ev2 = [e for e in events2 if e["type"] == "done"][0]
        assert done_ev2["completed_turns"] == 2

        invocations = [json.loads(ln) for ln in log_file.read_text(encoding="utf-8").splitlines()]
        assert len(invocations) == 2
        assert any("[Current room/area: 客廳]" in a for a in invocations[0])
        assert "--conversation" not in invocations[0]
        assert "--conversation" in invocations[1]
        assert "agy-conv-1" in invocations[1]
    finally:
        server.close()
        await server.wait_closed()


def test_concurrent_duplicate_turn0_spawns_once(tmp_path: Path) -> None:
    asyncio.run(_test_concurrent_duplicate_turn0_spawns_once(tmp_path))


async def _test_concurrent_duplicate_turn0_spawns_once(tmp_path: Path) -> None:
    count_file = tmp_path / "spawn_count.txt"
    fake_agy = _make_fake_agy(
        tmp_path,
        f"""
        import json, time
        with open({str(count_file)!r}, "a", encoding="utf-8") as fh:
            fh.write("1\\n")
        time.sleep(0.25)
        print(json.dumps({{"event": "init", "conversation_id": "agy-dup"}}), flush=True)
        print(json.dumps({{"event": "result", "result": {{"conversation_id": "agy-dup", "status": "SUCCESS", "response": "Done"}}}}), flush=True)
        """,
    )
    mcp_cfg = _make_mcp_config(tmp_path, "http://127.0.0.1:1/api/mcp")
    cfg = agy_bridge.BridgeConfig(
        host="127.0.0.1",
        port=0,
        token="secret-token",
        agy_bin=str(fake_agy),
        settings_path=str(tmp_path / "settings.json"),
        workspace=str(tmp_path),
        mcp_config_path=str(mcp_cfg),
    )
    server, port, _ = await _start_bridge(cfg)
    try:
        req = {
            "entry_id": "entry1",
            "boot_nonce": "nonce1",
            "caller_key": "user:admin",
            "conversation_id": "dup-conv",
            "is_new_session": True,
            "expected_turn": 0,
            "message": "broadcast hello",
        }
        r1, r2 = await asyncio.gather(
            _http_request(port, "POST", "/v1/chat/stream", body=req),
            _http_request(port, "POST", "/v1/chat/stream", body=req),
        )
        ev1 = _parse_sse(r1[1])
        ev2 = _parse_sse(r2[1])
        done_count = sum(1 for evs in (ev1, ev2) if any(e["type"] == "done" for e in evs))
        dup_count = sum(
            1
            for evs in (ev1, ev2)
            if any(e["type"] == "error" and e["code"] == "duplicate_session" for e in evs)
        )
        assert done_count == 1
        assert dup_count == 1
        assert len(count_file.read_text(encoding="utf-8").splitlines()) == 1
    finally:
        server.close()
        await server.wait_closed()


def test_cancelled_turn0_kills_subprocess_and_blocks_retry_without_spawn(tmp_path: Path) -> None:
    asyncio.run(_test_cancelled_turn0_kills_subprocess_and_blocks_retry_without_spawn(tmp_path))


async def _test_cancelled_turn0_kills_subprocess_and_blocks_retry_without_spawn(tmp_path: Path) -> None:
    count_file = tmp_path / "spawn_count.txt"
    pid_file = tmp_path / "child_pid.txt"
    fake_agy = _make_fake_agy(
        tmp_path,
        f"""
        import os, time
        with open({str(count_file)!r}, "a", encoding="utf-8") as fh:
            fh.write("1\\n")
        with open({str(pid_file)!r}, "w", encoding="utf-8") as fh:
            fh.write(str(os.getpid()))
        time.sleep(30)
        """,
    )
    mcp_cfg = _make_mcp_config(tmp_path, "http://127.0.0.1:1/api/mcp")
    cfg = agy_bridge.BridgeConfig(
        host="127.0.0.1",
        port=0,
        token="secret-token",
        agy_bin=str(fake_agy),
        settings_path=str(tmp_path / "settings.json"),
        workspace=str(tmp_path),
        mcp_config_path=str(mcp_cfg),
    )
    server, port, _ = await _start_bridge(cfg)
    try:
        req = {
            "entry_id": "entry1",
            "boot_nonce": "nonce1",
            "caller_key": "user:admin",
            "conversation_id": "cancel-conv",
            "is_new_session": True,
            "expected_turn": 0,
            "message": "turn on light",
        }
        # Open connection, send request, wait until child spawns, then disconnect abruptly
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        raw_body = json.dumps(req).encode("utf-8")
        hdr = (
            "POST /v1/chat/stream HTTP/1.1\r\n"
            "Host: 127.0.0.1\r\n"
            "Authorization: Bearer secret-token\r\n"
            "Content-Type: application/json\r\n"
            f"Content-Length: {len(raw_body)}\r\n"
            "Connection: close\r\n\r\n"
        ).encode("ascii")
        writer.write(hdr + raw_body)
        await writer.drain()

        for _ in range(40):
            if pid_file.exists():
                break
            await asyncio.sleep(0.05)
        assert pid_file.exists()
        child_pid = int(pid_file.read_text(encoding="utf-8").strip())

        # Disconnect while tool is running silently (no deltas yet)
        writer.close()
        await writer.wait_closed()

        # Subprocess must be killed promptly
        killed = False
        for _ in range(40):
            try:
                os.kill(child_pid, 0)
            except ProcessLookupError:
                killed = True
                break
            await asyncio.sleep(0.05)
        assert killed is True

        # Follow-up with same conversation_id must return session_uncertain WITHOUT spawning agy
        status, body = await _http_request(port, "POST", "/v1/chat/stream", body=req)
        assert status == 200
        events = _parse_sse(body)
        assert any(e["type"] == "error" and e["code"] == "session_uncertain" for e in events)
        assert len(count_file.read_text(encoding="utf-8").splitlines()) == 1
    finally:
        server.close()
        await server.wait_closed()


def test_malformed_session_field_types_rejected_400(tmp_path: Path) -> None:
    asyncio.run(_test_malformed_session_field_types_rejected_400(tmp_path))


async def _test_malformed_session_field_types_rejected_400(tmp_path: Path) -> None:
    fake_agy = _make_fake_agy(tmp_path, "import sys; sys.exit(0)")
    mcp_cfg = _make_mcp_config(tmp_path, "http://127.0.0.1:1/api/mcp")
    cfg = agy_bridge.BridgeConfig(
        host="127.0.0.1",
        port=0,
        token="secret-token",
        agy_bin=str(fake_agy),
        settings_path=str(tmp_path / "settings.json"),
        workspace=str(tmp_path),
        mcp_config_path=str(mcp_cfg),
    )
    server, port, _ = await _start_bridge(cfg)
    try:
        bad_req = {
            "entry_id": "entry1",
            "boot_nonce": "nonce1",
            "caller_key": "user:admin",
            "conversation_id": "conv-bad-types",
            "is_new_session": "false",
            "expected_turn": False,
            "message": "hi",
        }
        status, _ = await _http_request(port, "POST", "/v1/chat/stream", body=bad_req)
        assert status == 400
    finally:
        server.close()
        await server.wait_closed()


def test_large_tool_event_over_64kb_succeeds(tmp_path: Path) -> None:
    asyncio.run(_test_large_tool_event_over_64kb_succeeds(tmp_path))


async def _test_large_tool_event_over_64kb_succeeds(tmp_path: Path) -> None:
    fake_agy = _make_fake_agy(
        tmp_path,
        """
        import json
        big = "X" * 100000
        print(json.dumps({"event": "init", "conversation_id": "agy-big"}), flush=True)
        print(json.dumps({"event": "step_update", "step_update": {"conversation_id": "agy-big", "step_type": "tool", "tool_name": "homeassistant__GetLiveContext", "tool_info": {"output": big}}}), flush=True)
        print(json.dumps({"event": "step_update", "step_update": {"conversation_id": "agy-big", "step_type": "agent_response", "text_delta": "24 degrees."}}), flush=True)
        print(json.dumps({"event": "result", "result": {"conversation_id": "agy-big", "status": "SUCCESS", "response": "24 degrees."}}), flush=True)
        """,
    )
    mcp_cfg = _make_mcp_config(tmp_path, "http://127.0.0.1:1/api/mcp")
    cfg = agy_bridge.BridgeConfig(
        host="127.0.0.1",
        port=0,
        token="secret-token",
        agy_bin=str(fake_agy),
        settings_path=str(tmp_path / "settings.json"),
        workspace=str(tmp_path),
        mcp_config_path=str(mcp_cfg),
    )
    server, port, _ = await _start_bridge(cfg)
    try:
        req = {
            "entry_id": "entry1",
            "boot_nonce": "nonce1",
            "caller_key": "user:admin",
            "conversation_id": "conv-big",
            "is_new_session": True,
            "expected_turn": 0,
            "message": "what is the temperature",
        }
        status, body = await _http_request(port, "POST", "/v1/chat/stream", body=req)
        assert status == 200
        events = _parse_sse(body)
        assert [e["text"] for e in events if e["type"] == "delta"] == ["24 degrees."]
        assert any(e["type"] == "done" and e["completed_turns"] == 1 for e in events)
    finally:
        server.close()
        await server.wait_closed()


def test_queued_continuation_disconnect_before_lock_never_spawns(tmp_path: Path) -> None:
    asyncio.run(_test_queued_continuation_disconnect_before_lock_never_spawns(tmp_path))


async def _test_queued_continuation_disconnect_before_lock_never_spawns(tmp_path: Path) -> None:
    count_file = tmp_path / "spawn_count.txt"
    fake_agy = _make_fake_agy(
        tmp_path,
        f"""
        import json, time
        with open({str(count_file)!r}, "a", encoding="utf-8") as fh:
            fh.write("1\\n")
        time.sleep(0.3)
        print(json.dumps({{"event": "init", "conversation_id": "agy-q"}}), flush=True)
        print(json.dumps({{"event": "result", "result": {{"conversation_id": "agy-q", "status": "SUCCESS", "response": "ok"}}}}), flush=True)
        """,
    )
    mcp_cfg = _make_mcp_config(tmp_path, "http://127.0.0.1:1/api/mcp")
    cfg = agy_bridge.BridgeConfig(
        host="127.0.0.1",
        port=0,
        token="secret-token",
        agy_bin=str(fake_agy),
        settings_path=str(tmp_path / "settings.json"),
        workspace=str(tmp_path),
        mcp_config_path=str(mcp_cfg),
    )
    server, port, _ = await _start_bridge(cfg)
    try:
        req1 = {
            "entry_id": "entry1",
            "boot_nonce": "nonce1",
            "caller_key": "user:admin",
            "conversation_id": "conv-q",
            "is_new_session": True,
            "expected_turn": 0,
            "message": "turn 1",
        }
        req2 = {
            **req1,
            "is_new_session": False,
            "expected_turn": 1,
            "message": "turn 2",
        }
        t1 = asyncio.create_task(_http_request(port, "POST", "/v1/chat/stream", body=req1))
        await asyncio.sleep(0.05)

        # Queue req2, wait for SSE headers, then disconnect while req1 still holds lock
        r2, w2 = await asyncio.open_connection("127.0.0.1", port)
        raw2 = json.dumps(req2).encode("utf-8")
        w2.write(
            (
                "POST /v1/chat/stream HTTP/1.1\r\n"
                "Host: 127.0.0.1\r\n"
                "Authorization: Bearer secret-token\r\n"
                "Content-Type: application/json\r\n"
                f"Content-Length: {len(raw2)}\r\n"
                "Connection: close\r\n\r\n"
            ).encode("ascii")
            + raw2
        )
        await w2.drain()
        await r2.readline()
        w2.close()
        await w2.wait_closed()

        status1, body1 = await t1
        assert status1 == 200
        assert any(e["type"] == "done" for e in _parse_sse(body1))
        await asyncio.sleep(0.1)
        assert len(count_file.read_text(encoding="utf-8").splitlines()) == 1
    finally:
        server.close()
        await server.wait_closed()


def test_kill_process_group_kills_sigterm_ignoring_descendant(tmp_path: Path) -> None:
    asyncio.run(_test_kill_process_group_kills_sigterm_ignoring_descendant(tmp_path))


async def _test_kill_process_group_kills_sigterm_ignoring_descendant(tmp_path: Path) -> None:
    desc_pid_file = tmp_path / "desc.pid"
    script = _make_fake_agy(
        tmp_path,
        f"""
        import subprocess, sys, time
        child = subprocess.Popen(
            [
                sys.executable,
                "-c",
                "import os, signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
                "open({str(desc_pid_file)!r}, 'w').write(str(os.getpid())); time.sleep(30)",
            ]
        )
        time.sleep(30)
        """,
    )
    proc = await asyncio.create_subprocess_exec(
        str(script),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    for _ in range(40):
        if desc_pid_file.exists():
            break
        await asyncio.sleep(0.05)
    assert desc_pid_file.exists()
    desc_pid = int(desc_pid_file.read_text(encoding="utf-8").strip())

    await agy_bridge.kill_process_group(proc, grace_sec=0.2)
    with pytest.raises(ProcessLookupError):
        os.kill(desc_pid, 0)


def test_nul_byte_in_message_rejected_400_before_sse(tmp_path: Path) -> None:
    asyncio.run(_test_nul_byte_in_message_rejected_400_before_sse(tmp_path))


async def _test_nul_byte_in_message_rejected_400_before_sse(tmp_path: Path) -> None:
    fake_agy = _make_fake_agy(tmp_path, "import sys; sys.exit(0)")
    mcp_cfg = _make_mcp_config(tmp_path, "http://127.0.0.1:1/api/mcp")
    cfg = agy_bridge.BridgeConfig(
        host="127.0.0.1",
        port=0,
        token="secret-token",
        agy_bin=str(fake_agy),
        settings_path=str(tmp_path / "settings.json"),
        workspace=str(tmp_path),
        mcp_config_path=str(mcp_cfg),
    )
    server, port, _ = await _start_bridge(cfg)
    try:
        req = {
            "entry_id": "entry1",
            "boot_nonce": "nonce1",
            "caller_key": "user:admin",
            "conversation_id": "conv-nul",
            "is_new_session": True,
            "expected_turn": 0,
            "message": "Temperature?\x00",
        }
        status, body = await _http_request(port, "POST", "/v1/chat/stream", body=req)
        assert status == 400
        assert b"HTTP/1.1 500" not in body
    finally:
        server.close()
        await server.wait_closed()


def test_locked_inflight_session_pinned_during_lru_eviction() -> None:
    asyncio.run(_test_locked_inflight_session_pinned_during_lru_eviction())


async def _test_locked_inflight_session_pinned_during_lru_eviction() -> None:
    store = agy_bridge.SessionStore(max_sessions=3, ttl=3600.0)
    k0 = ("e", "b", "u", "inflight")
    store.pin(k0)
    store.pin(k0)  # simulate holder + queued waiter
    lock = store.lock_for(k0)
    await lock.acquire()
    try:
        store.put(k0, agy_bridge.SessionRecord("retired_uncertain", None, 0, 1.0))
        lock.release()
        store.unpin(k0)  # holder releases while waiter is still pinned during handoff
        for i in range(10):
            store.put(("e", "b", "u", f"other-{i}"), agy_bridge.SessionRecord("active", f"a-{i}", 1, 1.0))
        # Pinned key must survive eviction during lock handoff
        assert store.get(k0) is not None
        assert store.lock_for(k0) is lock
    finally:
        store.unpin(k0)


def test_config_admin_prefix_rejected_in_health_and_local_policy(tmp_path: Path) -> None:
    mcp_cfg = {
        "mcpServers": {
            "homeassistant": {
                "serverUrl": "http://127.0.0.1:8123/api/mcp/assist",
                "enabledTools": [
                    "homeassistant__GetLiveContext",
                    "intent__HassTurnOn",
                    "config__reload_config_entry",
                ],
                "tools": {
                    "homeassistant__GetLiveContext": {"eager": True},
                    "intent__HassTurnOn": {"eager": True},
                    "config__reload_config_entry": {"eager": True},
                },
            }
        }
    }
    res = agy_bridge.evaluate_mcp_config_and_tools(
        mcp_cfg,
        ["homeassistant__GetLiveContext", "intent__HassTurnOn", "config__reload_config_entry"],
    )
    assert res["mcp_ok"] is False
    assert "admin" in res["reason"]

    cfg_path = tmp_path / "mcp_config.json"
    cfg_path.write_text(json.dumps(mcp_cfg), encoding="utf-8")
    srv = agy_bridge.AgyBridgeServer(
        agy_bridge.BridgeConfig(
            host="127.0.0.1",
            port=0,
            token="tok",
            agy_bin="/bin/true",
            settings_path=str(tmp_path / "s.json"),
            workspace=str(tmp_path),
            mcp_config_path=str(cfg_path),
        )
    )
    assert srv._validate_local_mcp_policy() is not None

    # Missing enabledTools or missing file must fail closed
    srv_missing = agy_bridge.AgyBridgeServer(
        agy_bridge.BridgeConfig(
            host="127.0.0.1",
            port=0,
            token="tok",
            agy_bin="/bin/true",
            settings_path=str(tmp_path / "s.json"),
            workspace=str(tmp_path),
            mcp_config_path=str(tmp_path / "missing.json"),
        )
    )
    assert srv_missing._validate_local_mcp_policy() is not None
