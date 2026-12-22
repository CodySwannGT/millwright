# Optional private access to an AWS factory

Use this step after [factory deployment](operator.md#prepare-a-proposal) or on a running Millwright AWS factory that started with access off. Skip it for an SSM-only deployment. The same operator can manage separate factories with different choices. Access applies only to the named factory. It changes no AWS ingress, CI, gateway, tailnet policy or worker grant.

| Desired access | What to select |
| --- | --- |
| AWS Systems Manager administration | Leave access off |
| Owner SSH through an authorized Session Manager tunnel | Set only `sshKey` |
| Private SSH from a tailnet | Add `tailscaleLogin` and `tailnet` |
| Persistent Rex sessions over either SSH transport | Set `rex` to true |
| A phone, tablet or second computer | Add a named entry to `deviceKeys` |
| Watch the factory, ask it questions or work on it in Rex | Add the optional [factory console](factory-console.md) afterward |

The SSH owner is the controller account with Docker access. Treat that as host administration. Keep this key away from workers. Authorize the organization, plan, owner and devices before enrolling. Restrict peers to the necessary connection in the [tailnet policy](https://tailscale.com/docs/features/access-control). The component creates no EC2 resources. Network use and provider subscriptions can have costs.

## Deploy or add the component

Use a private directory outside checkouts and the same operator registry as the original deployment. Start with an approved Ed25519 public key. The example uses an OpenSSH public key file. With an existing key, omit key generation.

```sh
umask 077
ssh-keygen -t ed25519 -f forge-owner
millwright factory status forge
millwright factory example access | jq -e --arg key "$(cut -d' ' -f1,2 forge-owner.pub)" '
  .result + {sshKey:$key, rex:true,
             tailscaleLogin:"owner@example.org", tailnet:"example.org"}' > access.json
millwright factory access forge --config access.json
```

Use the exact account login and network name shown in Tailscale. Leave both empty for SSH without Tailscale. A deployment with first-boot access already configured stays under its original configuration. The operator refuses to replace unmanaged access. It checks the original deployment, controller, instance, network interfaces and security groups. Review the proposed account, region, instance, controller, SSH key digest, software digest and effects. Save the approved digest for retries.

```sh
millwright factory access forge --config access.json --approve ACCESS_DIGEST --login
```

Omit `--login` for SSH alone or for a headless preparation. For interactive enrollment the workstation needs `age`, `age-keygen` and a browser. The workstation supplies a temporary public recipient. The host encrypts the Tailscale approval link before it leaves the host. Sign in to the intended network in the browser. Treat the browser history as private. SSM command history can contain the public key, account login and network name. Never put an auth key in this JSON.

The first request can return `pending`. The firewall and SSH owner checks apply immediately. Incoming Tailscale connections stay blocked until the approved login and network match. After signing in or obtaining device approval, repeat the same approved operation without `--login`. A lost acknowledgement is safe to retry. If the link expires, repeat with `--login`. If the reviewed software or target changes, review the new proposal.

```sh
millwright factory access forge --config access.json --approve ACCESS_DIGEST > result.json
jq -e '.ok and .result.state=="ready"' result.json
millwright factory status forge
```

The returned host key comes from the confirmed AWS instance through SSM. The operator pins it on first readback and checks it on retries. Current checks verify the host configuration, the personal Rex server if requested and Tailscale enrollment and preferences. A host check cannot establish end-to-end reachability from a particular device.

## Verify from an authorized device

For Tailscale, use a client on the approved network. Bind the key to a dedicated alias in a protected OpenSSH config. The example uses a directory without spaces. Use absolute paths if you move the config. Keep the private key on the operator device.

```sh
ip=$(jq -er '.result.ip | select(length>0)' result.json)
jq -er '"forge " + .result.hostKey' result.json > forge.known_hosts
cat > forge.ssh <<EOF
Host forge
    HostName $ip
    HostKeyAlias forge
    User millwright
    IdentityFile $PWD/forge-owner
    IdentitiesOnly yes
    StrictHostKeyChecking yes
    UpdateHostKeys no
    UserKnownHostsFile $PWD/forge.known_hosts
    GlobalKnownHostsFile /dev/null
    ForwardAgent no
EOF
ssh -F forge.ssh forge 'millwright --version'
```

For [SSH through Session Manager](https://docs.aws.amazon.com/systems-manager/latest/userguide/session-manager-getting-started-enable-ssh-connections.html), substitute the approved instance ID for the IP and configure the documented `AWS-StartSSHSession` ProxyCommand with the same AWS profile and region. Verify the same host key.

For Rex, make the alias available to OpenSSH with an explicit `Include` of that protected configuration or equivalent client settings. Verify `ssh -G forge` first. Use an unlocked key for the operator's noninteractive SSH connection. Do not forward the SSH agent. Test `rex --autostart=false -S ssh://forge whoami --json` and a disposable session from the [Rex client](https://www.superlogical.com/rex/docs/linux/remote-access). No model login or workload is needed. Rex uses local Unix socket forwarding. On Noble, disabling TCP forwarding globally also blocked the socket in a live test. The host restricts the shared OpenSSH destination list to the exact Rex socket. Check that a different key fails, `ssh -F forge.ssh -W 127.0.0.1:22 forge` fails, and the temporary session is gone.

### Rex for Mac

The app keeps its own list of hosts. A host added with `rex hosts add` works in a terminal and does not appear in the app. Open the command palette, choose **Add Remote Host** and enter `ssh://millwright@forge`, with the login name and your alias. The app uses the same OpenSSH configuration, so the pinned host key still applies.

## Add a phone or another device

Give each device its own key so one can be revoked alone. Every key has the same host administrator access as the owner key. Create the key on the device and copy only its public half. Millwright accepts Ed25519 and ECDSA P-256, which covers keys held in a phone's Secure Enclave. Start from the reviewed access configuration.

```sh
jq --arg key "$(cut -d' ' -f1,2 phone.pub)" '.deviceKeys.phone=$key' access.json > devices.json
millwright factory access forge --config devices.json
millwright factory access forge --config devices.json --approve ACCESS_DIGEST
```

Compare the fingerprint in the proposal with the one on the device. Device keys change in place. Tailscale stays signed in and Rex sessions keep running. Any other access change still requires withdrawal first. A factory allows up to five device keys. A factory with first-boot access cannot use them.

To revoke a device, remove its entry and approve the new proposal. This ends every open SSH connection, including yours, and Rex sessions continue. Then remove the device from the tailnet.

Rex for iPhone and iPad can create or import the SSH key and sign in to Tailscale. See its [settings](https://www.superlogical.com/rex/docs/reference/ios-settings). Add the host as `ssh://millwright@` followed by the approved Tailscale address. Compare the host key fingerprint with the pinned `hostKey` before trusting it. Test the first connection from the device itself. A ready status does not prove that a phone can connect.

## Maintenance and removal

For this component, review and apply withdrawal before replacing a key or changing networks. Keep an SSM recovery session available. Save any session work first. The withdrawal denies new owner logins, stops managed Rex and signs out the managed Tailscale node. Verify disconnection of any existing SSH sessions separately. Packages and protective firewall configuration remain. Check device records in the tailnet console.

```sh
millwright factory access forge --disable
millwright factory access forge --disable --approve WITHDRAWAL_DIGEST
millwright factory status forge
```

For unattended first boot, the original `sshKey`, `rex` and `tailscaleParameter` fields in the AWS registration remain available. Configure these instead of this later step. That path gives the new host read access to one reviewed SSM SecureString for one-use enrollment. See [host setup](aws-host.md#authority-and-dependencies). Both paths use the same package verification and socket restrictions. The host firewall permits only SSH into the factory through Tailscale, drops forwarding in both directions and blocks new connections from the host to peers. Tailscale SSH, DNS changes, subnet routes and exit nodes stay off.
