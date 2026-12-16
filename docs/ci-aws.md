# Optional AWS host for Linux CI

One stack creates a dedicated Ubuntu x86-64 host for GitHub Actions runners. Its first boot installs the host software and leaves GitHub registration inactive. It can be operated separately from a Millwright factory. No project workflow is edited. See [runner setup and trust requirements](ushr-host.md) before granting access.

## Choose the target

Start in a private operator directory outside all repositories. Use the existing [AWS discovery and identity checks](operator.md#choose-an-aws-target-when-placement-is-open) only with permission for the intended account. The example uses jq.

```sh
umask 077
millwright ci example aws | jq .result > runner.json
```

Replace the example fields before registering. Keep credentials in the authorized AWS CLI profile.

| Fields | Review |
| --- | --- |
| `profile`, `account`, `region`, `az`, `vpc`, `subnet` | Use an existing subnet in the chosen account and commercial region. The default expects private placement. Confirm the route table, DNS and outbound access to AWS APIs, Ubuntu packages, Snap, the pinned downloads and GitHub. The stack supplies no NAT gateway or VPC endpoints. |
| `publicIpv4` | Defaults to `false`. For a pilot with an approved [internet gateway route](https://docs.aws.amazon.com/vpc/latest/userguide/VPC_Internet_Gateway.html), set this boolean to `true` to request an ephemeral public IPv4 address on the primary interface. AWS [charges for the address](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/using-instance-addressing.html). It may change after stop and start. The stack allocates no Elastic IP and adds no inbound rules. |
| `ami`, `instanceType`, `storageGiB`, `slots` | Choose the inspected Canonical Ubuntu 24.04 amd64 image, compatible Nitro instance and enough capacity for concurrent jobs. Size the encrypted gp3 root disk for OS, images, caches and builds, at least 50 GiB. Termination deletes the root disk. There is no data disk or backup policy. |
| `bucket` | Use a private same-account, same-region bucket with public access blocked. The host can read one approved bootstrap object. |
| `target`, `label` | Use a repository in `owner/repo` form or an organization name. Select private repositories only. Choose a dedicated runner label. Treat routing labels as selectors, never as access controls. |
| `runnerGroupId`, `trustedRepositories` | For a repository use 0 and an empty list. For an organization select a non-default runner group and list the exact allowed repositories in `owner/repo` form. Verify the actual group restrictions before activation. |
| `githubParameter` | Leave empty to omit the parameter grant. For later activation specify one reserved Parameter Store SecureString path such as `/millwright-ci/build/app-key`, using the default `alias/aws/ssm` key. Store the parameter before activation. Never include the private key in the configuration. |

T3 and T3a hosts use [standard CPU credits](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/burstable-performance-instances-standard-mode.html) to avoid surplus credit charges. Sustained builds can slow to baseline CPU as credits run low. Check job duration and credit balance before increasing concurrency.

## Review and authorize

```sh
millwright ci init build --config runner.json
millwright ci prepare build
millwright ci inspect build
millwright ci plan build
millwright ci show build
```

Preparation may download dependencies. Inspection uses authorized AWS reads. Check the identity, current target, permissions, bootstrap and estimate in the proposal. Include network transfer, NAT or endpoints, storage, monitoring and continuing costs during idle time in the budget. The estimate does not enforce a spending limit.

Deploy only with explicit authorization for the reviewed target, costs and plan digest. The operator needs the applicable stack, IAM creation and pass-role, bucket and infrastructure permissions. Keep that authority off the runner.

```sh
millwright ci deploy build --approve REVIEWED_SHA256
millwright ci status build
```

Use `millwright ci steps build` to review the last saved status offline. Confirm its age before relying on it.

The stack `millwright-ci-build` reports `InstanceId` and `PrivateIp`. The subnet fixes the availability zone. Millwright pins the image ID intentionally, so a CDK portability warning about the fixed AMI is expected. The host downloads `millwright-ci/build/SHA256.tar.gz` with an expected bucket owner, checks its bytes against the approved SHA-256 before extraction and runs `ushr_bootstrap.sh`. The deployment digest binds the bundle to the proposal. The checksum alone cannot establish signer identity.

The [CloudFormation creation policy](https://docs.aws.amazon.com/AWSCloudFormation/latest/TemplateReference/aws-attribute-creationpolicy.html) waits up to 45 minutes for a successful bootstrap signal. Check stack events and cloud-init diagnostics on failure, including whether the host could reach its dependencies and signal endpoint. Review outstanding resources and costs before retrying. The EC2 status alarm has no notification destination by default. Configure an approved notification path separately. Check runner health and actual job completion independently.

## Isolate and activate

The instance has no inbound rules or SSH key. Public IPv4 requires explicit selection. Its security group permits outbound IPv4. Restrict egress and access to other workloads at the network boundary. The [Systems Manager host role](https://docs.aws.amazon.com/systems-manager/latest/userguide/getting-started-create-iam-instance-profile.html) can establish management channels, read the single bundle and signal its stack. It cannot deploy infrastructure. Limit operator access to privileged SSM commands.

When configured, the role already permits `ssm:GetParameter` on the single GitHub key path at instance creation. CloudFormation and first boot do not retrieve the key. Review all principals with [Parameter Store access](https://docs.aws.amazon.com/systems-manager/latest/userguide/parameter-store-setting-up.html), especially with the default key. [IMDSv2](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/configuring-instance-metadata-options.html) is required with a one-hop response limit. Bootstrap installs a packet filter to prevent unprivileged processes and forwarded job traffic from requesting metadata. Treat host access as privileged. Never admit untrusted workflows to this host.

After reviewing the GitHub App, its installation and repository access, preview activation. Use the actual numeric App ID.

```sh
millwright ci activate build --app-id 12345
```

Only after separate approval for the exact activation proposal, apply its digest and check the result.

```sh
millwright ci activate build --app-id 12345 --approve ACTIVATION_SHA256
millwright ci status build
```

Confirm the expected online runners and group in GitHub. Run a permitted workflow to verify execution. A workflow edit, broader access or removal of the stack requires its own authority.
