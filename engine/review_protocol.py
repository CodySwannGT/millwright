"""One bounded document for an isolated reviewer. No execution, identity or policy from the diff."""
import re

from core import canonical, digest, require
from delivery_checks import SECRET

OPERATION = "millwright.code-review"
EFFORTS = ("low", "medium", "high")
ERROR = "invalid_code_review"


def packet(scope, rules, diffs):
    files = {path: digest(text.encode()) for path, text in diffs.items()}
    bound = dict(scope, files=files, rules=digest(rules))
    result = dict(scope=bound, request=digest(bound), rules=rules, diffs=diffs)
    require(0 < len(diffs) <= 256 and len(canonical(result)) <= 1 << 20, "review_size_limit")
    return result


def validate(packet, data):
    """Never expand an overall result, comment count or changed-file list into review coverage."""
    scope = packet["scope"]
    require(isinstance(data, dict) and set(data) == {
        "request", "provider", "effort", "pins", "coverage", "verdict", "findings", "reference"
    }, ERROR)
    require(data["request"] == packet["request"]
            and all(data[k] == scope[k] for k in ("provider", "effort", "pins"))
            and data["coverage"] == scope["files"]
            and isinstance(data["reference"], str)
            and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,199}", data["reference"]), ERROR)
    findings = data["findings"]
    require(isinstance(findings, list) and len(findings) <= 64
            and data["verdict"] == ("changes_requested" if findings else "approved"), ERROR)
    for f in findings:
        require(isinstance(f, dict) and set(f) == {"path", "line", "summary"}
                and isinstance(f["path"], str) and f["path"] in scope["files"]
                and type(f["line"]) is int and 0 < f["line"] < 2**31
                and isinstance(f["summary"], str) and f["summary"].strip()
                and len(f["summary"]) <= 1000 and f["summary"].isprintable(), ERROR)
    require(not SECRET.search(canonical(data).encode()), ERROR)
