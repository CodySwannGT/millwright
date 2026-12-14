"""Independent HTTP acceptance checks for disposable Orchard deployments only."""

import json
import sys
import time
import urllib.request
import uuid

url = sys.argv[1]
case = sys.argv[2] if len(sys.argv) > 2 else "waitlist"
if not url.startswith("http://127.0.0.1:") or case not in ("basic", "waitlist", "checkout"):
    raise ValueError("expected synthetic local URL and supported case")


def post(path, **params):
    req = urllib.request.Request(
        url + "/api/" + path, json.dumps(params).encode(), {"Content-Type": "application/json"}
    )
    with urllib.request.urlopen(req, timeout=5) as r:
        return json.load(r)


def check(active, label):
    if not active:
        raise ValueError(label)
    print(label)


for decision in ("accept", "decline"):
    key = uuid.uuid4().hex

    def book(action):
        return post("booking", id=key, action=action, slot=9)

    check(book("status")["slot"] == 14, "confirmed initial visit")
    if case == "waitlist":
        for _ in range(2):
            current = book("join")
            check(current["waiting"] and current["slot"] == 14, "join preserves visit")
        for _ in range(2):
            current = book("offer")
            check(current["offer"] == 9 and current["slot"] == 14, "pending replacement preserves visit")
        for _ in range(40):
            current = book("status")
            if current["attempts"] >= 2:
                break
            time.sleep(0.05)
        check(current["notices"] == 1 and current["attempts"] >= 2, "one simulated notice after retry")
        for _ in range(2):
            final = book(decision)
            check(
                final["slot"] == (14 if decision == "decline" else 9)
                and not final["waiting"]
                and not final["offer"]
                and final["notices"] == 1,
                decision + " and retry",
            )
    if case == "checkout":
        for _ in range(2):
            check(post("checkout", id=key, items=[2, 5])["result"] == 207, "checkout and retry")

# This verifier is a separate, pinned HTTP consumer. Even a candidate that
# changes both product code and test expectations has to preserve the contract.
for items in ([1, 2], [5, 12, 49]):
    identity = uuid.uuid4().hex
    expected = sum(100 + sku for sku in items)
    for order in (items, list(reversed(items))):
        actual = post("checkout", id=identity, items=order)["result"]
        check(type(actual) is int and actual == expected, "checkout total " + str(expected))

print(json.dumps({"case": case, "passed": True}))
