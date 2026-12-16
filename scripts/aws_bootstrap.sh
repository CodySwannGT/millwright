#!/bin/bash
# Run only as cloud-init on a new Ubuntu Noble Nitro host, in the verified bundle.
set +x
set -Eeuo pipefail
trap 'echo "Millwright bootstrap stopped at line $LINENO" >&2' ERR
umask 022
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin:/snap/bin
export DEBIAN_FRONTEND=noninteractive AWS_PAGER="" NEEDRESTART_MODE=a
[[ $EUID == 0 && $(uname -m) == x86_64 && -f host.json && -f ebs.py ]]
grep -qx 'VERSION_CODENAME=noble' /etc/os-release
[[ $AWS_REGION =~ ^[a-z0-9-]+$ && $MW_DATA_VOLUME_ID =~ ^vol-[a-f0-9]{17}$ ]]
exec 9>/run/millwright-bootstrap.lock
flock -n 9
tmp=$(mktemp -d /run/millwright.XXXXXXXX)
trap 'rm -rf -- "$tmp"' EXIT
base=/opt/millwright-bootstrap
data=/srv/millwright
account=$data/account
prefix=$data/platform
mw_home=$data/home
install -d -m 755 "$base" "$base/feed"
install -m 644 provision.py release.py ebs.py "$base/"
install -m 644 feed/{trust.pem,stable.json,stable.sig,*.tar.gz} "$base/feed/"

# Never install packages or configure services from within a private cloud-init directory.
install -m 600 host.json "$tmp/host.json"
cd /
apt-get -o Acquire::Retries=3 update --error-on=any
apt-get -o DPkg::Lock::Timeout=300 install -y --no-install-recommends jq curl ca-certificates util-linux e2fsprogs nftables
config=$tmp/host.json
jq -e --arg region "$AWS_REGION" '
  .region == $region and (.slots|type=="number" and floor==. and .>=1 and .<=128)
  and (.agents|type=="array" and all(.=="codex" or .=="claude"))
  and (.rex|type=="boolean")
  and (.tailscaleParameter|test("^(/[a-zA-Z0-9_./-]+)?$") and (test("[[:cntrl:]]")|not))
  and (.sshKey|type=="string" and (test("[[:cntrl:]]")|not))
  and (.name|test("^[A-Za-z0-9][A-Za-z0-9-]{0,62}$") and (test("[[:cntrl:]]")|not))
' "$config" >/dev/null
tail_parameter=$(jq -r .tailscaleParameter "$config")
[[ $tail_parameter == "${MW_TAILSCALE_PARAMETER:-}" ]]
recipient=$(jq -er '.backupRecipient // ""' "$config")
[[ -z $recipient || $recipient =~ ^age1[023456789acdefghjklmnpqrstuvwxyz]{58}$ ]]
name=$(jq -r .name "$config")

# Only host root (SSM and boot verification) needs metadata. Block bridges
# before Docker's forwarding rules and host processes before SNAT.
cat >/etc/millwright-guard.nft <<'NFT'
table inet millwright
flush table inet millwright
table inet millwright {
  chain output {
    type filter hook output priority -150; policy accept;
    ip daddr 169.254.169.254 meta skuid != 0 drop
    ip6 daddr fd00:ec2::254 meta skuid != 0 drop
  }
  chain forward {
    type filter hook forward priority -150; policy accept;
    ip daddr 169.254.169.254 drop
    ip6 daddr fd00:ec2::254 drop
  }
}
NFT
nft=$(command -v nft)
cat >/etc/systemd/system/millwright-guard.service <<UNIT
[Unit]
After=nftables.service
Before=docker.service
[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=$nft -f /etc/millwright-guard.nft
[Install]
WantedBy=multi-user.target
UNIT
install -d /etc/systemd/system/docker.service.d
cat >/etc/systemd/system/docker.service.d/millwright.conf <<'UNIT'
[Unit]
Requires=millwright-guard.service
After=millwright-guard.service
UNIT
systemctl daemon-reload
systemctl enable --now millwright-guard.service
python3 -IB "$base/ebs.py" "$AWS_REGION" "$MW_DATA_VOLUME_ID" --initialize
cat >/etc/systemd/system/millwright-storage.service <<UNIT
[Unit]
Wants=network-online.target
Requires=millwright-guard.service
After=network-online.target snapd.service snapd.seeded.service millwright-guard.service
[Service]
Type=oneshot
RemainAfterExit=yes
TimeoutStartSec=420
Environment=PATH=$PATH
ExecStart=/usr/bin/python3 -IB $base/ebs.py $AWS_REGION $MW_DATA_VOLUME_ID
[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload
systemctl enable --now millwright-storage.service

# Canonical EC2 images normally ship the SSM agent as a snap.
if systemctl cat amazon-ssm-agent.service >/dev/null 2>&1; then
    systemctl enable --now amazon-ssm-agent.service
else
    snap list amazon-ssm-agent >/dev/null 2>&1 || snap install amazon-ssm-agent --classic
    snap start --enable amazon-ssm-agent
    systemctl is-active --quiet snap.amazon-ssm-agent.amazon-ssm-agent.service
fi

# Packages needed by the signed runtime and its locked Chromium headless shell.
apt-get -o DPkg::Lock::Timeout=300 install -y --no-install-recommends git openssl age nodejs python3 docker.io dbus-user-session apparmor \
    openssh-server ripgrep fonts-liberation fonts-noto-color-emoji fonts-unifont libfontconfig1 libfreetype6 \
    libasound2t64 libatk-bridge2.0-0t64 libatk1.0-0t64 libatspi2.0-0t64 libcairo2 libcups2t64 \
    libdbus-1-3 libdrm2 libgbm1 libglib2.0-0t64 libnspr4 libnss3 libpango-1.0-0 libx11-6 \
    libxcb1 libxcomposite1 libxdamage1 libxext6 libxfixes3 libxkbcommon0 libxrandr2
systemctl enable --now docker.service
for image in \
    python@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016 \
    node@sha256:5ec23b7c622b00547753bc6ffd78085dd868a68aeb41c8e0a1418f033e13d96d \
    ruby@sha256:65680693964528b522a38d85ec5065538c7ab9e75268802aab9770f39ee56de0
do
    docker image inspect "$image" >/dev/null 2>&1 || docker pull "$image"
    docker image inspect "$image" >/dev/null
done

# Optional tools come from verified upstream archives, without lifecycle hooks.
download() { curl --proto '=https' --proto-redir '=https' --retry 3 -fsSL "$1" -o "$2"; }
agent_cli() {
    local tool=$1 url=$2 checksum=$3 binary=$4
    download "https://registry.npmjs.org/$url" "$tmp/$tool.tgz"
    [[ $(openssl dgst -sha512 -binary "$tmp/$tool.tgz" | openssl base64 -A) == "$checksum" ]]
    install -d "$base/$tool"
    tar --no-same-owner --no-same-permissions -xzf "$tmp/$tool.tgz" -C "$base/$tool"
    rm -f "$tmp/$tool.tgz"
    chmod 755 "$base/$tool/package/$binary"
    ln -sfn "$base/$tool/package/$binary" "/usr/local/bin/$tool"
}
if jq -e '.agents | index("codex") != null' "$config" >/dev/null; then
    agent_cli codex '@openai/codex/-/codex-0.178.0-linux-x64.tgz' \
        'B/+rnXGqC65TJO29PE38R2W/q+fdUe3l/+EMtStML5l2+0RHWO++8U2nOYMz26CYIeXO4b/m6eQluGbi9Upb+g==' \
        vendor/x86_64-unknown-linux-musl/bin/codex
fi
if jq -e .rex "$config" >/dev/null; then
    download https://pkgs.superlogical.com/rex/apt/pool/main/r/rex/rex_1.0.1_amd64.deb "$tmp/rex.deb"
    echo "184bdd3c16baac8f9aa5b9624b129962ad3e9e6b717b13a6388be1ee07a13810  $tmp/rex.deb" | sha256sum -c -
    dpkg -i "$tmp/rex.deb"
    apt-mark hold rex
fi
if jq -e '.agents | index("claude") != null' "$config" >/dev/null; then
    agent_cli claude '@anthropic-ai/claude-code-linux-x64/-/claude-code-linux-x64-2.1.348.tgz' \
        'Iv4CYqkqq2qW5HaucNXZxc+iww//KiZqpgjoKRm/uT4NcXxSGJAdCUE5t2MCar7K9L5N+UuRb3G+L3Awvea9qQ==' claude
fi

if ! id millwright >/dev/null 2>&1; then
    useradd -m -d "$account" -s /bin/bash -U -G docker millwright
fi
[[ $(getent passwd millwright | cut -d: -f6) == "$account" ]]
uid=$(id -u millwright)
[[ $uid -ne 0 ]]
for dir in "$mw_home" "$prefix" "$data/.mw-fences"; do
    [[ ! -L $dir ]]
    install -d -m 700 -o millwright -g millwright "$dir"
done
# Lingering may start the user manager before cloud-init on subsequent boots.
install -d "/etc/systemd/system/user@$uid.service.d"
cat >"/etc/systemd/system/user@$uid.service.d/millwright.conf" <<'UNIT'
[Unit]
Requires=millwright-storage.service
Wants=docker.service
After=millwright-storage.service docker.service
UNIT
systemctl daemon-reload
loginctl enable-linger millwright
systemctl start "user@$uid.service"
cat >/usr/local/bin/millwright <<'WRAPPER'
#!/bin/sh
set -eu
umask 077
[ "$(id -un)" = millwright ] && mountpoint -q /srv/millwright || exit 1
export HOME=/srv/millwright/account MW_HOME=/srv/millwright/home
export PATH=/usr/local/bin:/usr/bin:/bin
export XDG_RUNTIME_DIR=/run/user/$(id -u)
export DBUS_SESSION_BUS_ADDRESS=unix:path=$XDG_RUNTIME_DIR/bus
cd "$HOME"
exec /srv/millwright/platform/current/bin/millwright "$@"
WRAPPER
chmod 755 /usr/local/bin/millwright

as_controller() {
    runuser -u millwright -- env -i HOME="$account" USER=millwright LOGNAME=millwright \
        LANG=C.UTF-8 PATH=/usr/local/bin:/usr/bin:/bin MW_HOME="$mw_home" \
        XDG_RUNTIME_DIR="/run/user/$uid" DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/$uid/bus" "$@"
}
for tool in $(jq -r '.agents[]' "$config"); do as_controller "$tool" --version; done
jq --arg host "$(hostname)" --arg base "$base" --arg home "$mw_home" --arg prefix "$prefix" \
   '{hostname:$host,home:$home,prefix:$prefix,trust:($base+"/feed/trust.pem"),feed:($base+"/feed"),
     service:true,watch:false,setup:{slots:.slots}}' "$config" >"$base/config.json"
as_controller python3 -IB "$base/provision.py" --config "$base/config.json" |
    jq -e '.preflight.ready and (.services|length == 1)' >/dev/null
as_controller node "$prefix/current/node_modules/playwright/cli.js" install chromium --only-shell
# Noble restricts unprivileged user namespaces. Honor the Chromium sandbox
# by granting userns to only the signed release's matching browser executable.
revision=$(jq -er '.browsers[]|select(.name=="chromium-headless-shell")|.revision' \
    "$prefix/current/node_modules/playwright-core/browsers.json")
[[ $revision =~ ^[0-9]+$ ]]
browser=$account/.cache/ms-playwright/chromium_headless_shell-$revision/chrome-headless-shell-linux64/chrome-headless-shell
[[ -x $browser ]]
cat >/etc/apparmor.d/millwright-browser <<PROFILE
abi <abi/4.0>,
include <tunables/global>
profile millwright-browser $browser flags=(unconfined) {
    userns,
}
PROFILE
apparmor_parser -r /etc/apparmor.d/millwright-browser
if ! as_controller millwright commission >"$tmp/commission.json" ||
    ! jq -e '.ok and .result.qualified' "$tmp/commission.json" >/dev/null; then
    jq -r '(.reason // "unknown") | select(type=="string" and test("^[a-z_]{1,80}$")) |
        "Worker qualification failed: " + .' "$tmp/commission.json" >&2
    exit 1
fi
as_controller millwright status | jq -e '.ok and .result.instance.autonomous == false' >/dev/null
if [[ -n $recipient ]]; then
    install -d -m 700 -o millwright -g millwright "$data/backups"
    cat >"$base/backup.py" <<'BACKUP'
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys
import uuid


def call(*args):
    output = subprocess.check_output(["millwright", *args])
    return json.loads(output)["result"]


directory = Path.home().parent / "backups"
if directory.is_symlink() or directory.stat().st_mode & 0o077:
    raise SystemExit("unsafe backup directory")
target = directory / ("mw-" + uuid.uuid4().hex + ".age")
try:
    receipt = call("backup", "--recipient", sys.argv[1], "--output", str(target))
except subprocess.CalledProcessError:
    target.unlink(missing_ok=True)
    raise


def intact(path, record):
    if path.is_symlink() or not path.is_file():
        return False
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest() == record["sha256"]


if not intact(target, receipt):
    raise SystemExit("backup integrity failure")
# Only prune intact local exports with controller receipts, after success.
copies = []
for item in call("list", "--kind", "backup"):
    path = Path(item["output"])
    if path.parent == directory and re.fullmatch(r"mw-[0-9a-f]{32}\.age", path.name) and path.exists():
        copies.append((path, item))
for path, item in copies[:-4]:
    if intact(path, item):
        path.unlink()
BACKUP
    install -d /etc/systemd/user
    cat >/etc/systemd/user/millwright-backup.service <<UNIT
[Unit]
ConditionUser=millwright
[Service]
Type=oneshot
Environment=PATH=/usr/local/bin:/usr/bin:/bin
ExecStart=/usr/bin/python3 -IB $base/backup.py $recipient
UMask=0077
UNIT
    cat >/etc/systemd/user/millwright-backup.timer <<'UNIT'
[Timer]
OnCalendar=*-*-* 00,12:00:00
Persistent=true
[Install]
WantedBy=timers.target
UNIT
    as_controller systemctl --user daemon-reload
    as_controller systemctl --user start millwright-backup.service
    as_controller systemctl --user enable --now millwright-backup.timer
else
    echo 'No backup recipient set. Configure application backups separately.'
fi

# Only the owner account can log in. No EC2-imported Ubuntu key is usable.
ssh_conf=/etc/ssh/sshd_config.d/00-millwright.conf
if jq -e '.sshKey != ""' "$config" >/dev/null; then
    jq -er '.sshKey | select(test("^(ssh-ed25519|ecdsa-sha2-nistp256|ssh-rsa) [a-zA-Z0-9+/]+=*$"))' \
        "$config" >"$tmp/public"
    ssh-keygen -l -f "$tmp/public" >/dev/null
    install -m 644 "$tmp/public" /etc/ssh/millwright.pub
    cat >"$ssh_conf" <<'SSH'
AllowUsers millwright
AuthenticationMethods publickey
AuthorizedKeysFile /etc/ssh/millwright.pub
PasswordAuthentication no
KbdInteractiveAuthentication no
PermitRootLogin no
SSH
else
    echo 'DenyUsers *' >"$ssh_conf"
fi
install -d -m 755 /run/sshd
sshd -t
systemctl restart ssh.service
if jq -e .rex "$config" >/dev/null; then
    as_controller systemctl --user enable --now rex.service
    as_controller rex server status >/dev/null
fi

if [[ -n $tail_parameter ]]; then
    download https://pkgs.tailscale.com/stable/ubuntu/noble.noarmor.gpg "$tmp/tailscale.gpg"
    echo "3e03dacf222698c60b8e2f990b809ca1b3e104de127767864284e6c228f1fb39  $tmp/tailscale.gpg" | sha256sum -c -
    install -m 644 "$tmp/tailscale.gpg" /usr/share/keyrings/millwright-tailscale.gpg
    echo 'deb [signed-by=/usr/share/keyrings/millwright-tailscale.gpg] https://pkgs.tailscale.com/stable/ubuntu noble main' \
        >/etc/apt/sources.list.d/millwright-tailscale.list
    apt-get -o Acquire::Retries=3 update --error-on=any
    apt-get -o DPkg::Lock::Timeout=300 install -y --no-install-recommends tailscale
    systemctl enable --now tailscaled
    if ! tailscale status --json | jq -e '.BackendState=="Running"' >/dev/null; then
        # The single-use value travels only through a pipe and a private tmpfs file.
        (umask 077
         aws ssm get-parameter --region "$AWS_REGION" --name "$tail_parameter" --with-decryption --output json |
             jq -er '.Parameter|select(.Type=="SecureString")|.Value|select(startswith("tskey-auth-"))' >"$tmp/auth"
         tailscale up --auth-key="file:$tmp/auth" --hostname="$name" --ssh=false --accept-dns=false --timeout=2m
        ) >/dev/null 2>&1
        rm -f "$tmp/auth"
    fi
    tailscale status --json | jq -e '.BackendState=="Running"' >/dev/null
fi
as_controller millwright preflight | jq -e '.ok and .result.ready' >/dev/null
as_controller millwright health --controller | jq -e --arg recipient "$recipient" '
    .ok and .result.last_scheduler_cycle and .result.terminal > 0 and
    (.result.alerts | all(. == ["backup_overdue"] and $recipient==""))' >/dev/null
echo 'Millwright controller commissioned with manual dispatch.'
