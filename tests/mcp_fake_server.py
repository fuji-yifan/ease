#!/usr/bin/env python3
"""Minimal fake MCP stdio server used by EASE connector tests.

Talks newline-delimited JSON-RPC 2.0 over stdin/stdout with no Content-Length
framing, mirroring the assumptions of ``evolva.connectors.mcp_stdio``.

Behavior is selected by env vars so the same fixture stays a single file:
    EASE_FAKE_MCP_BEHAVIOR     echo | error | iserror | timeout  (default echo)
    EASE_FAKE_MCP_TOOL         tool name advertised in tools/list (default "chat")
    EASE_FAKE_MCP_PROMPT_PARAM name of the string prompt parameter  (default "prompt")
"""

import json
import os
import sys
import time


def send(obj: dict) -> None:
    sys.stdout.write(json.dumps(obj, separators=(",", ":")) + "\n")
    sys.stdout.flush()


def main() -> None:
    behavior = os.environ.get("EASE_FAKE_MCP_BEHAVIOR", "echo")
    tool_name = os.environ.get("EASE_FAKE_MCP_TOOL", "chat")
    prompt_param = os.environ.get("EASE_FAKE_MCP_PROMPT_PARAM", "prompt")

    for raw in sys.stdin:
        raw = raw.strip()
        if not raw:
            continue
        try:
            msg = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(msg, dict):
            continue
        method = msg.get("method")
        rid = msg.get("id")

        if method == "initialize":
            params = msg.get("params") or {}
            send(
                {
                    "jsonrpc": "2.0",
                    "id": rid,
                    "result": {
                        "protocolVersion": params.get("protocolVersion", "2025-03-26"),
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": "fake-mcp", "version": "1.0"},
                    },
                }
            )
        elif method == "notifications/initialized":
            continue
        elif method == "tools/list":
            send(
                {
                    "jsonrpc": "2.0",
                    "id": rid,
                    "result": {
                        "tools": [
                            {
                                "name": tool_name,
                                "description": "fake chat tool",
                                "inputSchema": {
                                    "type": "object",
                                    "properties": {
                                        prompt_param: {"type": "string", "description": "the prompt"},
                                        "extra": {"type": "string"},
                                    },
                                    "required": [prompt_param],
                                },
                            }
                        ]
                    },
                }
            )
        elif method == "tools/call":
            if behavior == "timeout":
                time.sleep(10)
                continue
            params = msg.get("params") or {}
            if behavior == "error":
                send(
                    {
                        "jsonrpc": "2.0",
                        "id": rid,
                        "error": {"code": -32000, "message": f"unknown tool: {params.get('name')}"},
                    }
                )
                continue
            args = params.get("arguments") or {}
            text = f"echo:{args.get(prompt_param, '')}"
            content = [{"type": "text", "text": text}]
            if behavior == "iserror":
                content.append({"type": "text", "text": "boom"})
            send(
                {
                    "jsonrpc": "2.0",
                    "id": rid,
                    "result": {"content": content, "isError": behavior == "iserror"},
                }
            )
        elif method == "shutdown":
            send({"jsonrpc": "2.0", "id": rid, "result": {}})
            break
        else:
            send({"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": f"method not found: {method}"}})


if __name__ == "__main__":
    main()