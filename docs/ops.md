# Operating a private installation

## Trust and installation

Use one non-admin OS account per trust domain and a separate VM per unrelated client. Anyone able to run the full CLI as that user has owner rights. Keep worker keys on worker hosts, SSH accounts separate, code execution in approved sandboxes and the installation, database, evidence and release keys outside all worker mounts. Use an encrypted disk, restricted private network and independently tested console recovery. Keep an approved patched OS, recovery keys and stable power available. An OS administrator or Docker administrator is trusted. Folder names alone cannot isolate users sharing a login. Do not put MW_HOME inside a project.

The target pairs are Darwin arm64 and Linux x86_64. Build the Rust binary natively per target. Use Python 3.11+, Git, OpenSSL 3+ with Ed25519, age and age-keygen, Node, the locked Playwright package and its matching Chromium build and Docker with the approved images. The tested machine was Darwin arm64, with Python 3.14.3, Git 2.56.0, age 1.3.2 and OpenSSL 4.1.1. Provision the Ruby and Node image digests in engine/ops_lisa.py and Python digest in engine/delivery_checks.py before disconnecting. For macOS use the Docker Desktop VM. Linux deployments that require a VM should enroll dedicated VM workers. Qualify the actual host and VM resources before use. Exercise power loss and reboot on each authorized deployment target. The offline exercises use private SSH on macOS and a Linux guest for isolated recovery probes.

After building the release binary and installing locked Node dependencies, build a private feed and install outside the tree.

```sh
umask 077
python3 scripts/release.py build --out dist
prefix="$HOME/mw-platform"
python3 scripts/release.py install --prefix "$prefix" --feed "$PWD/dist" --trust "$PWD/dist/trust.pem"
export MW_HOME="$HOME/mw-example"
export PATH="$prefix/current/bin:$PATH"
millwright setup
millwright preflight
millwright doctor
millwright commission
millwright serve
```

For a local build the key is created at .signing/release.pem. Restrict build identities and never transport this private key to clients. For a received build, authenticate the installer and trust.pem out of band first. Never establish a trust pin from an unverified feed. Use an immutable installation per signer. Run diagnostics with Python -B to avoid modifying installed trees. The installed version includes the example and tests. Code and platform files remain separate from client data.

Setup is idempotent. Preflight checks heartbeat prerequisites, architecture, encrypted volume indications, storage, Docker, memory and service tools. An unknown encryption mode needs investigation. Native authentication remains unqualified until the official client is configured and the operator has authorized that use. Commission exercises a disposable synthetic journey. Check worker qualification and pressure before enabling autonomous admission. Save the instance UUID and the opaque `boot_session` returned by preflight before an authorized OS restart. Call preflight again. Expect the same instance, a different boot session and successful storage, service, network and native login checks. A null boot session means the OS did not supply proof. Independently verify disk unlock, account sign-in, the actual user service and scheduler progress with `health --controller`. Process restart alone cannot establish recovery from power loss.

## Provisioning

Use `python3 scripts/provision.py --guide --config example.json` for a guided configuration or create this file with absolute paths. Only the trust file belongs on the operator host. The feed is read by the target.

```json
{
  "hostname":"build01.example.invalid",
  "home":"/home/factory/mw",
  "prefix":"/home/factory/platform",
  "trust":"/approved/installer/trust.pem",
  "feed":"/approved/releases",
  "channel":"stable",
  "disk":4294967296,
  "ram":2147483648,
  "service":false,
  "watch":false
}
```

Use `python3 scripts/provision.py --config example.json --host SSH_ALIAS`, or omit --host to install locally. From an existing controller use `millwright provision --host SSH_ALIAS --config example.json`. Use a restricted known_hosts entry and explicit private SSH alias. The installer refuses interactive login and unverified host keys. Confirm each person's authorization using the host and network identity provider. Rerun the same command after interruption. Hostname, package signatures, setup and the candidate probe are checked again. A restore configuration can include a "restore" object with file, identity and sha256 from the backup procedure, with target-side paths. No password or key material belongs in JSON.

With explicit host authorization set service true to register a user launchd agent on macOS or user systemd unit on Linux. Set watch true as well to register the independent puller. Account login, Linux lingering, OS approvals and disk unlock must support the required uptime. A service definition differing from an existing unit is refused, except for the renewal below. Record returned unit labels for later teardown. Admin commands use `millwright status --host SSH_ALIAS` and require the remote SSH account to resolve millwright and MW_HOME without interactive shell setup. Never enable owner RPC on a worker key.

### Renew the service of a factory on a Mac

macOS gives a launchd agent without `ProcessType` less processor time and disk, and everything it starts as well. In a measurement the same tests took twice as long. New factories are set to `Interactive`. An update cannot change this for a factory that was set up before, so each of those needs one command once:

1. Look at `health`. If `machine.service.runs` is `limited`, run `millwright provision --config example.json` with the configuration of that factory. The answer lists the agent under `scheduled`. Nothing has been restarted yet.
2. A launchd job of its own, named like the agent with `.renew` at the end, waits until no request, ticket or check runs. Then it replaces the definition, restarts the service and waits until the scheduler has completed a cycle.
3. Look at `health` again. `machine.service.renewal.state` says `waiting` or `renewing` with the reason, and at the end one of these:

| State | Meaning |
|---|---|
| `renewed` | Done. `runs` says `free`. |
| `went_back` | The new definition did not work, for example because the factory did not answer as usual within three minutes. The old one runs again. `reason` says why. |
| `stopped` | It gave up and left the service as it is, because somebody else changed the definition or the job was cut off three times. |

After `went_back` or `stopped`, resolve the reason and run the command again.

- **It never gets quiet:** pause the factory with the reason `maintenance`. Running work still finishes. Resume the factory afterwards, because the renewal does not do that. `health` reminds you. While the factory is paused for any other reason, the renewal waits.
- **Requests during the restart:** a new request waits for the writer lock before it does anything. If the restart ends it, the caller gets the reason `transport`. Send the same request ID again. It counts once, also if only the answer was lost. The job holds the lock for at most two minutes. Then it is ended and the lock is free.
- **Interruption:** launchd starts the job again, also after a restart of the Mac, and it goes on where it was.
- **What stays the same:** the agent keeps the Python and PATH it was set up with. The puller keeps the limit, because nobody waits for it.
- **Teardown:** the `.renew` job removes itself at the end. If you take the factory down before that, boot out and delete the `.renew` agent first.

## Worker enrollment

Give the worker key a forced command like `restrict,command="/opt/mw/current/bin/millwright worker-rpc"` in the controller's authorized_keys with a dedicated restricted account environment pointing at the correct MW_HOME. A non-default home or PATH may need a trusted wrapper. Only administrator-managed forced commands should set these variables. Set host and network policy to block shell and forwarding. Keep authorization independent from the controller SSH login. Verify the target UUID out of band using `millwright setup`.

```sh
millwright invite '{"id":"builder1","roles":["implementation"],"slots":1,"ttl":600,"output":"/approved/new-invite"}'
```

Transfer the mode-600 invitation through a protected channel. On the worker, use a separately provisioned copy of the package and a fresh private credential path. The following invocations assume the shell variables identify the verified factory UUID, credential file, ticket and current revision.

```sh
python3 scripts/worker.py join --host PRIVATE --instance "$UUID" --invitation "$INVITE" --credential "$CRED"
python3 scripts/worker.py heartbeat --host PRIVATE --instance "$UUID" --credential "$CRED"
```

Run `millwright commission --worker builder1` on the controller. For a managed project set policy.workers to ["builder1"] during creation. Submit an authorized offline ticket under that project. The worker may pull that ticket alone. Use a fresh owner-only directory under a trusted parent.

```sh
python3 scripts/worker.py pull --host PRIVATE --instance "$UUID" --credential "$CRED" --workspace "$JOB" --ticket "$TICKET" --expected "$REV"
python3 scripts/worker.py return --host PRIVATE --instance "$UUID" --credential "$CRED" --workspace "$JOB"
```

See [adding a worker](worker-capacity.md) for opt-in resumable transfers and the owner’s capacity preview.

Between pull and return, give the isolated editor access only to JOB/source and selected context from JOB/context.json. Never mount JOB itself or CRED. No project build runs on the administration host. The controller reapplies the returned patch, checks scope and owns Git and verification. For an authorized deterministic patch, replace pull and return with a single run and append --patch PATH --repo app. For interrupted pull use retry with the same workspace and endpoint. Each return uses a request ID derived from the result and lease. An accepted return is only a candidate. The owner continues with `millwright run --ticket "$TICKET" --continue "$FENCE"` using the fence recorded on the active attempt. Revoke with `millwright worker revoke --id builder1` and remove its SSH access. New enrollment changes the generation. Tokens expire after 30 days.

The worker must send a heartbeat before commissioning. The worker reports a host and tool fingerprint. It is self-reported. Commission verifies the controller's pipeline bound to this generation. Independent trust in the worker image, tools, limits and real editor still requires operator qualification. The shipped worker transports offline source patches up to a bounded size. CI-only service integration uses the separate signed check adapter. Tests use --local BINARY to exercise the same restricted RPC in a local process.

Inspect the worker's `qualification` and `proofs` fields after commissioning. Expect an unanswered question to block, a stale attempt denial, syntax and assertion failures, then a passing independent build and a fresh interpreter reading that exact proof. The fingerprint includes the worker generation, tools, roles, capacity and verifier code. If it changes, repeat commission. Use `--fresh` to force the journey. A `commission_prerequisite` error identifies a missing tool or unavailable pinned image. Rehearse actual service restart, worker loss, encrypted restoration and failed upgrade on a disposable installation with the recovery test command before deployment.

## Secret enrollment

Use the optional [Bitwarden gateway](credential-gateway.md) to give agents named HTTPS reads through a separate OS account. The gateway can supply signed observations for mission readiness.

Enroll references from operator-owned, non-symlink, mode-600 files outside the installation, repository, logs and backup set. Use a private runtime filesystem and provider-specific least privilege. The broker copies the value into MW_HOME/keys on encrypted storage. Never pass a raw secret as an argument, in a prompt, project file or ticket. Only project, ref, actor, expiry, action, operation metadata and internal handle are journaled. Remove temporary input files under your retention policy. Configure narrow approved endpoints. A local loopback HTTP endpoint is available for synthetic tests.

```sh
millwright credential grant --ref secret://portal/diag --file "$INPUT" --project portal --action read --actors '["owner"]' --expires "$EXPIRY" --url https://diagnostics.example.invalid/status
millwright credential use --ref secret://portal/diag --project portal --action read
millwright credential revoke --ref secret://portal/diag
```

EXPIRY is an absolute Unix timestamp. Repeat grant to rotate. The broker's read action issues a GET to the fixed destination and returns status and a digest. Optional ticket binding requires exact ticket identity on use. Other action names include deploy, ci, announce, inference, integration:ID and intake:ID. Use separate provider identities and TLS endpoints per trust boundary. Native coding logins stay in the official client. Do not enroll human subscription sessions as API keys.

For [Bitwarden Secrets Manager](https://bitwarden.com/help/secrets-manager-cli/), install the approved bws binary. Full offline adapter acceptance requires bws 2.1.0 on PATH. The TLS negative test is skipped without it and uses only a synthetic identity and local listener. Add --bitwarden SECRET_UUID to a grant and use the machine account access token as the protected input file. Optionally set --vault-url to a trusted self-hosted HTTPS base. The broker launches bws secret get with BWS_ACCESS_TOKEN only in that process and an empty HOME. Synthetic testing with bws 2.1.0 reached the loopback TLS listener and rejected an untrusted certificate. Real secret access remains untested. To add a vault, implement retrieval inside ops.secret after grant validation using a fresh process environment and verify the returned secret identity. Keep authorization, audit, error scrubbing and fixed destinations invariant.

## Health, export and recovery

Use `millwright health --controller --deep` to check the private service socket and scheduler freshness, inspect deadlines, credentials, workers and cache ages, and rehash current index and proof artifacts plus the latest backup. Its `machine` entry says whether this machine has [enough room](execution.md#is-there-enough-room-on-this-machine) for the factory's work. For standalone operation omit --controller. Autonomous mode always checks controller availability. Use --heartbeat PATH to write a minimal freshness marker to a dedicated path polled by an independent watchdog. Alert on stale timestamps and nonzero alert counts. A current empty cycle is useful evidence of idle work. It cannot clear a missed terminal event for a different job.

Health keeps expired proof and index entries from retired commissioning runs visible in `historical`. This requires a settled disposable run with no remaining worker reference or other workload. Each proof needs a matching terminal verification. Even a shallow check hashes the referenced files, including index inventory and readiness data, before moving an age warning out of `alerts`. Missing or changed evidence, uncertain provenance and active dependencies still require investigation. This classification leaves the journal, age limits, backup contents and delivery checks unchanged.

The service polls five seconds after each reply. When automatic dispatch is off, the same process can wait after a quiet empty cycle while the journal head is unchanged. Each poll still checks storage pressure. The next full check is due by the earliest known deadline, a quarter of the configured idle limit or 15 seconds, whichever comes first. Checks start on the first poll at or after the deadline. An active attempt, pending comparison, chat notification route or unfinished metrics backfill prevents waiting. A restart, a lost reply, a journal change or an explicit tick forces a full check. The wait is local to that service process. It records no new completion or heartbeat. Expect fewer empty records on a quiet manual factory. Measure scheduler health from real terminal times and overdue jobs.

Set persistent budgets in bytes. These examples reserve 1 GiB free on the device, set an 8 GiB admission threshold for logical instance data and limit disposable scheduler samples to 64 KiB.

```sh
millwright health configure --expected 0 --disk-floor 1073741824 --max-bytes 8589934592 --log-bytes 65536
millwright health refresh
millwright record --kind health_policy --id limits
```

Use the recorded revision for subsequent policy updates. Each scheduler start and explicit health refresh reconciles storage pressure. A pressure hold stops admissions until space recovers. Recovery releases only its own unmodified hold. The default free space floor is 256 MiB. The optional instance threshold defaults to zero, which disables the full tree traversal at each scheduler start. These controls leave existing evidence and active work intact. Capacity can still grow as the protected journal records new events. Enforce a filesystem quota and leave recovery headroom. Use an external log limit for the service manager.

The scheduler rotates sanitized samples in logs/scheduler.jsonl at complete line boundaries. The default limit is 256 KiB. A missing log is recreated on the next terminal event. If the checksum changes, preserve the disputed file elsewhere before allowing regeneration. No operator logs are pruned. Keep the immutable audit records as the source for recovery. An unavailable monitor is itself an alert.

Use `millwright health`, `doctor`, `status` and `audit verify` for independent views. External schedulers record --id and --stage using schedule record. Register expected and --due EPOCH before launch, then started, progress and one of success, empty or failed. Missing terminals, invalid clock inputs, low disk and overdue backups require explicit investigation. Monitor volume limits and service logs independently. Do not delete unique edits, stashes, unverified artifacts or interrupted attempts to regain capacity. Archive with --hash DIGEST. With --apply, hot storage is retained when the journal, request ledger or live records reference it. Use --restore to validate and restore the cold copy.

```sh
age-keygen -o "$RECOVERY_KEY"
RECIPIENT=$(age-keygen -y "$RECOVERY_KEY")
millwright pause
millwright backup --recipient "$RECIPIENT" --output "$OFFSITE"
# Keep the successful backup receipt independently. On a fresh host with the same fencing authority,
# use its sha256 and snapshot_audit JSON object after authenticating the receipt.
millwright setup
millwright restore checked --file "$OFFSITE" --identity "$RECOVERY_KEY" \
  --sha256 "$DIGEST" --snapshot-audit "$SNAPSHOT_AUDIT"
millwright audit verify
millwright doctor
```

Ordinary and staged backup receipts include `snapshot_audit`, the event count and last hash from the frozen database. The live controller can advance before it records the export. Use the receipt for the exact archive. Its time and the later upload time cannot identify the last included event. This receipt alone cannot confirm an offsite upload.

`restore checked` verifies the event chain and requires the supplied count and head to match before transferring the writer. Stop on disagreement, missing evidence or an unsupported operation. Keep the original receipt and reconcile later work separately. Older receipts may lack this field. For those archives, the original `millwright restore --file "$OFFSITE" --identity "$RECOVERY_KEY" --sha256 "$DIGEST"` remains available. Keep dispatch paused until the restored history and the gap have been checked against independent records.

Store a request ID before starting a restore and keep it with the receipt. After a lost reply, repeat the same request with the same operation and arguments. Once the writer has moved, the replacement returns the original reply without reading the archive again. Its `result` names the archive digest in `source`, the `snapshot_audit`, the restored `instance` and the transferred writer `fence`, which equals the contents of the shared authority file. A changed archive digest, argument or operation under that ID returns `request_conflict`. A new ID returns `FRESH_INSTANCE_REQUIRED`. If the replacement stopped after committing its database but before the writer moved, the same request returns `WRITER_FENCED` and claims nothing. Check the authority and the old installation, then restore the same archive into another fresh home. The restore adopts the archive's instance. A retry that names the old instance as `target` returns `wrong_instance`. Name the restored instance or omit the target. `REQUEST_ID_IN_ARCHIVE` means the archive already holds that ID. Use a new one. Nothing changed. An archive of an installation that was itself restored carries that earlier restore request. On the new installation that request returns `RESTORED_ELSEWHERE` with its original result, which names the archive and fence it produced. It never counts as this installation's restore. A replay also compares the stored `fence` with the live writer and returns `RESTORED_ELSEWHERE` when they differ. Millwright 1.40.49 and older readers apply neither check. After an upgrade the replay check still holds, but an older controller can replay such a success as `ok`. Readback covers the restore and the writer transfer only. For a retirement export, a stop after the writer moved but before the custody receipt was written leaves no `.custody` file, and a successful readback does not say otherwise. Confirm custody with the offline retirement tool, which reports `CUSTODY_REQUIRED` until the receipt exists. Keep the source installation until then.

Restore checks that the decrypted input contains one complete compressed stream and one tar with its end markers. Keep the original ciphertext and receipt. If the decoder reports `INVALID_BACKUP`, inspect the source copy and the digest before taking further action. A rejected input leaves the writer authority in place.

The backup and retirement commands still write gzip. For compatibility trials, restore can also read a single checksummed Zstandard frame with a window up to 256 MiB. It uses Python's optional [Zstandard module](https://docs.python.org/3.14/library/compression.zstd.html) or the system [libzstd streaming decoder](https://github.com/facebook/zstd/blob/dev/lib/zstd.h). A missing decoder returns `ZSTD_REQUIRED`. Before relying on compact input, demonstrate a clean restore on the current, rollback, rehearsal and off-site installations and retain those readers for the lifetime of the archive. An older gzip-only installation cannot recover this format.

An ordinary backup holds the database writer for the SQLite snapshot and a filesystem inventory. It releases the writer before reading draft contents, scanning for secrets or building the private archive. The shared writer fence stays in place to prevent concurrent restore or retirement. The scheduler and controller can continue. If a captured file changes during collection, the export fails closed. For `SNAPSHOT_CHANGED`, wait for the file changes to settle and use a new request ID. Check the destination and receipt before retrying any uncertain result. Changes during encryption belong to the next backup.

During capture, allow space for the full uncompressed snapshot, staged drafts and a database copy while previous archives are retained. After checking for changes, the controller discards the staged files. It compresses the frozen tar in the original order into a single gzip stream and releases each temporary part after reading it. There are at most 16 anonymous files. The first 15 each hold at most 256 MiB and the last can grow. A second recipient adds a second ciphertext. Keep a conservative capacity check for the growing outputs, filesystem overhead, other writers and delayed space reclamation. The archive format and restore procedure are unchanged.

Repeated draft files with the same contents and executable bit are stored once. These archives use snapshot schema 2 and require Millwright 1.25.1 or later to restore. Restoration creates independent files and verifies workspace digests. Schema 1 exports remain readable. Keep a compatible export for any older rollback installation. Retirement retains the exclusive fence and exports every file separately.

Keep the recovery identity separately from backup data. Authenticate the digest from the backup receipt over a separate channel. Restore assumes an operator-controlled archive and digest. The SQLite snapshot, Git mirrors, permitted drafts, linked worktree indexes, intelligence, immutable artifacts, archive, sealed migration files and public release key are included. Private or ignored draft files block export and require separate custody. Interrupted work is suspended with a checkpoint and its previous reservation settled conservatively. Delegated access and worker bindings are invalidated. Release keys and broker files are excluded. Checkpoint and drain changes before backup and separately escrow the migration decryption key, release signing key, external repositories, stashes, private ignored files and customer data. The database snapshot cannot make in-flight external systems atomic.

The owner cookie in writer.json references a private authority under the parent's .mw-fences directory. For cross-host recovery put that directory on independent trusted storage with reliable POSIX lock semantics mounted at the same absolute path. Never share the SQLite file. Restore needs exclusive access to the authority. If it is offline or the old generation cannot be fenced, stop and recover that authority first. The restored generation remains paused. Verify shared locking and power loss on deployment hardware. The portable controller recovery probe uses a disposable Linux guest, host-side age over private standard streams, and only the independent fence directory shared with the old instance.

### Reconcile work since the snapshot

Keep dispatch paused while you account for work the old controller could have sent after the database snapshot. A remote review can already exist even if the restored ticket has no publication record and `uncertain` is empty. The old controller can keep working during encryption and upload.

1. Use the count and head in the restore record’s `snapshot_audit` to locate the last included event. Compare it with independently retained history through the fencing of the old writer. Starting at the archive completion time can miss work.
2. Under existing read authority, compare affected branches, reviews, tracker items and deployments with the receiving systems. Include requests still in flight when the writer stopped. Match stable request or delivery IDs where available. A missing local record or lost reply is insufficient evidence to send again.
3. Keep unresolved work on hold. If you cannot bound the gap or isolate the affected work, keep dispatch paused. Before resuming, recheck current decisions and budgets, reconcile suspended tickets, reconnect repositories, re-enroll credentials and workers, and recommission under current authority.

For an inbound relay, verify that it still has the events after the restored cursor before re-enabling the route and its grants. Replaying an incident first recorded after the snapshot can create a ticket with a different local ID. Match the project, route, delivery ID and receipt fingerprint against the old history. For a local incident ticket, compare its `dedup` field with the episode ID. Check any external effects separately. Keep gaps on hold.

Restore reports `uncertain` effects and `detached` environments. Do not resubmit an uncertain operation to see whether it worked. Inspect its stable ID at the receiver. For a tracker issue, authorize the same route under fresh credentials and run `millwright effects reconcile --effect ID`. A matching receiver marker can close the record without a second write. If readback is unavailable, keep it unresolved. A detached container belongs to the prior host. Look up its preserved descriptor with `record --kind detached_environment --id ID`, reconcile the resource on that host and prepare a fresh environment on the replacement. Old previews check the writer fence on every request.

After restore, inspect delivery separately for each active release. The signed archive and past receipt are historical evidence. The backup excludes `targets/`, running containers and external deployments. Check the intended target with a new `millwright release readback --release RELEASE_ID` request after reestablishing any required access. A missing target requires separate authorized recovery. A replay of an old response cannot establish readiness. See [delivery evidence](readiness.md).

### Recover a missing controller checkout

Losing a whole controller checkout can prevent new backups, even after a draft was saved. A worker can also lose its own source copy. For a worker loss alone use normal suspension and reassignment. Keep the last verified backup.

For a missing controller checkout, inspect the attempt, its ticket, the workspace and its checkpoint. Let the attempt settle first. On a stopped worker, revoke that worker and reconcile the attempt with `recover`. Check its reservation. From the private owner interface, preview the repair and compare the missing repositories, source, pins, digest and revision with your records.

```sh
millwright workspace recover --attempt "$ATTEMPT" --checkpoint "$CHECKPOINT"
millwright workspace recover --attempt "$ATTEMPT" --checkpoint "$CHECKPOINT" --approve "$PLAN"
millwright record --kind workspace_recovery --id "$ATTEMPT"
```

Use the preview's plan digest only for the reviewed repair. The operation writes whole absent directories, preserves the existing Git registration and refuses drift. It leaves ticket state, holds, assignments, revisions of the ticket and publication unchanged. It cannot establish whether other edits existed after the checkpoint. An earlier version could record an empty checkpoint if the whole directory vanished during suspension. Investigate unexpected deletions before using a saved tree.

Omit the checkpoint only when that attempt has none. Review the resulting commit pins and the risk of unsaved changes. This path reconstructs the permitted committed files. Uncommitted edits remain unknown. Missing Git metadata, an edited sibling checkout or a partial directory needs separate investigation. Never clear an existing path to force the repair. After interruption, inspect the saved receipt and preview again. Verify each worktree, the new encrypted backup and a restore before relying on it.

### Recover a publication after restoring a controller

Restore disables GitHub App bindings and Git remotes and keeps admissions
paused. Inspect the restore receipt's `publications` list and any
`publication_reconciliation` health alerts alongside the ordinary
`uncertain` list. Each publication has a record kind and an ID. These
cover the snapshot. Check for later activity separately before resuming.

Reconnect the original destination explicitly. Use `git connect` with the
restored revision for a standalone remote, or preview and reapply the
[GitHub connection](factory-github.md) for the same repository, App and
installation. Readback needs only `fetch` for a Git ref, `sync` for an
issue or comment, or `checks` for a pull request. An owner can then run

```sh
millwright effects reconcile --kind git_effect --effect "$PUSH_ID"
millwright effects reconcile --kind github_effect --effect "$MERGE_ID" --method squash
```

For a GitHub issue edit supply the original `changes` object in the JSON
arguments. For an issue comment supply the original `body`. Supply the
original merge method for a merge. The controller compares these inputs
against the recorded intent. It reads the receiver and updates the
local receipt only on a match. The operation sends no push, issue edit,
comment or merge request. A confirmed merge can move its original
integrating attempt into observation. It cannot restart a suspended
attempt or establish a production result.

A different branch head, a changed issue, a missing record or an
unverifiable destination leaves the effect pending. Do not replay the
write to resolve the uncertainty. Check the provider history and any
independent receipts. Observing a matching ref establishes its current
value. It does not prove who pushed it.

### Keep a settled checkout in its Git mirror

A closed ticket can have an unmerged candidate. Its working files may duplicate bytes the controller already retains in the candidate's Git objects. Use the private owner interface to preview one settled attempt. It requires a completed, cancelled or rejected ticket, no hold or claim, a settled reservation, local objects, the original branch and a matching index. Every visible file and executable bit must match the permitted candidate. Private omissions stay omitted. Untracked files, ignored additions, stashes or edited sources stop the operation. Never use this for user-maintained folders, local attributes or timestamps. The recoverable unit is the controller's Git checkout.

```sh
millwright workspace storage --attempt "$ATTEMPT" --mode compact --reserve "$SPARE_BYTES"
millwright workspace storage --attempt "$ATTEMPT" --mode compact --reserve "$SPARE_BYTES" --approve "$PLAN"
millwright record --kind workspace_storage --id "$ATTEMPT"
```

Inspect the ticket, candidate pins, source digest, revision, allocated bytes and cost of re-expansion first. Supply the exact plan digest only within your existing authority. The optional reserve in bytes can raise the project disk floor. Retain a verified independent backup. Count no space as free until you remeasure. Keep room to expand the required checkouts before a downgrade. A complete site restore still needs all workspaces at full size.

Compaction removes only byte-matched working copies. It keeps the Git link, branch, index, checkpoint, evidence and project unchanged. Raw Git status can show absent files. The controller blocks ordinary checkout operations on that workspace. Do not stage the apparent deletions. To recover the files, preview with `--mode expanded` and apply the new digest. This reads the local candidate objects without contacting the origin. The complete checkout must pass the same comparison. A folder from before the project [took in another repository](operator.md#add-a-repository-to-a-project-that-is-already-here) cannot be compacted (`older_than_project`). Use `git.prune` only for its existing landed-work purpose.

After a lost reply check the workspace and last receipt. A committed intent can leave the workspace in `changing`. A fresh preview identifies the remaining files. Recheck the source and the reserve before approving completion or a return to the prior mode. A different plan needs a new request ID. Preserve unexpected files for investigation. Changing one checkout does not stop the scheduler. An overlapping snapshot can detect change and decline.

An ordinary encrypted export includes complete permitted checkout files even for compact workspaces. Restoration verifies the working tree and resolves the storage marker. An older reader can restore the same files while leaving the marker in its record. After upgrading, a preview may report `restored`. Review and approve `expanded` to reconcile that record. Expand before switching a running controller to an older version.

### Transfer and verify removal

Drain active leases and stop automated services before transfer. Disable owned service units and end private network sessions. Check labels and paths before removing definitions. Revoke upstream permissions with the provider. Transfer only to an authorized recipient, using the recovery authority and the separately escrowed material described above.

Ordinary `offboard` retains the source indefinitely. To authorize eventual logical removal of a stopped installation, set an explicit `--retain-until` Unix timestamp at offboarding, using the agreed retention deadline. This only sets the earliest eligibility time. A second scoped instruction is mandatory for removal. An explicit zero is suitable for disposable tests only. Use an absolute, canonical private installation path with a parent owned by the operator account and no group or other write permission. Keep the encrypted export, recovery identity and receipts outside that installation.

```sh
MW_HOME="$SOURCE" millwright offboard --instance "$UUID" --recipient "$RECIPIENT" \
  --output "$EXPORT" --retain-until "$EARLIEST_REMOVAL"
```

Preserve the returned archive `sha256` and `retirement.digest` independently. The second value pins the private manifest at `$EXPORT.retirement.json`. The shared authority also pins the manifest. The source retires its writer, removes invitation, inspector and worker bindings, disables routes and profiles, erases broker copies, suspends dispatch and records the handoff. Stale commands must fail with `WRITER_FENCED`. The archive contains the final work graph before local revocation. Every restore invalidates delegated authority again.

On a newly initialized replacement installation with access to the same durable authority, the custodian restores the exact export. Before confirming custody, restore checks archive integrity, decrypted SQLite integrity, the journal chain, instance identity, worktree relocation, and the old writer fence. The replacement remains paused. A backup from before retirement cannot stand in for the final transfer.

```sh
MW_HOME="$DESTINATION" millwright setup
MW_HOME="$DESTINATION" millwright restore --file "$EXPORT" --identity "$RECOVERY_KEY" --sha256 "$ARCHIVE_SHA256"
MW_HOME="$DESTINATION" millwright audit verify
```

Inspect the restored work independently. After the retention deadline, run the installed offline tool on the old host. Use the exact source UUID and returned manifest digest. If release or migration keys exist, supply the directory containing separately protected copies under their original names with `--escrow "$KEY_CUSTODY"` on both invocations. No key material belongs on the command line.

```sh
python3 -IB "$prefix/current/engine/ops_retirement.py" --home "$SOURCE" --instance "$UUID" \
  --export "$EXPORT" --manifest-sha256 "$MANIFEST_SHA256"
```

A dry run returns `eligible` and a scoped confirmation string only after validating custody, the current writer, the exact stored export, the time limit and the complete directory inventory. Resolve any holds first. `RETAINED` disallows early removal or indefinite-retention exports. `CUSTODY_REQUIRED` means the replacement has not completed handover. `KEY_CUSTODY_REQUIRED`, `UNSAFE_ENTRY` and `TREE_CHANGED` require investigation. There is no force flag. On explicit authorization to remove this verified installation, repeat the command with the exact confirmation from that preview.

```sh
python3 -IB "$prefix/current/engine/ops_retirement.py" --home "$SOURCE" --instance "$UUID" \
  --export "$EXPORT" --manifest-sha256 "$MANIFEST_SHA256" --confirm "$SCOPED_CONFIRMATION"
```

The tool moves the source into a private sibling location and removes only previously measured entries through directory descriptors without following links. Interruption during deletion can be resumed with the same command. Compare the `removed` result with `$EXPORT.removed.json`. Rerunning verifies absence and returns the same proof. Reuse of the path blocks stale removal. This is logical deletion of managed installation files. The evidence does not cover storage-controller remapping, hypervisor snapshots, unrelated directories, external repository copies, access already issued upstream or network credentials. Keep the media out of service until those obligations and any required device sanitization are independently verified.

Run `PYTHONPATH=tests python3 -B -m unittest -v test_ops_retirement test_restore_readback test_ops.Recovery.test_j5` to exercise these paths only in new temporary synthetic installations.


### Stage a frozen backup on a separate Linux volume

The owner RPC `backup.staged` accepts the ordinary `recipient`, `output` and optional `rehearsal` arguments plus an explicit `scratch` object. Use a trusted encrypted filesystem with anonymous temporary file support. Verify volume identity, encryption, mount and snapshot custody independently before each use and after a reboot or remount. Device and inode numbers can be recycled. The frozen tar contains plaintext until the encryptors consume it. A block snapshot can retain those bytes after the descriptor closes.

Set `directory` to an existing absolute path on a different device from the controller home. It must belong to the controller account with mode 0700 and no symlink components. Bind `device` and `inode` to the observed directory. Set `limit` to the positive maximum raw tar length and `reserve` to the positive spare capacity required on that volume, both in bytes. Include space for concurrent ciphertext and other work when choosing the reserve. The controller preallocates the limit after releasing the database writer and checks free space again before encryption. Concurrent allocations can still consume that space.

A short read or write stops publication. The scratch descriptor stays open while sealing and closes before a successful response. Allow for any file retained by the filesystem until its allocation is visibly reclaimed. The operation never falls back to the home volume. The database copy and draft preparation still use the home volume. Older controllers reject the separate operation. Ordinary `backup` and retirement keep their original placement. On success, compare the receipt’s `scratch.plan` digest and `scratch.bytes` against the approved inputs, then verify the encrypted export and restore through the usual procedure. Store a request ID before starting. The controller commits that intent before resolving either destination and before inspecting the scratch filesystem. A failed preflight or a lost reply after this point can leave the request in `reconcile`. Inspect both output paths and backup records before deciding whether a new request is safe. Replaying the ID cannot produce a second export.

## Signed upgrades

The operator starts with an independently trusted key. The release manifest binds platform, architecture, schema, file inventory, source revision, digest, channel, sequence and expiry. Use stable, early, canary or conservative. Keep sequence increasing even when version strings repeat. The updater accepts local directories and HTTPS feeds.

Read the installation with `millwright platform status --prefix "$prefix"`. Compare the digests in `install.json` with the target of `current`. Two different builds can display the same version.

For a [managed Linux factory](factory-updates.md), use its existing updater. For a standalone installation, choose one update path. Run `millwright update --prefix "$prefix" --feed "$FEED"` once or run the independent watcher as a separate service.

```sh
python3 "$prefix/recovery.py" watch --prefix "$prefix" --feed "$FEED"
```

When an update is held, the answer is `UPDATE_HELD`. Its message starts with one of these causes, and `next` says what to do. The running version stays in every case. The message never contains a path, an address or the new version's own text. Those stay in the installer's output on its machine.

| Cause | What happened |
|---|---|
| `feed_unreachable` | The feed or a file in it could not be read. |
| `feed_invalid` | The feed's description or package is damaged or incomplete. |
| `untrusted_signer`, `bad_signature` | The signing key is not trusted, or the signature does not belong to this release. |
| `expired_release`, `older_release`, `wrong_platform` | The release is past its date, older than one seen before, or made for another machine, channel or database. |
| `practice_check_failed` | The new version gave a wrong answer in one of its three practice checks. The message says what was expected and what came. It is refused at once. |
| `practice_check_cut_off` | A practice check could not finish, because Docker did not answer or the machine was too slow. The full check ran up to three times from its start. None of the answers that were saved before was wrong. |
| `practice_check_unclear` | The practice checks were cut off, and it is not certain what they had answered by then. So the check was not repeated. |
| `version_failed` | The new version does not start or work on this machine. |
| `installation` | This installation needs repair first, or a setting is missing. |
| `installer_cut_off` | The installer itself did not finish in time. |
| `unexpected` | None of these. Read the installer's own message. |

One wrong answer always refuses a version, also when the check was cut off afterwards. Before it repeats anything, the installer reads the answers that the new version had already saved.

For a manual rollback, turn off automatic updates and let any active check finish. Verify the previous build is still trusted, then run `millwright platform rollback --prefix "$prefix"`. Confirm the pinned digest and service health before resuming work.

An interrupted switch leaves a digest and direction in `install.json`. The supervisor checks the committed digest before starting a service. Run `python3 "$prefix/recovery.py" recover --prefix "$prefix"` independently while offline to complete a pending rollback or restore the last healthy link after an interrupted activation. The updater checks the installed file inventory and signer revocation before recovery. If this was the first installation and there is no healthy digest, rerun the signed install. Do not delete or edit the receipt to clear a hold.

A one-shot install with `recovery.py` also reconciles a staged or interrupted update. The service supervisor pauses admissions and drains active leases before switching controller processes. A manual serve process needs a controlled restart. Verify the new worker qualification before unattended operation. First install checks the signed package, process restart, an intentionally missed job, recovery, the scheduler and journal on a synthetic home. Before replacing a healthy version, each new digest must also pass commissioning using a local Docker Unix socket. The independent supervisor attempts a pinned rollback on unexpected controller exit or three consecutive failed reachability or scheduler probes. Rehearse supervisor recovery on the deployment host. Native hardware trust and arbitrary database format migration require separate checks. Incompatible schema is refused.

### Keep a rollback target during planned key rotation

Adding a key leaves the signatures on installed builds unchanged. Revoking a signer blocks recovery of a healthy build signed by that key and rollback to a previous build signed by it. If a key is compromised, follow the incident response procedure immediately. The overlap below is for planned rotation only.

1. Independently verify the replacement public key. Check that any [independent monitors](factory-updates.md#offline-compatibility-checks-for-operator-tools) can verify the new signer before the first activation. Under the existing operator authority, enroll the key.

   ```sh
   python3 "$prefix/recovery.py" trust --prefix "$prefix" --trust "$NEW_PUBLIC_KEY"
   ```

2. Keep the old key trusted while the new builds qualify. After the first successful activation under the new key, `previous` can still point to a build signed by the old key. A second distinct healthy build signed by the new key can supply the needed overlap.
3. Stop updates and wait for any in-flight operation. Check that `switch` is absent, `current` points to `active`, `active` equals `healthy`, and `previous` is a distinct usable rollback target. For both digests, check `versions[digest].signer`, the signed receipts and the installed inventories. Both signers must remain in `keys` and outside `revoked`. If either build still depends on the retiring signer, stop here. Rehearse rollback on an isolated copy before retiring the key.
4. With authorization to retire the old key, revoke its fingerprint.

   ```sh
   python3 "$prefix/recovery.py" revoke --prefix "$prefix" --fingerprint "$OLD_KEY_SHA256"
   ```

5. Read back `revoked` and confirm that the active and previous digests are unchanged. Check service health, then restore the prior update setting.

## Lisa migration

Transfer a project outcome only when independent evidence shows why it matters.
For example, exercise a clean install and a broken startup on the same revision.
Keep the startup check if it distinguishes them. A green review context with no
files examined proves nothing. A pinned reporter still belongs to the old workflow.
Do not turn either into factory policy, an automatic retry or a new provider dependency.

Discovery inventories callers and gate declarations for reconciliation. It never
imports those commands as policy. A transfer creates a project with empty policy,
archives imported history as private inactive records and keeps project-owned overlays.
Treat mixed files and unproven replacements as holds. Leave their protections in place
until the replacement passes both a good case and a deliberately broken one.

Check `lisa_guidance` in the plan for agent instructions that could reactivate
Lisa outside CI. Each entry identifies a file, a count and the first 32 matching
line numbers. An empty list means the path itself references Lisa.
Check the agent directories and registration files even after removing generated
blocks from the main instructions. A tool can discover a role by filename alone.
For example, inspect Codex and OpenCode configuration, agent definitions, plugin
and server registrations and the files named by managed manifests. A path match
or comment flags a file for review. It does not establish ownership or prove a
tool is active. Check which rules the project actually needs. Preserve project
instructions and retire obsolete automation in a reviewed change before planning
again. The planner neither runs these instructions nor deletes text between
generated markers.

Start with a read-only inventory. Supply explicit project roots and keep the plans in a private factory home outside those roots. To see a compact report and then inspect one saved plan, run

```sh
millwright project migrate --from lisa ./web ./service --summary
millwright project migrate --status "$PLAN_ID"
```

The compact view groups unresolved shell expressions by file and counts each occurrence. It lists scripts that reference Lisa, static workflow calls, proposed replacements and reasons to hold the transfer. Each ID points to the complete evidence including line numbers and ownership. Use `--summary` only for planning or status. Status describes the saved observation. Plan again to inspect current files. Never treat a plan ID as permission to apply.

A project with a `gates` block in `.lisa.config.json` needs independent behavioral checks before a transfer. The supported wrapper rehearsal cannot establish those checks. Such plans stay on hold, including when the configuration cannot be read. An earlier transfer can roll back with its original configuration intact.

The compact `gates` counts distinguish required, optional and disabled declarations across all moments. `registry_defaults` counts enabled entries with no explicit task or check reference. Inspect the pinned registry for their behavior. `unresolved` counts parsing gaps, including unsupported fields or missing literal task references. A zero count says nothing about execution. The full plan retains identifiers, App IDs and hashes of the configuration, declarations, runner, check names and explicitly referenced scripts. Compare the UTF-8 hashes of exact task names and script bodies against independent inputs. Inspect the effective hook path, fallback scripts, installed files and external reporting separately. A check name alone cannot establish its issuer or outcome.

The four version fields answer separate questions.

| Field | Evidence |
| --- | --- |
| `declared` | Root package request for `@codyswann/lisa` or `lisa`. A range can include multiple releases. |
| `pinned` | Root resolution in an npm package lock or text `bun.lock`. A nested copy cannot establish the root pin. |
| `installed` | Version in this checkout's package directory. Absent and linked packages supply no version. |
| `receipt` | Version from an apply receipt. Inspect `apply_receipts` for the mode, timestamp and stale file count where available. A postinstall-safe apply skips part of setup. |

Missing evidence stays null. Inspect `packages` for disagreement between dependencies or locks and `version_gaps` for mismatches. An independently supplied template may match exactly while its behavior remains unsupported. The summary distinguishes missing, different and exact templates. A match alone cannot establish ownership or remove a hold. A static Lisa workflow call through a moving branch or tag remains unresolved. Preserve mixed files and their local hooks until replacement behavior and writer controls are proven. A project can be enrolled while Lisa still controls installation or CI. No automatic transition follows enrollment.

Generate disposable fixtures in an empty private directory using `python3 examples/lisa/generate.py "$DIR"`. The three roots are typescript, rails and mixed. Plan multiple roots with `millwright project migrate --from lisa "$DIR/typescript" "$DIR/rails"`. Apply requires an explicit control authority. Local registry mode is only for local projects without Git remotes or external routes. To bind it, add --controls with a JSON object mapping each explicit absolute root to its sibling .controls file. Planning does not execute inherited project scripts. Unknown callers and drift hold transfer. Inspect ownership, hook layers, worktrees, version skew, pending records and unknowns before authorization.

Use --apply PLAN, --status PLAN, --resume PLAN or --rollback PLAN with project migrate. The interrupted handoff option --stop-after-fence leaves no writer until resume or reversal. The shadow comparison runs real local project checks in pinned no-network Node and Ruby workloads against passing and seeded failing cases. The transfer preserves overlays, rechecks effective inputs and writes a Git commit against the observed base. For the TypeScript fixture expect boot and missing-asset failures. Rails checks reject a synthetic token, absent table and incorrect application behavior. The mixed project retains its modified workflow and shared plugin, two worktrees, withdrawn lesson and unanswered chat decision. The local authority serializes cooperating writers with a lock on the registry parent directory. It provides no fencing for outside providers. The adapter replaces only understood wrappers and requires the specific passing and failing controls to execute. It also runs a clean offline npm install from the candidate commit inside the isolated Node runner. A missing checkout input, unexpected script, unresolved registration, undrained claim or provider without conditional authority stops the transfer. Never apply to customer projects based on a synthetic comparison.

For machine-specific inputs, export only the authorized registrations for that project into separate private files. Pass absolute canonical paths outside the repository. Example using a synthetic tree and local authority follows.

```sh
millwright project migrate --from lisa /private/example \
  --controls '{"/private/example":"/private/example.controls"}' \
  --sources '{"/private/example":{"global_git":"/private/git-export","plugins":"/private/plugins.json","receipt":"/private/apply-receipt.json","templates":{".husky/pre-push":"/private/pinned-pre-push"}}}'
```

All source fields are optional. The Git export is a standalone Git config. Included configs and external effective hooks require reconciliation. The plugin export records names under `shared` and `scoped` arrays. Shared names stay in place. Active scoped registrations block the transfer. The planner recognizes Lisa schema 1 in `.lisa/apply-receipt.json` with `lisa_version` and `applied_at`. Older exports with `version` or `lisaVersion` have unknown mode. An extra historical template must be byte-identical to the observed wrapper and have the same understood executable body as the shipped Husky or Lefthook template. Unsupported historical behavior stays untouched. Verify source hashes on review. Changing one after planning requires reinspection.

The plan lists the Husky caller, its local push layer, boot input and compiled asset. For Rails, follow the Lefthook extension to the push script and inspect its secret scan, schema preflight and test edges. Discovery resolves simple literal shell variables and reports unresolved expansion in recognized hooks. It never evaluates shell text. Missing machine exports, arbitrary dynamic dispatch and other unrecognized formats require owner inspection. Discovery is not a license to retire global assets.

For worker returns use the client bundled with this release. The worker hashes the complete returned file set including executable bits. Before changing the controller worktree or creating a candidate, Millwright compares that digest to the independently reconstructed checkout. A recovered draft already contains the previous attempt's edit. A new worker's explicit patch still has to be applied. If a return is held for a missing digest or mismatched tree, retain the worker checkout, inspect its diff and lease, and reconcile the attempt before retrying. A matching digest establishes the transfer, leaving verification to the protected checks.

## Operating the safeguards

The provisioning guide accepts an instance label, slots, cost mode, spending limits, update channel, adopted project IDs, vault grant references, native profile IDs, reporting route IDs and service choices. Provide only identifiers. Configure pending integrations explicitly on the target and rerun the same file. The installer checks user service manager reachability. Required native profiles must have an authorized, unexpired login proof for the current profile revision checked in the past hour. Run `millwright profile probe --id ID` after official sign-in. An empty native selection permits offline installation. Autonomous enablement still requires commissioning. Keep it disabled during recovery.

With a private operator SSH alias, `millwright preview --host ALIAS --environment ENV --generation N --ttl 120` returns a laptop loopback URL. The client exchanges the preview token through an SSH stdio channel to that one host-loopback port, then accepts only the documented GET paths and a per-preview cookie. It requires permission for that loopback destination. Do not loosen worker key restrictions. If private forwarding is unavailable, the client returns a transport failure. Host authorization, reset and expiry continue to govern the preview. Actual SSH forwarding and reconnect behavior need testing on your infrastructure.

At less than 256 KiB free in the factory filesystem, even opening SQLite can fail. An ordinary local `health` without explicit target or request ID then reports `low_disk` and `journal_unavailable` with no ledger data or heartbeat. The scheduled tick returns `held` and makes no writes. Preserve unknown files and protected evidence. Release space outside the factory or extend the volume, then run `health --deep`, `audit verify` and a fresh tick.

When storage pressure causes an admission hold, subsequent polling stops allocating schedule entries until recovery. Manual pauses survive. A last-sample receipt binds the bounded ring to the latest terminal record. Returning an older ring after a failed log write cannot substitute for the missing sample. A later successful terminal write can repair a missing ring. Preserve disputed files for investigation. The immutable ledger remains subject to operator capacity planning.

### Conditional migration authority

For a remote project, configure a dedicated `credential.grant` for action `migration.control`, a fixed HTTPS URL for exactly one project, the owner actor, a private file reference and a bounded expiry. Pass the explicit control mapping when planning, for example `--controls '{"/approved/project":{"ref":"secret://migration/alpha","project":"alpha"}}'`. Only planning GETs occur before authorized apply. The endpoint URL digest is pinned at planning. A loopback URL is supported for private tests.

The provider must enforce a single writer generation at the effect boundary, including schedules and incoming callbacks. GET returns the same control document used by the fixtures, a strong ETag and the header `Millwright-Fence: generation`. PUT requires If-Match and carries an idempotency key and the next complete JSON state. Reject stale writes and read back the effective state immediately. Unsupported providers must remain on hold. An endpoint that merely stores a declaration cannot serve as this authority. No hosted compatibility is assumed.

The migration owns only the exact Lisa entries in the checks and schedules lists. Fencing adds the replacement check alongside the original and suppresses only the owned schedule. Activation and rollback preserve unrelated entries and their order. Changing any control during a handoff stops reconciliation. A prior generation cannot submit callbacks to a new plan. For a retry after completed rollback, plan again from the new generation and apply its new ID. An old plan remains terminal on redelivery. Inspect reported call edges, merged receipt evidence, unmanaged hooks and unknowns before authorizing any transfer. Discovery reads named local files without executing their contents. Dynamic calls and machine-wide registrations still require separate confirmation.

Read back `worker_source` in the completed plan. It records the commit verified in
the checkout, worker mirror and source index at handoff. A missing readback on
an older active plan blocks new work with `migration_source`. Resume that plan to
verify and align the original transfer. If either copy has unrelated work, preserve
it and reconcile the difference separately. Drain active attempts before rollback.
Rollback restores the original source and disables new factory work on this project.
After a lost acknowledgement, check the saved phase and resume the same plan.

Run `PYTHONPATH=tests python3 -B -m unittest -v test_ops test_ops_controls test_ops_boundary` to exercise offline synthetic recovery, conditional authority, release and storage cases.
