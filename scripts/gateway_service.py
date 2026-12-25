"""Operator-only AWS policy activation and encrypted Bitwarden token delivery."""

import base64
import getpass
import re
import secrets
import sys

from factory_common import AGE_RECIPIENT, SCRIPTS, encode, read, require, run, save, sha, valid
import factory_cloud as cloud

sys.path.insert(0, str(SCRIPTS.parent / "engine"))
import gateway_host
import gateway_remote

HOME = "/srv/mw-gateway"
PREFIX = """set -eu
umask 077
cd /
exec 9>/run/mw-gateway-operator.lock
flock -x 9
base=/etc/mw-gateway
home=/srv/mw-gateway
"""


def proposal(policy, state):
    require(policy.get("schema") == 2 and len(encode(policy)) <= 12000, "remote_policy_required_or_too_large")
    gateway_host.validate(policy)
    # This host's firewall and systemd unit deliberately deny instance metadata.
    require(policy["provider"]["kind"] != "ec2", "managed_gateway_blocks_metadata")
    remote = policy["remote"]
    require(gateway_remote.endpoint(remote) == (state["privateIp"], 8443), "wrong_listener")
    gateway_remote.identities(remote)
    value = dict(policy=policy, public=state["public"], home=HOME,
                 server_sha256=sha(gateway_remote.certificate(state["certificate"])))
    return dict(**value, plan_sha256=sha(encode(value)))


def activate(plan):
    digest = plan["plan_sha256"]
    blob = base64.b64encode(encode(plan["policy"])).decode()
    return PREFIX + f"""
candidate=$(mktemp /run/mw-gateway/plan.XXXXXXXX)
trap 'rm -f "$candidate"' EXIT
printf '%s' '{blob}' | base64 -d >"$candidate"
chown mwgateway:mwgateway "$candidate"
runuser -u mwgateway -- millwright gateway plan --home "$home" --config "$candidate" |
    jq -e '.ok and .result.plan_sha256=="{digest}"' >/dev/null
runuser -u mwgateway -- install -m 0600 "$candidate" "$home/.policy.new"
runuser -u mwgateway -- mv -Tf "$home/.policy.new" "$home/policy.json"
printf '%s\\n' 'DIGEST={digest}' >"$base/approved.new"
mv -Tf "$base/approved.new" "$base/approved.env"
systemctl enable mw-gateway.service
systemctl restart mw-gateway.service
for i in $(seq 1 20); do
    if systemctl is-active --quiet mw-gateway.service &&
       ss -Hltnp 'sport = :8443' | grep -Fq "pid=$(systemctl show mw-gateway.service -p MainPID --value),"; then
        /usr/local/sbin/mw-gateway-status
        exit
    fi
    sleep 1
done
exit 1
"""


def token():
    if sys.stdin.isatty():
        require(sys.stderr.isatty(), "interactive_terminal_required")
        value = getpass.getpass("Dedicated Bitwarden machine account token: ").encode()
    else:
        value = sys.stdin.buffer.read(8193).rstrip(b"\r\n")
    require(re.fullmatch(rb"[!-~]{32,8192}", value), "invalid_token")
    return value


def enroll(send, value, digest, *, github=False):
    # The unencrypted token never enters AWS API arguments, shell commands or output.
    require(re.fullmatch("[a-f0-9]{64}", digest), "approval_required")
    slot = "github-access-token" if github else "access-token"
    key = "/run/mw-install-" + secrets.token_hex(16)
    material = send(PREFIX + f"""
age-keygen -o {key} 2>/dev/null
printf '{{"recipient":"%s"}}' "$(age-keygen -y {key})"
""")
    try:
        recipient = material["recipient"]
        require(valid(AGE_RECIPIENT, recipient), "bad_enrollment_recipient")
        encrypted = run(["age", "-r", recipient], "encryption_failed", input=value)
        payload = base64.b64encode(encrypted).decode()
        result = send(PREFIX + f"""
trap 'rm -f {key} {key}.out' EXIT
if systemctl is-active --quiet mw-gateway.service; then
    grep -qx 'DIGEST={digest}' "$base/approved.env"
fi
printf '%s' '{payload}' | base64 -d | age -d -i {key} >{key}.out
test -s {key}.out
runuser -u mwgateway -- sh -ec '
    umask 077
    cd /srv/mw-gateway
    file=$(mktemp .access.XXXXXXXX)
    cat > "$file"
    mv -Tf "$file" {slot}
' <{key}.out
printf '{{"stored":true}}'
""")
        require(result == {"stored": True}, "check_enrollment")
        return result
    finally:
        send(PREFIX + f"""rm -f {key}
printf '{{}}'
""")


def operate(a, path, config, receipt, state):
    file = path / "policy-plan.json"
    if a.op == "policy":
        plan = proposal(read(a.config), state)
        save(file, plan)
        return plan
    plan = read(file)
    require(a.approve == plan["plan_sha256"] and plan == proposal(plan["policy"], state), "policy_mismatch")

    def send(command):
        return cloud.remote(config, receipt, command)

    if a.op == "enroll":
        if getattr(a, "github", False):
            require(plan["policy"].get("github_provider", {}).get("kind") == "bitwarden",
                    "github_provider_required")
            return enroll(send, token(), a.approve, github=True)
        require(plan["policy"]["provider"]["kind"] == "bitwarden", "bitwarden_policy_required")
        return enroll(send, token(), a.approve)
    result = send(activate(plan))
    require(result["active"] and result["enabled"] and result["certificate"] == state["certificate"]
            and result["public"] == state["public"], "verify_service")
    return dict(active=True, plan_sha256=a.approve)
