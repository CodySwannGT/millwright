# Orchard agent access

The sample appointment service exposes the same synthetic bookings and orders to the UI, HTTP clients and agents. The dependency-free [Orchard MCP server](../examples/product/orchard_mcp.py) calls the running product over HTTP. The [portable skill](../examples/product/skills/orchard/SKILL.md) explains how to handle intent, authority, recovery and receipt checks. Copy its enclosing orchard directory into a compatible host's skill location. Review and trust the adapter files separately from candidate edits before running them.

## Run on a private machine

Start the disposable service from the repository or installed release root. Use a free loopback port and a new private data directory.

```sh
umask 077
lab=$(mktemp -d)
cd examples/product
DB="$lab/visit.sqlite" PORT=8080 python3 -B server.py
```

Configure the MCP host to launch the adapter with an absolute script path. This example grants only readiness and a scoped status check.

```json
{
  "mcpServers": {
    "orchard": {
      "command": "python3",
      "args": ["-IB", "/absolute/path/examples/product/orchard_mcp.py", "--port", "8080", "--booking", "guest"]
    }
  }
}
```

Omit `--booking` for health alone. `booking_status` lazily initializes the chosen synthetic booking. The initial product has no waitlist. On the waitlist-enabled build, grant only the needed actions by appending individual flags such as `--allow join` and `--allow decline`. The other grants are `--allow offer` for a simulated opening and `--allow accept` for a reschedule. To delegate one fixed cart, add `--order order-1 --cart 1 3`. All mutations require `--ledger /absolute/private/path/receipts.sqlite` in an owner-only directory. Never point the ledger at a product database. Preserve the same ledger across adapter restarts for a given service instance. Start a new ledger when replacing that instance. Stop the adapter before resetting product state.

| Tool | HTTP operation | Required tool arguments |
| --- | --- | --- |
| health | GET /health | None |
| booking_status | POST /api/booking, status | None |
| waitlist_join | POST /api/booking, join | request_key, generation |
| waitlist_offer | POST /api/booking, offer | request_key, generation, slot |
| waitlist_accept | POST /api/booking, accept | request_key, generation, slot |
| waitlist_decline | POST /api/booking, decline | request_key, generation, slot |
| checkout | POST /api/checkout | request_key, items |

Status returns the approved booking fields without its identifier. The launcher's fixed order ID is also kept out of tool arguments. Checkout accepts only the configured exact cart. Status and checkout results reflect API observations. Unknown or ungranted names fail at the protocol boundary. Input mistakes, stale decisions and application failures return tool errors. A request key accepts 1–80 ASCII letters, digits, underscores or hyphens.

## Boundaries and proof

The shared [transport](../examples/product/mcp_stdio.py) implements newline-delimited UTF-8 [stdio](https://modelcontextprotocol.io/specification/2025-11-25/basic/transports), [initialization](https://modelcontextprotocol.io/specification/2025-11-25/basic/lifecycle), ping and [tool discovery and invocation](https://modelcontextprotocol.io/specification/2025-11-25/server/tools). It negotiates 2025-11-25 or 2025-06-18 and returns both structured and textual results. Orchard limits calls to 90 per minute per process and accepts input lines up to 64 KiB. No third-party MCP SDK or external connection is needed.

The adapter reserves an intent before changing state, returns saved receipts on exact retries and refuses conflicting reuse. An ambiguous outcome stays unresolved. Check the product and original receipt before further changes. The adapter supplies the offer generation. The API checks it and the selected offer inside the same transaction as the action. Legacy HTTP callers can omit generation. The raw loopback service has no client authentication. Isolate it and keep other processes, untrusted agents and arbitrary network or shell access outside this demonstration. Never use real customer or payment data.

```sh
PYTHONPATH=tests python3 -B -m unittest -v test_product_mcp
```

Tests start real temporary HTTP servers, use real stdio clients, and apply the waitlist patch to a disposable copy. They compare API responses, check missing grants and malformed inputs, exercise both appointment decisions and verify a single simulated charge across duplicate requests. One test stops the service and verifies an unconfirmed operation stays held after recovery.
