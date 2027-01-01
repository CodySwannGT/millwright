"""A bounded edit channel for native clients that cannot run a nested filesystem sandbox."""

import json
from pathlib import Path
import re

from core import Error, digest, require
import scopes

NOTICED = re.compile(r'\{\s*"noticed"\s*:')
PROMPT = ("Return only JSON of the form "
          '{"edits":[{"path":"repo/file","before":"exact existing text","after":"replacement"}]}. '
          "Each nonempty before must occur exactly once at its step. Use only the supplied text files. "
          "Do not call tools, run commands or write files. The factory applies and verifies the requested changes.")


def offer(scope, paths, prior):
    files = {}
    remaining = 128 << 10
    for name in sorted(prior):
        if not scopes.matches(name, scope):
            continue
        repo, rel = name.split("/", 1)
        path = Path(paths[repo]) / rel
        remaining -= path.stat().st_size
        require(remaining >= 0, "response_scope_too_large")
        raw = path.read_bytes()
        require(digest(raw) == prior[name][0] and b"\0" not in raw, "response_source_changed")
        try:
            files[name] = raw.decode()
        except UnicodeError:
            raise Error("response_text_required") from None
    require(files, "response_scope_empty")
    return dict(instructions=PROMPT, files=files)


def apply(provider, raw, offer, paths):
    try:
        if provider == "codex":
            lines = [json.loads(line) for line in raw.splitlines() if line.strip()]
            reply = next(x["item"]["text"] for x in reversed(lines)
                         if x["type"] == "item.completed" and x["item"]["type"] == "agent_message")
        else:
            reply = json.loads(raw)["result"]
        # What an agent noticed belongs into the same object. When it follows as another one, the edits still count.
        text = reply.strip()
        result, end = json.JSONDecoder().raw_decode(text)
        require(not (rest := text[end:].strip()) or NOTICED.match(rest), "invalid_response_edits")
        require(isinstance(result, dict) and {"edits"} <= set(result) <= {"edits", "noticed"}, "invalid_response_edits")
        edits = result["edits"]
        require(isinstance(edits, list) and 0 < len(edits) <= 128, "invalid_response_edits")
        files = offer["files"]
        changed = {}
        for item in edits:
            require(isinstance(item, dict) and set(item) == {"path", "before", "after"}
                    and all(isinstance(v, str) for v in item.values()), "invalid_response_edits")
            name, old, new = item["path"], item["before"], item["after"]
            require(name in files and old and old != new and "\0" not in new, "invalid_response_edits")
            text = changed.get(name, files[name])
            require(text.count(old) == 1, "ambiguous_response_edit")
            changed[name] = text.replace(old, new, 1)
            require(len(changed[name]) <= 256 << 10, "response_scope_too_large")
        for name, data in changed.items():
            repo, rel = name.split("/", 1)
            path = Path(paths[repo]) / rel
            require(path.read_bytes() == files[name].encode(), "response_source_changed")
            path.write_bytes(data.encode())
    except (KeyError, TypeError, ValueError, AttributeError, StopIteration, RecursionError):
        raise Error("invalid_response_edits") from None
