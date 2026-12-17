# Private link to a credential gateway

Use one registration per workload host. This optional command connects dedicated, non-overlapping VPCs in two AWS accounts in the same commercial region. It changes network reachability. It grants no gateway operation, job identity or secret access.

Before planning, confirm that the source and gateway instances are running and use stable primary private IPv4 addresses. Review the gateway security group separately. Allow TCP 8443 only from approved host addresses with a `/32` suffix. A route is destination-specific and applies to every host sharing the route table. It cannot enforce a source address or port. Check network ACLs, source security groups, host routes and container network overlaps. Never publish the listener to the internet.

Use authorized AWS CLI profiles on a private operator workstation. Both principals need STS identity and EC2 instance, VPC and route table reads. The requester also inspects peering connections. Creation needs requester peering creation and tagging, gateway acceptance, and route creation in each applicable table. For a CI guard change only, grant Systems Manager SendCommand for AWS-RunShellScript on that CI instance and GetCommandInvocation. Treat this as root access. Obtain approval for both accounts and any transfer charges.

## Review

Replace all example identifiers. Use `"source":"factory"` with `ciGuard` omitted for a factory host. A CI link without `"ciGuard":true` leaves the job firewall unchanged and the private gateway blocked from jobs.

```sh
umask 077
cat >link.json <<'JSON'
{
  "source": "ci",
  "ciGuard": true,
  "from": {
    "account":"111111111111", "profile":"build", "region":"us-east-1",
    "instance":"i-11111111111111111", "vpc":"vpc-11111111111111111"
  },
  "gateway": {
    "account":"222222222222", "profile":"vault", "region":"us-east-1",
    "instance":"i-22222222222222222", "vpc":"vpc-22222222222222222"
  }
}
JSON
millwright gateway link plan build-vault --config link.json
millwright gateway link show build-vault
```

Plan performs AWS reads. Show reads the local plan. Review both principal ARNs, all associated IPv4 blocks, effective subnet or main route tables, both destination host routes, the existing peering ID if any, and the complete optional CI command. The digest binds these facts. Protect the local registry under `MW_OPERATOR_HOME` or `~/.millwright-operator`. Do not place it in a project.

## Apply and reconcile

Only after approval of that specific plan and targets, run

```sh
millwright gateway link apply build-vault --approve REVIEWED_SHA256
millwright gateway link status build-vault
```

Begin within 24 hours. Apply rechecks both identities and targets. It uses a reviewed active peering or creates one tagged with the plan digest and accepts it from the gateway account. It adds the return and forward `/32` routes without replacing existing entries. A conflicting route or unrelated pending peering requires review.

The optional CI command validates the active ushr guard and persistent rules. It inserts a single exception for traffic arriving from `ushr-jobs` to the gateway IPv4 address on TCP 8443 immediately before the private IPv4 drop. It checks the updated file with `nft -c`, installs the file atomically, inserts the live rule if missing and checks readback. Metadata and IPv6 denials remain. It does not restart Docker, systemd services or runners. Every job on that bridge gains network reachability. Keep enforcing workload authentication and per-operation policy at the gateway.

After a timeout inspect status before retrying the same approved apply. Preserve the registration and its intent. A retry reconciles the tagged peering, existing host routes and recorded command ID. Pending operations may need time to propagate. Investigate guard failures before retrying. Completed links are checked without resending the command. Status reads live EC2 state. `guard_verified_at` records the last successful application in Unix seconds. It is historical. Confirm actual access separately with a scoped gateway request and a negative control. An active peering alone does not prove service health.

There is no automatic rollback or deletion. For replacement or retirement, obtain separate approval. Remove obsolete firewall exceptions from both the live chain and the persistent file, review both host routes and security group rules, and verify other links before removing any shared peering. Revoke access before releasing or reassigning a private address.
