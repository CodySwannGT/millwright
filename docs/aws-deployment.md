# Deploy a factory and CI independently

Start from the [operator workstation](operator.md). An existing Mac factory can use Linux CI in AWS. An AWS factory can use ordinary GitHub Actions with no ushr installation. No CI host needs a coding agent subscription. Deploy only the components that are useful.

> Inspect our authorized AWS and GitHub setup. Prepare separate proposals for a factory and a private CI runner. Reuse suitable accounts and networks. Show the expected bill, permissions and verification plan. Leave workflows and dispatch unchanged.

## Find the right scope

Use [discovery](operator.md#choose-an-aws-target-when-placement-is-open) with an expected account ID. Keep inventory permissions separate from the workload profiles. Limit access to one trust domain per host. In an organization, dedicated member accounts can isolate identity, budgets and failure domains. Existing member accounts can skip account creation. Use the approved regions and exclude retired targets.

Run [ci baseline](ci-baseline.md) on an authorized repo to see how the current service performs. Compare representative job types, repeated work, failures, queue delays, concurrency and total cost including idle hosts. A two-slot pilot may queue jobs that run simultaneously on GitHub. Keep the hosted workflow and its required checks working until there is evidence to switch. GitHub [queues unmatched jobs](https://docs.github.com/en/actions/reference/runners/self-hosted-runners#routing-precedence-for-self-hosted-runners) rather than falling back automatically.

Use a protected workstation directory outside Git and `umask 077`. The operator stores the local factory registration under `~/.millwright-operator/NAME`. Separate hidden directories `.account`, `.foundation` and `.ci` contain the other registrations. Back up the private registry. Plans include resource names, account IDs and, for Account Factory, email addresses. Names use lowercase letters, digits and internal hyphens, 2 to 32 characters. The CLI returns JSON. Inspect `ok` and read `result` for a success. A digest binds the reviewed plan. It never grants permission by itself.

## Optional Control Tower accounts

Only use an authorized [Account Factory](https://docs.aws.amazon.com/controltower/latest/userguide/account-factory.html) administrator in the landing zone home region. Check account quota, account ownership, billing, contact addresses, SSO administrator and existing access. Use a unique, monitored account email for every new member. Creating an AWS account is persistent, can grant administrative access, and can incur charges immediately. This operator targets a single standard Service Catalog Account Factory product, launch path and active artifact in the management account. For customized portfolios use the client's provisioning process instead.

Example private input for one new member follows. Replace every value with approved data.

```json
{"profile":"inventory","account":"123456789012","region":"us-east-1","ou":"ou-abcd-12345678","email":"cloud+factory@example.org","ssoEmail":"admin@example.org","first":"Example","last":"Operator"}
```

```sh
millwright account plan team-factory --config account.json
millwright account show team-factory
# Only after approval of that account, administrator and cost
millwright account deploy team-factory --approve ACCOUNT_SHA256
millwright account status team-factory
```

Review the OU, administrator, product, account name and emails. The operator checks for existing member names and root emails, verifies OU enrollment and uses a stable Service Catalog request token. After submission poll status until the record succeeds and the correct parent and actual account enrollment are verified. If interrupted use the same registration and digest. Inspect Service Catalog records, Control Tower and Organizations before taking further action on a failed or ambiguous request. A failed record may already have allocated an account. Status reports the latest product record separately from the member, parent and baseline. If enrollment succeeded, verify the original name, email, OU and SSO parameters against the member. Where supported, reconcile the existing product through Service Catalog using those unchanged values and a short update token. A product in ERROR may reject updates even after successful auto-enrollment. Preserve the record, check the actual baseline and contact AWS Support before any operation that could unenroll a live account. Verify the product is AVAILABLE and the baseline is in sync. Never create a replacement blindly. Repeat with a separate name and email for CI if appropriate. No move, access change to existing accounts, or account closure is performed.

## Network and hosts

Select a workload profile in the new account through the client's normal access process. Confirm the actual role and permissions. Verify the account using `millwright factory discover --scope identity --account EXPECTED_ID --region REGION --profile PROFILE`. Inspect existing networking, routing and bucket policies first. If needed, create an [optional foundation](aws-foundation.md) in each workload account. The foundation plan checks the zone and obtains current NAT and public IPv4 pricing. It installs the locked CDK dependencies locally. Approval covers continuous NAT, IP, storage, bandwidth and monitoring costs. The host plans price compute and disks separately. Include backups, security services, subscriptions and tax when assessing the total.

For low utilization, compare direct IPv4 with private egress. Setting `publicIpv4` to true on both the foundation and its host skips NAT and Elastic IPs. Each host gets one temporary public address and no inbound rules. Keep subnet auto-assignment disabled. Check client policy first. Burstable T3 and T3a hosts use standard CPU credits by default. Expect throttling after sustained CPU use: once the saved credits are spent, the host runs at its baseline, 20% of each vCPU on a `t3a.medium`. A throttled host can fail its health checks and roll back a working release. Set `"cpuCredits": "unlimited"` to let it use more. AWS then bills CPU use above the baseline per vCPU-hour, and the plan states the most this can add in a month. The stack adds an alarm that fires when surplus credits are charged. Changing the mode does not restart the host.

After foundation creation, the following example combines its outputs with the target profile and an inspected Canonical image. Verify that the instance type is offered in the selected AZ. Use the intended workload profile for both discovery and operation.

```sh
millwright foundation status work | jq -e '.result | {account,region,az,vpc,subnet,bucket}' > network.json
millwright factory discover --profile work --region us-east-1 --account TARGET_ID > inventory.json
millwright factory example aws | jq -e --slurpfile net network.json --slurpfile aws inventory.json '
  select($aws[0].ok and $aws[0].result.account == $net[0].account and $aws[0].result.region == $net[0].region)
  | .result + $net[0] + {profile:"work",ami:$aws[0].result.ami}' > factory.json
```

For CI repeat using its own account and network and `millwright ci example aws`. Verify all fields, especially the repository scope and reserved GitHub key path. Each component has its own init, prepare, inspect, plan, deploy, status and steps. Inspect the IAM policies and synthesized template, not just the price. Host approval does not authorize a GitHub App, new sign-in, project ingestion, secrets transfer, model usage or autonomous dispatch.

- Follow [factory deployment](operator.md#prepare-a-proposal). Check actual storage, recovery, worker qualification, restart, integrations and mission evidence.
- Optionally [configure private access](factory-access.md) with `millwright factory access` after the first live status. Keep it independent of CI and the gateway.
- Follow [CI deployment](ci-aws.md). Confirm host health before granting GitHub access. For qualification, use an approved private canary repository with a new unique label. After explicit enrollment, run a minimal permitted workflow on that label. For a pilot on an existing repository, use a unique orphan branch containing only the approved one-job workflow. Restrict its push trigger to that branch, set `permissions: {}`, omit checkout and secrets, and verify the absence of host credentials and sockets. Verify the job's actual runner, completion and cleanup. Recheck after a separately authorized restart. Restrict self-hosted access to trusted repositories. Keep public pull requests on GitHub-hosted capacity.

## Change a deployed host in place

To preview a CPU credit change for an existing AWS factory, put the proposed configuration in a separate file and run `millwright factory plan NAME --config CHANGED.json`. Only `cpuCredits` can change in place. A different change requires a new host. The plan keeps the original package and startup script, compares the live template and credit mode, and lists the credit setting and any surplus-credit alarm change. Read back this exact proposal with `millwright factory show NAME --update`. Check the monthly estimate and obtain authority for the change and its cost before using the plan digest.

Run `millwright factory deploy NAME --approve PLAN_SHA256` with the approved digest. The operator needs to read stack events, templates, change sets and EC2 credit specifications. CloudFormation can remove other proposals on the same stack. Coordinate a single writer for that stack. The command lists change sets before preparing an update and again before execution. It stops on an incomplete list or another pending proposal. Before execution it checks the resources, properties, template and running host again. It refuses replacements. It records success after the approved stack operation completes, the instance and volume still match, and the deployed template and EC2 credit mode agree with the plan.

After an interruption, repeat the same approved command. The operator keeps the existing plan while an update is pending. Once execution has been recorded as attempted, a retry can only inspect the result and finish saving the local configuration. If the change set still reads as available, the command reports `execution_unconfirmed_inspect_change_set`. This can be a delayed observation. Inspect the stack events and the original change set with the operator before taking further action. Keep the local files intact and avoid issuing another update.

For a failed stack, inspect CloudFormation events and retained resources. Keep the receipt and request token. Do not reapply a changed plan to the same registration. There is no automatic destruction. Budget for ongoing resources until their authorized removal is independently confirmed.
