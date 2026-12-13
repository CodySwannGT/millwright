"""Synchronous MCP stdio transport. The adapter owns tool definitions, policy and validation."""

import json
import sqlite3
import sys
import time
from collections import deque

VERSION = "2025-11-25"
LIMIT = 65536


def encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


class ToolError(Exception):
    """Only constant, safe failure codes cross this boundary."""


def result(value, error=False):
    return {
        "structuredContent": value,
        "content": [{"type": "text", "text": encode(value)}],
        "isError": error,
    }


def tool(name, description, properties, readonly=False, *, destructive=False):
    return {
        "name": name,
        "description": description,
        "inputSchema": {
            "type": "object",
            "properties": properties,
            "required": list(properties),
            "additionalProperties": False,
        },
        "annotations": {
            "readOnlyHint": readonly,
            "destructiveHint": destructive,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    }


def error(code, message, identifier=None):
    return {"jsonrpc": "2.0", "id": identifier, "error": {"code": code, "message": message}}


class Server:
    def __init__(self, product, name, version):
        self.info = {"name": name, "version": version}
        self.product = product
        self.stage = "new"
        self.calls = deque()

    def limit(self):
        stamp = time.monotonic()
        while self.calls and self.calls[0] <= stamp - 60:
            self.calls.popleft()
        if len(self.calls) >= 90:
            raise ToolError("rate_limited")
        self.calls.append(stamp)

    def rpc(self, message):
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            return error(-32600, "Invalid request")
        method = message.get("method")
        if not isinstance(method, str):
            if "response" in message or "error" in message or "result" in message:
                return None
            return error(-32600, "Invalid request")
        params = message.get("params", {})
        if "id" not in message:
            if method == "notifications/initialized" and self.stage == "initializing":
                self.stage = "ready"
            return None
        identifier = message["id"]
        if type(identifier) not in (str, int):
            return error(-32600, "Invalid id")
        reply = {"jsonrpc": "2.0", "id": identifier}
        if not isinstance(params, dict):
            return error(-32602, "Invalid parameters", identifier)
        if method == "ping":
            reply["result"] = {}
        elif method == "initialize" and self.stage == "new":
            version = params.get("protocolVersion")
            if not (
                isinstance(version, str)
                and isinstance(params.get("capabilities"), dict)
                and isinstance(params.get("clientInfo"), dict)
            ):
                return error(-32602, "Invalid initialization", identifier)
            self.stage = "initializing"
            reply["result"] = {
                "protocolVersion": version if version in ("2025-06-18", VERSION) else VERSION,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": self.info,
            }
        elif self.stage != "ready":
            return error(-32002, "Initialize the server first", identifier)
        elif method == "tools/list":
            if params.get("cursor") is not None:
                return error(-32602, "Unknown cursor", identifier)
            reply["result"] = {"tools": list(self.product.tools.values())}
        elif method == "tools/call":
            name = params.get("name")
            arguments = params.get("arguments", {})
            if not isinstance(name, str) or name not in self.product.tools:
                return error(-32602, "Unknown or unauthorized tool", identifier)
            if not isinstance(arguments, dict) or set(params) - {"name", "arguments", "_meta"}:
                return error(-32602, "Invalid call", identifier)
            try:
                self.limit()
                reply["result"] = self.product.invoke(name, arguments)
            except ToolError as exc:
                reply["result"] = result({"error": str(exc)}, True)
            except sqlite3.Error:
                reply["result"] = result({"error": "unconfirmed"}, True)
        else:
            return error(-32601, "Method not found", identifier)
        return reply


def unique_object(pairs):
    values = dict(pairs)
    if len(pairs) != len(values):
        raise ValueError("Ambiguous parameters")
    return values


def serve(server):
    stream = sys.stdin.buffer
    while line := stream.readline(LIMIT + 1):
        try:
            if len(line) > LIMIT:
                while line and not line.endswith(b"\n"):
                    line = stream.readline(LIMIT + 1)
                raise ValueError
            reply = server.rpc(json.loads(line.decode(), object_pairs_hook=unique_object))
        except (ValueError, RecursionError):
            reply = error(-32700, "Parse error")
        if reply is not None:
            print(encode(reply), flush=True)
