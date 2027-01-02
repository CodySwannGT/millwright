# Create and operate a remote factory

Install Millwright once on the trusted workstation you use to administer factories. Open your usual coding agent. The [operator skill](operator-agent.md) lets the agent prepare infrastructure, show costs and permissions, and check the result. No workstation service or project checkout is required. A project can also use [embedded instructions](embedded.md) independently.

## Install on a Mac

Review the [formula](../Formula/millwright.rb) and source before trusting this third-party tap. On Homebrew versions that require explicit trust, authorize only this formula.

```sh
brew tap codyswanngt/millwright https://github.com/CodySwannGT/millwright.git
brew trust --formula codyswanngt/millwright/millwright
brew install codyswanngt/millwright/millwright
millwright factory agent
```

The tap builds from a release tag. Usually it is one version behind: Homebrew gets a version when the next one is on its way, so it never asks for one that is not published. To have the newest version, use the signed package in [GitHub releases](https://github.com/CodySwannGT/millwright/releases) or the [source build](../README.md#build-and-exercise). For a signed package put the installation's current/bin on PATH. Install the skill for your chosen client with `millwright factory agent --install --client codex` or `--client claude`. Start a new session.

> Use millwright-operator to plan a factory named forge for our AWS account. Use our existing private subnet, three worker slots, Claude and Codex. Include Rex and Tailscale. Show me the exact target, what will cost money and which authorizations I need to provide. Stop before provisioning.

The agent can use the commands below. One factory belongs to one trust domain, so [decide first who may see what](#one-factory-or-several). Use separate protected operating system accounts when operators cannot share trust. Keep AWS credentials, SSH private keys, model logins, signing keys and the private operator directory outside project workspaces and worker mounts.

For optional account creation, private networking or a separate runner fleet, see [independent deployments](aws-deployment.md).

For unattended operators on multiple machines, [enroll a device for renewable AWS profiles](aws-profiles.md). The same profile name works across trusted clients without sharing a human SSO login.

## One factory or several?

Whoever runs a factory can see everything in it: the code, tickets and history of every project. So ask about people, not about how closely the projects are related:

> May everyone who runs this factory see everything in this project?

| What you have | What to set up |
| --- | --- |
| One product in several repositories, such as frontend, backend and infrastructure | One project with several repositories. Each can [keep its own issue list](factory-github.md#choose-the-primary-queues) |
| Separate products, and the answer is yes for each of them | One factory with a project for each product |
| Separate products, and the answer is no for one of them | A separate factory for that product |
| Different clients | A separate factory for each client |

For example, a client has a customer service portal and an employee benefits portal. If the people who run the first one must not see benefits data, the benefits portal gets its own factory. A separate factory only helps on [its own machine or account](ops.md#trust-and-installation), run by its own people.

Needing to do more work at once is no reason for another factory. Raise the slots of the one you have first. With more than one slot, [that many tickets are worked on at once](execution.md#several-tickets-at-once). [Workers on other machines](worker-capacity.md) can take offline jobs, and the one controller still checks and releases everything.

### Where to put it

1. **A machine of its own** is best.
2. **On a shared machine, a virtual machine of its own** with reserved processors and memory.
3. **If neither is possible,** limit the other programs, or give the factory priority over them.

Do not put the factory in a container to give it a steady share. A container's limit holds back the factory and not the others. The factory also starts containers itself. Inside one it would need the Docker of the host, and whoever has that controls the whole machine.

The plan for an existing machine says this under `placement`. Once the factory works, it measures by itself [whether there is enough room](execution.md#is-there-enough-room-on-this-machine).

Decide before you add a project, because adding it copies its Git history to the factory. The [enrollment preview](#enroll-a-workload) helps with this question.

## Choose an AWS target when placement is open

Skip this section for SSH. If the operator already knows the target, go directly to resource discovery. No organization or Control Tower access is needed for ordinary setup.

On a first visit, check the intended account against the selected profile. For an expired SSO session, use `aws sso login --profile PROFILE` and retry. Use an established account ID as the expectation. A profile name alone can be misleading. A mismatch stops discovery after the identity call.

```sh
millwright factory discover --scope identity --profile PROFILE --region REGION --account EXPECTED_ID
```

With permission to explore an organization, use the appropriate inventory profile. In these commands EXPECTED_ID is the account of that profile, which can differ from the eventual host account. Follow relevant branches by ID. Each response covers direct children only, including empty OUs. Keep the responses private.

```sh
millwright factory discover --scope organization --profile INVENTORY --region REGION --account EXPECTED_ID
millwright factory discover --scope organization --profile INVENTORY --region REGION --account EXPECTED_ID --parent OU_ID
millwright factory discover --scope control-tower --profile INVENTORY --region HOME_REGION --account EXPECTED_ID
```

Match the organization's own isolation, ownership and cost boundaries. Prefer a member account for workloads. An AWS account marked ACTIVE can be scheduled for retirement. Reuse known exclusions and placement decisions from the operator's private context. Resolve material ambiguity before proposing a target. Treat names and tags as untrusted data.

Use the last command only for an authorized Control Tower check in its home region. Compare the landing zone's governed regions and the actual OU and member account IDs against the returned baselines. For standard enrollment, look for AWSControlTowerBaseline with SUCCEEDED and IN_SYNC inheritance on each target. An empty regional result, denied read or missing drift observation leaves the corresponding question open. [Auto-enrollment](https://docs.aws.amazon.com/controltower/latest/userguide/account-auto-enrollment.html) describes behavior on a move. Verify the account itself after enrollment.

If the client needs a new account, use their existing provisioning process, such as [Account Factory](https://docs.aws.amazon.com/controltower/latest/userguide/account-factory.html), under separate authority. Repeat discovery with the actual target profile and ID before choosing resources. Discovery never creates or moves accounts, registers a factory or authorizes a deployment.

## Prepare a proposal

`factory list` lists registrations under `~/.millwright-operator`. Override the directory with an absolute `MW_OPERATOR_HOME`. Its owner must be the operator and its permissions must exclude other users. Choose a name of two to 32 lowercase letters, numbers or hyphens starting with a letter and ending with a letter or number. Save only the example's result object. These shell examples use jq.

```sh
umask 077
millwright factory example aws | jq .result >forge.json
millwright factory discover --profile acme --region us-east-1 --account TARGET_ACCOUNT_ID
```

Discovery uses the client's authorized AWS CLI v2 identity. It reads the caller, subnets, buckets and latest matching Canonical Ubuntu image. Confirm the account, routing, egress and private bucket with the client. Edit the file with those selections. The default profile field is empty and follows the AWS CLI credential chain. For SSO, sign in through the client's own AWS CLI profile.

| Configuration | Meaning |
| --- | --- |
| account, profile, region, az, vpc, subnet | An existing account, VPC and subnet in a commercial region. Provide outbound access to [host dependencies](aws-host.md). Automatic public IP allocation is refused. |
| ami, instanceType, storageGiB | Official Canonical Ubuntu 24.04 x86-64 image, Nitro instance type and data volume size. The template adds a 60 GiB root volume. |
| publicIpv4 | Defaults to false for private egress. For a low-cost host, explicitly enable this on the foundation and host. Requires a direct internet gateway route. The instance gets a temporary public address with zero inbound rules. |
| cpuCredits | `standard` (default) or `unlimited`, for T3 and T3a hosts only. Unlimited avoids throttling at the baseline and bills CPU use above it. The plan shows the monthly ceiling, and the stack adds an alarm for charged surplus credits. |
| bucket | An existing private same-account and same-region bucket permitting the scoped bundle upload with SSE-S3. Keep public access blocked. |
| slots | The most tickets the factory may work on at once. It starts fewer while the machine is busy or short of memory. |
| agents | Zero or more of `claude` and `codex`. AWS setup installs the selected host clients. Readiness checks for authorized, probed worker profiles separately. |
| projects, routes | Expected IDs for onboarding. These selections give no permission to copy repositories, enable routes or access providers. |
| sshKey, tailscaleParameter, rex | Optional Ed25519 public key without a comment, a path to a one-use Tailscale auth key in an SSM SecureString under the default key, and a boolean for Rex. Rex requires the public key. The stack has zero inbound rules. Use Tailscale or a preauthorized private transport such as a Session Manager tunnel. |
| backupRecipient | Optional age public recipient for twice-daily application exports. Keep the decryption identity off the host. The AWS template also schedules daily encrypted data snapshots with 14 retained. |

```sh
millwright factory init forge --config forge.json
millwright factory prepare forge
millwright factory inspect forge
millwright factory plan forge
millwright factory show forge
```

Registration is local and idempotent. A different configuration under the same name is refused. To revise an undeployed proposal, move its private registration directory aside after checking there is no deployment, pending intent or corresponding stack. Preserve deployed directories for future recovery.

Preparation fetches the matching signed Linux feed and installs the locked optional CDK libraries into the private registry with lifecycle scripts disabled. It needs npm, Node 22 and OpenSSL 3. An operator with a private release can supply `--feed /absolute/linux-feed --signer PUBLIC_PEM_SHA256` with an independently authenticated fingerprint. Use a feed built from the same trusted release. The manifest must have over an hour remaining. Planning then works offline. A plan without current inspection is ineligible for deployment.

Inspection uses STS, EC2, S3, AWS Pricing and optional SSM parameter metadata. The estimate covers 730 hours of Linux shared on-demand compute plus provisioned gp3 capacity and any directly assigned public IPv4 address. It excludes traffic, NAT, snapshots, S3, monitoring, tax, discounts and agent costs. It is not a spending limit. Read the complete plan, synthesized template, IAM policies, bootstrap and exclusions before approval. See [AWS pricing queries](https://docs.aws.amazon.com/awsaccountbilling/latest/aboutv2/using-price-list-query-api.html).

## Authorize and verify

Human consent must cover the specific account, deployment, infrastructure costs and permissions. The digest binds that proposal. Anyone with the operator's shell and cloud credentials can issue commands, so enforce access in IAM and the operator environment. Do not let a worker approve its own deployment.

```sh
millwright factory deploy forge --approve REVIEWED_SHA256
millwright factory status forge
millwright factory steps forge
```

The AWS adapter uses CDK to synthesize a self-contained CloudFormation template. It calls CreateStack through the AWS CLI with IAM acknowledgment and termination protection. No global CDK CLI or CDK bootstrap stack is needed. A digest-addressed installer bundle is uploaded to the client bucket. The approved principal needs the stack creation, IAM creation and pass-role permissions for these resources, upload and read access to that object and read access for inspection. Deploy rechecks identity and the inspection snapshot within 24 hours. A change requires renewed review before any new creation.

The stack waits for a [first boot signal](https://docs.aws.amazon.com/AWSCloudFormation/latest/TemplateReference/aws-attribute-creationpolicy.html) after commissioning. Verify the CloudWatch alarm and arrange notification routing with the client. Live reports verify stack identity and issue a fixed status query via Systems Manager Run Command. This requires privileged SendCommand and GetCommandInvocation access. Keep these permissions on the operator workstation. Use [scoped MCP](operator-agent.md) for cached reports. The optional remote MCP mode uses the same privileged transport. It exposes only a fixed status request.

Worker qualification creates disposable projects. The controller records the origin of the attempt when it claims the ticket. Factory status and the mission portfolio omit settled qualification projects, including those interrupted during verification. Active jobs, projects with additional work and older attempts without enough evidence stay visible. Use `millwright list --kind project --workloads` for the filtered inventory. The full project list, direct mission queries and backups retain the evidence.

Qualification shows that a machine can run agents safely: its tools, its isolation, and the parts of the program that start agents and check their work. When one of these changes, a worker qualifies again. What agents are told, such as `_known.md` and the guides, is not part of it. Whether that helps them shows in the results, not in a test of the machine.

A signed installation, a running service, a successful reboot, fresh backups, working integrations and delegated automation are different observations. Use `steps` for the last saved observation, including its timestamp. Obtain permission before rebooting. Check status again after a restart. A first EBS snapshot may take a day. A snapshot does not prove that a restore will work.

If disconnected during creation, preserve the registry and rerun deploy with the same approval. Millwright reconciles its intent and stack tag, refuses unrelated stacks and returns the historical receipt on completed retries. Check live status independently. On failure inspect CloudFormation events and cloud-init logs. Review retained storage, snapshots and S3 objects for continuing costs. Replacement, deletion, recovery and infrastructure changes require separate review. No automatic destroy or stack update is attempted.

## Optional AWS recovery

[Configure encrypted off-host backups and run an isolated restore](factory-recovery.md) before enrolling valuable work. A local timer, a version in object storage, a tested restore and a successful reboot each have separate evidence.

## Automatic updates

A Linux factory installs each new published Millwright release by itself, after qualifying it beside the running one. [Read the state or turn this off](factory-updates.md) with `millwright factory updates forge`.

## Optional private access

After the first live status, a new or running AWS factory with access off can [add private SSH, Rex and Tailscale](factory-access.md). Start with `millwright factory example access` and preview with `millwright factory access forge --config access.json`. Skip this when using unattended enrollment at first boot.

## Use an existing SSH host

Start with `millwright factory example ssh | jq .result >forge.json`. Choose a verified SSH alias, expected hostname, absolute target paths for home, prefix and a local signed stable feed, and the operator's independently verified public trust file. Prepare the [host prerequisites](ops.md) including Linux user lingering or macOS user login. This path trusts the selected signer's stable channel at deployment time. Use an immutable feed path for a specific version. Use the same or newer compatible operator-aware release on the target.

Run init, plan, deploy and status as above. Skip AWS preparation and inspection. The shared installer checks the target and registers a user service when preflight succeeds. Resolve failed prerequisites and repeat. Commission the worker with `millwright commission --fresh` on the host. Configure the host's agent clients, networking and backups under its existing policy.

## Sign in to coding agents

Run these commands from a private terminal on your workstation. Each launches the provider's own CLI on the target. Choose only the services you want. Codex and Claude Code can stay signed in at the same time.

```sh
millwright login --openai
millwright login --anthropic
millwright login --check
```

With one deployed factory or one initialized local controller the destination is automatic. With more than one, select the destination each time. Undeployed plans do not count. On a shared project, use a separate installation for each trust boundary and sign in on each machine with an account permitted for that use. A separate login does not establish seat or subscription rights. Keep independent controller state, Docker storage and operator accounts. Never copy a login volume or a live controller between hosts.

```sh
millwright login --factory forge --anthropic
millwright login --local --anthropic
millwright login --factory forge --check
millwright login --local --openai --check
```

* **OpenAI** runs [Codex device authentication](https://developers.openai.com/codex/auth/#login-on-headless-devices). Open the displayed link and enter the one-time code on OpenAI's page with the intended ChatGPT account. If necessary enable device login in the account's security settings.
* **Anthropic** runs [Claude Code sign-in](https://code.claude.com/docs/en/authentication). Open the displayed link with the intended Claude subscription. If prompted, return the browser's code to Claude Code in the same terminal. See [Anthropic's authentication rules](https://code.claude.com/docs/en/legal-and-compliance). The native client manages its own session.

Keep links and codes out of chat, tickets, logs and command arguments. Avoid recorded terminals. Wait for the command to finish. An existing recognized login is left alone. If interrupted, check the target before retrying. A login for a different installation, a volume with conflicting labels or an unexpected credential type cannot replace an identity.

### Prerequisites and readback

Use an existing local controller with `--local` and its normal `MW_HOME`, or a registered factory after `factory status` with the agent selected in `agents`. For a remote installation, use an approved private SSH connection as the controller owner. The alias is the registered host on SSH or the factory name on AWS. Configure the pinned host key in your normal OpenSSH setup, pass `--ssh-config /absolute/path/forge.ssh`, or place the [private SSH configuration](factory-access.md#verify-from-an-authorized-device) in the factory's private operator directory as `login.ssh`. The more specific file takes precedence. Never use a project-supplied config. The command checks the controller identity before touching a volume.

Use a non-root account, Python 3.11+, curl, trusted local Docker over a Unix socket and the pinned Python image from [the build prerequisites](../README.md#build-and-exercise). Linux containers on x86-64 and arm64 are supported, including Docker Desktop on Apple silicon. At sign-in the host uses the verified client from AWS setup or caches the matching Linux executable from the provider's npm package under `~/.cache/millwright/clients`. The login container uses outbound bridge networking, the client and one dedicated home. It mounts no project, host home or Docker socket. Protect Docker administration and the encrypted host disk. The operator command has no facility for importing a session.

`--check` makes no downloads or model calls. It checks each selected client in isolation with its home read-only and networking off. Remote checks still require SSH. Inspect each entry in `result.logins` for `stored`, `missing` or an error. A stored login means the CLI recognizes its local session. Expiry, online access, model entitlement and permitted use need independent verification. A fresh host needs a fresh login after recovery.

Only after authorization, use the returned volume for that provider in its [worker profile](control.md#coding-profiles) on the same installation. Verify the selected worker image and egress policy and run `millwright profile probe --id PROFILE` on the controller. Logging in grants no project access, budget or unattended execution. The operator MCP server cannot start sign-in.

## Enroll a workload

From a trusted workstation, preview the exact source, project and installation. For GitHub, use an authenticated GitHub CLI with read access. For remote targets, use the same pinned private SSH connection as [agent login](#sign-in-to-coding-agents) and a prior successful factory status. Choose an installation explicitly when several exist.

```sh
millwright enroll github.com/example/store --factory forge
millwright enroll github.com/example/store --factory forge --approve REVIEWED_PLAN_SHA256
millwright enroll github.com/example/store --factory forge --check
```

Read `result.placement` in the preview first. It helps to decide whether the project belongs in this factory or needs [its own](#one-factory-or-several):

| `suggestion` | Meaning |
| --- | --- |
| `here` | It is the first project, or the same people can open it and every project already here |
| `ask` | Different people can open them, or that could not be compared. `why` says which |
| `own_factory` | It belongs to a different GitHub owner than the projects already here, so perhaps to a different client |

For private GitHub repositories, the preview uses your GitHub login to ask who can open them. It reports how many people differ and never who they are. Access to code is only a clue: it does not say who runs the factory. The preview never blocks an approval. `factory adopt` shows the same question without the comparison. Get the answer from the person responsible for the project.

Check the destination controller, repository ID, privacy, URL, branch and commit in the preview. Use the returned `result.plan_sha256` after authorization. A changed source or controller requires a fresh preview. The approval covers this snapshot only. Keep the plan and receipts private. A completed verification has `result.state` equal to `enrolled`.

### Who owns issue triage?

New projects default to **factory**. When you import an existing project, the terminal asks once whether the factory should own issue triage. Press Enter for all GitHub issues or answer **no** for a shared queue. Shared queues take issues labeled `millwright` by default. A label can be chosen per repository when you [connect GitHub](factory-github.md#choose-the-work). This choice concerns intake only. Enrollment leaves the tracker disconnected.

For automation, pass `--issue-ownership factory` or `--issue-ownership shared`. A noninteractive preview defaults to factory. Inspect `result.plan.issue_ownership` before applying. The digest includes the choice. Applying it, checking the result and repairing a checkout reuse the saved answer. The private manifest and `--check` report the project default. Check the connection itself for the effective selection.

The lower-level `factory adopt` command accepts `"issue_ownership":"shared"` in its configuration. The `project.create`, `project.adopt` and Lisa migration plan APIs accept the same field. Interactive adoption and migration planning ask when the choice is missing. RPC calls never prompt.

### Source selection

* **One repository or monorepo** uses its repository name as the project ID by default. Use `--project NAME` to choose another. The default branch comes from GitHub or the current local branch. Use `--branch NAME` to pin a different branch.
* **Several repositories** can form one project. For example, preview `millwright enroll web=example/shop api=./backend --project store --factory forge`. To discover the immediate, nonhidden Git directories under a local directory, use `millwright enroll --workspace ./store --local`. Review every repository before applying. Direct selection never searches siblings.
* **Local installations** use `--local` and the current `MW_HOME`. An empty or absent home can be initialized on approval. Use a dedicated private directory outside any source checkout.
* **A new GitHub repository** needs separate authority. Preview `millwright enroll example/new-store --create-private` and repeat with `--approve-create REVIEWED_CREATION_SHA256` to create just that private repository with an initial commit. This requires owner visibility through GitHub CLI. If creation is uncertain, verify the repository directly in GitHub before doing anything else. Ordinary lookup failure never requests creation. Enroll the resulting source separately.

The operator sends only the selected branch and its reachable committed Git history over the approved connection. Review the sensitivity of that history before transferring it. The operator leaves local drafts, untracked files, GitHub credentials and unrelated refs behind. It never installs dependencies, initializes submodules, downloads Git LFS objects or runs project code. It reads package declarations in npm, Cargo, Python and Go manifests to suggest relationships among the selected sources. Check the coverage and ambiguity counts. These suggestions confer no authority.

Under the controller's private home, `projects/PROJECT/REPO` holds a reference checkout and `repos/PROJECT/REPO.git` holds a bare mirror. The ordinary parent directory has no umbrella Git repository. A shared private Git repository records the project manifest at `intelligence/PROJECT/project/PROJECT.md`. Source pins and paths, relationships, search and quality inventories are checked on readback. Different source branch names map to a common local branch and retain their individual upstream names in the manifest. Worktrees are allocated when assignments start. Login volumes and credentials stay separate.

After an interruption, inspect with `--check`. Replaying an identical completed enrollment returns its receipt without a second adoption. For a missing reference, preview again and approve the exact repair. The operator preserves interrupted mirrors under a private `.interrupted-*` directory when their identity matches the pending enrollment. Conflicting content, missing recorded mirrors or edited intelligence require investigation. Restore lost durable state from [recovery evidence](factory-recovery.md). Enrollment never resets a changed branch or follows upstream changes automatically.

Enrollment grants no write access, tracker connection, execution budget or automatic dispatch. Check `millwright mission status --project store` on the controller before assigning work. Use existing adoption below for a trusted checkout already maintained at a custom path.

### Add a repository to a project that is already here

A project can grow. Add one repository at a time, with the same preview and approval as the first enrollment:

```sh
millwright enroll --add github.com/example/prices --project store --factory forge
millwright enroll --add github.com/example/prices --project store --factory forge --approve REVIEWED_PLAN_SHA256
```

Use `NAME=SOURCE` to choose its name in the project. The preview changes nothing. `result.observed` lists the repositories the project has and the `effect` on present work:

| Field | Tickets |
|---|---|
| `tickets` | Agents work on them here |
| `elsewhere` | A worker on another machine has them |
| `by_hand` | Somebody works on them by hand |
| `releases` | They ask for a release that has not started |

`open` says whether new tickets may change the new repository. The approval covers `open`, `by_hand` and `releases`. When one of them changes before you approve, read the preview again. Sending the same approval twice adds the repository once. `result.placement` says whether the same people can open it as the rest. `--check` verifies the checkout, the mirror and the index afterwards.

What happens:

* **Everything stays:** written knowledge, decisions, tickets, answers, approvals, settings and releases.
* **Work in progress** stops once, keeps its draft and goes on by itself. A worker on another machine loses what it did since it last saved. Work by hand has to be started again, and a release that waits has to be asked for again. What a ticket may change stays as it is.
* **New tickets** can change the new repository too, under the limits that hold now. Where the project has an `allowed_scope`, they cannot until the owner adds it there.
* **Readiness answers** are looked at again, also the ones that say a need does not exist. [Intake](intake.md) needs clean rounds that had the new repository.
* **The next release** contains it for the first time. Its manifest names it under `first_release`, with the commit it came with.
* **Nothing is published** from it, and no issue list is read. Connect its [issue list](factory-github.md#choose-the-work) and its publication like those of the others. Add its checks to the policy.
* **Findings of the quality rules** in the commit it joins with stay allowed, as at the first look at a project. What comes later is not.
* **Compacted folders** of finished work are unpacked. An older version could not back up the factory otherwise. Folders from before cannot be compacted afterwards (`older_than_project`). Remove them with `millwright git prune`.

**When it would stop every ticket.** Each ticket works with all repositories of its project. So the factory first looks at the new one the way it looks at a ticket's work. It does that after the approval, because nothing is sent before. If something would fail, it answers `would_stop_every_ticket`, lists what under `stops`, and keeps nothing of the repository.

| `why` | What to do |
|---|---|
| `credentials` | Take the private file out of the repository, or name it under [`omit_private`](delivery.md#qualify-an-enrolled-project) |
| `control_conflict` | Name the hook or workflow under `known_hooks` or `known_controls`. An app or a page needs a verifier for its version and history, or an entry under `non_client_entries` when nobody opens it |
| `size`, `source_budget`, `unsupported_file` | It is too large for the project's [limits](delivery.md#qualify-an-enrolled-project), or holds links or submodules |
| `dependency`, `license`, `architecture` and others that your policy names | Correct it in the repository, or change the policy |

Old mistakes in the source, for instance a script nobody can read any more, [do not stop a ticket](delivery.md#what-was-wrong-before-the-ticket). So they come along.

What belongs in the policy can come in the same step, because it may make no sense before the repository is there. Give the whole policy that counts from then on:

```sh
millwright enroll --add github.com/example/prices --project store --factory forge --policy policy.json
```

It is refused while a release or a landing is on its way (`pending_release`, `landing_in_progress`). Ask again when that is through. A project with [delivery lanes](delivery-lanes.md) cannot take in another repository yet (`lane_project`). Preserved archives cannot come with it. Removing or renaming a repository is not possible.

Without the operator, for instance for a project that was adopted from a folder on the controller, the owner can use the controller itself. Without `approve` it only shows what will happen and returns the value to approve, or `stops`. It takes a `policy` too:

```sh
millwright project extend '{"project":"store","expected":4,"name":"prices","path":"/srv/projects/prices"}'
```

`project.refresh` only fetches the repositories that are there. It refuses anything else by name.

**Going back to an older version.** A version that cannot do this starts nothing in this project: its tickets say `incomplete_inventory`, and the project lists the repository under `gaps` as `needs_a_newer_version`. The other projects work as before, and so does the backup. A ticket that was being worked on at that moment ends as `ineligible` with its draft saved. After the next update the project goes on, and that ticket needs a `ticket.revise`.

### Preserve reviewed archives in Git

Before the first enrollment with preserved assets, verify a full backup and a compatible recovery binary. Applying that enrollment raises the minimum database reader for the whole controller. Versions before 1.36 refuse to open it, including after a binary rollback. Recover with an asset-aware version. To return to an older binary, restore the separate pre-enrollment backup in isolation and reconcile subsequent work before enabling dispatch. Ordinary enrollment and previews leave the database version unchanged.


When unrelated archives exceed the source budget, the owner can use `enroll --preserve-assets FILE`. First confirm that every selected file can be left out of local checks and that its full history is safe for the controller, Git publication and encrypted backups. This option saves checkout and check-input space. It retains every reachable Git object and does not sanitize history or fetch external Git LFS content.

Use a private JSON object mapping repository aliases to exact relative paths and their Git blob IDs. Read IDs at the reviewed commit with `git ls-tree -r COMMIT`. Only non-executable, ordinary archive files ending in `.jsonl`, `.ndjson`, `.parquet`, `.mp4`, `.webm`, `.mov`, `.mp3`, `.wav` or `.flac` qualify. Hidden paths are ineligible. Selection is literal and the canonical manifest is limited to 512 KiB. For a trusted local repository this example previews a single file.

```sh
umask 077
blob=$(git -C /srv/source rev-parse 'main:media/clip.webm')
jq -n --arg oid "$blob" '{source: {"media/clip.webm": $oid}}' > assets.json
millwright enroll /srv/source --branch main --local --preserve-assets assets.json
```

Use the same manifest for approval and `--check`. Compare each repository's file count and SHA-256 in `preserved_assets` with the reviewed mapping. The digest covers compact, sorted JSON with ASCII escapes. The operator checks the source commit and pinned objects before sending the bundle. The project API accepts the same mapping through `project.adopt` under `preserved_assets`. Adoption from an existing local path never edits that source checkout.

Archived paths stay in Git. The managed reference checkout, worker copies, source index and local check inputs omit their contents. Missing or changed blobs and changes of file mode stop verification. New paths receive normal checks. A new asset boundary requires a fresh reviewed adoption. The remaining files still face the ordinary file-count, byte, scope and quality limits.

**Delivery is restricted to Git review.** The check manifest records the asset digest and `git_only`. Publishing a reviewed branch retains the complete Git tree. A hosted merge still requires an authenticated passing baseline for the exact project revision and branch, explicit review and every protected check. The controller refuses to land or deploy the reduced archive, including unchanged-source releases. Use full enrollment for workloads that need these files in a local test, build or deployment.

## Hand over the work

For each expected route, `factory status` uses the actions required by the project's active missions. A selected tracker's `intake` check, a [capability bound to an integration](capabilities.md) and a direct `integration` need can all supply evidence. Every required action on that route must have a current successful observation. An integration need without an action selects all configured actions.

For example, if the mission needs only issue sync, a complete tracker snapshot can verify that route. If another mission also needs issue creation, the route stays unverified until both operations have evidence. Inspect `mission status` for the missing action. Never perform a write solely to change readiness.

The new AWS service starts in manual mode. Use the [provider and worker guide](control.md) to enroll approved worker images and login volumes. Run profile.probe after sign-in. Configure authorized integrations and select the actions to check in a mission. An installed CLI or an enabled route alone cannot establish working access.

For a custom checkout already staged on the target, use the lower-level adoption command. Preview ingestion using a file such as the following. Use only nonsensitive paths and mission descriptions because SSM records command parameters.

```json
{"id":"store","repos":{"app":"/srv/projects/store"},"branch":"main","missions":[{"id":"maintain","title":"Maintain the store","needs":[{"kind":"worker","id":"local"},{"kind":"integration","id":"github","action":"sync"},{"kind":"embedded"}]}]}
```

```sh
millwright factory adopt forge --config adopt.json
millwright factory adopt forge --config adopt.json --approve REVIEWED_ADOPTION_SHA256
millwright factory status forge
```

Adoption requires a prior live status. It binds the request to the observed controller and imports existing local Git repositories without writing to the checkout. Check missing mirrors and [mission evidence](readiness.md) on the host. Review resource ceilings, scopes, recovery and explicit delegation before enabling autonomous admission through the controller's revision-checked configure operation. The workstation can disconnect while the service runs.
