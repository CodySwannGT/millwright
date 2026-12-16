#!/bin/bash
# Dedicated, new Ubuntu Noble EC2 instance only. Run from the approved S3 payload.
set +x
set -Eeuo pipefail
umask 022
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin:/snap/bin
export DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=a AWS_PAGER=''
[[ $EUID == 0 && $(uname -m) == x86_64 && -f host.json && -f ushr_status.sh ]]
grep -qx 'VERSION_CODENAME=noble' /etc/os-release
base=/etc/millwright-ushr
[[ ! -e $base/activated ]]
install -d -m 755 "$base"
if [[ -e $base/host.json ]]; then cmp host.json "$base/host.json"; fi
install -m 600 host.json "$base/host.json"
install -m 755 ushr_status.sh /usr/local/sbin/millwright-ushr
cd /
apt-get -o Acquire::Retries=3 update --error-on=any
apt-get -o DPkg::Lock::Timeout=300 install -y --no-install-recommends \
    openssl python3 curl jq nftables ca-certificates
jq -e --arg region "$AWS_REGION" '.region==$region' "$base/host.json" >/dev/null
if systemctl cat amazon-ssm-agent.service >/dev/null 2>&1; then
    systemctl enable --now amazon-ssm-agent.service
else
    snap list amazon-ssm-agent >/dev/null 2>&1 || snap install amazon-ssm-agent --classic
    snap start --enable amazon-ssm-agent
    systemctl is-active --quiet snap.amazon-ssm-agent.amazon-ssm-agent.service
fi

# No metadata to jobs or unprivileged host processes. Job traffic cannot
# reach host services, other bridge peers or private IPv4 destinations.
cat >"$base/guard.nft" <<'NFT'
table inet ushr
flush table inet ushr
table inet ushr {
  chain output {
    type filter hook output priority -150; policy accept;
    ip daddr 169.254.169.254 meta skuid != 0 drop
    ip6 daddr fd00:ec2::254 meta skuid != 0 drop
  }
  chain input {
    type filter hook input priority -150; policy accept;
    iifname "ushr-jobs" drop
  }
  chain forward {
    type filter hook forward priority -150; policy accept;
    ip daddr 169.254.169.254 drop
    ip6 daddr fd00:ec2::254 drop
    iifname "ushr-jobs" meta nfproto ipv6 drop
    iifname "ushr-jobs" ip daddr { 10.0.0.0/8, 100.64.0.0/10, 127.0.0.0/8, 169.254.0.0/16, 172.16.0.0/12, 192.168.0.0/16 } drop
  }
}
NFT
nft=$(command -v nft)
cat >/etc/systemd/system/ushr-guard.service <<UNIT
[Unit]
After=nftables.service
Before=docker.service
[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=$nft -f $base/guard.nft
[Install]
WantedBy=multi-user.target
UNIT
install -d /etc/systemd/system/docker.service.d /etc/docker
cat >/etc/systemd/system/docker.service.d/ushr.conf <<'UNIT'
[Unit]
Requires=ushr-guard.service
After=ushr-guard.service
UNIT
if [[ ! -e /etc/docker/daemon.json ]]; then
    echo '{"log-driver":"none"}' >/etc/docker/daemon.json
fi
systemctl daemon-reload
systemctl enable --now ushr-guard.service
apt-get -o DPkg::Lock::Timeout=300 install -y --no-install-recommends docker.io apparmor
systemctl enable --now docker.service
[[ $(docker info --format '{{.LoggingDriver}}') == none ]]
docker network inspect ushr-jobs >/dev/null 2>&1 ||
    docker network create --driver bridge -o com.docker.network.bridge.name=ushr-jobs \
        -o com.docker.network.bridge.enable_icc=false ushr-jobs >/dev/null

tmp=$(mktemp -d)
trap 'rm -rf -- "$tmp"' EXIT
curl --proto '=https' --proto-redir '=https' --retry 3 -fsSL \
    https://github.com/paddo-tech/ushr/releases/download/v0.2.18/ushr_0.2.18_linux_amd64.tar.gz -o "$tmp/ushr.tgz"
echo "6e48454db3bc0be7f948c0c455cc262a4ece1d34eec63bfaec53d86453a1d9ab  $tmp/ushr.tgz" | sha256sum --check --strict -
tar --no-same-owner --no-same-permissions -xzf "$tmp/ushr.tgz" -C "$tmp" ushr ushr-agent ushr-controller LICENSE
install -m 755 "$tmp"/ushr{,-agent,-controller} /usr/local/bin/
install -m 644 "$tmp/LICENSE" "$base/LICENSE"
[[ $(ushr --version) == 'ushr 0.2.18' ]]
for account in ushr-controller ushr-agent; do
    if ! id "$account" >/dev/null 2>&1; then
        useradd --system --user-group --home-dir "/var/lib/$account" --shell /usr/sbin/nologin "$account"
    fi
    "$account" --version 2>&1 | grep -F 'version=0.2.18'
done
millwright-ushr initialize
image=ghcr.io/actions/actions-runner@sha256:f27b6b17cac3d21c17d5c04f785d5230fae2f5d728c1aecb2038bbcf2ad3eae7
docker pull "$image"
docker run --rm --network none --pull never --entrypoint /bin/sh "$image" \
    -c 'test -x /home/runner/run.sh && test ! -e /var/run/docker.sock && test ! -e /run/ushr-private'

cat >/etc/systemd/system/ushr-controller.service <<'UNIT'
[Unit]
Description=Local ushr scheduler
After=network.target
[Service]
User=ushr-controller
StateDirectory=ushr-controller
StateDirectoryMode=0700
WorkingDirectory=/var/lib/ushr-controller
ExecStart=/usr/local/bin/ushr-controller --config /etc/millwright-ushr/controller.yaml
RestrictAddressFamilies=AF_UNIX AF_INET
IPAddressDeny=any
IPAddressAllow=localhost
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
UMask=0077
Restart=always
RestartSec=5
[Install]
WantedBy=multi-user.target
UNIT

# Deliberately disabled. Only the separate authorized activation enables it.
cat >/etc/systemd/system/ushr-agent.service <<'UNIT'
[Unit]
Description=Single-target ushr agent
ConditionPathExists=/etc/millwright-ushr/activated
Wants=network-online.target
Requires=ushr-guard.service docker.service ushr-controller.service
PartOf=docker.service ushr-controller.service
After=network-online.target snapd.service ushr-guard.service docker.service ushr-controller.service
[Service]
User=ushr-agent
SupplementaryGroups=docker
StateDirectory=ushr-agent
StateDirectoryMode=0700
WorkingDirectory=/var/lib/ushr-agent
RuntimeDirectory=ushr-observe
RuntimeDirectoryMode=0700
ExecStartPre=+/usr/bin/install -d -m 0750 -o root -g ushr-agent /run/ushr-private
ExecStartPre=+/usr/local/sbin/millwright-ushr prepare
ExecStart=/usr/local/sbin/millwright-ushr worker
ExecStopPost=+/usr/bin/rm -f /run/ushr-private/agent.yaml /run/ushr-private/app.pem
TimeoutStartSec=120
UMask=0077
LimitCORE=0
NoNewPrivileges=yes
Restart=always
RestartSec=30
StandardOutput=null
StandardError=null
[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload
systemctl enable --now ushr-controller.service
for _ in {1..20}; do
    if millwright-ushr status | jq -e '.host_ready and (.activated|not) and (.agent|not) and (.job_ready|not)' >/dev/null; then
        echo 'ushr controller ready. Job processing requires separate activation.'
        exit 0
    fi
    sleep 1
done
exit 1
