"""Dedicated mTLS AWS role issuer. Only trusted credential_process clients receive sessions."""

from datetime import datetime, timezone
import json
import os
import re
import stat
import subprocess
import tempfile
import time

from factory_common import REGION, SCRIPTS, encode, private, require, run, sha, unique, valid
import gateway_remote

BAD = "invalid_aws_binding"
DENIED = "aws_session_unavailable"
DURATION = 1800
ROLE = r"arn:aws:iam::([0-9]{12}):role/(?:[A-Za-z0-9+=,.@_-]+/)*([A-Za-z0-9+=,.@_-]{1,64})"


def validate(aws):
    require(isinstance(aws, dict) and set(aws) == {"region", "role", "role_id", "profile"}
            and valid(r"[a-z][a-z0-9._-]{0,90}", aws["profile"])
            and valid(REGION, aws["region"]) and valid(ROLE, aws["role"]) and len(aws["role"]) <= 640
            and valid(r"AROA[A-Z0-9]{12,124}", aws["role_id"]), BAD)


def grant(op):
    return dict(scope=op["scope"], aws=op["aws"])


def allowed(request, op, actor):
    return (isinstance(actor, str) and re.fullmatch(r"mtls:[a-f0-9]{64}", actor)
            and request == dict(op="aws-session", operation=op["scope"]["operation"], grant=sha(encode(grant(op)))))


def _sts(region, credentials, *args):
    # Never consult a workstation profile, credential_process, shared cache, proxy or custom endpoint.
    with tempfile.TemporaryDirectory() as tmp:
        env = dict(PATH=os.environ["PATH"], HOME=tmp, AWS_CONFIG_FILE=os.devnull,
                   AWS_SHARED_CREDENTIALS_FILE=os.devnull, BOTO_CONFIG=os.devnull,
                   AWS_IGNORE_CONFIGURED_ENDPOINT_URLS="true", AWS_EC2_METADATA_V1_DISABLED="true",
                   AWS_EC2_METADATA_DISABLED="true" if credentials else "false",
                   AWS_MAX_ATTEMPTS="1", AWS_CLI_AUTO_PROMPT="off", AWS_PAGER="", **credentials)
        raw = run(["aws", "--no-cli-pager", "--region", region, "--output", "json",
                   "--cli-connect-timeout", "3", "--cli-read-timeout", "6", "sts", *args],
                  DENIED, env=env, cwd=tmp, stdin=subprocess.DEVNULL, timeout=14)
        require(len(raw) <= 32768, DENIED)
        return json.loads(raw, object_pairs_hook=unique)


def _credentials(value, expires):
    require(isinstance(value, dict) and set(value) == {"AccessKeyId", "SecretAccessKey", "SessionToken", "Expiration"}
            and valid(r"ASIA[A-Z0-9]{16}", value["AccessKeyId"])
            and valid(r"[0-9a-zA-Z+/=]{40}", value["SecretAccessKey"])
            and isinstance(value["SessionToken"], str) and re.fullmatch(r"[!-~]{1,16384}", value["SessionToken"])
            and isinstance(value["Expiration"], str)
            and re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?(?:Z|\+00:00)", value["Expiration"]), DENIED)
    end = datetime.fromisoformat(value["Expiration"].replace("Z", "+00:00"))
    now = time.time()
    require(now + 900 < end.timestamp() <= min(now + DURATION + 30, expires), DENIED)
    return dict(value, Expiration=end.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))


def issue(op, provider, secret, actor, sequence, expires):
    aws = op["aws"]
    validate(aws)
    source = {}
    if provider == {"kind": "ec2"}:
        require(secret is None, DENIED)
    else:
        require(provider["kind"] == "bitwarden" and isinstance(secret, str), DENIED)
        pair = json.loads(secret, object_pairs_hook=unique)
        require(isinstance(pair, dict) and set(pair) == {"AccessKeyId", "SecretAccessKey"}
                and valid(r"AKIA[A-Z0-9]{16}", pair["AccessKeyId"])
                and valid(r"[0-9a-zA-Z+/=]{40}", pair["SecretAccessKey"]), DENIED)
        source = dict(AWS_ACCESS_KEY_ID=pair["AccessKeyId"], AWS_SECRET_ACCESS_KEY=pair["SecretAccessKey"])
    account, name = re.fullmatch(ROLE, aws["role"]).groups()
    session = f"mw-{actor[5:29]}-{sequence}"
    arn = f"arn:aws:sts::{account}:assumed-role/{name}/{session}"
    uid = aws["role_id"] + ":" + session
    require(time.time() + DURATION + 30 < expires, DENIED)
    reply = _sts(aws["region"], source, "assume-role", "--role-arn", aws["role"],
                 "--external-id", op["scope"]["binding"], "--role-session-name", session,
                 "--duration-seconds", str(DURATION))
    require(reply["AssumedRoleUser"] == dict(Arn=arn, AssumedRoleId=uid), DENIED)
    value = _credentials(reply["Credentials"], expires)
    if source:
        require(value["SecretAccessKey"] != source["AWS_SECRET_ACCESS_KEY"], DENIED)
    # Check the issued bytes independently, including the immutable role ID on delete/recreate.
    caller = _sts(aws["region"], dict(AWS_ACCESS_KEY_ID=value["AccessKeyId"],
                  AWS_SECRET_ACCESS_KEY=value["SecretAccessKey"], AWS_SESSION_TOKEN=value["SessionToken"]),
                  "get-caller-identity")
    require(caller == dict(Account=account, Arn=arn, UserId=uid), DENIED)
    return dict(grant=sha(encode(grant(op))), credentials=value)


def bundle(home, subject, approval):
    """Export just the selected client's routing information and public role pins."""
    import gateway_host as host
    plan = host.plan(home)
    policy = plan["policy"]
    require(plan["plan_sha256"] == approval and policy["operations"][0]["auth"] == "aws-role", BAD)
    remote = policy["remote"]
    require(subject in remote["clients"], BAD)
    client = remote["clients"][subject]
    pem = host.protected(home / "tls.pem").decode()
    require(sha(gateway_remote.certificate(pem)) == plan["server_sha256"], BAD)
    target = dict(address=remote["address"], port=remote["port"], subject=subject, kind="mtls", certificate=pem)
    return dict(remote=target, client_sha256=sha(gateway_remote.certificate(client["certificate"])),
                roles={op["scope"]["operation"]: grant(op) for op in policy["operations"]
                       if op["scope"]["subject"] == subject})


def client(path):
    import gateway_host as host
    require(path.is_absolute() and path.resolve() == path, BAD)
    private(path.parent)
    item = json.loads(host.protected(path), object_pairs_hook=unique)
    require(set(item) == {"ok", "result"} and item["ok"] is True, BAD)
    data = item["result"]
    require(set(data) == {"remote", "client_sha256", "roles"}, BAD)
    remote = data["remote"]
    require(set(remote) == {"address", "port", "subject", "kind", "certificate"}
            and remote["kind"] == "mtls", BAD)
    gateway_remote.endpoint(remote)
    gateway_remote.certificate(remote["certificate"])
    pem = host.protected(path.parent / "client.pem").decode()
    require(sha(gateway_remote.certificate(pem)) == data["client_sha256"], BAD)
    host.protected(path.parent / "client.key")
    require(isinstance(data["roles"], dict) and 1 <= len(data["roles"]) <= 64, BAD)
    for name, role in data["roles"].items():
        require(valid(r"[a-z][a-z0-9._-]{0,90}", name) and set(role) == {"scope", "aws"}
                and role["scope"]["purpose"] == "millwright-aws-session-v1"
                and role["scope"]["operation"] == name and role["scope"]["subject"] == remote["subject"], BAD)
        validate(role["aws"])
    require(len({role["aws"]["profile"] for role in data["roles"].values()}) == len(data["roles"]), BAD)
    return data


def profiles(path, executable=None):
    data = client(path)
    exe = SCRIPTS.parent / "bin/millwright"
    if not exe.exists():
        exe = SCRIPTS.parent / "target/release/millwright"
    if executable is not None:
        # A verified installation's current/bin link survives normal upgrades.
        require(executable.is_absolute() and executable.samefile(exe), BAD)
        exe = executable
    require(exe.is_file() and os.access(exe, os.X_OK) and all(
        re.fullmatch(r"/[ a-zA-Z0-9_./+-]+", str(p)) for p in (path, exe)), BAD)
    command = f'"{exe}" gateway aws-credentials --remote "{path}" --pin {sha(encode(data))}'
    return "\n".join(f"[profile mw-{role['aws']['profile']}]\nregion = {role['aws']['region']}\n"
                     f"credential_process = {command} --operation {name}\n" for name, role in data["roles"].items())


def process(path, name, pin):
    # The AWS SDK reads stdout via a pipe. Never print credentials to a terminal or a regular file.
    require(stat.S_ISFIFO(os.fstat(1).st_mode), DENIED)
    data = client(path)
    require(pin == sha(encode(data)) and name in data["roles"], DENIED)
    digest = sha(encode(data["roles"][name]))
    request = dict(op="aws-session", operation=name, grant=digest)
    reply = gateway_remote.exchange(path, request, config=data["remote"])
    require(reply["ok"] is True and reply["result"]["grant"] == digest, DENIED)
    credentials = _credentials(reply["result"]["credentials"], float("inf"))
    require(pin == sha(encode(client(path))), DENIED)
    return encode(dict(Version=1, **credentials)).decode()
