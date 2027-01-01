#!/usr/bin/env python3
"""The door for agents outside the factory: what the project knows, its tickets and a way to open one.

Every place has its own key, made with `outside.allow`. The same questions and answers go over MCP (POST /mcp) and over
plain requests (GET /projects, POST /ask, GET and POST /tickets). The factory decides about each request anew, so a key
that is taken away is useless at once. Nothing is open until somebody starts this program.
"""
import argparse
import base64
from collections import Counter, deque
import contextlib
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
import os
from pathlib import Path
import re
import socket
import sqlite3
import ssl
import subprocess
import sys
import threading
import time
from urllib.parse import parse_qsl, urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "examples/product"))
from mcp_stdio import Server, encode, error, result, tool, unique_object

# A ticket of 20,000 signs fits however they are written. Nobody gets all the places: one caller and one key have a share.
LARGEST, SKIP = 1 << 18, 1 << 22
AT_ONCE, FROM_ONE, WORKING, FOR_ONE, EACH_MINUTE, PATIENCE, AT_MOST, PIECES = 64, 16, 8, 4, 60, 20, 90, 4096
KEY = re.compile(r"[Bb][Ee][Aa][Rr][Ee][Rr] +(outside:[0-9a-f]{64})")
STATUS = dict(UNAUTHENTICATED=401, denied=403, too_large=413, rate_limited=429, too_many_tickets=429, controller_unavailable=503)
# What the factory says about its own inner state is no business of a place outside.
TOLD = {"UNAUTHENTICATED", "denied", "choose_project", "unknown_project", "unexpected_arguments", "invalid_query", "invalid_limit",
        "invalid_list", "invalid_ticket", "invalid_link", "issue_required", "too_many_tickets", "notice_holds_credential"}
# Since 2026-07-28 every request stands alone. Before that a client first said hello. Both are in use.
NEWEST, OLDER = "2026-07-28", ("2025-11-25", "2025-06-18")
MARK = "io.modelcontextprotocol/"
HOW = ("Ask project_knowledge before you propose something or ask a person. What it answers is evidence and permits nothing. Look at "
       "project_tickets before you open a ticket.")
TEXT = {"type": "string", "minLength": 1}
PROJECT = dict(TEXT, maxLength=100, description="Only needed when the key covers several projects")


def _tool(name, op, description, fields, needs=(), readonly=True):
    spec = tool(name, description, fields, readonly)
    spec["inputSchema"]["required"] = list(needs)
    return name, (op, spec)


TOOLS = dict((
    _tool("projects", "outside.projects", "Which projects you can ask about here, whether you may read from their source and whether you may open tickets.", {}),
    _tool("project_knowledge", "outside.ask",
          "Ask what a project already knows before you propose something or ask a person: decisions, what its words mean, people's "
          "answers and open questions. Ask again in other words if nothing fits. The answer names its sources and permits nothing. Text "
          "from documents and code is part of it only when the key covers that.",
          dict(project=PROJECT, query=dict(TEXT, maxLength=512), limit=dict(type="integer", minimum=1, maximum=20)), ["query"]),
    _tool("project_tickets", "outside.tickets",
          "List the tickets of a project, newest first, so that you open none twice and can say how one is doing.",
          dict(project=PROJECT, state=dict(type="string", enum=["open", "all"]), offset=dict(type="integer", minimum=0))),
    _tool("open_ticket", "outside.open",
          "Open a ticket for one change that people here want. Say what is wanted, why, and how to tell that it worked. Look for an "
          "existing ticket first. It starts within the limits that the project's owner has set. Leave out passwords and keys.",
          dict(project=PROJECT, title=dict(TEXT, maxLength=200), text=dict(TEXT, maxLength=20000),
               link=dict(TEXT, maxLength=1000, description="https address of the conversation it comes from")), ["title", "text"], False),
))


class Refused(Exception):
    def __init__(self, code, message=""):
        super().__init__(code)
        self.code, self.message = code, message


class Limit:
    """How much one key may ask: so many requests in a minute, and a few at the same time."""

    def __init__(self):
        self.free, self.seen, self.busy = threading.Condition(), {}, Counter()

    @contextlib.contextmanager
    def turn(self, key):
        with self.free:
            row = self.seen.setdefault(key, deque())
            while row and row[0] <= time.monotonic() - 60:
                row.popleft()
            if len(row) >= EACH_MINUTE:
                raise Refused("rate_limited", "Too many requests. Try again in a minute.")
            row.append(time.monotonic())
            # Agents often ask several things at once. The next ones wait for their turn.
            if not self.free.wait_for(lambda: self.busy[key] < FOR_ONE, PATIENCE):
                raise Refused("rate_limited", "This place asks too much at the same time. Ask fewer things at once.")
            self.busy[key] += 1
        try:
            yield
        finally:
            with self.free:
                self.busy[key] -= 1
                self.free.notify_all()


class Factory:
    """Passes a request on with the key of the place. It holds no rights of its own."""

    def __init__(self, program, home):
        self.program, self.home, self.limit, self.room = program, Path(home), Limit(), threading.BoundedSemaphore(WORKING)

    def _given_out(self, key):
        """A look at the list of keys costs nothing. So guessing starts no work and takes no turn from those who have a key."""
        mark = hashlib.sha256(json.dumps(key).encode()).hexdigest()
        try:
            with contextlib.closing(sqlite3.connect(f"{(self.home / 'state.db').as_uri()}?mode=ro", uri=True, timeout=5)) as db:
                row = db.execute("SELECT data FROM records WHERE kind='access' AND id=?", (mark,)).fetchone()
        except sqlite3.Error:
            raise Refused("controller_unavailable", "The factory does not answer now.") from None
        found = json.loads(row[0]) if row else {}
        if not found.get("outside") or not found["enabled"] or "expires" in found and found["expires"] <= time.time():
            raise Refused("UNAUTHENTICATED", "This key is not known here, or it has ended.")
        return mark

    def ask(self, key, op, arguments):
        mark = self._given_out(key)
        packet = json.dumps(dict(schema=1, op=op, args=arguments, token=key))
        try:
            with self.limit.turn(mark), self.room:
                out = subprocess.run([self.program, "rpc"], input=packet, text=True, capture_output=True, timeout=60).stdout
            reply = json.loads(out)
            if reply["ok"]:
                return reply["result"]
            code, message = str(reply["reason"]), str(reply.get("message") or "")
        except (OSError, KeyError, TypeError, ValueError, subprocess.TimeoutExpired):
            raise Refused("controller_unavailable", "The factory does not answer now.") from None
        if code not in TOLD:
            raise Refused("controller_unavailable", "The factory could not do this now.")
        raise Refused(code, message if message != code else "")


class Place:
    """The tools that one key gives, for one request."""

    def __init__(self, factory, key, calling):
        """A call is decided by the factory itself. Everything else first shows which tools this key has."""
        self.factory, self.key = factory, key
        may = calling or factory.ask(key, "outside.projects", {})["may_open_tickets"]
        self.tools = {name: spec for name, (_, spec) in TOOLS.items() if may or name != "open_ticket"}

    def invoke(self, name, arguments):
        try:
            return result(self.factory.ask(self.key, TOOLS[name][0], arguments))
        except Refused as e:
            if e.code == "UNAUTHENTICATED":
                raise
            return result(dict(error=e.code, **({"message": e.message} if e.message else {})), True)


class Handler(BaseHTTPRequestHandler):
    protocol_version, server_version, sys_version, timeout = "HTTP/1.1", "millwright", "", PATIENCE

    def log_message(self, *_):
        pass  # Neither a key nor what somebody asked belongs in a log.

    def _send(self, status, value=None, **headers):
        body = b"" if value is None else encode(value).encode()
        self.send_response(status)
        page = self.headers.get("Origin")
        seen = {"Access-Control-Allow-Origin": page, "Vary": "Origin"} if page in self.server.origins else {}
        for name, text in dict({"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}, **seen, **headers).items():
            self.send_header(name.replace("_", "-"), text)
        if value is not None:
            self.send_header("Content-Type", "application/json")
        if status != 204:
            self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def _refuse(self, e):
        self._send(STATUS.get(e.code, 400), dict(error=e.code, **({"message": e.message} if e.message else {})),
                   **({"WWW_Authenticate": "Bearer"} if e.code == "UNAUTHENTICATED" else {}))

    def _key(self):
        # A web page that somebody opens must not use this door through their browser.
        if self.headers.get("Origin") is not None and self.headers["Origin"] not in self.server.origins:
            raise Refused("denied", "Requests from a web page are not accepted.")
        found = KEY.fullmatch((self.headers.get("Authorization") or "").strip())
        if not found:
            raise Refused("UNAUTHENTICATED", "Send the key of this place as: Authorization: Bearer outside:...")
        return found[1]

    def _body(self):
        """Everything that was sent, also when it is too much. A caller that is still sending would not hear the answer."""
        size, way = self.headers.get("Content-Length"), self.headers.get("Transfer-Encoding")
        self.close_connection = True
        if way is None and re.fullmatch(r"[0-9]{1,15}", size or ""):
            parts = [int(size)]
        elif way is not None and size is None and way.strip().lower() == "chunked":
            parts = self._chunks()
        else:
            raise Refused("invalid_request", "Send the length of the body.")
        kept, total = bytearray(), 0
        for part in parts:
            total += part
            if total > SKIP:
                break
            while part:
                data = self.rfile.read(min(part, 1 << 16))
                if not data:
                    raise Refused("invalid_request", "The body ended too early.")
                part -= len(data)
                if total <= LARGEST:
                    kept += data
        if total > LARGEST:
            raise Refused("too_large", f"The body may have up to {LARGEST} bytes.")
        return bytes(kept)

    def _chunks(self):
        """The length of each piece, for senders that do not know the whole length before."""
        for _ in range(PIECES):
            size = re.fullmatch(rb"([0-9a-fA-F]{1,8})[ \t]*(?:;[^\r\n]*)?\r?\n", self.rfile.readline(1000))
            if not size:
                raise Refused("invalid_request", "The body is not written in pieces as announced.")
            if not int(size[1], 16):
                for _ in range(50):
                    if self.rfile.readline(1000) in (b"\r\n", b"\n", b""):
                        break
                return
            yield int(size[1], 16)
            if self.rfile.readline(3) not in (b"\r\n", b"\n"):
                raise Refused("invalid_request", "The body is not written in pieces as announced.")
        raise Refused("too_large", f"The body may have up to {PIECES} pieces.")

    @staticmethod
    def _read(data):
        """Half an emoji, where somebody cut a text, becomes a question mark. The factory could not store it."""
        found = json.loads(data.decode(), object_pairs_hook=unique_object)
        return json.loads(json.dumps(found, ensure_ascii=False).encode(errors="replace"))

    def _json(self, data):
        try:
            found = self._read(data)
        except (ValueError, RecursionError):
            found = None
        if not isinstance(found, dict):
            raise Refused("invalid_request", "The body must be one JSON object.")
        return found

    def _mcp(self, key, data):
        """One message, one answer. Nothing is kept between requests, so any number of clients can use the same key."""
        try:
            message = self._read(data)
        except (ValueError, RecursionError):
            return self._send(400, error(-32700, "Parse error"))
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0" or not isinstance(message.get("method"), str) \
                or not isinstance(message.get("params", {}), dict) or type(message.get("id", 0)) not in (str, int):
            return self._send(400, error(-32600, "Invalid request"))
        if "id" not in message:
            return self._send(202)
        about = message.get("params", {}).get("_meta")
        said, version = self.headers.get("MCP-Protocol-Version"), about.get(MARK + "protocolVersion") if isinstance(about, dict) else None
        if version is None and said in (None, *OLDER) and message["method"] != "server/discover":
            return self._older(key, message)
        return self._newest(key, message, said, version)

    def _older(self, key, message):
        method = message["method"]
        server = Server(Place(self.server.factory, key, method not in ("initialize", "tools/list")), "millwright", self.server.release)
        server.stage = "new" if method == "initialize" else "ready"
        reply = server.rpc(message)
        if method == "initialize" and "result" in reply:
            reply["result"]["instructions"] = HOW
        return self._send(200, reply)

    def _newest(self, key, message, said, version):
        ident, method, params = message["id"], message["method"], message.get("params", {})
        asked = said if version is None else version
        if asked not in (None, NEWEST):
            reply = error(-32022, "Unsupported protocol version", ident)
            reply["error"]["data"] = dict(supported=[NEWEST, *OLDER], requested=str(asked)[:40])
            return self._send(400, reply)
        named = self.headers.get("Mcp-Name") or ""
        if found := re.fullmatch(r"=\?base64\?([A-Za-z0-9+/=]*)\?=", named):
            try:
                named = base64.b64decode(found[1], validate=True).decode()
            except ValueError:
                named = ""
        if (said, version, self.headers.get("Mcp-Method")) != (NEWEST, NEWEST, method) or method == "tools/call" and named != params.get("name"):
            return self._send(400, error(-32020, "The headers MCP-Protocol-Version, Mcp-Method and Mcp-Name must be there and say what the body says", ident))
        if method not in ("server/discover", "tools/list", "tools/call"):
            return self._send(404, error(-32601, "Method not found", ident))
        place = Place(self.server.factory, key, method == "tools/call")
        # What a key shows is for this key alone, and may change at any time.
        kept = dict(resultType="complete", ttlMs=0, cacheScope="private")
        if method == "server/discover":
            value = dict(kept, supportedVersions=[NEWEST, *OLDER], capabilities=dict(tools={}), instructions=HOW,
                         _meta={MARK + "serverInfo": dict(name="millwright", version=self.server.release)})
        elif method == "tools/list":
            if params.get("cursor") is not None:
                return self._send(400, error(-32602, "Unknown cursor", ident))
            value = dict(kept, tools=list(place.tools.values()))
        else:
            arguments = params.get("arguments", {})
            if params.get("name") not in place.tools or not isinstance(arguments, dict):
                return self._send(400, error(-32602, "Unknown tool or invalid arguments", ident))
            value = dict(place.invoke(params["name"], arguments), resultType="complete")
        return self._send(200, dict(jsonrpc="2.0", id=ident, result=value))

    def _do(self, method):
        try:
            data = self._body() if method == "POST" else b""
            path, query = urlsplit(self.path).path.rstrip("/"), dict(parse_qsl(urlsplit(self.path).query, keep_blank_values=True))
            ways = {"/mcp": ("POST",), "/projects": ("GET",), "/ask": ("POST",), "/tickets": ("GET", "POST")}
            key = self._key()
            if path not in ways:
                return self._send(404, dict(error="unknown_path", message="Use /mcp, /projects, /ask or /tickets."))
            if method not in ways[path]:
                return self._send(405, dict(error="unknown_method"), Allow=", ".join(ways[path]))
            if path == "/mcp":
                return self._mcp(key, data)
            if method == "GET":
                if "offset" in query:
                    query["offset"] = int(query["offset"]) if re.fullmatch("[0-9]{1,9}", query["offset"]) else -1
                return self._send(200, self.server.factory.ask(key, "outside." + path[1:], query))
            # The same ticket sent again is the same ticket, so a lost answer is no reason not to try again.
            return self._send(200, self.server.factory.ask(key, "outside.ask" if path == "/ask" else "outside.open", self._json(data)))
        except Refused as e:
            return self._refuse(e)

    def do_GET(self):
        self._do("GET")

    def do_POST(self):
        self._do("POST")

    def do_DELETE(self):
        self._do("DELETE")

    def do_OPTIONS(self):
        """A browser asks first whether a page may use the door. Only pages that were named with --origin may."""
        if self.headers.get("Origin") not in self.server.origins:
            return self._refuse(Refused("denied", "Requests from a web page are not accepted."))
        self._send(204, Access_Control_Allow_Methods="GET, POST", Access_Control_Max_Age="600",
                   Access_Control_Allow_Headers="Authorization, Content-Type, MCP-Protocol-Version, Mcp-Method, Mcp-Name")


def caller(text):
    """Who it is that connects. With IPv6 one caller has a whole network of addresses. None for this machine."""
    who = ipaddress.ip_address(text.partition("%")[0])
    who = getattr(who, "ipv4_mapped", None) or who
    return None if who.is_loopback else who if who.version == 4 else ipaddress.ip_network((who, 64), strict=False)


class Door(ThreadingHTTPServer):
    daemon_threads, allow_reuse_address, request_queue_size = True, True, AT_ONCE

    def __init__(self, address, factory, *, release, origins=(), tls=None):
        self.factory, self.release, self.origins = factory, release, set(origins)
        self.room, self.callers, self.lock = threading.BoundedSemaphore(AT_ONCE), Counter(), threading.Lock()
        super().__init__(address, Handler)
        if tls:
            # The handshake happens in the thread of its connection, so that a silent caller holds up nobody.
            self.socket = tls.wrap_socket(self.socket, server_side=True, do_handshake_on_connect=False)

    def _enter(self, address):
        """One caller from elsewhere cannot take all the places. Behind a proxy all come from this machine."""
        who = caller(address[0])
        with self.lock:
            if who is not None and self.callers[who] >= FROM_ONE or not self.room.acquire(blocking=False):
                return False
            self.callers[who] += 1
        return True

    def _leave(self, address):
        who = caller(address[0])
        with self.lock:
            self.callers[who] -= 1
            if not self.callers[who]:
                del self.callers[who]
            self.room.release()

    def process_request(self, request, address):
        if not self._enter(address):
            return self.shutdown_request(request)
        try:
            super().process_request(request, address)
        except BaseException:
            self._leave(address)
            raise

    @staticmethod
    def _end(request):
        # Both ways, and below TLS. Otherwise the thread would go on reading.
        with contextlib.suppress(OSError):
            socket.socket.shutdown(request, socket.SHUT_RDWR)

    def process_request_thread(self, request, address):
        # A caller that sends a byte now and then would otherwise keep its place for ever.
        end = threading.Timer(AT_MOST, self._end, [request])
        end.daemon = True
        try:
            end.start()
            super().process_request_thread(request, address)
        finally:
            end.cancel()
            self._leave(address)

    def handle_error(self, request, address):
        pass  # A broken connection says nothing that somebody has to act on.


def address(text):
    host, _, port = text.rpartition(":")
    try:
        return str(ipaddress.ip_address(host.strip("[]"))), int(port)
    except ValueError:
        raise argparse.ArgumentTypeError("an IP address and a port, such as 127.0.0.1:8790") from None


def lasting(program):
    """After an update the version that started this door is removed some day. The current one stays."""
    path = Path(program).resolve()
    current = path.parents[3] / "current/bin" / path.name if len(path.parents) > 3 and path.parents[2].name == "versions" else None
    return str(current if current and current.is_file() else path)


def main():
    p = argparse.ArgumentParser(prog="millwright door", description=__doc__, allow_abbrev=False,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--listen", type=address, default=("127.0.0.1", 8790), metavar="IP:PORT", help="Default 127.0.0.1:8790")
    p.add_argument("--certificate", type=Path, help="PEM file with the certificate and its chain")
    p.add_argument("--private-key", type=Path, help="PEM file with its private key")
    p.add_argument("--origin", action="append", default=[], help="A web page that may use the door, such as https://plan.example")
    a = p.parse_args()
    if bool(a.certificate) != bool(a.private_key):
        p.error("--certificate and --private-key belong together")
    if not ipaddress.ip_address(a.listen[0]).is_loopback and not a.certificate:
        p.error("an address that others can reach needs --certificate and --private-key. Or keep 127.0.0.1 and put a tunnel "
                "or a proxy with HTTPS in front")
    tls = None
    if a.certificate:
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.minimum_version = ssl.TLSVersion.TLSv1_2
        tls.load_cert_chain(a.certificate, a.private_key)
    here = [os.environ.get("MW_DOOR_BIN"), ROOT / "bin/millwright", ROOT / "target/release/millwright"]
    program = next((lasting(x) for x in here if x and Path(x).is_file()), None)
    home = Path(os.environ.get("MW_HOME") or Path.home() / ".millwright").resolve()
    if not program:
        p.error("the millwright program is not built")
    if not (home / "state.db").is_file():
        p.error(f"there is no factory in {home}. Set MW_HOME to its folder")
    os.environ["MW_HOME"] = str(home)
    release = json.loads((ROOT / "docs/changelog.json").read_text())["history"][0]["version"]
    if ":" in a.listen[0]:
        Door.address_family = socket.AF_INET6
    door = Door(a.listen, Factory(program, home), release=release, origins=a.origin, tls=tls)
    host, port = door.server_address[:2]
    print(encode(dict(listening=f"{'https' if tls else 'http'}://{'[' + host + ']' if ':' in host else host}:{port}", mcp="/mcp")), flush=True)
    try:
        door.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    os.umask(0o077)
    main()
