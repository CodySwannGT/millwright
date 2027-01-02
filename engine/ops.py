"""Private control-plane operations. No inherited project commands run here."""

# millwright-restore-6
import contextlib
import gzip
import hashlib
import http.client
import json
import os
import platform
import re
import secrets
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

from core import Error, canonical, digest, now, require, uid
from operations import OPS
import ops_writer
from ops_writer import fence, private, write


def identifier(s):
    require(re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._:-]{0,99}", s), "INVALID_ID")
    return s


def authenticate(c, token):
    if token.startswith("invite:"):
        _, code, fresh = token.split(":")
        require(re.fullmatch("[a-f0-9]{64}", fresh), "INVALID_TOKEN")
        i = c.need("invitation", digest(code))
        require(not i["used"] and i["expires"] > now(), "EXPIRED_INVITATION")
        c.joinhash = (i["id"], digest(fresh))
        return i["worker"], "enroll"
    w = c.get("binding", digest(token))
    require(w and w["expires"] > now(), "UNAUTHENTICATED")
    worker = c.need("worker", w["worker"])
    require(worker["enabled"] and worker["generation"] == w["generation"], "WORKER_REVOKED")
    return w["worker"], "worker"


def enroll(c, op, a):
    if op == "invite":
        wid = identifier(a["id"])
        require(wid not in ("local", "owner"), "RESERVED_ID")
        code = secrets.token_hex(32)
        ttl = a.get("ttl", 600)
        slots = a.get("slots", 1)
        require(0 < ttl <= 3600 and 1 <= slots <= 128, "OUT_OF_RANGE")
        old = c.get("worker", wid, {})
        require(not old.get("enabled"), "WORKER_EXISTS")
        i = c.put(
            "invitation",
            digest(code),
            dict(
                worker=wid,
                expires=now() + ttl,
                used=False,
                roles=a.get("roles", ["ci"]),
                slots=slots,
                prior=old.get("generation", 0),
            ),
        )
        write(Path(a["output"]), code + "\n", True)
        return i
    if op == "join":
        if c.role == "enroll":
            code, binding = c.joinhash
        else:
            require(c.role == "owner", "DENIED")
            code = digest(private(Path(a["file"])))
            fresh = secrets.token_hex(32)
            binding = digest(fresh)
        i = c.need("invitation", code)
        require(not i["used"] and i["expires"] > now(), "EXPIRED_INVITATION")
        wid = i["worker"]
        old = c.get("worker", wid, {})
        require(not old.get("enabled") and old.get("generation", 0) == i["prior"], "STALE_INVITATION")
        require(not c.get("binding", binding), "REUSED_CREDENTIAL")
        if c.role != "enroll":
            write(Path(a["output"]), fresh + "\n", True)
        c.put("invitation", code, dict(i, used=True))
        c.put("binding", binding, dict(worker=wid, generation=i["prior"] + 1, expires=now() + 30 * 86400))
        return c.put(
            "worker",
            wid,
            dict(
                enabled=True, qualified=False, roles=i["roles"], generation=i["prior"] + 1, slots=i["slots"]
            ),
        )
    w = c.need("worker", a["id"])
    return c.put("worker", w["id"], dict(w, qualified=False, enabled=False, generation=w["generation"] + 1))


def secret(c, ref, action, project, ticket=None, *, broker_get=False):
    g = c.get("grant", ref, {})
    ok = (
        g.get("expires", 0) > now()
        and g.get("enabled")
        and g["project"] == project
        and g["action"] == action
        and c.actor in g["actors"]
        and g.get("ticket") == ticket
        and (not broker_get or (g.get("url") and action == "read"))
    )
    c.event(
        "credential.audit",
        ref,
        dict(
            actor=c.actor,
            project=project,
            action=action,
            ticket=ticket,
            permitted=bool(ok),
            mode="broker",
            expires=g.get("expires"),
        ),
    )
    require(ok, "CREDENTIAL_SCOPE")
    value = private(c.home / "keys" / g["file"])
    if g.get("bitwarden"):
        import bitwarden
        value = bitwarden.fetch(value, g["bitwarden"], g.get("vault_url"))
    require(value and "\n" not in value and "\r" not in value, "MALFORMED_CREDENTIAL")
    return value


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise Error("REDIRECT_DENIED")


def observe_read(c, grant, outcome, status=None):
    """Only after secret's scope check, under the same controller transaction."""
    if c.role != "owner" or c.actor != "owner" or grant.get("ticket") is not None:
        return
    project = c.get("project", grant["project"])
    if project:
        c.put("broker_read", digest([project["id"], grant["id"]]),
              dict(project=project["id"], project_revision=project["rev"], grant_revision=grant["rev"],
                   outcome=outcome, status=status))


def credential(c, op, a):
    ref = a["ref"]
    require(re.fullmatch(r"(secret://)?[a-zA-Z0-9_./:-]{1,200}", ref), "INVALID_REF")
    root = c.home / "keys"
    root.mkdir(mode=0o700, exist_ok=True)
    old = c.get("grant", ref)
    if op == "credential.use":
        action, project = a["action"], a["project"]
        try:
            token = secret(c, ref, action, project, a.get("ticket"), broker_get=True)
        except (Error, OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError) as exc:
            # Denied callers cannot supersede another principal's valid receipt.
            if not isinstance(exc, Error) or exc.code != "CREDENTIAL_SCOPE":
                observe_read(c, old, "vault" if old.get("bitwarden") else "failed")
            c.commit()
            if isinstance(exc, Error):
                raise
            raise Error("BROKER_UNAVAILABLE") from None
        try:
            request = urllib.request.Request(old["url"], headers={"Authorization": "Bearer " + token})
            with urllib.request.build_opener(NoRedirect, urllib.request.ProxyHandler({})).open(
                request, timeout=10
            ) as r:
                response = {"status": r.status, "digest": digest(r.read(1048576))}
        except (OSError, http.client.HTTPException, Error) as exc:
            code = exc.code if isinstance(exc, Error) else "BROKER_UNAVAILABLE"
            status = None
            if isinstance(exc, urllib.error.HTTPError):
                status = exc.code
                exc.close()
            observe_read(c, old, "redirect" if code == "REDIRECT_DENIED" else "failed", status)
            c.event("credential.failure", ref, dict(reason=code, ticket=a.get("ticket")))
            c.commit()
            raise Error(code) from None
        except (ValueError, TypeError):
            observe_read(c, old, "failed")
            c.commit()
            raise Error("BROKER_UNAVAILABLE") from None
        status = response["status"]
        observe_read(c, old, "success" if 200 <= status < 300 else "failed", status)
        return response
    require(c.role == "owner", "DENIED")
    if op == "credential.grant":
        value = private(Path(a["file"]))
        require(value and "\n" not in value and "\r" not in value and type(a["expires"]) is int
                and a["expires"] > now() and isinstance(a["actors"], list) and a["actors"]
                and all(isinstance(actor, str) and actor for actor in a["actors"]), "INVALID_GRANT")
        url = a.get("url")
        if url:
            p = urllib.parse.urlparse(url)
            require(
                not p.username
                and not p.password
                and not p.query
                and (p.scheme == "https" or p.scheme == "http" and p.hostname == "127.0.0.1"),
                "INSECURE_ENDPOINT",
            )
        bws = a.get("bitwarden")
        if bws:
            require(str(uuid.UUID(bws)) == bws, "INVALID_VAULT_ID")
        vault_url = a.get("vault_url")
        if vault_url:
            endpoint = urllib.parse.urlparse(vault_url)
            require(
                endpoint.scheme == "https"
                and endpoint.hostname
                and not endpoint.query
                and not endpoint.username
                and not endpoint.password,
                "INSECURE_ENDPOINT",
            )
        file = uid()
        write(root / file, value, True)
        result = c.put(
            "grant",
            ref,
            dict(
                enabled=True,
                file=file,
                url=url,
                bitwarden=bws,
                vault_url=vault_url,
                expires=a["expires"],
                actors=a["actors"],
                project=a["project"],
                action=a["action"],
                ticket=a.get("ticket"),
            ),
        )
    else:
        require(old, "UNKNOWN_GRANT")
        result = c.put("grant", ref, dict(old, enabled=False))
    c.commit()
    if old:
        (root / old["file"]).unlink(missing_ok=True)
    return result


def probe(command):
    try:
        p = subprocess.run(command, capture_output=True, timeout=6)
        if p.returncode == 0:
            return p.stdout.decode().strip()
    except (OSError, subprocess.TimeoutExpired):
        pass


def preflight(c, a):
    system = platform.system()
    arch = platform.machine()
    host = platform.node()
    if system == "Darwin":
        boot = probe(["sysctl", "-n", "kern.bootsessionuuid"])
        encrypted = probe(["fdesetup", "status"]) == "FileVault is On."
        ram = int(probe(["sysctl", "-n", "hw.memsize"]) or 0)
    else:
        boot = probe(["cat", "/proc/sys/kernel/random/boot_id"])
        src = probe(["findmnt", "-no", "SOURCE", "-T", str(c.home)])
        encrypted = bool(src and "crypt" in (probe(["lsblk", "-sno", "TYPE", src]) or "").split())
        if not encrypted and system == "Linux":
            import ebs
            encrypted = ebs.encrypted(c.home)
        ram = os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE")
    # Check existing sign-in proof without triggering an interactive client or provider call.
    profiles = {p["id"]: p for p in c.all("profile") if p.get("provider") in ("codex", "claude")}
    requested = set(a.get("profiles", [])) | {k for k, p in profiles.items() if p.get("enabled")}
    login = {}
    for key in sorted(requested):
        p = profiles.get(key, {})
        evidence = c.get("login", key, {})
        login[key] = bool(p.get("enabled") and p.get("authorized") and p.get("expires",0) > now()
                          and evidence.get("revision") == p["rev"] and evidence.get("available")
                          and 0 <= now() - evidence["checked"] < 3600)
    restart = (["launchctl", "print-disabled", "gui/" + str(os.getuid())] if system == "Darwin"
               else ["systemctl", "--user", "show", "--property=Version"])
    checks = dict(
        identity=host == a.get("hostname", host),
        non_root=os.getuid() != 0,
        platform=(system, arch) in [("Linux", "x86_64"), ("Darwin", "arm64")],
        encryption=encrypted,
        memory=ram >= a.get("ram", 2**31),
        disk=shutil.disk_usage(c.home).free >= a.get("disk", 2**30),
        tools={name: shutil.which(name) for name in ["git", "openssl", "age", "node", "python3", "docker"]},
        container=bool(probe(["docker", "info", "--format", "{{.ServerVersion}}"])),
        restart=probe(restart) is not None,
        native_session=all(login.values()),
    )
    return dict(
        hostname=host,
        system=system,
        arch=arch,
        memory=ram,
        checks=checks,
        native_logins=login,
        boot_session=digest([c.instance, boot]) if boot else None,
        ready=all(checks.values()) and all(checks["tools"].values()),
        required="commission worker, verify restart and qualify each native login separately",
    )


def archive(c, a):
    h = a["hash"]
    require(re.fullmatch("[0-9a-f]{64}", h), "INVALID_HASH")
    root = c.home / "archive"
    root.mkdir(exist_ok=True)
    src, dest = c.home / "artifacts" / h, root / h
    if a.get("restore"):
        data = dest.read_bytes()
        require(digest(data) == h, "ARCHIVE_CORRUPT")
        write(src, data)
        return {"restored": h}
    write(dest, c.read(h))
    require(digest(dest.read_bytes()) == h, "ARCHIVE_CORRUPT")
    # Reacquire writer and re-read references before removing hot bytes.
    c.commit()
    refs = []
    for table in ("events", "records", "requests"):
        col = "response" if table == "requests" else "data"
        if c.db.execute(f"select 1 from {table} where instr({col},?) limit 1", (h,)).fetchone():
            refs.append(table)
    if a.get("apply") and not refs:
        src.unlink()
    return dict(hash=h, protected_by=refs, hot=src.exists())


BACKUP_DIRS = (
    "artifacts",
    "archive",
    "intelligence",
    "repos",
    "release.pub",
    "migrations",
    "checkpoints",
    "workspaces",
)


def capture_workspaces(c, staging, workspaces, copies, material=None):
    """Copy permitted drafts, preserving the Git index under repos and validating each link."""
    import agents
    import delivery

    hashes, seen = {}, {}
    for w in workspaces:
        if w.get("removed"):
            continue
        saved = None
        if w.get("storage"):
            import workspace_storage
            files, saved = workspace_storage.archive(c, w)
        else:
            delivery.validate(w)
            files = agents.workspace_tree(w)
        for repo, path in w["paths"].items():
            src = Path(path)
            require(src.resolve() == c.home / "workspaces" / w["id"] / repo, "UNSAFE_WORKSPACE")
            ignored = delivery.git(
                src, "ls-files", "-z", "--others", "--ignored", "--exclude-standard", binary=True
            )
            require(not ignored, "PRIVATE_FILES_REQUIRE_SEPARATE_CUSTODY")
            copy = staging / "workspaces" / w["id"] / repo
            gitfile = (src / ".git").read_bytes()
            if material:
                material.charge(copy / ".git", len(gitfile))
            copy.mkdir(parents=True, exist_ok=True)
            (copy / ".git").write_bytes(gitfile)
        for name, (expected, executable) in files.items():
            repo, rel = name.split("/", 1)
            src = Path(w["paths"][repo]) / rel
            dest = staging / "workspaces" / w["id"] / repo / rel
            # Multiple attempts often contain the same checkout. Preserve distinct files on restore.
            if copies is not None:
                content = (expected, executable)
                relpath = str(dest.relative_to(staging))
                if content in seen:
                    copies[relpath] = seen[content]
                    continue
                seen[content] = relpath
            data = saved[name][1] if saved is not None else src.read_bytes()
            require(digest(data) == expected, "WORKSPACE_DRIFT")
            if material:
                material.charge(dest, len(data))
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)
            dest.chmod(0o700 if executable else 0o600)
        if saved is None:
            require(agents.workspace_tree(w) == files, "WORKSPACE_DRIFT")
        else:
            workspace_storage.inspect(c, w, files, saved)
        hashes[w["id"]] = digest(files)
    return hashes


def relocate_workspaces(c, meta):
    import agents
    import delivery

    old = Path(meta["home"])
    for w in c.all("workspace"):
        if w.get("removed"):
            continue
        checksums = {}
        for repo, path in w["paths"].items():
            root = Path(path)
            gitfile = root / ".git"
            require(
                root.resolve() == c.home / "workspaces" / w["id"] / repo
                and digest(gitfile.read_bytes()) == w["metadata"][repo],
                "WORKSPACE_DRIFT",
            )
            old_dir = Path(gitfile.read_text().strip().removeprefix("gitdir: "))
            new_dir = c.home / old_dir.relative_to(old)
            require(
                new_dir.resolve().is_relative_to(c.home / "repos") and new_dir.parent.name == "worktrees",
                "UNSAFE_WORKSPACE",
            )
            link = new_dir / "gitdir"
            require(link.read_text().strip() == str(old / gitfile.relative_to(c.home)), "UNSAFE_WORKSPACE")
            write(gitfile, "gitdir: " + str(new_dir) + "\n")
            write(link, str(gitfile) + "\n")
            checksums[repo] = digest(gitfile.read_bytes())
        w = dict(w, metadata=checksums)
        if w.get("storage"):
            import workspace_storage
            w = workspace_storage.relocated(c, w, meta["workspaces"][w["id"]])
        w = c.put("workspace", w["id"], w)
        if not w.get("storage"):
            delivery.validate(w)
        require(digest(agents.workspace_tree(w)) == meta["workspaces"][w["id"]], "WORKSPACE_DRIFT")


def seal_snapshot(snapshot, destinations):
    """Compress once. Each encryptor sees the same bytes and only its own recipient."""
    with contextlib.ExitStack() as files:
        outputs = [files.enter_context(tempfile.NamedTemporaryFile(dir=path.parent)) for path, _ in destinations]
        with contextlib.ExitStack() as processes:
            encryptors = [
                processes.enter_context(subprocess.Popen(["age", "-r", recipient],
                                                         stdin=subprocess.PIPE, stdout=out))
                for (_, recipient), out in zip(destinations, outputs)
            ]

            class Stream:
                def write(self, data):
                    for process in encryptors:
                        require(process.stdin.write(data) == len(data), "INCOMPLETE_SNAPSHOT")
                    return len(data)

            with gzip.GzipFile(fileobj=Stream(), mode="wb", compresslevel=1) as stream:
                snapshot.drain(stream)
            for process in encryptors:
                process.stdin.close()
            require(all(process.wait() == 0 for process in encryptors), "ENCRYPTION_FAILED")
        receipts = []
        for (path, recipient), out in zip(destinations, outputs):
            os.fsync(out.fileno())
            size = os.fstat(out.fileno()).st_size
            out.seek(0)
            require(out.read(22) == b"age-encryption.org/v1\n", "ENCRYPTION_FAILED")
            out.seek(0)
            checksum = hashlib.file_digest(out, "sha256").hexdigest()
            receipts.append(dict(output=str(path), bytes=size, sha256=checksum, recipient=recipient))
        # Publish the retained file last. Never replace an existing archive.
        for receipt, out in reversed(list(zip(receipts, outputs))):
            os.link(out.name, receipt["output"])
        if len(receipts) == 2:
            receipts[0]["rehearsal"] = {k: receipts[1][k] for k in ("bytes", "sha256")}
        return receipts[0]


def backup_destinations(c, a, retire):
    dest = Path(a["output"]).resolve()
    require(not dest.is_relative_to(c.home), "USE_OFFSITE_STORAGE")
    require(not dest.exists(), "EXPORT_OCCUPIED")
    if retire:
        require(not Path(str(dest) + ".retirement.json").exists() and not Path(str(dest) + ".removed.json").exists(),
                "EXPORT_OCCUPIED")
    require(re.fullmatch(r"age1[a-z0-9]+", a["recipient"]), "INVALID_RECIPIENT")
    destinations = [(dest, a["recipient"])]
    if "rehearsal" in a:
        extra = a["rehearsal"]
        require(not retire and c.role == "owner" and isinstance(extra, dict)
                and set(extra) == {"recipient", "output"} and isinstance(extra["output"], str)
                and isinstance(extra["recipient"], str) and re.fullmatch(r"age1[a-z0-9]+", extra["recipient"])
                and extra["recipient"] != a["recipient"], "INVALID_REHEARSAL")
        sibling = Path(extra["output"]).resolve()
        require(not sibling.is_relative_to(c.home), "USE_OFFSITE_STORAGE")
        require(sibling != dest and not sibling.exists(), "EXPORT_OCCUPIED")
        destinations.append((sibling, extra["recipient"]))
    return destinations


def backup_receipt(c, a):
    """Resolve an owner export from the ledger without opening files or dispatching another backup."""
    from core import safe

    require(set(a) == {"op", "request", "args"} and a["op"] in ("backup", "backup.staged")
            and isinstance(a["args"], dict), "INVALID_BACKUP_QUERY")
    original = safe(a["request"])
    error = "UNCONFIRMED_BACKUP"
    row = c.db.execute("select fingerprint,response from requests where id=?",
                       (f"{c.role}/{c.actor}/{original}",)).fetchone()
    require(row and row["response"] and row["fingerprint"] == digest([a["op"], a["args"], c.instance, c.role]), error)
    try:
        reply = json.loads(row["response"])
    except ValueError:
        raise Error(error) from None
    require(isinstance(reply, dict) and reply.get("ok") is True and reply.get("request") == original
            and reply.get("instance") == c.instance and reply.get("target") == a["op"], error)
    record = reply.get("result")
    require(isinstance(record, dict) and isinstance(record.get("id"), str)
            and canonical(c.get("backup", record["id"])) == canonical(record), error)
    events = c.db.execute("select kind,id,actor,at,data,prev,hash from events where kind='backup' and id=? limit 2",
                          (record["id"],)).fetchall()
    expected = dict(schema=1, request=original, instance=c.instance, body=record)
    require(len(events) == 1 and events[0]["actor"] == c.actor and events[0]["data"] == canonical(expected)
            and events[0]["hash"] == digest(events[0][:-1]), error)
    return record


def backup(c, a, retire=False, staged=False):
    import backup_storage
    import backup_snapshot
    import ops_retirement
    if "expansion" in a:
        require(staged and "rehearsal" in a and isinstance(a["expansion"], dict)
                and set(a["expansion"]) == {"limit"} and type(a["expansion"]["limit"]) is int
                and 0 < a["expansion"]["limit"] < 2**63, "INVALID_EXPANSION")
    require(staged or "material" not in a, "INVALID_MATERIAL")
    require(staged == ("scratch" in a) and not (staged and retire), "INVALID_SCRATCH")
    policy = None
    exported = {}
    if retire:
        require(c.instance == a["instance"], "INSTANCE_MISMATCH")
        require(not any(r.get("state") == "active" for r in c.all("attempt")), "DRAIN_FIRST")
        policy = ops_retirement.plan(c, a)
        ops_writer.exclusive(c._writer_lock)
    if staged:
        backup_storage.check_plan(c.home, a["scratch"])
    else:
        destinations = backup_destinations(c, a, retire)
    auth = json.loads(private(c.home / "writer.json"))
    with contextlib.ExitStack() as files, contextlib.ExitStack() as staging:
        p = Path(staging.enter_context(tempfile.TemporaryDirectory(dir=c.home)))
        material = backup_storage.Material(p, a["material"]) if "material" in a else None
        with (
            contextlib.closing(sqlite3.connect(c.home / "state.db")) as src,
            contextlib.closing(sqlite3.connect(p / "state.db")) as dst,
        ):
            if material:
                pages = src.execute("pragma page_count").fetchone()[0]
                size = pages * src.execute("pragma page_size").fetchone()[0]
                material.charge(p / "state.db", size)
            src.backup(dst)
            if material:
                require((p / "state.db").stat().st_size == size, "MATERIAL_CHANGED")
            reader = dst.execute("pragma user_version").fetchone()[0]
            fenced = reader >= 2
            workspaces = c.all("workspace")
            if not retire:
                # The shared writer fence still excludes restore and retirement. Keep scheduler
                # ticks and health probes live during secret scanning, draft copy and archiving.
                generations = backup_snapshot.inventory(c.home, BACKUP_DIRS)
                c.unlock()
            require(dst.execute("pragma integrity_check").fetchone()[0] == "ok", "DB_INTEGRITY")
            if not retire:
                # The live log can advance after unlock. Use the frozen copy.
                count = dst.execute("select count(*) from events").fetchone()[0]
                head = dst.execute("select hash from events order by seq desc limit 1").fetchone()
                require(count and head, "audit_corrupt")
                boundary = dict(count=count, head=head[0])
        if staged:
            # Even opening a second filesystem can block. Keep every access after unlock.
            destinations = backup_destinations(c, a, retire)
            snapshot = files.enter_context(backup_storage.stage(c.home, a["scratch"]))
            snapshot.reserve()
        else:
            snapshot = files.enter_context(backup_snapshot.FrozenTar(c.home))
        copies = {}
        hashes = capture_workspaces(c, p, workspaces, None if retire else copies, material)
        manifest = canonical(dict(
            # Older readers ignore the SQLite version during restore. Fail before importing their records.
            schema=reader + 1 if fenced else 2 if copies else 1,
            instance=c.instance,
            workspaces=hashes,
            **({"copies": copies} if copies or fenced else {}),
            home=str(c.home),
            authority=auth["path"],
            retirement=policy,
            fence=digest(auth["token"]),
        )).encode()
        if material:
            material.charge(p / "restore.json", len(manifest))
        (p / "restore.json").write_bytes(manifest)
        if material:
            material.check()
        with tarfile.open(fileobj=snapshot, mode="w") as tf:
            for n in ("restore.json", "state.db"):
                tf.add(p / n, n)
            for n in BACKUP_DIRS:
                origin = p if n == "workspaces" else c.home
                base = origin / n
                if not base.exists():
                    continue
                for f in [base, *base.rglob("*")]:
                    if f.is_file() and not f.is_symlink():
                        rel = f.relative_to(origin)
                        require(
                            not re.search(r"(^|/)(\.env(?:\..*)?|\.netrc|\.npmrc|id_rsa|.*\.pem)$", str(rel)),
                            "PRIVATE_FILES_REQUIRE_SEPARATE_CUSTODY",
                        )
                        if retire:
                            exported[str(rel)] = ops_retirement.sha(f)
                        tf.add(f, str(rel), recursive=False)
        if "expansion" in a:
            block = os.fstatvfs(snapshot.stream.fileno()).f_frsize
            expanded = backup_storage.expansion(tf.members, copies, block, a["expansion"]["limit"])
        # The database and the files must describe a single point in time. Never publish
        # an export spanning a change. Writes after this check belong to the next export.
        if not retire:
            require(generations == backup_snapshot.inventory(c.home, BACKUP_DIRS), "SNAPSHOT_CHANGED")
        if material:
            material.check()
        staging.close()
        receipt = seal_snapshot(snapshot, destinations)
        if not retire:
            receipt["snapshot_audit"] = boundary
        if material:
            receipt["material"] = dict(plan=digest(a["material"]), bytes=material.used)
        if "expansion" in a:
            receipt["expansion"] = dict(plan=digest(a["expansion"]), bytes=expanded)
        if staged:
            receipt["scratch"] = dict(plan=digest(a["scratch"]), bytes=snapshot.tell())
    c.lock()
    rec = c.put("backup", uid(), receipt)
    if retire:
        invalidate(c)
        c.put("retirement", policy["id"], dict(policy, archive=rec["sha256"]))
        c.call("audit.verify", {})
        grants = c.all("grant")
        with Path(auth["path"]).open("r+b") as owner:
            prior = digest(auth["token"])
            require(os.path.samestat(os.fstat(c._writer_lock.fileno()), os.fstat(owner.fileno()))
                    and ops_writer.current(owner) == prior.encode(), "WRITER_FENCED")
            with ops_writer.transfer(owner, prior.encode(), "retired:" + prior, rec["sha256"],
                                     commit_retirement=c.unlock):
                directory = c.home / "keys"
                require(directory.resolve() == directory, "UNSAFE_CREDENTIAL")
                for g in grants:
                    require(re.fullmatch("[a-f0-9]{32}", g["file"]), "UNSAFE_CREDENTIAL")
                    (directory / g["file"]).unlink(missing_ok=True)
                return ops_retirement.seal(c, rec, auth, policy, exported)
    return rec


def pending_publications(c):
    """Keep the original effect namespace alongside publication-specific receipts."""
    return [dict(kind=kind, id=r["id"]) for kind, state in
            (("git_effect", "pending"), ("github_effect", "uncertain"))
            for r in c.all(kind) if r.get("state") == state]


def invalidate(c):
    old = c.need("system", "instance")
    c.put("system", "instance", dict(old, paused=True, autonomous=False))
    for kind in ("binding", "invitation", "access"):
        for r in c.all(kind):
            c.delete(kind, r["id"])
    for g in c.all("grant"):
        c.put("grant", g["id"], dict(g, enabled=False))
    for route in c.all("route"):
        c.put("route", route["id"], dict(route, enabled=False))
    # Restored gateway paths and Git URLs identify past targets. Reconnect
    # explicitly before asking the replacement to use them.
    for app in c.all("github_app"):
        if app["enabled"]:
            c.put("github_app", app["id"], dict(app, enabled=False))
    for remote in c.all("git_remote"):
        if remote.get("enabled", True) or remote["actions"]:
            c.put("git_remote", remote["id"], dict(remote, enabled=False, actions=[]))
    for login in c.all("login"):
        c.delete("login", login["id"])
    for profile in c.all("profile"):
        if profile.get("provider") != "offline":
            c.put("profile", profile["id"], dict(profile, enabled=False, authorized=False))
    for w in c.all("worker"):
        c.put(
            "worker",
            w["id"],
            dict(w, generation=w["generation"] + 1, qualified=False, enabled=w["id"] == "local"),
        )
    for r in c.all("attempt"):
        if r.get("state") == "active":
            import agents
            import work

            t = c.need("ticket", r["ticket"])
            cp = t.get("checkpoint")
            w = c.get("workspace", r["id"])
            if w and not w.get("removed"):
                cp = agents.snapshot(c, t, r)
            work.finish(c, r, "suspended", "restore requires reconciliation", hold=True, checkpoint=cp)
    for r in c.all("ticket"):
        if r.get("attempt") and r["state"] not in ("closed", "completed", "cancelled", "done"):
            c.put(
                "ticket",
                r["id"],
                dict(r, state="suspended", attempt=None, hold="restore requires reconciliation"),
            )


def elsewhere(reply):
    """A restore reply that belongs to another writer: keep what it produced, never as a success."""
    return dict(reply, ok=False, reason="RESTORED_ELSEWHERE", next="Inspect this home's restore records.",
                message="This request restored an earlier writer. Its result names that archive and fence.")


def readback(c, reply):
    """A stored restore success counts only while this home holds the writer fence it produced.

    Readers up to 1.40.49 copy an archived success verbatim. The live writer decides at replay.
    The reply never covers a retirement custody receipt."""
    if reply.get("ok") is not True:
        return reply
    result = reply.get("result")
    live = digest(json.loads(private(c.home / "writer.json"))["token"])
    if isinstance(result, dict) and result.get("fence") == live:
        return reply
    return elsewhere(reply)


def restore(c, a, *, checked=False):
    expected = a.get("snapshot_audit")
    if checked or "snapshot_audit" in a:
        require(isinstance(expected, dict) and set(expected) == {"count", "head"}
                and type(expected["count"]) is int and expected["count"] > 0
                and isinstance(expected["head"], str) and re.fullmatch("[0-9a-f]{64}", expected["head"]),
                "INVALID_SNAPSHOT_AUDIT")
    require(
        not c.all("project") and not c.all("ticket") and not c.all("grant") and not c.all("restore"),
        "FRESH_INSTANCE_REQUIRED",
    )
    # Only the owner reaches this handler, so the controller keyed its request row like this.
    ledger = f"{c.role}/{c.actor}/{c.request}"
    identity = Path(a["identity"])
    private(identity)
    with tempfile.TemporaryDirectory(dir=c.home) as tmp:
        p = Path(tmp)
        # Hash and decrypt through the same descriptor without retaining the archive in RAM.
        with Path(a["file"]).open("rb") as data, (p / "backup.tgz").open("xb") as f:
            changed = os.fstat(data.fileno()).st_ctime_ns
            require(hashlib.file_digest(data, "sha256").hexdigest() == a["sha256"], "BACKUP_MISMATCH")
            data.seek(0)
            try:
                subprocess.run(["age", "-d", "-i", identity], stdin=data, stdout=f, stderr=subprocess.DEVNULL, check=True)
            except subprocess.CalledProcessError:
                raise Error("BACKUP_DECRYPTION_FAILED", "Verify the archive and recovery identity.") from None
            require(os.fstat(data.fileno()).st_ctime_ns == changed, "BACKUP_MISMATCH")
        import backup_reader
        with backup_reader.contents(p / "backup.tgz") as tf:
            for ent in tf:
                path = Path(ent.name)
                require(
                    path.parts[0] in (*BACKUP_DIRS, "state.db", "restore.json")
                    and ".." not in path.parts
                    and ent.isfile()
                    and not ent.issparse(),
                    "INVALID_BACKUP",
                )
                file = p / path
                file.parent.mkdir(parents=True, exist_ok=True)
                with file.open("xb") as out:
                    shutil.copyfileobj(tf.extractfile(ent), out)
                file.chmod(0o700 if ent.mode & 0o100 else 0o600)
        meta = json.loads((p / "restore.json").read_bytes())
        import backup_snapshot
        backup_snapshot.expand(p, meta)
        auth = Path(meta["authority"])
        require(auth.exists(), "WRITER_AUTHORITY_OFFLINE")
        require(auth.resolve() == auth and auth.parent.name == ".mw-fences"
                and auth.stat().st_nlink == 1 and not auth.is_relative_to(c.home)
                and re.fullmatch("[a-f0-9]{32}", auth.name), "UNSAFE_AUTHORITY")
        with auth.open("r+b") as owner:
            ops_writer.exclusive(owner)
            actual = ops_writer.verify_transfer(owner, meta, a["sha256"])
            with contextlib.closing(sqlite3.connect(p / "state.db")) as src:
                require(src.execute("pragma integrity_check").fetchone()[0] == "ok", "DB_INTEGRITY")
                version = src.execute("pragma user_version").fetchone()[0]
                require(type(meta["schema"]) is int and version in (1, 2, 3, 4, 5) and (meta["schema"] in (1, 2) if version == 1
                        else meta["schema"] == version + 1), "INCOMPATIBLE")
                if version == 5:
                    c.db.execute("pragma user_version=5")
                elif version == 4:
                    c.db.execute("pragma user_version=4")
                elif version == 3:
                    c.db.execute("pragma user_version=3")
                elif version == 2:
                    c.db.execute("pragma user_version=2")
                # The archive's ledger replaces this one, and this request's row must survive it
                # for readback. Never overwrite an archived request under the same key.
                require(not src.execute("select 1 from requests where id=?", (ledger,)).fetchone(),
                        "REQUEST_ID_IN_ARCHIVE", "The archive already holds this request ID. Use a new one.")
                for tbl, n in (("records", 3), ("events", 8), ("requests", 3)):
                    c.db.execute(f"delete from {tbl}")
                    c.db.executemany(
                        "insert into " + tbl + " values (" + ",".join(["?"] * n) + ")",
                        src.execute("select * from " + tbl),
                    )
                # An archived restore reply describes the writer that request produced, not this
                # one. Keep it readable, naming that archive and fence, but never as a success here.
                rows = c.db.execute("select id,response from requests where response like ? order by rowid",
                                    ('%"target":"restore%',)).fetchall()
                for key, text in rows:
                    reply = json.loads(text)
                    if (isinstance(reply, dict) and reply.get("target") in ("restore", "restore.checked")
                            and reply.get("ok") is True):
                        c.db.execute("update requests set response=? where id=?", (canonical(elsewhere(reply)), key))
            c.instance = meta["instance"]
            require(c.need("system", "instance")["uuid"] == c.instance, "INSTANCE_MISMATCH")
            # Capture the verified prefix before relocation and access reset append events.
            boundary = c.call("audit.verify", {})
            if expected is not None:
                require(boundary == expected, "SNAPSHOT_AUDIT_MISMATCH")
            projects = c.all("project")
            require(version >= 2 or not any(row.get("preserved_assets") for row in projects), "INCOMPATIBLE")
            if version < 3:
                require(not c.get("execution", "local")
                        and not any("execution" in p["policy"] for p in projects)
                        and not any("execution" in t for t in c.all("ticket")), "INCOMPATIBLE")
            import lanes
            lanes.check_restore(c, version, projects)
            import index_rows
            index_rows.check_restore(c, p, version)
            for row in c.db.execute("select * from records").fetchall():
                if meta["home"] + "/" in row["data"]:
                    c.put(
                        row["kind"],
                        row["id"],
                        json.loads(row["data"].replace(meta["home"] + "/", str(c.home) + "/")),
                    )
            conflicts = backup_snapshot.relocate_projects(c, p, meta["home"], projects)
            for name in BACKUP_DIRS:
                if (p / name).exists():
                    dest = c.home / name
                    if dest.exists():
                        dest.rename(c.home / ("pre-restore-" + name + "-" + uid()))
                    (p / name).rename(dest)
            relocate_workspaces(c, meta)
            invalidate(c)
            # A container name on the previous machine is not a grant to
            # inspect or manipulate a same-named resource on the new host.
            detached = []
            for env in c.all("environment"):
                if env.get("state") != "stopped":
                    detached.append(env["id"])
                    c.put("detached_environment", env["id"], env)
                    c.delete("environment", env["id"])
            new = json.loads(private(c.home / "writer.json"))
            # Keep a single authority file over repeated recoveries. All older
            # writer records will fail the comparison when their lock is granted.
            new["path"] = str(auth)
            write(c.home / "writer.json", canonical(new))
            fence = digest(new["token"])
            record = c.put(
                "restore",
                uid(),
                dict(
                    source=a["sha256"],
                    snapshot_audit=boundary,
                    instance=c.instance,
                    # The authority holds exactly this value once this request has transferred it.
                    fence=fence,
                    detached=detached,
                    **({"reference_conflicts": conflicts} if conflicts else {}),
                    uncertain=[e["id"] for e in c.all("effect") if e.get("state") == "uncertain"],
                    publications=pending_publications(c),
                    next="reconnect repositories, investigate pending effects, re-enroll and recommission",
                ),
            )
            # Keep this request's reply in the restored ledger, keyed and fingerprinted as a retry
            # will find it: the restored instance replaces the fresh one. Only a context that holds
            # the new fence can read it, so a stop before the transfer below gets no credit.
            target = "restore.checked" if checked else "restore"
            reply = dict(schema=1, request=c.request, target=target, ok=True, reason="ok", next=None,
                         evidence=record.get("evidence", []), revision=record.get("rev", 0),
                         instance=c.instance, result=record)
            c.db.execute("insert into requests values(?,?,?)",
                         (ledger, digest([target, a, c.instance, c.role]), canonical(reply)))
            c.commit()
            with ops_writer.transfer(owner, actual, fence, a["sha256"]):
                if meta.get("retirement"):
                    import ops_retirement
                    ops_retirement.custody(auth, meta, a["sha256"], new)
                return record


def platform_action(c, op, a):
    cmd = [
        sys.executable,
        c.root / "scripts/release.py",
        "install" if op == "update" else op.split(".")[1],
        "--prefix",
        a["prefix"],
    ]
    if op == "update":
        cmd.extend(["--feed", a["feed"], "--channel", a.get("channel", "stable")])
        if a.get("stage_only"):
            cmd.append("--stage-only")
    try:
        # Longer than release.py can take for its repeated full checks.
        p = subprocess.run(cmd, capture_output=True, timeout=360)
    except subprocess.TimeoutExpired as e:
        raise Error("UPDATE_HELD", "installer_cut_off: no answer in 360 seconds",
                    "Run recovery.py recover, then read platform status.") from e
    if p.returncode == 0:
        return json.loads(p.stdout)
    try:
        why = json.loads(p.stdout)["held"]
        raise Error("UPDATE_HELD", why["cause"] + ": " + why["detail"], why["next"])
    except (KeyError, TypeError, ValueError) as e:
        raise Error("UPDATE_HELD", "unexpected: the installer ended without a reason",
                    "Read platform status, then run recovery.py install to see its own message.") from e


def handle(c, op, a):
    if op in ("preflight",):
        return preflight(c, a)
    if op == "credential.use":
        return credential(c, op, a)
    if op == "join":
        return enroll(c, op, a)
    require(c.role == "owner", "DENIED")
    if op in ("project.migrate", "migration.callback"):
        import ops_lisa

        return ops_lisa.handle(c, op, a)
    if op in ("invite", "worker.revoke"):
        return enroll(c, op, a)
    if op == "worker.reach":
        import reach

        return reach.configure(c, a)
    if op.startswith("credential."):
        return credential(c, op, a)
    if op in ("schedule.record", "health", "health.configure", "health.refresh"):
        from ops_health import monitor

        return monitor(c, op, a)
    if op == "backup.receipt":
        return backup_receipt(c, a)
    if op in ("backup", "offboard", "backup.staged"):
        return backup(c, a, retire=op == "offboard", staged=op == "backup.staged")
    if op in ("restore", "restore.checked"):
        return restore(c, a, checked=op == "restore.checked")
    if op == "archive":
        return archive(c, a)
    if op == "provision":
        cmd = [sys.executable, c.root / "scripts/provision.py", "--config", a["config"]]
        if a.get("host"):
            cmd.extend(["--host", a["host"]])
        # It asks this very factory, which could not answer while this request holds the database.
        c.unlock()
        try:
            done = subprocess.run(cmd, capture_output=True, text=True, timeout=420)
        finally:
            c.lock()
        require(not done.returncode, "provision_failed", (done.stderr.strip().splitlines() or ["no answer"])[-1][-300:])
        return json.loads(done.stdout)
    return platform_action(c, op, a)
