"""Record test vectors for the URL reading in ops.py's credential checks (issue #234).

Run from the repository root: python3 -I -B engine-rs/mw-engine/vectors/gen_ops.py
Synthetic URLs only. `grant` is what credential.grant checks of `urllib.parse.urlparse(url)`;
`redirect` is whether urllib's redirect handler accepts a Location's scheme.
"""

import json
import urllib.parse
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent

URLS = [
    "https://broker.example/x", "http://127.0.0.1:48731/ok", "HTTP://127.0.0.1/ok", "hTTps://Broker.EXAMPLE",
    "https://user:pw@broker.example/", "https://user@broker.example/", "https://:pw@broker.example/",
    "https://@broker.example/", "https://a@b@broker.example/", "https://broker.example/?q=1",
    "https://broker.example/#frag?q=1", "https://broker.example/?", "https://broker.example?x#y",
    "  https://broker.example/a b", "\x00\x1fhttps://broker.example/", "ht\ttps://bro\nker.example/\r",
    "https://", "https:///path", "https:", "//broker.example/x", "broker.example/x", "/relative",
    "", "mailto:someone", "1http://x/", "+http://x/", "a+b.c-d://host/", "https://Broker.Example:8443/p",
    "https://broker.example:/p", "https://broker.example:abc/p", "https://BROKER%zone.example/",
    "https://x%Ab:1/", "ftp://127.0.0.1/", "file:///etc/x", "javascript:alert(1)", "http:x", "http:/x",
    "https://broker.example;params/p;q", "https://a:b:c@host:1:2/", "https://host/p@q", "https://h/?a@b",
]
REDIRECTS = ["/ok", "http://127.0.0.1:1/ok", "javascript:alert(1)", "", "ftp://x/", "HTTPS://x",
             "  file:///x", "\thttp://x", "ma\nilto:x", "data:text/plain,x", "1abc:x", "a b:x", "x:y",
             "Https://x", "//other.example/p", "?q", "#f", ":x", "http://[::1]/", "http://[::1", "http://::1]/",
             "http://[1.2.3.4]/", "http://[v1.x]/", "http://[v.x]/", "http://[vg.x]/", "http://[fe80::1%en0]/",
             "http://u@[::1]:80/", "//[bad]/", "/p?[x]", "http://h/[x]", "http://[::1]x/", "http://\xe9/"]
UUIDS = ["6f9619ff-8b86-d011-b42d-00c04fc964ff", "6F9619FF-8B86-D011-B42D-00C04FC964FF",
         "{6f9619ff-8b86-d011-b42d-00c04fc964ff}", "urn:uuid:6f9619ff-8b86-d011-b42d-00c04fc964ff",
         "6f9619ff8b86d011b42d00c04fc964ff", "not-a-uuid", "", "6f9619ff-8b86-d011-b42d-00c04fc964f",
         "-0000000-0000-0000-0000-000000000000", " 6f9619ff8b86d011b42d00c04fc964f ",
         "6f9619ff_8b86d011b42d00c04fc964ff", "0x6f9619ff8b86d011b42d00c04fc964", "+6f9619ff8b86d011b42d00c04fc964f"]


def grant(url):
    try:
        p = urllib.parse.urlparse(url)
        return {"ok": dict(scheme=p.scheme, netloc=p.netloc, query=p.query, username=p.username,
                           password=p.password, hostname=p.hostname)}
    except Exception as e:  # noqa: BLE001
        return {"raised": type(e).__name__}


def redirect(location):
    try:
        return {"ok": urllib.parse.urlparse(location).scheme in ("http", "https", "ftp", "")}
    except Exception as e:  # noqa: BLE001
        return {"raised": type(e).__name__}


def vault_id(text):
    try:
        return {"ok": str(uuid.UUID(text))}
    except Exception as e:  # noqa: BLE001
        return {"raised": type(e).__name__}


cases = [dict(fn="urlparse", args=[u], expect=grant(u)) for u in URLS]
cases += [dict(fn="redirect", args=[u], expect=redirect(u)) for u in REDIRECTS]
cases += [dict(fn="uuid", args=[u], expect=vault_id(u)) for u in UUIDS]
(HERE / "ops.json").write_text(json.dumps(cases, indent=1, sort_keys=True) + "\n")
print(len(cases))
