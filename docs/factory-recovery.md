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

## Restore enrolled repositories

Git mirrors, intelligence and private drafts travel in the encrypted backup. A project that [preserves archives in Git](operator.md#preserve-reviewed-archives-in-git) requires a compatible controller. Its database has minimum reader version 2 and its export uses restore schema 3. Older readers must decline these backups before importing state.

Keep the restored controller paused. A relocated mirror can be rebound only from the exact managed reference location. Review any `reference_conflicts` in the restore receipt. Edited project pages are preserved. The backup retains the Git mirrors. Separate reference checkouts can be recovered locally from them. Preview the repair with the controller still paused.

```sh
millwright enroll --recover-references --factory forge --project store
millwright enroll --recover-references --factory forge --project store --approve "$approved_digest"
millwright enroll --recover-references --factory forge --project store --check
```

Check the controller, restore ID, missing references and both pin sets before authorizing the digest. A later verified fetch can leave the protected mirror ahead of the original checkout. Recovery restores only the original enrollment commits and honors the original asset boundary. It never queries upstream, resets existing checkouts or changes the protected branch. Recheck after interruption and preview any remaining work. A `references_verified` result confirms the local pins only. The ordinary source-based `enroll --check` still rejects drift. Reconcile upstream changes separately before resuming work.

## Rehearse and verify restart

Use a trusted Linux image containing a verified Millwright installation for the archive, Python 3.11 or later, Git and age on PATH. The image must work as UID 10001 and declare no volumes. Select its exact local SHA-256 image ID. The container receives the private key through stdin. The Docker daemon and chosen image must be trusted. The command refuses network daemon URLs. Use a genuinely local socket. A forwarded socket can send secrets elsewhere.

```sh
image_id=$(docker image inspect --format '{{.Id}}' "$trusted_image")
millwright factory recovery forge --drill "$image_id" --identity /private/recovery.agekey
millwright factory status forge
```

The operator fetches and hashes the recorded S3 version. A separate read on the live host encrypts a copy of the matching writer marker to the recovery recipient. The disposable container runs without network access, host mounts or a writable image. It performs the normal restore on temporary filesystems, verifies controller identity, SQLite integrity, audit history, paused dispatch and reset access, then exits. Keep the dated `recovery-drill.json` receipt. A historical pass covers only its tested version. Investigate uncertain effects and detached environments before any real resumption. Remove temporary identity files after confirming custody.

For a restart exercise, first check for running attempts, queued dispatch and active operator sessions. Preserve the current controller ID, boot session, audit head and approved deployment record. Obtain reboot authority. Reboot only the recorded EC2 instance once. Reconcile an uncertain response by checking the boot session. After startup, rerun `millwright factory status forge` and check that the same controller is healthy on a new boot. Inspect deep health, storage, the worker, held work, the timer and any enabled private access or gateway routes. Verify audit continuity. Retain manual dispatch unless separately authorized. Never promote a rehearsal or connect a copied writer marker to a live installation.
