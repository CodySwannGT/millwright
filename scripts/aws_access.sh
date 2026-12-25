#!/bin/bash
# Shared by the verified first boot bundle and the operator's approved SSM operation.
set +x
set -Eeuo pipefail
umask 077
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin:/snap/bin
export DEBIAN_FRONTEND=noninteractive AWS_PAGER="" NEEDRESTART_MODE=l
exec 3>&1 >/dev/null 2>&1
mode=$1
stage=preflight
failure() {
    if [[ $1 == bootstrap || $BASH_SUBSHELL != 0 ]]; then exit 1; fi
    printf '{"error":"%s"}\n' "$stage" >&3
    exit 0
}
trap 'failure "$mode"' ERR
[[ $EUID == 0 && $(uname -m) == x86_64 ]]
grep -qx 'VERSION_CODENAME=noble' /etc/os-release
systemctl is-active --quiet millwright-guard.service
exec 8>/run/millwright-access.lock
flock -n 8
tmp=$(mktemp -d /run/millwright-access.XXXXXXXX)
trap 'rm -rf -- "$tmp"' EXIT
config=$2
owner=/srv/millwright/account
[[ $(getent passwd millwright | cut -d: -f6) == "$owner" ]]
runtime=/run/user/$(id -u millwright)
as_owner() {
    (cd "$owner" && runuser -u millwright -- env HOME="$owner" XDG_RUNTIME_DIR="$runtime" \
        DBUS_SESSION_BUS_ADDRESS="unix:path=$runtime/bus" PATH=/usr/local/bin:/usr/bin:/bin "$@")
}
download() { curl --proto '=https' --proto-redir '=https' --retry 3 -fsSL "$1" -o "$2"; }
field() { jq -r --arg k "$1" '.[$k] // ""' "$config"; }
name=$(field name)
key=$(field sshKey)
login=$(field tailscaleLogin)
tailnet=$(field tailnet)
parameter=$(field tailscaleParameter)
recipient=$(field recipient)
if [[ $recipient == age1pq1* ]]; then
    # Check the login response can be encrypted before changing any access settings.
    age -r "$recipient" </dev/null >/dev/null
fi
rex=$(jq -er '.rex | tostring' "$config")
conf=/etc/ssh/sshd_config.d/00-millwright.conf
pub=/etc/ssh/millwright.pub
devices=/etc/ssh/millwright-devices.pub
pending=/etc/millwright-access.revoking
marker=/etc/millwright-access.id
# Device keys stay outside the identity below so they can change without withdrawing access.
jq -r '.deviceKeys // {} | to_entries[] | "\(.value) \(.key)"' "$config" >"$tmp/devices"
id=$(jq -cS '{name,sshKey,rex,tailscaleLogin,tailnet,tailscaleParameter}' "$config" | sha256sum | cut -d' ' -f1)
[[ $name =~ ^[a-z][a-z0-9-]{0,30}[a-z0-9]$ && ( $rex == false || ( $rex == true && -n $key ) ) ]]
[[ ! -s $tmp/devices || -n $key ]]
if grep -Evq '^(ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAI[A-Za-z0-9+/]{43}|ecdsa-sha2-nistp256 AAAAE2VjZHNhLXNoYTItbmlzdHAyNTYAAAAIbmlzdHAyNTYAAABBB[A-Za-z0-9+/]{86}=) [a-z][a-z0-9-]{0,30}$' "$tmp/devices"; then failure "$mode"; fi
if [[ $mode != bootstrap ]]; then
    stage=identity
    expected_key=$(field hostKey)
    [[ -z $expected_key || $expected_key == "$(cut -d' ' -f1,2 /etc/ssh/ssh_host_ed25519_key.pub)" ]]
    as_owner millwright status | jq -e --arg expected "$(field controller)" \
        '.ok and .result.instance.uuid == $expected and ($expected|length)>0'
fi
if [[ -n $key ]]; then
    [[ $key =~ ^ssh-ed25519\ AAAAC3NzaC1lZDI1NTE5AAAAI[A-Za-z0-9+/]{43}$ ]]
    printf '%s\n' "$key" >"$tmp/key"
    ssh-keygen -l -f "$tmp/key"
    cat >"$tmp/ssh" <<'SSH'
AllowUsers millwright
AuthenticationMethods publickey
AuthorizedKeysFile /etc/ssh/millwright.pub
PasswordAuthentication no
KbdInteractiveAuthentication no
PermitRootLogin no
AllowAgentForwarding no
X11Forwarding no
PermitListen none
SSH
    if [[ -s $tmp/devices ]]; then
        ssh-keygen -l -f "$tmp/devices"
        sed -i "s|^AuthorizedKeysFile .*|& $devices|" "$tmp/ssh"
    fi
    if [[ $rex == true ]]; then
        # Noble OpenSSH uses the same local permission list for TCP and Unix sockets.
        # A literal path and wildcard port matches Rex's Unix socket, not an IP or host.
        cat >>"$tmp/ssh" <<SSH
AllowTcpForwarding local
AllowStreamLocalForwarding local
PermitOpen [$runtime/rex/server.sock]:*
SSH
    else
        echo "DisableForwarding yes" >>"$tmp/ssh"
    fi
else
    echo 'DenyUsers *' >"$tmp/ssh"
fi

apply_ssh() {
    stage=ssh
    install -d -m 755 /run/sshd
    sshd -t -f "$tmp/ssh"
    if [[ -f $conf ]]; then cp "$conf" "$tmp/previous"; fi
    if [[ -n $key ]]; then install -m 644 "$tmp/key" "$pub"; fi
    # A lost phone can still be connected. Record that first, so a retry after an interruption also ends it.
    if [[ -f $devices ]] && grep -Fxvf "$tmp/devices" "$devices"; then touch "$pending"; fi
    if [[ -s $tmp/devices || -f $devices ]]; then install -m 644 "$tmp/devices" "$devices"; fi
    install -m 644 "$tmp/ssh" "$conf"
    if ! sshd -t || ! systemctl reload-or-restart ssh.service; then
        if [[ -f $tmp/previous ]]; then install -m 644 "$tmp/previous" "$conf"; else rm -f "$conf"; fi
        failure "$mode"
    fi
    if [[ ! -s $tmp/devices ]]; then rm -f "$devices"; fi
    # Rex sessions run in their own service and survive this.
    if [[ -e $pending ]]; then
        pkill -u millwright -x sshd || [[ $? == 1 ]]
        rm "$pending"
    fi
}

stage=ownership
if [[ $mode == disable ]]; then
    if [[ ! -e $marker ]]; then
        grep -Fxq 'DenyUsers *' "$conf" && [[ ! -e $pub ]] || failure "$mode"
    else
        [[ $(cat "$marker") == "$id" ]]
        key=
        : >"$tmp/devices"
        echo 'DenyUsers *' >"$tmp/ssh"
        apply_ssh
        rm -f "$pub"
        if [[ -n $login$parameter ]] && command -v tailscale; then
            stage=logout
            systemctl start tailscaled
            if ! tailscale status --json | jq -e '.BackendState=="NeedsLogin"'; then
                tailscale set --shields-up || tailscale down
                tailscale logout
            fi
            systemctl disable --now tailscaled
        fi
        if [[ $rex == true ]] && command -v rex; then
            stage=rex
            as_owner systemctl --user disable --now rex.service
        fi
        rm "$marker"
    fi
    echo '{"state":"disabled"}' >&3
    exit 0
fi
if [[ $mode == bootstrap && -z $key$parameter$login ]]; then
    apply_ssh
    echo '{"state":"disabled"}' >&3
    exit 0
fi
if [[ -f $marker ]]; then
    [[ $(cat "$marker") == "$id" ]]
else
    [[ $mode == bootstrap || $mode == apply ]]
    if [[ $mode == apply ]]; then grep -Fxq 'DenyUsers *' "$conf"; fi
    [[ ! -e $pub ]]
    if command -v tailscale || command -v rex || [[ -e /var/lib/tailscale/tailscaled.state ]]; then
        # Re-enrollment after a managed disable leaves the verified packages installed.
        [[ -f /etc/millwright-access.installed ]]
        if systemctl is-active --quiet tailscaled; then failure "$mode"; fi
    fi
    printf '%s\n' "$id" >"$marker"
    touch /etc/millwright-access.installed
fi

if [[ $mode != status ]]; then
    if [[ $rex == true ]]; then
        stage=rex
        if ! dpkg-query -W -f='${Version}' rex | grep -Fxq 1.0.1; then
            download https://pkgs.superlogical.com/rex/apt/pool/main/r/rex/rex_1.0.1_amd64.deb "$tmp/rex.deb"
            echo "184bdd3c16baac8f9aa5b9624b129962ad3e9e6b717b13a6388be1ee07a13810  $tmp/rex.deb" | sha256sum -c -
            dpkg -i "$tmp/rex.deb"
        fi
        apt-mark hold rex
        as_owner systemctl --user daemon-reload
        as_owner systemctl --user enable --now rex.service
    fi
    if [[ -n $login$parameter ]]; then
        stage=firewall
        # Apply before the package can start, and on every boot. No VPC or container forwarding.
        cat >/etc/millwright-access.nft <<'NFT'
table inet millwright_access
flush table inet millwright_access
table inet millwright_access {
  chain input {
    type filter hook input priority -150; policy accept;
    iifname "tailscale0" tcp dport 22 accept
    iifname "tailscale0" drop
  }
  chain output {
    type filter hook output priority -150; policy accept;
    oifname "tailscale0" ct direction reply tcp sport 22 accept
    oifname "tailscale0" drop
  }
  chain forward {
    type filter hook forward priority -150; policy accept;
    iifname "tailscale0" drop
    oifname "tailscale0" drop
  }
}
NFT
        nft -c -f /etc/millwright-access.nft
        install -d /etc/systemd/system/tailscaled.service.d
        cat >/etc/systemd/system/tailscaled.service.d/millwright.conf <<'UNIT'
[Unit]
Requires=millwright-guard.service
After=millwright-guard.service
[Service]
ExecStartPre=/usr/sbin/nft -f /etc/millwright-access.nft
UNIT
        nft -f /etc/millwright-access.nft
        systemctl daemon-reload
        stage=tailscale
        if ! command -v tailscale; then
            umask 022
            download https://pkgs.tailscale.com/stable/ubuntu/noble.noarmor.gpg "$tmp/tailscale.gpg"
            echo "3e03dacf222698c60b8e2f990b809ca1b3e104de127767864284e6c228f1fb39  $tmp/tailscale.gpg" | sha256sum -c -
            install -m 644 "$tmp/tailscale.gpg" /usr/share/keyrings/millwright-tailscale.gpg
            echo 'deb [signed-by=/usr/share/keyrings/millwright-tailscale.gpg] https://pkgs.tailscale.com/stable/ubuntu noble main' \
                >/etc/apt/sources.list.d/millwright-tailscale.list
            apt-get -o Acquire::Retries=3 -o Acquire::http::No-Cache=true update --error-on=any
            apt-get -o DPkg::Lock::Timeout=120 install -y --no-install-recommends tailscale
        fi
        umask 077
        systemctl enable --now tailscaled
    fi
    apply_ssh
fi
stage=ssh
cmp "$tmp/ssh" "$conf"
if [[ -n $key ]]; then cmp "$tmp/key" "$pub"; fi
if [[ -s $tmp/devices ]]; then cmp "$tmp/devices" "$devices"; else [[ ! -e $devices ]]; fi
[[ ! -e $pending ]]
systemctl is-active --quiet ssh.service
if [[ $rex == true ]]; then
    stage=rex
    as_owner systemctl --user is-active --quiet rex.service
    as_owner rex --autostart=false whoami --json | jq -e 'type=="object"'
fi
state=ready
ip=
sealed=
if [[ -n $login$parameter ]]; then
    stage=firewall
    nft list table inet millwright_access >"$tmp/firewall"
    # Compare the effective rules in order, including both directions of the forward chain.
    rules() { awk '/iifname|oifname/ {$1=$1;print}' "$1"; }
    diff -u <(rules /etc/millwright-access.nft) <(rules "$tmp/firewall")
    [[ $(grep -c 'name "tailscale0" drop' "$tmp/firewall") == 4 ]]
    stage=tailscale
    systemctl is-active --quiet tailscaled
    tailscale status --json >"$tmp/status"
    if [[ $mode != status ]] && jq -e '.BackendState=="NeedsLogin" or .BackendState=="Stopped"' "$tmp/status"; then
        args=(--hostname="$name" --ssh=false --accept-dns=false --accept-routes=false)
        if [[ -n $parameter ]]; then
            aws ssm get-parameter --region "$AWS_REGION" --name "$parameter" --with-decryption --output json |
                jq -er '.Parameter|select(.Type=="SecureString")|.Value|select(startswith("tskey-auth-"))' >"$tmp/auth"
            tailscale up "${args[@]}" --auth-key="file:$tmp/auth" --timeout=2m
            rm -f "$tmp/auth"
        elif [[ -n $recipient ]]; then
            tailscale up "${args[@]}" --shields-up --timeout=7s || :
        fi
        tailscale status --json >"$tmp/status"
    fi
    if jq -e '.BackendState=="NeedsLogin" or .BackendState=="NeedsMachineAuth"' "$tmp/status"; then
        [[ -n $login ]]
        state=pending
        if [[ -n $recipient ]] && jq -e '.AuthURL | strings | length>0' "$tmp/status"; then
            sealed=$(jq -er .AuthURL "$tmp/status" | age -r "$recipient" | base64 -w0)
        fi
    else
        stage=network_identity
        jq -e '.BackendState=="Running"' "$tmp/status"
        if [[ -n $login ]]; then
            if ! jq -e --arg login "$login" --arg net "$tailnet" \
                '.User[(.Self.UserID|tostring)].LoginName==$login and .CurrentTailnet.Name==$net' "$tmp/status"; then
                if [[ $mode == apply ]]; then tailscale set --shields-up; fi
                failure "$mode"
            fi
        fi
        stage=preferences
        if ! tailscale debug prefs | jq -e '(.RunSSH==false and .CorpDNS==false and .RouteAll==false)
            and (.AdvertiseRoutes|length)==0 and (.ExitNodeID|length)==0'; then
            if [[ $mode == apply ]]; then tailscale set --shields-up; fi
            failure "$mode"
        fi
        if [[ $mode != status && -n $login ]]; then tailscale set --shields-up=false; fi
        if tailscale debug prefs | jq -e '.ShieldsUp==false'; then
            ip=$(jq -er '.Self.TailscaleIPs[] | select(startswith("100."))' "$tmp/status")
        else
            state=pending
        fi
    fi
fi
jq -n --arg state "$state" --arg ip "$ip" --arg sealed "$sealed" \
    --arg hostKey "$(cut -d' ' -f1,2 /etc/ssh/ssh_host_ed25519_key.pub)" \
    '{state:$state,ip:$ip,sealed:$sealed,hostKey:$hostKey}' >&3
