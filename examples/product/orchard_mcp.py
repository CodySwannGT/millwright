"""Scoped stdio MCP adapter for the local Orchard HTTP API. No product database access."""

import argparse
import hashlib
import http.client
import json
import os
import re
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from mcp_stdio import Server, ToolError, encode, result, serve, tool

ACTIONS = {
    "join": "Join the waitlist while keeping the confirmed visit.",
    "offer": "Simulate an earlier opening and enqueue a local notice.",
    "accept": "Replace the confirmed visit with the specified pending offer.",
    "decline": "Decline the pending offer and retain the confirmed visit.",
}
KEY = {"type": "string", "pattern": "^[a-zA-Z0-9_-]{1,80}$"}
GENERATION = {"type": "integer", "minimum": 0}
SLOT = {"type": "integer", "minimum": 1, "maximum": 23}
LIMIT = 65536


def fingerprint(value):
    return hashlib.sha256(encode(value).encode()).hexdigest()


def grant():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--booking")
    parser.add_argument("--allow", choices=list(ACTIONS), action="append", default=[])
    parser.add_argument("--order")
    parser.add_argument("--cart", type=int, nargs="+")
    parser.add_argument("--ledger", type=Path)
    args = parser.parse_args()
    if not 1 <= args.port <= 65535 or any(
        name is not None and not re.fullmatch("[a-z0-9-]{1,40}", name) for name in (args.booking, args.order)
    ):
        parser.error("Use a local port and valid synthetic identifiers")
    if args.allow and not args.booking:
        parser.error("Waitlist grants require a booking")
    if bool(args.order) != bool(args.cart) or (
        args.cart and (len(args.cart) != len(set(args.cart)) or any(not 0 <= v < 256 for v in args.cart))
    ):
        parser.error("Authorize one order and its exact list of distinct SKU numbers")
    if args.order or args.allow:
        if not args.ledger:
            parser.error("Mutations require a private ledger path")
        directory = args.ledger.parent
        if (
            directory.stat().st_uid != os.getuid()
            or directory.stat().st_mode & 0o077
            or args.ledger.is_symlink()
            or (args.ledger.exists() and (not args.ledger.is_file() or args.ledger.stat().st_mode & 0o077))
        ):
            parser.error("Use an owner-only directory and private ledger")
    return args


class Orchard:
    def __init__(self, args):
        self.args = args
        self.ledger = None
        self.tools = {"health": tool("health", "Check local API readiness.", {}, True)}
        if args.booking:
            # The API creates the synthetic booking on the first status request.
            self.tools["booking_status"] = tool(
                "booking_status", "Read the scoped visit, initializing it on first access.", {}
            )
        for action in args.allow:
            properties = {"request_key": KEY, "generation": GENERATION}
            if action != "join":
                properties["slot"] = SLOT
            name = "waitlist_" + action
            self.tools[name] = tool(
                name, ACTIONS[action], properties, destructive=action in ("accept", "decline")
            )
        if args.order:
            self.tools["checkout"] = tool(
                "checkout",
                "Submit the authorized synthetic order. Its cart is fixed by the launcher.",
                {
                    "request_key": KEY,
                    "items": {
                        "type": "array",
                        "const": args.cart,
                        "items": {"type": "integer", "minimum": 0, "maximum": 255},
                        "uniqueItems": True,
                    },
                },
                destructive=True,
            )
        if args.order or args.allow:
            self.ledger = sqlite3.connect(args.ledger, timeout=2)
            self.ledger.execute("PRAGMA synchronous=FULL")
            self.ledger.execute(
                "CREATE TABLE IF NOT EXISTS receipts(key TEXT PRIMARY KEY, intent TEXT, result TEXT)"
            )

    def api(self, path, payload=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.args.port, timeout=5)
        try:
            if payload is None:
                conn.request("GET", path)
            else:
                conn.request("POST", path, encode(payload), {"Content-Type": "application/json"})
            response = conn.getresponse()
            if response.status == 400:
                raise ToolError("request_rejected_or_action_unavailable")
            if response.status != 200 or response.headers.get_content_type() != "application/json":
                raise ToolError("unconfirmed")
            data = json.loads(response.read(LIMIT))
            if not isinstance(data, dict):
                raise ToolError("unconfirmed")
            if path == "/health" and data.get("ok") is True:
                return {"ok": True}
            if path == "/api/checkout":
                total = data.get("result")
                if type(total) is int and 0 < total <= 100000 or total in ("sold out", "declined"):
                    return {"result": total}
            if path == "/api/booking":
                fields = ("slot", "waiting", "generation", "attempts", "notices")
                if (
                    data.get("id") == self.args.booking
                    and all(type(data.get(k)) is int for k in fields)
                    and "offer" in data
                    and (data["offer"] is None or type(data["offer"]) is int)
                ):
                    return {k: data[k] for k in (*fields, "offer")}
            raise ToolError("unconfirmed")
        except (http.client.HTTPException, OSError, ValueError, RecursionError):
            raise ToolError("unconfirmed") from None
        finally:
            conn.close()

    def booking(self, action="status", slot=0, generation=None):
        return self.api(
            "/api/booking",
            {"id": self.args.booking, "action": action, "slot": slot, "generation": generation},
        )

    def mutate(self, name, arguments):
        # Reserve first. A crash or transport loss leaves an unresolved intent, never an automatic resend.
        target = self.args.order if name == "checkout" else self.args.booking
        key = fingerprint([self.args.port, target, arguments["request_key"]])
        intent = fingerprint([name, arguments])
        with self.ledger as db:
            db.execute("BEGIN IMMEDIATE")
            previous = db.execute("SELECT intent,result FROM receipts WHERE key=?", (key,)).fetchone()
            if previous:
                if intent != previous[0]:
                    raise ToolError("request_key_conflict")
                if previous[1] is None:
                    raise ToolError("unconfirmed")
                return json.loads(previous[1])
            db.execute("INSERT INTO receipts VALUES(?,?,NULL)", (key, intent))
        try:
            if name == "checkout":
                value = self.api("/api/checkout", {"id": target, "items": arguments["items"]})
            else:
                current = self.booking()
                action = name.removeprefix("waitlist_")
                if current["generation"] != arguments["generation"]:
                    raise ToolError("stale_generation")
                if action in ("accept", "decline") and arguments["slot"] != current["offer"]:
                    raise ToolError("offer_mismatch")
                value = self.booking(action, arguments.get("slot", 0), arguments["generation"])
            failed = value.get("result") in ("sold out", "declined")
            reply = result(value, failed)
        except ToolError as exc:
            if str(exc) == "unconfirmed":
                raise
            reply = result({"error": str(exc)}, True)
        with self.ledger as db:
            db.execute("UPDATE receipts SET result=? WHERE key=?", (encode(reply), key))
        return reply

    def invoke(self, name, arguments):
        schema = self.tools[name]["inputSchema"]["properties"]
        if set(arguments) != set(schema):
            raise ToolError("invalid_arguments")
        for key, value in arguments.items():
            spec = schema[key]
            if spec["type"] == "integer":
                if type(value) is not int or not spec["minimum"] <= value <= spec.get("maximum", 2**63 - 1):
                    raise ToolError("invalid_arguments")
            elif spec["type"] == "string":
                if not isinstance(value, str) or not re.fullmatch(spec["pattern"], value):
                    raise ToolError("invalid_arguments")
            elif (
                not isinstance(value, list)
                or not all(type(i) is int for i in value)
                or value != spec["const"]
            ):
                raise ToolError("cart_out_of_scope")
        if name == "health":
            return result(self.api("/health"))
        if name == "booking_status":
            return result(self.booking())
        return self.mutate(name, arguments)


if __name__ == "__main__":
    os.umask(0o077)
    serve(Server(Orchard(grant()), name="orchard", version="1.0.0"))
