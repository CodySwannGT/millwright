# Dedicated ushr host

This host is a separate trust domain for approved private GitHub Actions workflows. Use the [CI provisioning guide](ci-aws.md) to prepare a dedicated Ubuntu 24.04 amd64 EC2 instance. Never install the bootstrap on a shared developer machine or a Millwright controller. The host, temporary runner storage, network and GitHub API operations can incur costs. Use only the authorized account and reviewed plan.

## What starts

First boot installs [ushr v0.2.18](https://github.com/paddo-tech/ushr/releases/tag/v0.2.18), checks the pinned Linux archive SHA-256 and individual binaries, and starts the local scheduler on loopback port 7080. It pulls the official [Actions runner](https://github.com/actions/runner/releases/tag/v2.339.1) by Linux amd64 manifest digest. A network-disabled container checks for the runner entry point and absence of the Docker socket and App credentials. No GitHub enrollment, hosted ushr account, workflow edit, App key retrieval or job dispatch occurs at first boot.

The agent stays disabled until activation. ushr's [scale-set source](https://github.com/paddo-tech/ushr/blob/v0.2.18/internal/source/scaleset/scaleset.go) requires a valid target on startup. After authorization it finds or creates the named GitHub scale set and can immediately run matching jobs. Choose an unused label unique to this fleet. Review existing workflows before activating. Use `runs-on: private-linux` for the example label. A label routes work. Repository and workflow policy govern access.

## Operator-owned GitHub App

With the client's approval, create a [dedicated private GitHub App](https://docs.github.com/en/apps/creating-github-apps/registering-a-github-app/registering-a-github-app). Disable webhooks. Do not add OAuth callbacks or user authorization. Generate its RSA private key and record the numeric App ID. This flow does not run interactive `ushr setup`. It checks these exact [upstream permissions](https://github.com/paddo-tech/ushr/blob/v0.2.18/cmd/ushr/setup.go) at activation and on every agent service start.

| Target | Repository permissions | Organization permissions | Installation |
| --- | --- | --- | --- |
| `owner/repo` | Metadata read, Actions read, Administration write | None | Select only that private repository. Use group 0 and an empty trusted list. |
| `org` | Metadata read, Actions read | Self-hosted runners write | Select exactly the private repositories in `trustedRepositories`, up to 100. |

Organization targets require a dedicated, non-inherited, non-default [runner group](https://docs.github.com/en/rest/actions/self-hosted-runner-groups) with selected-repository access, public access disabled and exactly the same list. Supply its numeric ID in `runnerGroupId`. If the account cannot create such a group, use one private repository. GitHub App Administration write is powerful. Install only on approved repositories and keep the App dedicated to this host.

Reserve the exact `githubParameter` path in the deployment plan. Leaving it empty provisions no enrollment permission. Store the PEM including line breaks in that AWS region as a Systems Manager SecureString using the approved default SSM encryption key. Use a secure administrative channel. Keep the value out of shell arguments, chat, user data, project files, logs and approval documents. Use `millwright ci activate` to preview and approve the App ID, target and parameter version. Approval authorizes registration and matching jobs. The SSM host role can read the named parameter. Limit root and SSM access to trusted administrators.

## Runtime boundaries

The root setup process reads the approved [parameter version](https://docs.aws.amazon.com/systems-manager/latest/APIReference/API_GetParameter.html) and checks App identity and scope before starting the agent. Only the executing agent receives a private runtime key file. Its system account has Docker access and must be trusted as an administrator. A separate account runs the keyless controller. Both management endpoints stay on loopback. The host retains an activation record and key fingerprint under root control. The private key is staged under `/run` and removed when the unit stops.

Runners use a dedicated bridge. Metadata, private IPv4 ranges, IPv6 forwarding and access to host services are blocked for the bridge. Enforce egress separately at the network boundary. The driver has no Docker socket, device, extra group or build-cache mounts. ushr may share public action archives read-only. Docker-based actions, service containers and nested Docker builds that rely on the host socket will fail. The host daemon and privileged administrators can see runner registration arguments. Ordinary jobs cannot administer that daemon.

Only route trusted jobs. Restrict workflow edits, fork pull requests, action versions, secrets and workflow permissions. A container is not a VM boundary. Do not run untrusted submissions here. GitHub owns ongoing routing decisions. Access checks run on activation and service startup, so stop intake before changing repository visibility, App access, runner groups or workflows. Do not broaden an active group's access.

## Verification and maintenance

`millwright ci status` invokes the root status helper over SSM. It reads local evidence without fetching a key or calling GitHub.

* `host_ready` checks the local controller, tools, runner image, Docker network and guard. `activated` records enrollment authorization.
* `job_ready` also requires a running agent, a recent scale-set listener poll, a live controller heartbeat, the configured slot count and no disk hold. It does not imply a free slot or a passing workflow.
* `completed` reports success of the most recent completion observed in the current agent session. The agent monitor discards raw output and retains only timing and outcome markers. Check the specific approved canary run in GitHub before relying on the host.

For approved maintenance, stop scheduling and drain in GitHub. Check running jobs and `docker ps --filter label=ushr=runner` from an authorized root SSM session. Disable the service with `systemctl disable --now ushr-agent.service` after draining. For rotation, create a new key for the same App and a higher version of the same SecureString. Preview and approve activation again. Verify a canary before revoking the old key. Replays with changed App IDs, replaced key bytes at the same version, or older versions fail. Disabling the unit does not revoke a GitHub installation or remove its scale set. Revoke keys and grants and retire the group separately with owner authorization. Review upstream runner expiration and security notices regularly. Refresh the pinned release and image through an approved deployment.

To run local tests, use `cd tests && python3 -B -m unittest -v test_ushr_host`. For the additional offline binary check provide `USHR_TEST_RELEASE` pointing to a previously downloaded `ushr_0.2.18_linux_amd64.tar.gz` and a local amd64 Ubuntu 24.04 Docker image. This test boots the real loopback controller and checks both agent target forms up to missing credentials with networking disabled.
