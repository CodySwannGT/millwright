"""A resumable offline checkout. Persist an inventory, never a second source copy."""

import base64
import json
import os
import stat
import time

import agents
import delivery
import delivery_inputs
import economy
import ops_health
import ticket_start
import work
from core import canonical, digest, require

PART = 2 << 20
INDEX_LIMIT = 4 << 20


def ceiling(project, requested):
    approved = project["policy"].get("worker_transfer_mib")
    require(type(approved) is int and 1 <= approved <= 96, "transfer_not_enabled")
    require(type(requested) is int and 1 <= requested <= 96, "transfer_limit")
    return min(min(approved, requested) << 20, delivery_inputs.limits(project["policy"])[0])


def preflight(entries, limit, storage):
    # Every SHA-256 is the same length. Size the exact manifest representation
    # from the approved Git pins before creating an independent worktree.
    rows = []
    size = 0
    placeholder = "0" * 64
    for _, name, mode, _, length in entries:
        size += length
        require(size <= limit, "transfer_limit")
        rows.append([name, length, placeholder, bool(mode & 0o111)])
    blocks = [placeholder] * ((size + PART - 1) // PART)
    meta = len(canonical(dict(version=1, files=rows, total=size, part=PART, blocks=blocks)))
    require(meta <= INDEX_LIMIT, "transfer_limit")
    # The checkout also has Git metadata. Measure actual usage after checkout.
    require(size + meta < storage, "storage_budget")
    return size


def permitted(c, ticket):
    require(c.role == "worker", "worker_token_required")
    agents.qualified(c, c.actor)
    project = c.need("project", ticket["project"])
    require(c.actor in project["policy"].get("workers", [])
            and ticket["role"] in c.need("worker", c.actor)["roles"]
            and ticket["profile"] == "offline" and ticket_start.workers(c, project, ticket) is None, "denied")
    require(not c.need("system", "instance")["paused"], "paused")
    require(not ops_health.pressure(c, ops_health.limits(c, {}))["alerts"], "storage_pressure")
    return project


def current(c, args):
    require(c.role == "worker", "worker_token_required")
    x = c.need("attempt", args["attempt"])
    require(x["worker"] == c.actor and x["fence"] == args["fence"]
            and x.get("manifest") and x["manifest"] == args["manifest"]
            and x["state"] == "active" and not x.get("launched"), "stale_attempt")
    t = c.need("ticket", x["ticket"])
    require(t["state"] == "implementing" and t.get("attempt") == x["id"], "stale_attempt")
    permitted(c, t)
    require(work.current(c, t["id"])["id"] == x["id"], "stale_attempt")
    agents.launch_budget(c, x, json.loads(c.read(x["context"])))
    w = c.need("workspace", x["id"])
    require(not w.get("removed") and not w.get("storage") and w["ticket"] == t["id"], "workspace_changed")
    return x, w


def source_file(paths, name, executable):
    # Only names from the controller's checked inventory. Open each component
    # without following links, including intermediate checkout directories.
    repo, *names = name.split("/")
    require(names and all(n not in ("", ".", "..", ".git") for n in names), "unsafe_file")
    flags = os.O_RDONLY | os.O_NOFOLLOW
    directory = os.open(paths[repo], flags | os.O_DIRECTORY)
    try:
        for item in names[:-1]:
            sub = os.open(item, flags | os.O_DIRECTORY, dir_fd=directory)
            os.close(directory)
            directory = sub
        fd = os.open(names[-1], flags | os.O_NONBLOCK, dir_fd=directory)
    finally:
        os.close(directory)
    info = os.fstat(fd)
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or bool(info.st_mode & 0o111) != executable):
        os.close(fd)
        require(False, "workspace_changed")
    return os.fdopen(fd, "rb")


def inventory(w, limit):
    # Scan with the same private-file, link, count and content rules as inline pulls.
    tree = agents.workspace_tree(w)
    rows, hashes = [], []
    tail = bytearray()
    total = 0
    for name, (sha, mode) in sorted(tree.items()):
        with source_file(w["paths"], name, mode) as stream:
            size = os.fstat(stream.fileno()).st_size
            total += size
            require(total <= limit, "transfer_limit")
            data = stream.read(size + 1)
        require(len(data) == size and digest(data) == sha, "workspace_changed")
        rows.append([name, size, sha, mode])
        for offset in range(0, size, PART):
            tail.extend(data[offset:offset + PART])
            if len(tail) >= PART:
                hashes.append(digest(bytes(tail[:PART])))
                del tail[:PART]
    if tail:
        hashes.append(digest(bytes(tail)))
    raw = canonical(dict(version=1, files=rows, total=total, part=PART, blocks=hashes)).encode()
    require(len(raw) <= INDEX_LIMIT, "transfer_limit")
    return raw


def checkout(c, a):
    require(c.role == "worker", "worker_token_required")
    require(set(a) == {"ticket", "expected", "mib"} and type(a["expected"]) is int, "invalid_transfer")
    ticket = c.need("ticket", a["ticket"])
    project = permitted(c, ticket)
    maximum = ceiling(project, a["mib"])
    x = work.claim(c, dict(ticket=ticket["id"], expected=a["expected"], worker=c.actor))
    require(c.need("profile", x["route"]["profile"])["provider"] == "offline", "denied")
    limit = min(maximum, x["route"]["limits"]["storage"])
    w = c.call("git.prepare", dict(ticket=ticket["id"], attempt=x["id"], chunk_limit=limit))
    if ticket.get("checkpoint"):
        agents.restore(c, ticket, w)
    raw = inventory(w, limit)
    peak = economy.check_storage(c, x["id"], w["paths"])
    require(peak + len(raw) <= x["route"]["limits"]["storage"], "storage_budget")
    manifest = c.blob(raw)
    booked = c.need("reservation", x["id"])
    c.put("reservation", x["id"], dict(booked, peak_storage=peak + len(raw)))
    work.transition(c, c.need("ticket", ticket["id"]), "implementing", "remote worker acquired")
    brief = json.loads(c.read(x["context"]))
    brief["budget"] = agents.launch_budget(c, x, brief)
    c.put("attempt", x["id"], dict(x, transfer_budget=brief["budget"], manifest=manifest))
    result = dict(attempt=x["id"], fence=x["fence"], expires=brief["budget"]["expires"],
                  context=brief, manifest=manifest, limit=limit, bases=w["bases"])
    current(c, result)
    return result


def block(paths, manifest, number):
    require(type(number) is int and 0 <= number < len(manifest["blocks"]), "invalid_range")
    start = number * PART
    end = min(manifest["total"], start + PART)
    pos, data = 0, bytearray()
    for name, length, _, mode in manifest["files"]:
        nxt = pos + length
        if nxt > start and length:
            with source_file(paths, name, mode) as stream:
                require(os.fstat(stream.fileno()).st_size == length, "workspace_changed")
                left = max(0, start - pos)
                stream.seek(left)
                data.extend(stream.read(min(end, nxt) - pos - left))
        pos = nxt
        if pos >= end:
            break
    require(len(data) == end - start and digest(bytes(data)) == manifest["blocks"][number], "workspace_changed")
    return base64.b64encode(data).decode()


def read(c, a):
    require(set(a) == {"attempt", "fence", "manifest", "index"}, "invalid_transfer")
    x, w = current(c, a)
    manifest = json.loads(c.read(x["manifest"]))
    index = a["index"]
    if index == "manifest":
        result = manifest
    elif index == "ready":
        expected = {name: [sha, mode] for name, _, sha, mode in manifest["files"]}
        require(agents.workspace_tree(w) == expected, "workspace_changed")
        result = {"verified": True}
    else:
        result = {"data": block(w["paths"], manifest, index)}
    require(x["started"] <= time.time() < x["transfer_budget"]["expires"], "stale_attempt")
    return dict(attempt=x["id"], manifest=x["manifest"], index=index, **result)
