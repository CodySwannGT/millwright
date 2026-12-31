"""Record Python's parsing of agent client output for the Rust port (issue #234).

Run from the repository root: python3 -I -B engine-rs/mw-engine/vectors/gen_agents.py
Synthetic client output only. Writes vectors/agents.json: agents.parse and agents.reported_error
on the same bytes (hex-encoded).
"""

import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[2] / "engine"))

import agents  # noqa: E402
from core import Error  # noqa: E402


def outcome(fn):
    try:
        return {"ok": fn()}
    except Error as e:
        return {"error": e.code, "message": str(e)}
    except Exception as e:  # noqa: BLE001
        return {"raised": type(e).__name__}


def lines(*items):
    return "\n".join(x if isinstance(x, str) else json.dumps(x) for x in items).encode()


H = "a" * 64
OUTPUTS = [
    b"", b"   \n", b"not json", b"\xff\xfe", b"[]", b"null", b"5",
    lines({"type": "thread.started", "thread_id": "th-1"}, {"type": "turn.started"},
          {"type": "turn.completed", "usage": {"input_tokens": 10, "cached_input_tokens": 4, "output_tokens": 3}}),
    lines({"type": "thread.started", "thread_id": "th-1"},
          {"type": "turn.completed", "usage": {"input_tokens": 1, "cached_input_tokens": 4}}),
    lines({"type": "turn.failed", "error": {"message": "You hit your usage limit"}}),
    lines({"type": "turn.failed", "error": {"message": "Not logged in"}}),
    lines({"type": "error", "message": "boom"}, {"type": "turn.failed"}),
    lines({"type": "turn.completed"}, "", "  ", {"type": "item"}),
    lines({"type": "turn.completed", "usage": []}),
    lines({"type": "turn.completed", "usage": {"input": -1}}),
    lines({"type": "turn.completed", "usage": {"input": True}}),
    lines({"type": "turn.completed", "usage": {"input": 1.0}}),
    lines({"type": "turn.completed", "model": "m" * 301}),
    lines({"type": "turn.completed", "model": "gpt"}, {"type": "thread.started", "thread_id": 5}),
    lines({"type": "thread.started"}, {"type": "turn.completed"}),
    lines({"no_type": 1}, {"type": "turn.completed"}),
    lines({"type": "turn.completed"}, {"no_type": 1}),
    lines([1, 2], {"type": "turn.completed"}),
    lines({"type": "turn.completed"}, "garbage"),
    b'{"type": "turn.completed"}\r\n{"type": "x"}\x0b\n',
    lines({"type": "result", "is_error": False, "session_id": "s-1", "modelUsage": {"claude-x": {}, "y": {}},
           "usage": {"input_tokens": 5, "output_tokens": 6, "cache_creation_input_tokens": 1,
                     "cache_read_input_tokens": 9}}),
    lines({"type": "result", "is_error": True, "result": "API Error: 429 rate_limit_error"}),
    lines({"type": "result", "is_error": True, "result": "Invalid API key · Please run /login"}),
    lines({"type": "result", "is_error": True, "result": "other"}),
    lines({"type": "result", "is_error": 0}),
    lines({"type": "result"}),
    lines({"type": "assistant"}),
    lines({"type": "result", "is_error": False, "modelUsage": []}),
    lines({"type": "result", "is_error": False, "usage": {"input_tokens": 2 ** 70}}),
    lines({"type": "result", "is_error": False, "usage": {"input_tokens": 2 ** 63}}),
    lines({"type": "result", "is_error": False, "session_id": ["x"]}),
    lines({"outcome": "edited", "session": "s", "model": "m", "effort": "high", "guidance_used": [H],
           "usage": {"input": 1, "output": 2, "read": 3, "write": 4, "input_tokens": 7}}),
    lines({"outcome": "edited", "guidance_used": ["x"]}),
    lines({"outcome": "edited", "guidance_used": H}),
    lines({"outcome": "failed"}),
    lines({"outcome": "edited", "effort": 5}),
    lines({"outcome": "edited", "usage": {"input": 1, "cash": 3}}),
    lines({"outcome": "edited", "usage": None}),
    b'{"outcome": "edited", "usage": {"input": 1e400}}',
    b'{"outcome": "edited", "x": NaN}',
    b'{"outcome": "edited", "x": "\\ud800"}',
    b'\xef\xbb\xbf{"outcome": "edited"}',
    b"[" * 2000 + b"]" * 2000,
]
# Values Python's json accepts but serde_json's Value cannot hold (integers past 64 bits, NaN,
# overflowing floats, lone surrogates): the Rust port reports those outputs as invalid_output.
# Recorded, and checked as such.
UNREPRESENTABLE = {b'{"outcome": "edited", "usage": {"input": 1e400}}', b'{"outcome": "edited", "x": NaN}',
                   b'{"outcome": "edited", "x": "\\ud800"}'}
CASES = []
for raw in OUTPUTS:
    for provider in ("codex", "claude", "external", "offline"):
        CASES.append({"fn": "parse", "provider": provider, "raw": raw.hex(),
                      "unrepresentable": raw in UNREPRESENTABLE or b"1180591620717411303424" in raw,
                      "expect": outcome(lambda: agents.parse(provider, raw))})
        CASES.append({"fn": "reported_error", "provider": provider, "raw": raw.hex(),
                      "expect": outcome(lambda: agents.reported_error(provider, raw))})
(HERE / "agents.json").write_text(json.dumps(CASES, indent=1, sort_keys=True) + "\n")
print(len(CASES), "cases")
