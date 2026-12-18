# Dedicated AWS credential gateway

Use this optional host for the [credential gateway](credential-gateway.md). Provisioning creates an **inactive host**. Routing, client enrollment, secret custody and service activation each need separate authority. The operator commands run outside the controller and use its private operator registry (`MW_OPERATOR_HOME`, default `~/.millwright-operator`).

## Select the account and network

Use a dedicated commercial AWS account with an already approved [foundation](aws-foundation.md) deployment in this registry. Verify account isolation across regions with the account administrator. Inspection rejects another registered factory or CI workload in that account and any other live or stopped EC2 instance in the chosen region. The gateway inherits the foundation's approved account, profile, region, zone, VPC, subnet, bundle bucket and public address choice.

Choose an available Canonical Ubuntu Server 24.04 amd64 AMI and zone offering `t3a.micro`. Identify a free private IPv4 host address. For the default foundation CIDR, `10.76.0.10` lies in the private subnet. With `publicIpv4: true` use an address such as `10.76.8.10` in the public subnet. The first four and last addresses in a subnet are [reserved by AWS](https://docs.aws.amazon.com/vpc/latest/userguide/subnet-sizing.html). In either mode the gateway listens on its private address. Specify one to 32 unique RFC 1918 peer host addresses outside this VPC, each with a literal `/32`. Confirm the peer networks do not overlap.

```sh
umask 077
millwright gateway aws example | jq -e .result >gateway.json
```

Replace the example with approved values. The file has exactly four fields.

```json
{
  "foundation": "gateway-net",
  "ami": "ami-0123456789abcdef0",
  "privateIp": "10.76.0.10",
  "peers": ["10.80.0.12/32"]
}
```

## Prepare and inspect

Run on the operator machine with AWS CLI v2, a named profile, Node/npm and OpenSSL 3. Keep profile credentials outside the registry. The operator needs STS identity, EC2 descriptions (including instance type offerings, network interfaces and security groups), S3 ownership and public-access metadata, pricing and CloudFormation stack reads.

```sh
millwright gateway aws init vault --config gateway.json
millwright gateway aws prepare vault
millwright gateway aws inspect vault
millwright gateway aws plan vault
```

For a local signed release use `millwright gateway aws prepare vault --feed /absolute/feed --signer SHA256_OF_TRUST_PEM` in place of the default preparation. Verify the signer independently. The feed contains `trust.pem`, `stable.json`, `stable.sig` and the digest-named tarball for the same Millwright version on Linux x86_64. Preparation installs the locked CDK dependencies locally. A populated npm cache permits `npm_config_offline=true`. A plan made before inspection is reviewable and cannot deploy. Inspection must be less than 24 hours old at first create. Rerun inspection and planning after any target or price change.

## Authorize one host

Review `millwright gateway aws show vault` and the template at `result.review`. Confirm the approver accepts the account, caller, peers, subnet, private IP, signed package, bundle, instance and price. The plan covers one on-demand `t3a.micro` with standard CPU credits and a 16 GiB encrypted gp3 root disk. A public foundation adds an auto-assigned, billable public IPv4. Include foundation costs, network usage, S3, logging and taxes separately. Only TCP 8443 from the listed private sources is admitted. No SSH key is installed. The host needs outbound access for Ubuntu, Snap, AWS, GitHub releases and approved providers.

Deployment needs the exact bundle's conditional S3 upload/readback and CloudFormation creation with IAM, including EC2, security group, instance profile and role operations. The instance role permits just the install object read, a stack signal and SSM channels with instance registration. The instance requires IMDSv2 and the host firewall blocks metadata access for unprivileged processes. SSM operators have root-equivalent access. Scope and audit that access separately.

After explicit approval for deployment and spending, supply the reviewed `result.plan_sha256`.

```sh
millwright gateway aws deploy vault --approve REVIEWED_SHA256
millwright gateway aws status vault
```

The stack uses termination protection. If interrupted, resume using the same approval. A repeated successful deployment returns a historical receipt. Use `status` for fresh EC2, ingress and SSM readback, or `steps` for the last saved status. Status sends a fixed administrative SSM command. Host readiness covers installation and identity. Expect `active: false` and `enabled: false` at first boot. Neither flag proves a provider call succeeded.

## Identity and activation boundary

The host installs a root-owned signed Millwright tree with `/usr/local/bin/millwright` and the [official bws 2.1.0](https://github.com/bitwarden/sdk-sm/releases/tag/bws-v2.1.0) Linux x86_64 GNU archive pinned to SHA-256 `ba8233c3a4aee5d43e3c73bbd04d99e9bc5aba13bbbfd06d89b073abe732b860`. The non-login `mwgateway` account owns `/srv/mw-gateway` and `/run/mw-gateway` with mode 0700. Its Ed25519 signer, TLS private key and certificate stay under the service home. Status returns the original public signing key in `public` and a self-signed PEM server certificate in `certificate`, after checking the current files. Pin the exact certificate and private IP through this authenticated channel. Rotate before the 365-day certificate expires. Any replacement requires fresh identity review and client pinning.

Establish [private routes](gateway-link.md) separately. Do not put a Bitwarden token into the host plan, user data, arguments, SSM command text, logs or a client project. The host has no parameter-reading grant. An authorized administrator must independently provision the service's protected token and reviewed policy and enroll approved clients. Configure remote TLS on the assigned private address and TCP 8443.

## Recognize an independently installed upgrade

Before an authorized upgrade, run `millwright gateway aws status vault` and retain the operator registry. The saved status pins the gateway signing identity and TLS certificate. Keep the original deployment, plan and signer. With host administration access, stage a newer signed Linux release with the existing installer and `--stage-only` under `/opt/mw-gateway`. Preserve root ownership, readable files, execute bits and traversable directories. Update the package and version in `/etc/mw-gateway/host.json`, point `/usr/local/bin/millwright` to the new tree's `bin/millwright` and restart any running gateway service on that tree. Preserve the identities, service account, policy and secrets.

Use the operator release that matches the installed version and the original AWS role. Supply the verified Linux feed for that version. Review the preview's deployment, instance, signer, identity hash, version and package before approving.

```sh
millwright gateway aws reconcile vault --feed /absolute/feed
millwright gateway aws reconcile vault --feed /absolute/feed --approve REVIEWED_SHA256
millwright gateway aws status vault
```

The preview and approval use read-only SSM checks. Approval saves a separate local `reconciliation.json`. An identical retry verifies the live installation again. Status and policy operations reject an unreviewed version change and recheck the approved installation, file inventory and identities on every use. Reconciliation never installs software, changes access or replaces the deployment receipt.

## Configure the service

Prepare a [remote access policy](gateway-remote.md) for this host. Review the clients, workflow revisions, exact routes, server fingerprint, signing identity and expiry. Policies are nonsecret metadata visible to administrative SSM readers. Keep passwords, keys and secret values out of them. The AWS path limits encoded policies to 12,000 bytes.

```sh
millwright gateway aws policy vault --config policy.json
millwright gateway aws enroll vault --approve REVIEWED_POLICY_SHA256
millwright gateway aws activate vault --approve REVIEWED_POLICY_SHA256
millwright gateway aws status vault
```

Use the policy plan digest for both operations. Skip enrollment for a public provider or an already provisioned token. Enrollment uses local `age` and a single-use key in the host runtime directory. Enter the dedicated machine access token at the hidden prompt or supply it on standard input from a trusted secret source. The remote command carries ciphertext. The persistent token file is owned by the service user on the encrypted disk. The operator and AWS administrators with SSM access are trusted. Resolve an interrupted enrollment before retrying. Check for stale root-only enrollment files in `/run` after an interruption.

Activation checks the plan again on the host, installs the policy, pins the digest under `/etc/mw-gateway`, enables and restarts the service, then checks its listening process. Verify authenticated access and a signed outcome for each workload. A stored token alone proves no access. If Bitwarden accepts a machine token but returns 404, check the [machine account's project assignment](https://bitwarden.com/help/machine-accounts/#add-projects-to-a-machine-account) and the item UUID. Grant only **Can read** on the approved project.

For rotation, enroll a new token under the same approved policy, verify it, then revoke the old one. Stop the service before enrolling against a different policy. To withdraw activation, disable and stop the unit, remove the approval and revoke provider access. Preserve required audit records securely before separately approved termination. Deletion of the instance deletes its root volume and local identities.
