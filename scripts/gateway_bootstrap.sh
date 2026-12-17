#!/bin/bash
# New, dedicated Noble instance only. No customer policy or runtime authority here.
set +x
set -euo pipefail
umask 022
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin:/snap/bin
export DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=a
home=/srv/mw-gateway
prefix=/opt/mw-gateway
base=/etc/mw-gateway
[[ $EUID == 0 && $(uname -m) == x86_64 && ! -e $base && ! -e $home && ! -e $prefix ]]
grep -qx VERSION_CODENAME=noble /etc/os-release
apt-get -o DPkg::Lock::Timeout=300 -o Acquire::Retries=3 install -y --no-install-recommends \
    openssl age ca-certificates python3 curl unzip jq nftables iproute2
if systemctl cat amazon-ssm-agent.service >/dev/null 2>&1; then
    systemctl enable --now amazon-ssm-agent.service
else
    snap list amazon-ssm-agent >/dev/null 2>&1 || snap install amazon-ssm-agent --classic
    snap start --enable amazon-ssm-agent
    systemctl is-active --quiet snap.amazon-ssm-agent.amazon-ssm-agent.service
fi
for unit in ssh.socket ssh.service; do
    if systemctl cat "$unit" >/dev/null 2>&1; then systemctl disable --now "$unit"; fi
done
install -d -m 0700 "$base"
install -m 0600 host.json "$base/host.json"
ip=$(jq -er '.privateIp' host.json)
ip -j -4 address show | jq -e --arg ip "$ip" 'any(.[].addr_info[]; .local==$ip)' >/dev/null
signer=$(jq -er '.signer' host.json)
package=$(jq -er '.package' host.json)
[[ $package =~ ^[0-9a-f]{64}$ && $signer =~ ^[0-9a-f]{64}$ ]]
echo "$signer  feed/trust.pem" | sha256sum --check --strict -
echo "$package  feed/$package.tar.gz" | sha256sum --check --strict -
# The shared installer checks the signature, validity, OS, digest and unpacked inventory.
# Only stage the signed tree. This host never starts a factory or enrolls a worker.
python3 -I -B release.py install --prefix "$prefix" --stage-only --feed feed --trust feed/trust.pem >/dev/null
tree=$prefix/versions/$package
chmod 0755 "$prefix" "$prefix/versions"
find "$tree" -type d -exec chmod 0755 {} +
ln -s "$tree/bin/millwright" /usr/local/bin/millwright
[[ $(millwright --version) == "$(jq -er '.version' host.json)" ]]
curl -fsSL --proto '=https' --proto-redir '=https' --max-time 180 --retry 3 \
    https://github.com/bitwarden/sdk-sm/releases/download/bws-v2.1.0/bws-x86_64-unknown-linux-gnu-2.1.0.zip -o bws.zip
echo 'ba8233c3a4aee5d43e3c73bbd04d99e9bc5aba13bbbfd06d89b073abe732b860  bws.zip' | sha256sum --check --strict -
unzip -q bws.zip bws
install -m 0755 bws /usr/local/bin/bws
[[ $(bws --version) == 'bws 2.1.0' ]]

cd /
useradd --system --no-create-home --user-group --home-dir "$home" --shell /usr/sbin/nologin mwgateway
# Keep instance credentials inaccessible to unprivileged processes, even outside systemd.
cat >"$base/guard.nft" <<'NFT'
table inet mw_gateway
flush table inet mw_gateway
table inet mw_gateway {
  chain output {
    type filter hook output priority -150; policy accept;
    ip daddr 169.254.169.254 meta skuid != 0 drop
    ip6 daddr fd00:ec2::254 meta skuid != 0 drop
  }
}
NFT
cat >/etc/systemd/system/mw-gateway-guard.service <<'UNIT'
[Unit]
After=nftables.service
Before=mw-gateway.service
[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/usr/sbin/nft -f /etc/mw-gateway/guard.nft
[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload
systemctl enable --now mw-gateway-guard.service
echo 'd /run/mw-gateway 0700 mwgateway mwgateway -' >/etc/tmpfiles.d/mw-gateway.conf
systemd-tmpfiles --create /etc/tmpfiles.d/mw-gateway.conf
umask 077
temp=$(mktemp -d /srv/.mw-enroll.XXXXXXXX)
chown mwgateway:mwgateway "$temp"
runuser -u mwgateway -- millwright gateway init --home "$temp/home" >"$base/identity.json"
mv -T "$temp/home" "$home"
rmdir "$temp"
runuser -u mwgateway -- openssl req -newkey rsa:3072 -nodes -x509 -sha256 -days 365 \
    -subj /CN=mw-gateway -addext "subjectAltName=IP:$ip" -addext 'basicConstraints=critical,CA:FALSE' \
    -addext 'extendedKeyUsage=serverAuth' -keyout "$home/tls.key" -out "$home/tls.pem" 2>/dev/null
runuser -u mwgateway -- openssl x509 -in "$home/tls.pem" -outform PEM >"$base/tls.pem"
umask 022
cat >/etc/systemd/system/mw-gateway.service <<'UNIT'
[Unit]
Description=Millwright private credential gateway
Requires=mw-gateway-guard.service
After=mw-gateway-guard.service network-online.target systemd-tmpfiles-setup.service
Wants=network-online.target
ConditionPathExists=/etc/mw-gateway/approved.env
[Service]
Type=exec
User=mwgateway
Group=mwgateway
WorkingDirectory=/srv/mw-gateway
Environment=PATH=/usr/local/bin:/usr/bin:/bin HOME=/srv/mw-gateway
EnvironmentFile=/etc/mw-gateway/approved.env
ExecStart=/usr/local/bin/millwright gateway serve --home /srv/mw-gateway --approve ${DIGEST}
UMask=0077
NoNewPrivileges=yes
CapabilityBoundingSet=
ProtectSystem=strict
ReadWritePaths=/srv/mw-gateway /run/mw-gateway
ProtectHome=yes
PrivateTmp=yes
PrivateDevices=yes
RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX AF_NETLINK
RestrictSUIDSGID=yes
LockPersonality=yes
ProtectKernelTunables=yes
ProtectControlGroups=yes
IPAddressDeny=169.254.169.254/32 fd00:ec2::254/128
LimitCORE=0
Restart=on-failure
RestartSec=10
[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload
systemctl disable mw-gateway.service

# Return only installation-time public material. Verify current files as the service user.
cat >/usr/local/sbin/mw-gateway-status <<'PY'
#!/usr/bin/python3 -I
import json, os, pwd, stat, subprocess
from pathlib import Path

base = Path("/etc/mw-gateway")
home = Path("/srv/mw-gateway")
os.chdir("/")
os.environ["PATH"] = "/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
def command(*args):
    return subprocess.run(args, stdin=subprocess.DEVNULL, capture_output=True, timeout=15,
                          check=True, text=True).stdout.strip()
def service(*args):
    return command("runuser", "-u", "mwgateway", "--", *args)
def check(ok):
    if not ok:
        raise SystemExit("gateway verification failed")

data = json.loads((base / "host.json").read_text())
public = json.loads((base / "identity.json").read_text())["result"]["public"]
cert = (base / "tls.pem").read_text()
ip = data["privateIp"]
for path in (home, Path("/run/mw-gateway")):
    info = path.lstat()
    check(stat.S_ISDIR(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o700
          and info.st_uid == pwd.getpwnam("mwgateway").pw_uid)
check(any(a["local"] == ip for dev in json.loads(command("ip", "-j", "-4", "address", "show"))
          for a in dev["addr_info"]))
check(command("systemctl", "is-active", "mw-gateway-guard.service") == "active")
check(service("millwright", "--version") == data["version"])
check(service("bws", "--version") == "bws 2.1.0")
check(json.loads(service("millwright", "gateway", "public", "--home", home))["result"]["public"] == public)
check(service("openssl", "x509", "-in", home / "tls.pem") == cert.strip())
check(service("openssl", "pkey", "-in", home / "tls.key", "-passin", "pass:", "-pubout") ==
      service("openssl", "x509", "-in", home / "tls.pem", "-pubkey", "-noout"))
command("openssl", "verify", "-CAfile", base / "tls.pem", "-verify_ip", ip, "-purpose", "sslserver", base / "tls.pem")
def state(prop):
    return command("systemctl", "show", "--property=" + prop, "--value", "mw-gateway.service")
check(state("LoadState") == "loaded")
print(json.dumps(dict(host_ready=True, active=state("ActiveState") == "active", enabled=state("UnitFileState") == "enabled",
                      privateIp=ip, public=public, certificate=cert, version=data["version"], bws="bws 2.1.0")))
PY
chmod 0700 /usr/local/sbin/mw-gateway-status
/usr/local/sbin/mw-gateway-status | jq -e '.host_ready and (.active|not) and (.enabled|not)' >/dev/null
