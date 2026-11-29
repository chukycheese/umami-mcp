"""Smoke tests: the server starts over stdio, lists tools, and reports errors."""

from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import threading
from typing import Any

EXPECTED_TOOLS = {
    "list_websites",
    "create_website",
    "get_active_visitors",
    "get_stats",
    "get_pageviews",
    "get_metrics",
    "get_events",
}


def _start_server(extra_env: dict[str, str]) -> tuple[subprocess.Popen[str], "queue.Queue[dict[str, Any]]", list[str]]:
    env = dict(os.environ)
    env.pop("UMAMI_API_TOKEN", None)
    env.pop("UMAMI_USERNAME", None)
    env.pop("UMAMI_PASSWORD", None)
    env.update(extra_env)
    proc = subprocess.Popen(
        [sys.executable, "-m", "umami_mcp"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    messages: "queue.Queue[dict[str, Any]]" = queue.Queue()
    stderr_lines: list[str] = []

    def pump_stdout() -> None:
        assert proc.stdout is not None
        for line in proc.stdout:
            line = line.strip()
            if not line:
                continue
            try:
                messages.put(json.loads(line))
            except json.JSONDecodeError:
                stderr_lines.append(f"non-JSON stdout: {line}")

    def pump_stderr() -> None:
        assert proc.stderr is not None
        for line in proc.stderr:
            stderr_lines.append(line.rstrip())

    threading.Thread(target=pump_stdout, daemon=True).start()
    threading.Thread(target=pump_stderr, daemon=True).start()
    return proc, messages, stderr_lines


def _send(proc: subprocess.Popen[str], payload: dict[str, Any]) -> None:
    assert proc.stdin is not None
    proc.stdin.write(json.dumps(payload) + "\n")
    proc.stdin.flush()


def _receive(messages: "queue.Queue[dict[str, Any]]", stderr_lines: list[str]) -> dict[str, Any]:
    try:
        return messages.get(timeout=20)
    except queue.Empty:  # pragma: no cover - failure path
        raise AssertionError(f"server did not answer; stderr={stderr_lines!r}")


def _initialize(proc: subprocess.Popen[str], messages: "queue.Queue[dict[str, Any]]", stderr_lines: list[str]) -> dict[str, Any]:
    _send(
        proc,
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "smoke-test", "version": "0.1.0"},
            },
        },
    )
    init = _receive(messages, stderr_lines)
    assert "result" in init, init
    _send(proc, {"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}})
    return init


def _stop(proc: subprocess.Popen[str]) -> None:
    if proc.stdin:
        proc.stdin.close()
    proc.terminate()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:  # pragma: no cover
        proc.kill()


def test_stdio_server_lists_tools() -> None:
    proc, messages, stderr_lines = _start_server(
        {"UMAMI_URL": "https://umami.test", "UMAMI_API_TOKEN": "test-token"}
    )
    try:
        init = _initialize(proc, messages, stderr_lines)
        assert init["result"]["serverInfo"]["name"] == "umami"

        _send(proc, {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        listing = _receive(messages, stderr_lines)
        tools = {tool["name"]: tool for tool in listing["result"]["tools"]}
        assert set(tools) == EXPECTED_TOOLS

        for tool in tools.values():
            assert tool.get("description")
            assert tool.get("inputSchema", {}).get("type") == "object"

        stats_schema = tools["get_stats"]["inputSchema"]
        assert stats_schema["required"] == ["website_id"]
        assert {"website_id", "start_at", "end_at", "days"} <= set(stats_schema["properties"])
        events_schema = tools["get_events"]["inputSchema"]
        assert events_schema["required"] == ["website_id"]
    finally:
        _stop(proc)


def test_tool_error_is_reported_to_the_client() -> None:
    """Missing credentials must come back as a readable tool error, not a traceback."""
    proc, messages, stderr_lines = _start_server({"UMAMI_URL": "https://umami.test"})
    try:
        _initialize(proc, messages, stderr_lines)
        _send(
            proc,
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "list_websites", "arguments": {}},
            },
        )
        result = _receive(messages, stderr_lines)["result"]
        assert result["isError"] is True
        text = " ".join(part.get("text", "") for part in result["content"])
        assert "UMAMI_API_TOKEN" in text
    finally:
        _stop(proc)
