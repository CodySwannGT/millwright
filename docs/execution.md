# Choose a local check provider

Restricted Docker is the default. Firecracker is an optional adapter for a dedicated Linux verifier. Each Firecracker command boots a new kernel, loads the pinned Python image into a new private Docker daemon, runs the same restricted check and destroys the VM. The application has no daemon socket. Choose this boundary when a separate kernel or a fresh daemon matters. A short check usually spends most of its time starting the VM.

The decision covers local verification commands, upstream baselines, JSON product observations and one-shot experiments. Inference profiles, model choice, payment, remote checks, deployment, interactive workspaces and worker enrollment retain their own controls. Long-lived environments and browser products require Docker. A project requiring a fresh VM cannot silently use a persistent Docker sandbox. This adapter does not provision a machine, transfer credentials, expose the host Docker socket or grant network access.

## Inspect and configure

Use the owner RPC on a private controller. The examples below are JSON input to `millwright rpc`. Substitute local IDs. Keep a unique request ID for each consequential call and reuse it only for the same request. Read the original records on a lost reply. A `reconcile` result means that an effect could already have happened.

```json
{"schema":1,"op":"execution.plan","args":{"project":"demo"}}
```

Use `{"ticket":"T1"}` instead of the project to see the ticket requirements too. The response reports `selected`, `eligible`, `blocked` by provider, caps and decision inputs. A null selection prevents admission. `check.plan` includes the decision on configured work. A plan describes eligibility. The command and cleanup receipts establish what actually ran.

Before enabling any execution policy, ensure the active controller, recovery tools and rollback installation understand database reader version 3 and backup format 4. Approving `execution.configure` sets at least that minimum, even for Docker alone. A [higher reader requirement](control.md#recovering-knowledge-and-connector-state) stays in effect and appears in the preview. Reading newer data does not authorize execution. Until then, project and ticket `execution` fields return `execution_not_configured` and the home keeps its existing format. Older versions cannot open a home after opt-in. Keep a verified pre-change backup and rehearse recovery on a disposable home.

Preview the configuration while the controller is idle.

```json
{"schema":1,"op":"execution.configure","args":{"expected":0,"settings":{"providers":["docker","firecracker"],"max_seconds":90,"max_memory_mib":512}}}
```

Review `result.scope`, especially kit hashes and the worker. On a prepared worker, repeat the request with `args.approve` set to `result.approve` and a new request ID. The factory runs its own qualification before storing the registration. No registration is created on failure. Look up `record` with `{"kind":"execution","id":"local"}` for its revision and probe. Use that revision as `expected` to change the settings. To disable Firecracker, repeat the preview and approval with `providers` set to `["docker"]`. Previously mandatory VM work stays blocked.

| Scope | Configuration | Decision |
| --- | --- | --- |
| Factory | `execution.configure` settings | Enabled providers in preference order. Omitting providers selects Docker only. |
| Project | `policy.execution` in `project.adopt` or `project.policy` | Narrows and orders the factory list. Preserve the complete policy on replacement. |
| Ticket | `execution.requires` on `ticket.submit` or `ticket.revise` | Adds requirements. A ticket cannot register a provider or increase a limit. |

For example, set `execution` on a ticket to `{"requires":["private_daemon","separate_kernel"]}`. Both adapters provide `offline` and `clean_workspace`. Only Firecracker provides `private_daemon`, `separate_kernel` and `fresh_vm`. Requirements accumulate. The first provider meeting all constraints wins. A launch failure never retries the command in a different provider. Later decisions recheck the worker, policy and registration. Provider changes invalidate previous proof reuse.

Factory and project `max_seconds` limit each command to 1–300 seconds, subject to the check timeout and active lease. `max_memory_mib` limits the workload to 6–3072 MiB. A check requesting more is ineligible. The VM itself has a separate fixed 1536 MiB allocation and one vCPU. Budget additional host memory and scratch for the VMM, read-only inputs and controller. Never assume the workload limit is the total host cost.

## Prepare an optional offline kit

Use a dedicated disposable Linux machine and a non-root verifier account with read/write access to the KVM character device `/dev/kvm`. The host administrator supplies a reviewed, same-architecture bundle. Millwright never downloads it or changes device permissions. Keep signing and cloud credentials off this worker. The adapter starts the VMM directly as that account. It does not configure a jailer or make a shared machine suitable for unrelated tenants.

Place these regular, single-link files under `/opt/millwright/firecracker` with root ownership, no set-ID bits and no group or other write permission. All ancestors must be real root-owned directories without group or other write permission. Give the verifier read access and execute access to the VMM.

| Name | Required content |
| --- | --- |
| `firecracker` | Firecracker executable for this host. The offline test used v1.19.0 on Linux arm64. |
| `vmlinux` | Bootable guest kernel with virtio block, console, cgroups v2, namespaces and squashfs support. |
| `initrd` | Matching initramfs with BusyBox, modprobe and early block and squashfs support. The adapter appends its own `mw-init`. |
| `modules` | Block-aligned, read-only squashfs with `modules/<kernel-release>` including overlay, bridge and veth. |
| `root.tar` | Clean, 512-byte aligned Alpine root filesystem with Python 3, Docker Engine and CLI, iproute2, modprobe, BusyBox, poweroff and `python.tar`. Include no Docker state, host configuration, credentials or user data. |

Build the root filesystem in a clean guest from verified packages. Embed an offline image export as `/python.tar`. A fresh `docker load` into the containerd image store must preserve the exact repository digest `python@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016`. A mutable tag alone fails. Use a matching kernel, initramfs and module set. The exercised bundle used Alpine 7.3.9-0-virt and Docker 29.10.2. Other combinations need their own qualification.

Compare the five preview digests to trusted inputs before approval. The 90-second probe verifies a private daemon, fresh image load, numeric non-root workload UID, read-only root, loopback only, CPU, PID and memory caps, challenge response and cleanup. The worker identity, implementation and kit file identities are rechecked. A reboot, changed bundle or changed implementation requires requalification. Firecracker accepts the pinned Python workload, at most 128 MiB of input archive, 512 MiB of workload memory and 196 MiB of scratch. Missing, duplicate or inconsistent guest results fail closed.

## Experiments and comparisons

`execution.sandbox` takes `{"candidate":"CANDIDATE","argv":["python3","-ISc","print(2+2)"]}`. Preview and approve as above. It requires a current passed local proof with an execution plan and an idle factory. Each new request receives a fresh copy. Owner experiments and qualification use a single nonblocking slot. Replaying a completed request ID returns its previous receipt. Inspect `experiment.rc` and `experiment.receipt`. Output is bounded and edits disappear. The result cannot satisfy a release check.

`execution.compare` takes `{"verification":"RUN","check":"content","challenger":"firecracker","seconds":120}`. Use the `run` ID of a passing local proof. Both adapters must be eligible and the named check must have an uncached, exact set of successful observations. Preview and approve. The time budget covers four commands in two pairs. The first order is randomized and the second reversed. Each arm uses the same artifact and per-command cap. A changed case, interruption, cleanup failure or changed authority prevents a favorable result. One source tree counts once per comparison group, excluding release metadata.

Read `execution_trial` and `execution_study` records via `record` or `list`. The [paired scorer](improvement.md) requires at least four distinct trees, two pairs each, a lower gain estimate of at least 5% and no higher worker seconds per accepted check. This is a **shadow recommendation** based on previously observed results. The evidence is marked `held_out=false` so it cannot count as independent validation. It never changes live routing. Before a live experiment, independently test withheld faults on target hardware and measure all-in cost, retries, capacity, cleanup and delayed failures. A live canary would need its own authorization, expiry, drift checks and rollback.

## Several tickets at once

An autonomous factory works on as many tickets at once as it has slots. With one slot it finishes a ticket before it starts the next one.

Set the number with `configure '{"expected":REVISION,"slots":3}'`. When [workers that pull tickets](worker-capacity.md) take part of the work, `local_slots` says how much of it this machine takes. [Other machines that the factory reaches by itself](other-machines.md) bring slots of their own. A new number changes what the worker was qualified for, so pause autonomous work, set the number, run `commission` and turn autonomous work on again.

The number is the most the factory may run, not what it always runs. One ticket always goes on. Before each further one it looks at this machine: a processor and 1 GiB of memory must be free for the new session, with 512 MiB left over. A session that started in the last minute counts in full, because its load does not show yet. A ticket that waits for this has the reason `machine_busy`. Work that runs already is never stopped for it. A processor is free when it was idle over the last minute or so. One that waits for the disk is not free, because more work would wait there too. A Mac does not tell the two apart. Where the factory has no such reading yet, it takes what the load average leaves. That also counts work that only waits, so the machine looks busier than it is. On a Mac only the processors are looked at.

- **Checks of different projects run beside each other,** by the same rule: one always runs, and each further one needs a slot and room on this machine. Releases of one project go one at a time.
- **A check of the same project can start on top of the one before it.** When a finished ticket would have to wait for another check of its project and there is room for both, its draft moves onto that ticket's change and is checked there. No session is needed for that. The result counts only after the other ticket has landed, and only if exactly what was checked is what would land. A failure counts only then too. If the other ticket fails, this one moves back and is checked again, and that is no try of its own. Without room it waits as before.
- **These still go one at a time within a project:** checks that use an address or a staging environment outside, and all checks in a project with delivery lanes, a gradual rollout or a required code review.
- **A ticket whose work is written waits for its turn.** Waiting uses none of its time limit and none of its budget. Both count only the time a ticket is worked on, and so does [`day_seconds`](ticket-start.md#limits).
- **When another ticket of the project lands first,** the finished draft moves to the new base and is checked there. No new model session is needed and no attempt is used up. Only the factory's own run can do that. A worker on another machine, an assignment and a plain `claim` all start a session, so they need an attempt that is left. For such a ticket `explain` and `status` answer `next: run` with `next_reason: finished_draft`, and a `claim` that is refused names `run` too.
- **When both changed the same file,** the ticket starts again from what landed. That is an ordinary attempt. When none is left, the ticket is suspended with the reason `attempt_limit` instead, and its draft stays in its history. The same goes for a ticket that was changed after its draft was finished. Tickets whose scopes overlap never run together, so this is rare.
- **When one process dies,** the others go on. The ticket it worked on is recovered as usual.
- **A long ticket holds up nothing else.** Every ticket has a process of its own, also with one slot. Recovery, signals and the other housekeeping go on meanwhile.

### Is there enough room on this machine?

`health` answers this under `machine`, once for the whole factory. If something is short, `mission status` and the guardrail report of each project point to it. The factory measures it by itself while it works, and looks at the last seven days:

- **`ready`:** there was enough room on at least three days, and not too little on three.
- **`short`:** work lost at least a fifth of its time waiting for a processor, for memory or for the disk, and that on three days. `short` says which of the three it was, on how many days, about how many minutes a day, and what can help.
- **`unknown`:** the factory has not worked here on three days yet, or the system shows none of this. It is also the answer when days with and without room are mixed, for example two bad ones of three. `next` says which it is.

In a week with more work, one or two busy days change nothing, and neither does other work on the machine while the factory has none. Whether the machine is shared does not matter as long as there is room. On a machine with a new name or another number of processors it starts anew.

It is no alert and blocks nothing. A busy machine is a reason to wait or to send work elsewhere, never to skip a check. The console shows the sentence, because someone may want to do something about it. `options` names what can help, the cheapest first: keep temporary files in memory, work on fewer tickets at once, [use another machine as well](other-machines.md), limit the other programs, or [give the factory a machine of its own](operator.md#where-to-put-it). Whatever costs money is the owner's decision.

In a virtual machine, its host can give processor time to somebody else. Where Linux shows that, it counts as waiting, and `taken_by_host` says how many minutes it was. Fewer tickets help little then. Ask for reserved processors, or move the virtual machine.

What it cannot see:

- It measures the whole machine. It cannot tell whose work waited, and work with a low priority counts as well.
- For memory and the disk it only counts time in which nothing at all could go on. Beside other busy work it rather says too little.
- A Mac only shows how much wants to run. Then `not_shown` names memory and the disk, and `ready` does not cover them.
- `not_shown` also names what was measured on fewer than three days, for example because the system shows it only since an update. If one of those days was bad, the answer is `unknown` instead of `ready`.
- In a container it sees the whole machine and not the limits of the container.
- It does not look at free disk space. A full disk cannot wait for three days: the alert `low_disk` reports it at once, and the factory pauses by itself until there is space again.
- It is about this machine only, not about [the others](other-machines.md) that the factory reaches.

More slots help while writing takes longer than checking. Once finished tickets are waiting for their checks, another slot adds cost and no speed.

**Going back to 1.40.54 or earlier.** There, a finished draft may start a session that this version would move without one, and every attempt counts toward the limit. Let finished drafts land before you roll back, and do not raise a ticket's attempt limit to force a move there.
