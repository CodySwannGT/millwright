# Private Ubuntu factory host

Use a new official Ubuntu 24.04 LTS amd64 Nitro instance in the client's private subnet. The deployment needs egress to AWS APIs, the Ubuntu archives, Snap Store, Docker Hub, Playwright's download hosts and any selected optional package origins. No inbound security group rule is required. Infrastructure, snapshots, transfers and provider usage may incur costs. Obtain approval before deployment. Use one trust domain per host.

The stack verifies the private S3 bundle before invoking `scripts/aws_bootstrap.sh` as root under cloud-init. Treat the approved plan, bootstrap hash and release signer as security boundaries. The bootstrap is for this dedicated image only. It manages system services, SSH access, package selection and a new data volume. Never run it directly against a workstation or existing client host.

## Storage and restart

The stack allocates an encrypted retained gp3 volume at the EC2 attachment name `/dev/sdf`. Linux may assign a different device number on each boot. The root storage service checks the [IMDSv2 identity](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/configuring-instance-metadata-service.html), region, availability zone, [EC2 attachment and encryption](https://docs.aws.amazon.com/cli/latest/reference/ec2/describe-volumes.html), size and unique [Nitro NVMe serial](https://docs.aws.amazon.com/ebs/latest/userguide/identify-nvme-ebs-device.html).

Only initial setup can format a new, snapshot-free volume less than an hour old. It verifies the AWS-owned creation tags for the exact stack and logical data volume, the EBS attachment and NVMe serial, partitions, signatures and mount use. [AWS may supply pseudorandom bytes on new volumes](https://docs.aws.amazon.com/us_en/AWSEC2/latest/UserGuide/data-protection.html). A zero-byte sample cannot establish provenance. Before formatting, it reserves an ext4 UUID in `/var/lib/millwright-ebs.json` on the OS disk. A retry or reboot requires matching filesystem identity. Storage verification creates a root-owned proof under `/run`. Preflight matches the live boot, mount, device and serial to that proof. No EC2 permissions are delegated for preflight.

After an authorized restart confirm the same instance UUID, a changed preflight boot session, healthy scheduler progress and successful Docker and encryption checks. Use Session Manager or the approved private SSH route. From an authorized root session run

```sh
systemctl status millwright-guard millwright-storage docker
runuser -u millwright -- /usr/local/bin/millwright preflight
runuser -u millwright -- /usr/local/bin/millwright status
runuser -u millwright -- /usr/local/bin/millwright health --controller --deep
```

Missing identity, unavailable metadata or failed verification holds user service startup. Inspect `journalctl -u millwright-storage` and the EC2 attachment. Once corrected, start the storage service and `user@$(id -u millwright).service`. Never erase the UUID record or initialize a retained disk to bypass a failure. A replaced host or restored snapshot needs manual recovery with the old writer fenced. Preserve the original disk and inspect a read-only copy before choosing a recovery path. See [operations](ops.md) for backup, restore and custody requirements.

## Authority and dependencies

The non-root account uses `/srv/millwright/account`, state in `/srv/millwright/home` and signed releases in `/srv/millwright/platform`. The wrapper sets HOME, MW_HOME, PATH and user bus variables. Systemd lingering starts the controller after storage verification and Docker. Commissioning runs synthetic checks and leaves autonomous dispatch disabled. The installer caches the three Makefile image digests and the signed release's Playwright Chromium version. Ubuntu's [user namespace policy](https://documentation.ubuntu.com/release-notes/24.04/) gets an exception for the exact headless executable. On browser upgrades install the matching browser, update the path in `/etc/apparmor.d/millwright-browser`, reload that profile and recommission with the sandbox enabled.

Only the supplied owner key can log in over SSH as `millwright`. Without a key SSH logins are denied. Treat this account, including its Docker access, and administrative SSM sessions as host administrators. Keep them away from untrusted agents. Host metadata is restricted to root, with forwarding blocked by nftables and IMDSv2 hop limit one. Preserve container isolation and never mount the host Docker socket in workloads.

For a new or existing deployment with access off, use [optional private access](factory-access.md) after the first live status. For unattended first boot, select the access fields in the AWS plan.

Optional [Rex](https://www.superlogical.com/rex/docs/linux/installation) runs the personal user service on its Unix socket. Connect over `ssh://millwright@PRIVATE_HOST` after verifying the host fingerprint over SSM. The checksum-pinned Superlogical 1.0.1 package is held to avoid Ubuntu's unrelated rex package. Review the checksum before a deliberate upgrade. Optional [Tailscale](https://tailscale.com/docs/reference/tailscale-cli/up) uses an approved one-use auth key in a named SSM SecureString and a private temporary file. Restrict access by tailnet policy. Remove the spent parameter under the client's retention policy. Tailscale SSH stays disabled.

Optional host CLIs use registry-verified Linux binaries for Codex 0.178.0 and Claude Code 2.1.348. They provide operator tools. No model identity, paid inference, worker image, agent login, project or route is authorized by installation. For automated use, separately approve pinned worker images containing the tools, bounded provider profiles and their credentials.

## Backups

With an approved public age recipient, a systemd user timer writes an immediate export and repeats at midnight and noon host time. It retains four successful application exports under `/srv/millwright/backups` outside MW_HOME. Only receipt-matched files with intact hashes are pruned. New timers pin the controller identity and refuse the next export if a fifth managed file remains. See [ordinary retention and inspection](factory-recovery.md#if-a-fifth-file-remains). A product update leaves previously installed timer scripts in place. Keep the age identity off-host. Separately protect signing and credential keys. Exports share the data disk's failure domain, so arrange independent copies and test restores. The optional [off-host archive](factory-recovery.md) sends one PUT up to 4 GiB and, with a reviewed multipart schedule, larger exports in streamed 256 MiB parts. An approved uploader change replaces an earlier uploader in place. Status names a retention stop as `retention_blocked`. Without a recipient the initial health gate permits only the explicit `backup_overdue` warning. EBS snapshots do not clear this application warning.
