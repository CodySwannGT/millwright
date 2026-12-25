# Recover an AWS factory

Use this optional component on a deployed AWS factory with a working controller. Keep the existing daily encrypted volume snapshots. An application archive gives the operator a consistent database, project mirrors, eligible drafts, artifacts and history. See [the recovery procedure](ops.md) for credential exclusions, writer authority and live failover.

The original factory stack stays in place. A separate CloudFormation stack provisions a private versioned S3 bucket in the same account and region. A policy on the existing host role grants only TLS uploads to one object. The administrator verifies each inspected version independently. The host has no new read or delete grant. Previous versions expire after 14 days. The current version and bucket survive stack deletion. Budget for full versions, requests and any data transfer. The same account and region remain a shared failure domain.

## Prepare custody and storage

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

The first export runs immediately. The system timer runs at midnight and noon UTC with missed-run catch-up. Local exports retain four copies. A matching first-boot user timer is disabled after the replacement uploads. The controller account creates the encrypted export. Only the host uploader needs the instance role. The upload uses a single PUT with a 5 GiB application limit. Ensure adequate memory and free space for the database copy, temporary archive and retained copies.

Inspect `systemctl status millwright-archive.timer` and `journalctl -u millwright-archive.service` through an authorized administrator on failure. Reconcile the latest S3 version before a manual retry. A missing, changed or stale version, mismatched metadata, failed service or suspended versioning fails the off-host readiness check. Preserve `recovery-latest.json` independently. Status refreshes this file. To suspend uploads, disable the system timer with `systemctl disable --now millwright-archive.timer` as administrator and check for any running service. Keep the bucket and restore evidence. Remove the separate stack only under explicit authority. Key rotation requires custody of both keys until old versions are retired.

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

Keep stdout privately. Require exit zero and a fresh `ok` receipt with `scope=same_snapshot_separate_identity`. Compare `drill.heads_sha256` against the source pins at capture time. It hashes compact Python JSON of sorted `[project, repository, full branch ref, commit]` rows. Review uncertain effects, detached environments and reference conflicts before any live recovery. Only `archive.output` is a retained backup. Include it in normal upload and rotation or retain it separately until superseded. This script does not upload or rotate files. On failure check whether the retained archive already exists before retrying. Alert on failed or stale checks. This evidence covers a snapshot round trip. Custody of the recovery key, availability of the S3 version and restart remain separate checks.

## Rehearse and verify restart

Use a trusted Linux image containing a verified Millwright installation for the archive, Python 3.11 or later, Git and age on PATH. The image must work as UID 10001 and declare no volumes. Select its exact local SHA-256 image ID. The container receives the private key through stdin. The Docker daemon and chosen image must be trusted. The command refuses network daemon URLs. Use a genuinely local socket. A forwarded socket can send secrets elsewhere.

```sh
image_id=$(docker image inspect --format '{{.Id}}' "$trusted_image")
millwright factory recovery forge --drill "$image_id" --identity /private/recovery.agekey
millwright factory status forge
```

The operator fetches and hashes the recorded S3 version. A separate read on the live host encrypts a copy of the matching writer marker to the recovery recipient. The disposable container runs without network access, host mounts or a writable image. It performs the normal restore on temporary filesystems, verifies controller identity, SQLite integrity, audit history, paused dispatch and reset access, then exits. Keep the dated `recovery-drill.json` receipt. A historical pass covers only its tested version. Investigate uncertain effects and detached environments before any real resumption. Remove temporary identity files after confirming custody.

For a restart exercise, first check for running attempts, queued dispatch and active operator sessions. Preserve the current controller ID, boot session, audit head and approved deployment record. Obtain reboot authority. Reboot only the recorded EC2 instance once. Reconcile an uncertain response by checking the boot session. After startup, rerun `millwright factory status forge` and check that the same controller is healthy on a new boot. Inspect deep health, storage, the worker, held work, the timer and any enabled private access or gateway routes. Verify audit continuity. Retain manual dispatch unless separately authorized. Never promote a rehearsal or connect a copied writer marker to a live installation.
