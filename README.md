# Millwright

[![Checks](https://github.com/CodySwannGT/millwright/actions/workflows/checks.yml/badge.svg)](https://github.com/CodySwannGT/millwright/actions/workflows/checks.yml)

Millwright builds, runs and improves software factories, each shaped around your projects. A factory takes work from a ticket to a verified release. Run one locally with Git, isolated workers and a private controller. Start with the offline example to follow a failed check, a repair and a signed release without model credentials.

[First local delivery](#first-local-delivery) · [Issues](https://github.com/CodySwannGT/millwright/issues) · [Contributing](CONTRIBUTING.md) · [Report a vulnerability](SECURITY.md)

**Rule 1. Don't fight the Bitter Lesson.** Give agents general tools, room to choose their methods and trustworthy feedback from real outcomes.

**[Capabilities first](docs/agent-first.md#capabilities-first).** Define what the mission needs, choose a suitable implementation and verify the outcome. The factory needs a way to receive work. A local queue or an approved tracker can supply it.

**[Delegated ownership](docs/agent-first.md#delegated-ownership).** Humans set the mission, values and resource limits. They can change direction or withdraw authority. Within those boundaries, agents own the product, project and code through delivery, verification and repair. This applies when Millwright improves itself, too. See [AGENTS.md](AGENTS.md).

**[Learn from tickets](docs/feedback.md).** [Measure a session](docs/feedback.md#measure-a-session) before the build exists. Compare model recommendations with measured results, recover work across sessions and check whether a product signal reaches its intended ticket.

**Act on findings.** An authorized agent carries a recommendation through implementation, verification and delivery. Preserve the original evidence, respect read-only assessments and keep working on everything within scope while a genuine blocker is resolved.

**[Design for agents first](docs/agent-first.md).** Deliver meaningful tasks through a shared API, scoped MCP tools and portable skills. Verify that an agent can complete the journey without driving the UI. See the [appointment example](docs/product-mcp.md) and [quality review skill](skills/millwright-quality/SKILL.md).

**[Connect a GitHub App](docs/factory-github.md).** A factory can read issues, publish verified changes and check PRs without borrowing a workstation login. Select the repositories and operations to authorize. Keep GitHub Actions, self-hosted runners and merge approval independent.

**[Set up a remote factory](docs/operator.md).** Install the operator CLI on your workstation and ask Codex or Claude Code to prepare a plan. Choose an existing SSH host or an optional AWS CDK stack. Review the target, costs and permissions before authorizing deployment. No local controller is required.

**[Sign in to coding agents](docs/operator.md#sign-in-to-coding-agents).** Run `millwright login --openai` and `millwright login --anthropic` in a private terminal. Both logins can coexist. Check them with `millwright login --check`. Use `--local` or `--factory NAME` to choose an installation.

**[Enroll a workload](docs/operator.md#enroll-a-workload).** Preview `millwright enroll OWNER/REPO --factory NAME`. The preview helps to decide whether the project [needs its own factory](docs/operator.md#one-factory-or-several). Choose who triages GitHub issues for an existing project. The factory takes all by default, or you can share triage using a label. Approve the pinned plan to set up private checkouts, mirrors, project knowledge and source inventory. Use `--check` to verify the result. [Connect GitHub](docs/factory-github.md) separately.

**[Let other agents ask](docs/outside-agents.md).** Agents in a chat channel, an editor or a planning tool can ask what the factory knows and open tickets, over MCP or plain HTTPS. Each place has its own key. Off until you start it.

**[Deploy independent AWS components](docs/aws-deployment.md).** Choose existing infrastructure or provision a Control Tower member, private network, factory or Linux CI host separately. Use `millwright ci baseline OWNER/REPO` to compare GitHub Actions performance before changing runners. Hosted CI remains supported. Add [private factory access](docs/factory-access.md) with optional Rex and Tailscale independently of CI.

**[Work directly in your editor or terminal](docs/embedded.md).** Start `claude`, `codex` or `agy` in this checkout or a newly created project. The local Millwright skill and project instructions travel with Git. No daemon or Millwright installation is needed for ordinary coding. For an existing project, preview the integration with `millwright embed plan`.

**[Choose the engine](docs/engine.md).** Millwright's engine is moving from Python to Rust, with the same answers and stored bytes. `millwright engine --set python` sends a factory back to Python at once, with no update or restart.

**[Run continuous delivery](docs/continuous-delivery.md).** Use `millwright cd` with a trusted operator driver to verify a main-branch candidate, reconcile a lost publication receipt and roll back unhealthy deployments.

**[Improve the factory](docs/metrics.md).** Start with `millwright improvement next --project NAME`. Inspect missed defects, human rescues, verified deliveries, delays and cost coverage. Test how many checks it takes to uncover distinct failures. [Compare methods](docs/improvement.md) in a protected local trial. Local measurement needs no external service. [Signed observations](docs/feedback.md#observe-independent-releases-and-paired-decisions) connect isolated releases and paired decisions to the same project.

**[Maintain a standing outcome](docs/standing-outcomes.md).** Track a rolling target across releases. Investigate a sustained miss once, verify recovery, then keep watching. Try [CI duration](docs/ci-baseline.md#observe-a-standing-job-duration-objective) with existing GitHub Actions data. No new hook is required.

**[Check mission readiness](docs/readiness.md).** Run `millwright mission status --project NAME` to see what the factory can verify today. Use `millwright mission portfolio` for decisions and access requests across projects. Add `--owner agent` for the engineering work. [Check access](docs/capabilities.md) against specific operations, including ones handled by an external credential gateway.

Use the optional [Bitwarden gateway](docs/credential-gateway.md) to give agents named HTTPS reads through a separate OS account. A [remote gateway](docs/gateway-remote.md) can authorize factory and CI reads independently, including on an [optional AWS host](docs/gateway-aws.md). The gateway can supply signed observations for mission readiness.

Millwright runs a private software factory. The Rust controller serves a local Unix socket, supervises the scheduler and exposes the same operations over SSH and the CLI. Python operation modules use one local SQLite authority, a content-addressed artifact store, private intelligence Git and separate per-project Git mirrors. Coding runs have no release keys. Verification, integration, activation and observation keep separate records.

This build targets local evaluation. Read the [operator guide](docs/ops.md), [work and connector reference](docs/control.md), [delivery guide](docs/delivery.md), [branch and promotion guide](docs/delivery-lanes.md) and [economics and learning guide](docs/economy.md) before connecting a new system. [Release history](docs/changelog.json) is also available through `millwright platform notes`. Millwright is licensed under [Apache-2.0](LICENSE). See [third-party notices](THIRD_PARTY.md).

## Build and exercise

Millwright automatically [verifies the starting state](docs/delivery.md#verify-the-starting-state) for declared fixtures, PRD journeys and the built-in browser product. For local checks, [choose an execution provider](docs/execution.md). When this machine is full, [sessions can run on other machines](docs/other-machines.md). Restricted Docker is the default. A dedicated Linux verifier can opt in to disposable Firecracker microVMs.

Each client can [choose how much confidence a release needs](docs/assurance.md). Hard-to-undo changes always run every check first. Other checks can run on a schedule against the deployed release, within a deferral budget, and a failure is traced to the release that caused it.

[Require an independent code review](docs/code-review.md) when a project needs evidence of the exact commits, files, effort and findings before integration. Providers are optional. A skipped review leaves the change waiting.

Use a private, non-root account with an encrypted volume and Docker access. Keep unrelated tenants in separate VMs. The build requires a Git checkout, Make, a stable Rust toolchain supporting edition 2024 and File::try_lock (1.89+), Python 3.11+ with SQLite JSON functions, Node 22 and npm, Git, OpenSSL 3+ with Ed25519, age and age-keygen. Full offline conformance also uses bws 2.1.0 for a loopback TLS negative control. Playwright needs supported Chromium sandboxing and system libraries. Put the intended tools first on PATH. Reserve a few GB for the test images, browsers and working copies.

| Environment | Support and qualification |
|---|---|
| macOS arm64 | Native Rust and Python, Docker Desktop Linux VM. Exercised on Darwin 27 arm64. |
| Linux x86-64 | Native build and systemd user unit path. Docker Engine, preferably in a private VM. Needs independent host qualification. |
| Private SSH | Existing verified host key and named SSH alias. No public administration endpoint. Test account, login, reboot and isolation must be qualified on each host. |
| Offline | One heavy slot, no paid inference, hosted jobs or external notifications. The deterministic executable applies supplied transformations. |
| Native and external clients | Pinned approved image with /bin/sh, cp, mkdir and tar, [worker directory and funding policy](docs/control.md#coding-profiles), separate account per identity, authorized volume and constrained network as applicable. Installed CLI discovery is separate from model qualification. |

Populate the locked Cargo and npm caches, browser and three Docker images once with `make deps` where network access is permitted. Preload equivalent caches directly on an air-gapped machine. Test paths never pull missing images. Run the following from the repository root.

| Command | Result |
|---|---|
| `make build` | Frozen Rust build, offline npm install and local Ed25519-signed feed in dist |
| `make accept` | Build, Rust tests, fresh installation and entire offline suite including real headless browsers, recovery, experiments and resource benchmark |
| `make demo` | Installed waitlist, decision revision and one-slot interruption journeys on disposable synthetic data |
| `make recovery` | Installation, recovery, credentials, worker takeover, receipt crash and service restart tests |
| `make providers` | Opt-in contract tests using controlled endpoints, local process faults and Codex and Claude CLI version/help probes. Both native tools must be installed. No login or inference. |

The checks of a pull request run only the tests named in `.github/workflows/checks.yml`. To run the others on GitHub before a review, merge the change onto `main` in a branch `all-tests/NAME` and push it. Delete the branch afterwards. A test that an earlier version had keeps its name, and so does its entry in that list. A release refuses anything else, and `python3 .github/kept_tests.py` says so beforehand. With each new version number, run `python3 .github/formula.py --write`. It gives Homebrew the version published last, not the new one. If no other version follows soon, or the last one fixes something serious, run it again once that version is published, and open a pull request with the result alone. How Homebrew installs this source is in `.github/millwright.rb`.

The tests print an evidence directory under target with CLI observations, logs, resource and installation metadata. Preserve it before cleaning the build. To verify an existing feed, use `python3 -B scripts/accept.py accept --feed dist --prefix /absolute/new-prefix --evidence /absolute/new-evidence`. Normal operation needs no source checkout. The self-development exercise uses this checkout as clone input. Tests include intentional denials, a broken candidate and interrupted operations. Check the runner's final status and any skips. A test whose tool is missing fails and names the tool. Set `MW_WITHOUT_TOOLS=1` if you want to go without such tests. They then count as skipped. Acceptance runs each test module in its own process, up to eight at a time by default (never more than the CPU count), and still accounts for every discovered case in one log. Set `MW_ACCEPT_JOBS=1` to run serially. In `run.json`, `jobs` preserves the requested value. The suite reports its effective limit in `execution.jobs`, its load ceiling in `execution.ceiling`, whether it split the tests by module in `execution.sharded` and the most modules admitted at once in `execution.peak`. A high limit alone does not establish that modules ran concurrently. Earlier reports recorded the request even when the launcher dropped it. Before starting, acceptance waits up to 10 minutes (`MW_ACCEPT_WAIT_SECONDS`) for the 1-minute load average to fall to the CPU count (`MW_ACCEPT_MAX_LOAD`, a finite nonnegative number), and records the preflight and load samples in `run.json`, because timing-sensitive cases fail falsely on an overloaded host. While it runs, a further module starts only when the load is below that same ceiling, so other work on the host slows acceptance down instead of failing it. On a Mac it also waits, within the same ten minutes, for AC power and at least 20% charge (`MW_ACCEPT_MIN_CHARGE`), and records the power source in `run.json`. If the host sleeps during the run, `run.json` records `paused_seconds` and acceptance says that timing-sensitive failures were host interruptions.

To compare two runs, use `python3 -IB scripts/compare_acceptance.py /path/to/baseline /path/to/candidate`. The [comparison guide](docs/millwright/acceptance.md) explains how the report handles retries, newly added checks and missing evidence.

## Agent guidance

See [how workers find evidence and compare optional advice](docs/attention.md). Measure [queue delays](docs/friction.md), [review optional instructions under load](docs/maintenance.md) and inspect [which quality rules can leave enforcement](docs/quality-learning.md). The project-scoped `guidance_audit` MCP tool returns the same evidence as the CLI.

[Resolve missing intent](docs/intent.md) across related tickets. Millwright checks the governing decision and selected Git evidence, combines unanswered questions and keeps unrelated work eligible. Inspect one rule with `millwright intent inspect --project PROJECT --rule RULE`.

[Review instructions and orchestration](docs/guidance.md) with `millwright guidance audit --project PROJECT`. Project intake checks committed guidance against the source it cites. Findings are advisory. At launch, workers receive [their effective limits and deadline](docs/budget-signal.md).

## A project's own knowledge

[Find out whether a newcomer could run a project](docs/intake.md). New sessions redo work the team already finished, and what they guess wrong shows what was never written down.

## Project quality

[Inspect existing rules and adopt a baseline](docs/quality.md) or start with no inherited allowances. [Python, Ruby and React checks](docs/packs.md) are optional. Millwright checks its own source on self-builds. Use [measured rule reviews](docs/quality-learning.md) to challenge a rule while protecting independently verified outcomes.

## Public work and private tasks

Use [GitHub Issues](https://github.com/CodySwannGT/millwright/issues) to report a problem or discuss a proposal. Operators can [read public issues and maintain a private Beads graph](docs/control.md#public-github-and-private-beads). Neither a public issue nor an agent task can grant execution permission.

## Self-development

Develop Millwright with Millwright. Run `make dogfood` on a trusted, clean local checkout with the same prerequisites as acceptance and at least two commits. The installed bootstrap controller applies the most recent commit's actual diff to its first parent through a scoped offline ticket. It checks the controller in isolation, integrates the result and reads back a signed source release. A separate build step compares the complete Git tree with the reviewed input, builds the new Rust binary and signed platform package, installs it elsewhere and runs acceptance. The new installation must itself pass the self-development test. No branch in the input repository moves.

The source ticket includes two release checks. A valid squash must have the reviewed tree and exactly the reviewed parent. A successful main build must include a single successful candidate step in the expected job. The isolated verifier runs the assertions normally and again with altered function results. Inspect the `promotion` check in `mission.json` and the proof in `trace.jsonl` for the cases, targets and detections. Catching a changed result measures sensitivity to that fault. The independent supervisor still verifies the actual merge and GitHub run.

In GitHub Actions the installed smoke suite uses `.github/smoke.py --cache` to compile the controller once per job. A temporary directory holds hash-checked engine bytecode outside the installed package. The summary includes CPU seconds for setup and tests, the number of controller launches using the cache and any skips. Omit `--cache` to compare the same selectors with ordinary CLI startup. Installed release acceptance uses ordinary startup.

The same job runs [an upgrade and rollback check](.github/previous.py) from the installed candidate directory. It downloads the current public release, verifies its signature and installs it in a temporary directory. That release writes a project, unfinished tickets, a readiness correction and a partially completed intake round. The candidate changes them and the earlier program reads the changes. The check also has to catch a verifying ticket reported as ready. It records both commits and package digests and fails if the public selection changes during the run.

To measure implementation, [start a session](docs/feedback.md#measure-a-session) on a private planning ticket before editing. Once you review the staged tree, supply `git write-tree` as the tree and `SELF-` plus its first twelve characters as the build ticket to `session seal`. Keep the long-lived controller outside the build. Check the builder's ticket and tree against this record before relying on a delivery observation.

For a new change, stage only reviewed files and use a separate trusted installation. The native build runs code with your local account's privileges. Use a dedicated account or VM with no production secrets. Never pass an untrusted index or checkout.

```sh
python3 -B scripts/dogfood.py --staged --bin "$prefix/current/bin/millwright" \
    --title "Describe the change" --out /private/new-run-directory
```

The run directory contains the private authority, ticket trace, resulting source clone, signed feed in source/dist, installed replacement and acceptance evidence. Keep it private. Inspect result.json for the verified state and candidate commit before promoting anything. A completed source ticket alone does not qualify a platform release. The offline adapter applies supplied edits. It does not invent them. The same project operations support authorized native profiles. No update or publication is automatic here.

### Preparing a public release

When a separate signed release build will receive full acceptance, append `--through build` to the staged command above. Use the same toolchain, dependencies and reproducible compiler flags in both builds. The `built` result records a comparison archive. A source readback alone (`--through source`) ends at `source_verified`. Neither state qualifies a release.

Build and sign the final package independently from a clean, reviewed checkout on `main`. Verify the signer against the trusted key. From that checkout, with private paths to the earlier run and the new feed, run:

```sh
cargo test --frozen
python3 -IB scripts/accept.py accept --prepared "$prepared" --feed "$feed" \
    --prefix "$results/install" --evidence "$results/accept"
"$results/install/current/bin/millwright" quality-gate .
```

The comparison requires the reviewed tree and single parent, matching archive digests and an intact original archive. A rebase may change the commit ID. If any input differs, investigate and prepare the reviewed change again. Keep both directories under operator control. The final package still undergoes signature and integrity checks, fresh installation and full acceptance. To run only some installed tests, pass `--only FILE` with a JSON list of whole test modules (`test_x`) or single cases (`test_x.Class.test_y`). The run accounts for exactly those names and records `scope: selected` with the list and its digest in `run.json`. Every name must run at least one test: a module with no tests or a missing case fails the run, and `unmatched` lists the names that ran nothing. Only a full `accept` run records `scope: full`; other modes record their name. It never claims the whole suite. A release that reuses earlier results for the rest must prove them separately. Inspect the exit code, compared build, manifest, elapsed time and child CPU seconds in `run.json`. Python 3.12+ also lists the ten slowest tests in `tests.log`. Keep the installation and the evidence outside the checkout.

## First local delivery

Run in a new shell from a built checkout. These commands create a fresh private installation and a synthetic project. Generated trust.pem is suitable for this local build. For installations received elsewhere authenticate the public key separately.

```sh
umask 077
lab=$(mktemp -d)
python3 -B scripts/release.py install --prefix "$lab/platform" --feed "$PWD/dist" --trust "$PWD/dist/trust.pem"
export MW_HOME="$lab/factory"
export PATH="$lab/platform/current/bin:$PATH"
millwright setup --config examples/economical.json
millwright preflight
millwright commission
millwright project create --id visits
millwright quote '{"project":"visits","title":"Offer earlier appointments"}'
millwright ticket submit - < examples/waitlist.json
millwright ticket refine --ticket VISIT-12
millwright explain --ticket VISIT-12
millwright run --ticket VISIT-12
millwright run --ticket VISIT-12
millwright status --ticket VISIT-12
millwright release list --project visits
millwright notes draft --project visits
millwright release stop --project visits
```

New tickets wait for the owner's approval, or [start by themselves](docs/ticket-start.md) within limits the owner sets once. Then [another agent looks at every finished change](docs/ticket-start.md#another-agent-looks-at-every-finished-change) before it goes out. See [ticket refinement](docs/ticket-refinement.md) for rough requests. The agent identifies what would prove each outcome before the factory assigns work.

The first change fails the independent decline case. The second preserves the booking and releases. A successful RPC can contain a failed test or a suspended ticket. Read the state. For unattended execution, replace both run commands with `millwright configure --expected 2 --autonomous true` followed by `millwright serve` under supervision. This revision applies to the new example configuration above. Use `millwright status` to find the current revision elsewhere. Stop the service before removing the lab. Use `millwright --help` to discover operations.

## What the evidence means

A green suite establishes behavior in the exercised synthetic environments. It cannot establish actual provider entitlements, paid-account limits, customer demand, physical disaster recovery, or cross-host trust. The builder's separate evidence directory identifies the build, observed results and remaining gaps per contract ID. Do not use this build on customer systems on the strength of a local test run.
