# Recover an AWS factory

Use this optional component on a deployed AWS factory with a working controller. Keep the existing daily encrypted volume snapshots. An application archive gives the operator a consistent database, project mirrors, eligible drafts, artifacts and history. See [the recovery procedure](ops.md) for credential exclusions, writer authority and live failover.

The original factory stack stays in place. A separate CloudFormation stack provisions a private versioned S3 bucket in the same account and region. A policy on the existing host role grants only TLS uploads to one object and the abort of an incomplete upload of that object. The administrator verifies each inspected version independently. The host has no new read or delete grant. Previous versions expire after 14 days. Parts of an incomplete multipart upload are removed one day after it starts. The current version and bucket survive stack deletion. Budget for full versions, requests and any data transfer. The same account and region remain a shared failure domain.

## Prepare custody and storage

Use one native age identity per recovery file. [age 1.4](https://github.com/FiloSottile/age/releases/tag/v1.4.0) generates hybrid identities by default. Their public recipients begin with `age1pq1` and require [age 1.3 or later](https://github.com/FiloSottile/age/releases/tag/v1.3.0) on the writer, custodian and every recovery target, including the drill image. Test a complete encrypted restore on the intended replacement machine. An operator preview checks the local tool and command length. An approved installation or producer replacement also checks the host can encrypt for the hybrid recipient before running the installer.

The initial `backupRecipient` field is still limited to the original recipient format because [Ubuntu 24.04 supplies age 1.1](https://packages.ubuntu.com/noble/age). For a hybrid recipient, arrange compatible tools on the host through an authorized update before using the separate recovery schedule. An interactive login also requires a host that can encrypt for the workstation's temporary identity. A failure leaves the previous recipient in place. Millwright never generates a different key to work around a failed check or rotates an existing archive automatically.

Keep a dedicated age identity with a recovery custodian outside the factory, workers, CI and gateway. Use a private workstation with the AWS CLI, age and Docker. The host requires the Millwright AWS layout, systemd and the distribution Python boto3 package. Run on a trusted operator workstation. Use the registered name instead of `forge`.

```sh
umask 077
age-keygen -o /private/recovery.agekey
recipient=$(age-keygen -y /private/recovery.agekey)
millwright factory status forge
millwright factory recovery forge --storage
```

Create the key once. Save the private identity in a separate vault and verify a readback. For an existing local backup timer use its original public recipient. Review the account, host role, effects, retention, usage charges and the generated `recovery-template.json` in the private operator registry. After authorization apply the exact proposal. Repeat the same approval if creation is still in progress.

```sh
millwright factory recovery forge --storage --approve "$storage_digest"
millwright factory recovery forge --recipient "$recipient"
```

Wait until the returned `ready_after` Unix time. This allows [S3 versioning to propagate](https://docs.aws.amazon.com/AmazonS3/latest/userguide/manage-versioning-examples.html). Review the second plan separately. It binds the deployment, public recipient and installed tasks. Never put the private key in a plan or in a Systems Manager command.

```sh
millwright factory recovery forge --recipient "$recipient" --approve "$schedule_digest"
millwright factory status forge
```

The first export runs immediately. The system timer runs at midnight and noon UTC with missed-run catch-up. Local rotation keeps four verified copies for the current recipient. Unverified files and exports for another recipient stay on disk for inspection and can increase storage use. If the history read fails or omits the current receipt, the producer stops rotation, reports the warning and passes the verified new export to the uploader. Compare the local copies against their receipts before taking any cleanup action. A matching first-boot user timer is disabled after the replacement uploads. The controller account creates the encrypted export. Only the host uploader needs the instance role. An uploader approved before multipart support accepts an encrypted file of up to 5 GiB for a single S3 object. See [Large exports](#large-exports). Ensure adequate memory and free space for the database copy, temporary archive and retained copies.

### If a fifth file remains

An ordinary scheduled export may temporarily create a fifth file alongside the four retained copies. If more than four managed names remain **before** the next run, the producer stops under the directory lock before making another backup. This also stops the ordinary readiness probe, and a staged recovery request or its probe, before it reconciles a pending staged export; `--inspect-pending` still reads that pending record. It counts every `mw-<32 lowercase hex digits>.age` entry, even a damaged file, broken link, duplicate receipt or missing record. Unrelated filenames have no effect on this count. Plan free space separately. This check cannot reserve disk space or prevent another program from writing.

New timers pass the controller identity. The count applies to this pinned ordinary mode. A standalone invocation without a controller and older installed programs do not have this protection. Staged exports use the separate volume and pending request checks below.

An authorized operator can run a local inspection under the controller account with the approved recipient, pinned controller and **verified new ordinary producer**. Check the exact file digest against the reviewed program before running anything. Never try a flag to discover support. Some earlier programs ignore extra arguments and create a real export.

```sh
/usr/bin/python3 -IB "$verified_ordinary_producer" "$recipient" "$controller" --inspect-retention
```

The inspection takes the same lock and may read each matching ciphertext in full. It leaves the files in place, starts no export and has no upload or cleanup operation. Require exit zero and a complete JSON response. `blocked` describes only the starting count. `upload` is always `unknown`. The `files` object labels local names by their observed evidence.

| Label | Meaning |
| --- | --- |
| `matched` | One record matches the path, intended recipient, file identity checks, size and SHA-256. |
| `unverified` | A local file check failed. |
| `unmatched` | No corresponding record was visible. |
| `ambiguous` | Multiple records referred to this file. |
| `other_recipient` | The record names a different recipient. |

Preserve unresolved outputs. Reconcile the controller records, the actual off-host version and the key holder's restore evidence before any separately authorized maintenance. Count the space for every copy that coexists during that work. A matching digest alone does not prove decryption or grant removal authority. A blocked timer can miss the next upload. Check the resulting recovery interval immediately.

A failed backup command can leave a complete encrypted file. An unconfirmed export remains in place and cannot displace older copies. Compare `millwright list --kind backup` with the output path, recipient, byte count and SHA-256 of the retained file. Preserve anything unmatched for investigation. A local receipt alone cannot establish that the upload completed.

Inspect `systemctl status millwright-archive.timer` and `journalctl -u millwright-archive.service` through an authorized administrator on failure. Reconcile the latest S3 version before a manual retry. A missing, changed or stale version, mismatched metadata, failed service or suspended versioning fails the off-host readiness check. Preserve `recovery-latest.json` independently. Status refreshes this file. To suspend uploads, disable the system timer with `systemctl disable --now millwright-archive.timer` as administrator and check for any running service. Keep the bucket and restore evidence. Remove the separate stack only under explicit authority. Key rotation requires custody of both keys until old versions are retired.

## Upload attempts and recovery

New schedule plans include `put_attempts_per_export` set to 1. A lost response can follow a successful write to a versioned bucket. The uploader limits SDK retries and blocks a second PUT, including a region redirect. Even a temporary refusal can leave this export off the bucket. A failed upload keeps the last confirmed receipt. Each later scheduled run creates a new export.

Existing schedules keep the uploader pinned by their original approval, including during producer upgrades. Plans without `put_attempts_per_export` can still retry at the SDK level. An application update alone does not change that behavior.

After a lost response, check the service result and independently examine versions for `controller/state.age` before starting another upload. Match the controller, recipient, encrypted byte count and SHA-256 to the local export. A missing receipt leaves the outcome unknown. Preserve the files and version IDs for reconciliation.

## Large exports

Exports up to 4 GiB always use one PUT. A schedule approved with a `multipart` field sends a larger export in fixed 256 MiB parts, up to 200 parts (50 GiB), so every part digest fits one status reply. The uploader first hashes each part from the verified local file in 1 MiB reads, then streams the same byte range with its SHA-256. It never holds a whole part in memory. S3 rejects a part whose bytes no longer match. Allow enough bandwidth to finish within the service's one-hour limit. A part may be retried twice, rereading the same range. The full file hash is checked again before completion. Any failure before completion sends one abort. Completion is sent at most once per export, and a second PUT or completion is refused in the client. The receipt records `mode`, `part_size`, `parts` and each part's SHA-256. Status recomputes the S3 composite checksum, the SHA-256 of the concatenated part digests followed by `-N`. It also checks size, version, encryption, metadata and age, as for a single PUT.

If the completion reply is lost, or does not name a version and the exact composite checksum, the uploader records the unconfirmed parts and upload ID and fails the run. It never resends completion and never aborts after sending it. Factory status then reads the current S3 version and accepts it only if its composite checksum, size and metadata match those parts exactly. Otherwise the S3 backups row reports `archive_unconfirmed`. Incomplete parts expire after a day.

Multipart needs the recovery stack's abort grant and cleanup rule. A stack created before this support stays as it is until updated. `millwright factory recovery forge --storage` then previews an in-place update that names the previous approval, stack and bucket. Apply it with `--approve`, and repeat the approval until it reports `updated`. The confirmed update keeps its identity. A later preview shows the same proposal, and repeating its approval only rechecks the stack's template, tag, status and bucket without updating it again. Readiness accepts `UPDATE_COMPLETE` only while the stack's template matches the reviewed digest. A rollback or other change is reported for inspection. A new schedule requires an updated or new stack and is approved with multipart. A schedule approved before the update keeps its exact uploader, configuration and single PUT until an uploader change is approved. See [Update a scheduled uploader](#update-a-scheduled-uploader). With an uploader approved before multipart support, an export above 5 GiB fails as before. With the current uploader, an export above 50 GiB stops before any request and the backups row reports `archive_exceeds_upload_limit`.

## Status reasons

When the last run failed for a named cause, the S3 `backups` row shows that cause instead of `offsite_archive_unverified`. The uploader matches only the producer's final message and never reads backup contents. Status never scans local exports. Uploaders approved before this support report only the generic reason.

### Retention blocked

`retention_blocked` describes a failed run. The producer counted more than four managed names and stopped before making a backup. Status reads the recorded stop without counting the files again. The same message can still appear after an operator has set a file aside.

* For the verified current ordinary producer, follow [If a fifth file remains](#if-a-fifth-file-remains). Status suggests `--inspect-retention` only when the approved producer matches that program. Verify the actual file before inspection. Never try the flag on an older or staged producer.
* For a pending staged request, preserve the file and follow [Interrupted export](#interrupted-export). If the producer or count is uncertain, stop and reconcile the evidence before moving any file.
* If four or fewer managed names remain, leave them in place. If more than four remain, review the evidence and obtain the required maintenance authority before setting any export aside.

Check the next scheduled run and its offsite readback. A lower local count alone cannot confirm a fresh offsite backup.

## Update a scheduled producer

An application upgrade leaves the installed backup programs in place. With the original operator registry, run `millwright factory status forge` to verify the approved schedule and its latest upload. Reuse the original recipient to preview `millwright factory recovery forge --recipient "$recipient"`. A producer change identifies the previous approval, previous producer, replacement and maintenance helper by digest. Schedule the change away from backups and rehearsals. Review the additional disk reads required to verify the older copies.

Apply only that exact proposal through the same `--approve` interface. The operator checks the previous files and object, probes the proposed producer under the controller account, replaces one file while the archive service is idle, then independently checks the new installation. For ordinary exports, the change preview includes `max_existing_exports`. If the ordinary probe fails, `producer_unavailable` after independent readback leaves the original producer in place. Inspect that program's actual behavior, local retention and current controller before requesting a new preview. The timer, uploader, recipient and bucket stay in place. Verify the next scheduled export and rehearse a new restore before relying on the change. This operation covers the off-host archive service. A standalone first-boot user timer has its own installed copy.

A result of `installed` records the last known versions through an idle observation after replacement. A timer activation that raced the replacement might still have used the older program. The next successful readiness check must match a different version with an export time after that observation. An earlier version cannot earn restore credit under the new approval.

If the response is lost, keep the pending registry record. With `pending_readback` set, the same approval checks the original command and installation without requesting another replacement. A confirmed busy refusal and a separate verification of the original installation leave it current. Obtain a fresh preview before another attempt. If it still sees the prior version, preserve the registry and inspect the original command and host before further maintenance. Never remove an uncertain intent to force a second replacement.

### Move the scheduled snapshot to a separate disk

This optional producer upgrade works with an existing verified AWS recovery schedule and a Linux controller supporting `backup.staged` with material limits and `backup.receipt`. It moves the anonymous temporary tar file to the designated filesystem. All retained archives and the incoming encrypted output stay on the original volume. The recipient, system timer, root uploader and four-copy retention policy stay in place. The isolated restore rehearsal has its own budget.

Verify both encrypted filesystems and the host inventory under existing authority. Pin the directory and file identities again after a move, restore or remount. Use dedicated private directories owned by the controller account. Keep the input JSON with the operator. An example for a small fixture follows. Replace every identity and size with current measurements and reviewed limits.

```json
{
  "scratch": {
    "directory": "/mnt/recovery/frozen",
    "device": 901,
    "inode": 78,
    "limit": 67108864,
    "reserve": 536870912
  },
  "data_device": 902,
  "data_filesystem": 1001,
  "scratch_filesystem": 1002,
  "output_inode": 87,
  "material": 33554432,
  "data_reserve": 1073741824
}
```

The `scratch` fields follow the [owner storage plan](ops.md). Use the backups directory's device and inode for `data_device` and `output_inode`. Obtain each filesystem ID from Python's `os.statvfs(path).f_fsid`. Both device and filesystem IDs must differ across volumes. Keep the staging and backup directories private, with mode 0700.

Use bytes for every limit and reserve. Budget the database copy, unique draft files, restore metadata, directories, filesystem overhead and growth in `material`. The controller charges files rounded to filesystem blocks and at least one block per directory. Extra metadata, the journal and concurrent activity also need space. Keep `data_reserve` free beyond the estimated material and the new encrypted output. Count all retained copies. The output allowance is the tar limit plus two percent rounded up and 16 MiB. It must fit a single 5 GiB upload, or 50 GiB with a multipart schedule. Free space checks cannot reserve capacity against independent writers.

Preview `millwright factory recovery forge --recipient "$recipient" --staging-plan "$file"`. Review the storage change and program digests. Supply the exact approval only under existing authority. Before replacement the proposed producer runs a probe under the controller account. It checks the existing controller and paths, observes free space and tries a small unnamed allocation. Only an actual export exercises the full allocation. Recheck the next remote version and restore it.

An ordinary recovery command retains the selected plan. To return temporary storage to the controller volume, use `--reset-staging` in place of `--staging-plan` and review the new proposal. The return probe budgets the full tar, material and output on the original filesystem using the previous plan. Before the first staged export, a withdrawal requires a verified earlier object and a healthy archive service. Readiness still requires a new version after reversal.

#### Interrupted export

The staged producer persists a single request in `.pending-staged-export` in the backups directory. The controller's owner-only `backup.receipt` operation accepts an object containing the original `op`, `request` and `args`. It checks the original request fingerprint, cached response, current record and matching event. This operation reads the ledger only. It cannot verify the file, upload or restore.

An authorized operator can check a pending file locally using the verified, installed producer under the controller account. Pass the existing public recipient and controller ID. Do this only with the matching approved program and configuration.

```sh
/usr/bin/python3 -IB /opt/millwright-recovery/produce.py "$recipient" "$controller" --inspect-pending
```

This inspection checks the ledger, local file, recipient, checksum and plan. It leaves the marker in place. The producer removes the marker before returning a file to the uploader. If a later scheduled run confirms an interrupted local export, it keeps that generation under the normal rotation policy and creates a fresh file for the new period. An explicit refusal before publication with no output leaves the next period available. An unknown outcome blocks further exports and replacement. Preserve the marker and archives. Independently verify the original receipt and any remote object before intervention. Never submit another request to resolve an uncertain result.

## Update a scheduled uploader

After the stack update, a preview of a ready schedule whose producer is current proposes an uploader change. If the producer is also out of date, the producer change comes first and keeps the approved uploader. The uploader change names the previous approval, producer, helper and old uploader by digest. Its plan pins the new uploader and the multipart limits. Configuration and units are unchanged, so it replaces exactly one file.

Apply it through the same `--approve` interface. As root on the host, the helper requires an idle archive service and an installed uploader matching the old digest. It stages the new uploader and runs its status check against the installed configuration, units and producer. If that check fails, the old file stays and the result is `uploader_status_failed`. Otherwise it writes the new file, checks again that the service is idle and the old file is unchanged, renames it into place and syncs the directory. The operator then confirms with the new uploader before recording the approval as installed. A later export by the new uploader is needed for readiness, as for a producer change.

A lost reply keeps the pending record. The same approval resolves it only by readback. If the new uploader is installed, it is confirmed. If the command is known to have ended and the old uploader is still installed, the change is recorded as `replacement_not_applied` and needs a fresh preview. An unknown dispatch is never settled as unchanged and the change is never sent again.

Every helper command checks the installed uploader by digest and runs it without resending it. Each command sends its files as one xz-compressed tar, unpacked by the host's Python into a temporary directory, and checks every file's SHA-256 before running anything. The longest command, a first installation with a hybrid recipient and a 63-character bucket, stays at least 1,000 characters under the 15,000-character bound. A pending change keeps the helper it was approved with. Earlier helpers, including the one 1.40.27 approves changes with, are pinned by digest under `scripts/recovery_helpers/` and can only check or confirm.

### Rolling back after a storage or uploader change

Rolling back Millwright does not roll back recovery storage. Releases before 1.40.28 accept the recovery stack only in `CREATE_COMPLETE`. After the stack update they report `recovery_stack_changed` and refuse readiness, although the schedule itself still verifies. After the uploader change they also reject the schedule. Before either change, keep the matching 1.40.28 or later operator, with its registry, available for recovery. Keep it even if the controller is later rolled back. A producer-only change leaves older operators working.

## Recover an interrupted writer transfer

Keep the shared authority directory on storage with working POSIX file locks, atomic rename and directory sync. Mount the directory at its original path on both hosts. A copy of the file or a bind mount of one inode cannot follow an ownership change.

After a lost reply, stop dispatch. Read back the original and intended replacement with their respective homes. Check the instance, the restore record's archive digest, the journal and the paused state. A matching replacement already owns the service. Preserve any corresponding retirement and custody receipts before cleanup. A missing retirement manifest leaves the old home in custody.

If the previous controller is still the writer, drain it before a new authorized transfer. If neither controller owns the service after an interrupted transfer, retain both homes. Under the existing recovery authorization, use a fresh home and the exact encrypted archive and digest with this version or later. An interrupted transfer binds that archive to the existing authority. A second backup from the same writer cannot finish the transfer. Older releases refuse a pending transfer. Never edit the authority or promote a temporary file by hand.

* `WRITER_BUSY` means another process holds the lock. Verify its status and wait for it to drain.
* `BACKUP_DECRYPTION_FAILED` means the decryption command failed. Check the recovery identity, archive and available storage.
* `STALE_BACKUP` means this archive cannot take ownership. Inspect the current writer, existing transfer and archive identity. An absent or damaged authority requires separate recovery.

## Restore enrolled repositories

Git mirrors, intelligence and private drafts travel in the encrypted backup. A project that [preserves archives in Git](operator.md#preserve-reviewed-archives-in-git) requires a compatible controller. Its database has minimum reader version 2 and its export uses restore schema 3. Older readers must decline these backups before importing state.

Keep the restored controller paused. A relocated mirror can be rebound only from the exact managed reference location. Review any `reference_conflicts` in the restore receipt. Edited project pages are preserved. The backup retains the Git mirrors. Separate reference checkouts can be recovered locally from them. Preview the repair with the controller still paused.

```sh
millwright enroll --recover-references --factory forge --project store
millwright enroll --recover-references --factory forge --project store --approve "$approved_digest"
millwright enroll --recover-references --factory forge --project store --check
```

Check the controller, restore ID, missing references and both pin sets before authorizing the digest. A later verified fetch can leave the protected mirror ahead of the original checkout. Recovery restores only the original enrollment commits and honors the original asset boundary. It never queries upstream, resets existing checkouts or changes the protected branch. Recheck after interruption and preview any remaining work. A `references_verified` result confirms the local pins only. The ordinary source-based `enroll --check` still rejects drift. Reconcile upstream changes separately before resuming work.

## Schedule unattended restore checks

Run `scripts/rehearse.py` locally as the factory owner. It needs the existing **public** backup recipient, an approved local Docker daemon, age, age-keygen and the signed installation. Keep the custodian's private key offline. No vault connection or network grant is needed for the drill.

Build a Linux image from the same verified [signed installation](ops.md). On the Linux host, set `base` to an approved, locally available Linux image pinned by digest with a compatible runtime, Python 3.11+, Git, age, a shell and no declared volumes. Use a private local builder. Docker receives only the installed package directory. Keep the resulting image ID with the scheduler's configuration and refresh it on upgrades.

```sh
release=$(cd /srv/millwright/platform/current && pwd -P)
docker build --network=none --pull=false --build-arg BASE="$base" \
  -t millwright-rehearsal:local -f - "$release" <<'DOCKERFILE'
ARG BASE
FROM ${BASE}
USER root
RUN mkdir -p /scratch && chown 10001:10001 /scratch && chmod 700 /scratch
COPY --chown=10001:10001 . /opt/millwright
ENV PATH="/opt/millwright/bin:${PATH}"
USER 10001:10001
RUN millwright --version && git --version && age --version
DOCKERFILE
image_id=$(docker image inspect --format '{{.Id}}' millwright-rehearsal:local)
```

Have an existing timer or scheduler run the following on an approved cadence, serialized with manual upgrades and other backups. An [automatic update](factory-updates.md) waits for a running drill. Supply the registered controller UUID, pinned image ID and public recipient from trusted configuration. Use an existing owner-only output directory on encrypted storage, outside `MW_HOME`. Give every invocation a fresh file name.

```sh
set -eu
umask 077
export MW_HOME=/srv/millwright/home
release=$(cd /srv/millwright/platform/current && pwd -P)
export PATH="$release/bin:$PATH"
output="/srv/millwright/archives/mw-$(python3 -c 'import uuid; print(uuid.uuid4().hex)').age"
python3 -IB "$release/scripts/rehearse.py" --controller "$controller" \
  --image "$image_id" --output "$output" --recipient "$recipient" --disk
```

The owner backup compresses one frozen snapshot and feeds those bytes into two separate age encryptors. The retained archive has only the original recipient. A fresh key opens only the disposable copy. That key passes through memory and the guest's temporary filesystem. The guest sees an isolated copy of the writer marker. It has no network, live mounts or writable image. A version mismatch fails the preflight. The script checks both ciphertext hashes, restores the disposable copy with the normal reader, verifies SQLite, audit history, evidence and Git mirrors, and checks paused dispatch, reset access and unchanged live authority.

By default the guest uses memory for all files. For large installations, `--disk` gives the guest one CPU, 1 GiB RAM and an anonymous volume for the test archive, decrypted data and restored home. Use encrypted local Docker storage with enough space for all three, plus the host's snapshot and two encrypted outputs. Docker removes the guest and its anonymous volume on exit. Use encrypted or disabled swap. Inspect interrupted runs for leftover storage.

Keep stdout privately. Require exit zero and a fresh `ok` receipt with `scope=same_snapshot_separate_identity`. Compare `archive.snapshot_audit` with `drill.snapshot_audit`. The first records the frozen event count and last hash. The second comes from verifying the chain before the restore changes any records. The later `drill.events` includes recovery itself. Compare `drill.heads_sha256` against the source pins at capture time. It hashes compact Python JSON of sorted `[project, repository, full branch ref, commit]` rows. Check the four reconciliation counts below before any live recovery. Only `archive.output` is a retained backup. Include it in normal upload and rotation or retain it separately until superseded. This script does not upload or rotate files. On failure check whether the retained archive already exists before retrying. Alert on failed or stale checks. This evidence covers a snapshot round trip. Custody of the recovery key, availability of the S3 version and restart remain separate checks.

### Stage a disk rehearsal on a second volume

This optional Linux mode moves the anonymous frozen tar off the controller disk. Keep the private staging directory, both encrypted outputs and Docker's local anonymous volumes on the same **other** encrypted filesystem. Use a trusted, local Linux daemon and confirm the mounts, encryption, swap, image and available space independently. Use a 0700 staging directory owned by the controller account. The staging filesystem needs unnamed files and allocation support. Give the output a new name each time. Never put the plan or staging area in a project checkout.

Prepare a JSON file in a private directory before invoking the script. Record a fresh request ID once, using `rehearse-` followed by 32 lowercase hexadecimal digits. Use positive integer byte counts. Derive the bounds from a current inventory and policy for this backup. Include growth, allocation overhead and concurrent writers. The following example describes a small test fixture.

```json
{
  "request": "rehearse-237dda9be55e4da9b7b6dc1f4a3d399c",
  "directory": "/mnt/recovery/frozen",
  "material": 8388608,
  "limit": 16777216,
  "expanded": 20971520,
  "data_spare": 31457280,
  "spare": 104857600
}
```

* On the controller disk, `material` must cover the database copy, unique workspace files, directory blocks, metadata and growth. Include the full files that will be read from Git for compact checkouts. Leave `data_spare` available. The controller charges the copies before writing and reports `archive.material`. The rehearsal verifies this receipt, `archive.scratch` and `archive.expansion` before restoring. A missing or altered receipt stops the rehearsal even if both encrypted files exist.
* On the second disk, bound the whole frozen tar with `limit`. Set `expanded` high enough to hold the extracted archive and a separate copy of every shared draft. Before encryption the controller charges each file rounded to the destination block size, plus one block per directory. A 4 MiB draft in seven workspaces costs at least 28 MiB when restored. Include additional space for filesystem metadata, the database journal, recovery changes and growth. Leave `spare` available throughout.
* Each encrypted stream gets the tar limit plus two percent rounded up and 16 MiB. Allow for both host outputs during capture and restore. The restore adds two guest streams and twice the larger of the tar and expanded bounds. The script checks the larger peak up front. It measures available space again after the controller closes the anonymous tar and before the guest writes. It never assumes the space was reclaimed.

Add `--staging-plan "$plan"` to the disk command above. The preview shows its `plan` and `approval` without contacting Docker or the controller. Check the resolved paths, devices, directories, request, output, recipient, controller, image and both budgets. With existing authority, repeat the same command with `--approve "$approval"`. A changed binding requires a new review. A refused staged request ends the run. There is no automatic fallback. Check `storage` and `drill.storage` in the success receipt, including both guest measurements and the final host reserves.

These measurements cannot guarantee future space. Continue enforcing site limits and monitoring peaks. Keep the request, approval and result privately. After an interruption, inspect the original output, backup record and request history before deciding on another drill. The one-time identity cannot be regenerated. A failed rehearsal may have created a valid retained archive. Keep the normal archive schedule, retention and off-host checks separate.

### Close the disposable copy before restoration

For a local Linux disk rehearsal, `--handoff-plan "$plan"` lets the host close its temporary copy before the guest decrypts the archive. Use the same pinned image, private directories, separate filesystems and review process as above. This option requires `--disk`. Choose one plan option per invocation. The existing disk command and `--staging-plan` retain their original behavior and approvals.

* With `directory` in the JSON, the preview selects `backup.staged` and enforces the same material, frozen tar and expansion receipts.
* Omit only `directory` to select ordinary `backup`. The frozen tar stays on the controller disk, so the preview requires `material + limit + data_spare` there. Ordinary capture has no material, tar or expansion receipts. Use only with independent bounds and monitoring for those costs. If the bounds are uncertain, use the staged option or stop and measure.

Review the operation, destination, input limits, filesystems and both budgets in the preview. Run with the matching `--approve` digest only under existing authority. A staging approval cannot authorize an early close. Keep any independent capacity and retention checks in place.

For this plan, round the encrypted stream allowance up to a filesystem block. During transfer, allow for two host files and the guest input. During restoration, allow for one retained host file, the guest input and its decrypted compressed file. Reserve three stream allowances, twice the larger of `limit` and `expanded`, and the entire `spare`. The staged capture also needs room for its frozen tar and both host files plus `spare`. The preview uses the higher peak. These are admission checks. Other writers can consume free space during a drill.

The sender holds back the final block until it has checked the retained file, removed and closed its own private trial file and measured free space again. The guest requires the exact length and end of input, flushes the file to disk and independently checks capacity before restore. Check `storage.handoff`, `drill.storage.incoming` and `drill.storage.ready` alongside the original audit, repository and storage checks. A lost proof or insufficient space fails the rehearsal. Preserve the retained file and reconcile the original request before taking further action. The off-site drill and all existing retention rules are unchanged.

## Rehearse and verify restart

Use a trusted Linux image containing a verified Millwright installation for the archive, Python 3.11 or later, Git and age on PATH. The image must work as UID 10001 and declare no volumes. Select its exact local SHA-256 image ID. The container receives the private key through stdin. The Docker daemon and chosen image must be trusted. The command refuses network daemon URLs. Use a genuinely local socket. A forwarded socket can send secrets elsewhere.

```sh
image_id=$(docker image inspect --format '{{.Id}}' "$trusted_image")
millwright factory recovery forge --drill "$image_id" --identity /private/recovery.agekey
millwright factory status forge
```

The operator fetches and hashes the recorded S3 version. A separate read on the live host encrypts a copy of the matching writer marker to the recovery recipient. The disposable container runs without network access, host mounts or a writable image. It performs the normal restore on temporary filesystems, verifies controller identity, SQLite integrity, audit history, paused dispatch and reset access, then exits. Keep the dated `recovery-drill.json` receipt. A historical pass covers only its tested version. Remove temporary identity files after confirming custody.

Both drills return counts for uncertain effects (`uncertain`), pending Git pushes and uncertain GitHub writes (`publications`), detached environments (`detached`) and repository conflicts (`reference_conflicts`). The guest keeps the underlying identifiers private. An isolated restore can pass with unresolved work.

For the off-site drill, factory status shows the last matching test time and these counts. A positive count makes the restore check partial. A missing or invalid count in an older receipt appears as `null` and also leaves the check partial. Inspect the restore record and confirm outstanding writes with their destinations before any retry. Even four zeros describe only the frozen snapshot. Reconcile activity between the snapshot and the original writer stopping before resuming work.

For a restart exercise, first check for running attempts, queued dispatch and active operator sessions. Preserve the current controller ID, boot session, audit head and approved deployment record. Obtain reboot authority. Reboot only the recorded EC2 instance once. Reconcile an uncertain response by checking the boot session. After startup, rerun `millwright factory status forge` and check that the same controller is healthy on a new boot. Inspect deep health, storage, the worker, held work, the timer and any enabled private access or gateway routes. Verify audit continuity. Retain manual dispatch unless separately authorized. Never promote a rehearsal or connect a copied writer marker to a live installation.
