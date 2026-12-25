# Reuse AWS access across factory operators

Give each trusted operator machine its own identity and give the same job the same profile name everywhere. For example, both a MacBook and a Mac Mini can use `mw-observe`. Claude, Codex and scheduled tools under that trusted OS account can use the normal AWS CLI or SDK. A new chat needs no AWS login. Use a different OS account and key for a different trust boundary. Each profile grants the target role's **full AWS permissions** to every process that can use that key.

Choose the simplest identity that works.

* On AWS prefer a dedicated [workload role](https://docs.aws.amazon.com/IAM/latest/UserGuide/best-practices.html). A trusted EC2 process can use a native profile with `credential_source = Ec2InstanceMetadata` and an approved `role_arn`. Keep the factory's worker and uploader isolation intact.
* For trusted operators on different hosts with a private route, use the dedicated issuer below. Its own AWS identity can come from an EC2 instance role or a single restricted Bitwarden Secrets Manager project. Only the issuer needs that source. Clients keep a local private key and public configuration. The issuer can serve several approved roles per device.
* Keep human administration on SSO and protected CI jobs on their own scoped federation. Give isolated workers [named reads](credential-gateway.md) when they need a result. Keep the operator key away from repositories, workers, untrusted shell sessions, CI and factory backups.

## Set boundaries once

Use an isolated service account and a **separate gateway home, signer, listener and policy** for AWS sessions. Use private network access and protect the service account, executables, PATH, logs and encrypted storage. No listener is needed on a client. The issuer requires a trusted AWS CLI v2 on PATH. Only pinned mTLS identities can request roles. The ordinary gateway call, list and MCP tools cannot obtain sessions.

Define the roles independently in IAM. The issuer needs only `sts:AssumeRole` on the exact approved role ARNs. Each role's trust policy should admit only the intended issuer principal and require the binding's `sts:ExternalId`. Use a unique binding per trust relationship. Keep trust administration, approval, spending limits and recovery authority independent. IAM and resource policies enforce the operations, regions, accounts and data allowed. The profile name and region setting alone impose no such limits.

For example, an observer might have capacity metrics and approved backup verification. Keep a verifier independent of the uploader. [S3 metadata checks](https://docs.aws.amazon.com/AmazonS3/latest/API/API_HeadObject.html) can grant object read access too. Delegate only the intended encrypted object scope. Use separate roles for operating a factory, bounded experiments in a sandbox and protected delivery. Limit instance sizes, quantity, lifetime and concurrent experiments before authorizing billable work. An AWS budget alert can arrive after charges accrue. This gateway creates no IAM roles, grants, spending limits, hosts or network routes.

## Enroll one device

1. Install a verified Millwright build on the issuer and each client. Follow [private TLS setup](gateway-remote.md#1-establish-identities) to initialize the issuer signer and TLS files. On each device use a new, private directory on encrypted storage. Transfer only the resulting public identity to the operator over an authenticated channel.

```sh
umask 077
device="$HOME/.mw-aws"
millwright gateway identity --home "$device" >device-public.json
```

2. On the issuer build the following policy using that public identity, the **verified** target IAM role ARN and its immutable RoleId, and the authorized scope. The scope's instance and binding are 32 lowercase hexadecimal characters. The operator owns the input values. Protect the resulting files. Use a policy lifetime that allows renewal. The gateway requests [30-minute role sessions](https://docs.aws.amazon.com/STS/latest/APIReference/API_AssumeRole.html) and stops issuing with 30 minutes and 30 seconds left.

```sh
umask 077
jq -n --slurpfile device device-public.json --arg ip "$PRIVATE_IP" \
  --arg role "$ROLE_ARN" --arg id "$ROLE_ID" --arg region "$REGION" \
  --arg instance "$INSTANCE" --arg binding "$BINDING" --argjson expires "$EXPIRES" '
  {schema:2,expires:$expires,provider:{kind:"ec2"},
   remote:{address:$ip,port:8443,clients:{laptop:$device[0].result}},
   operations:[{auth:"aws-role",fields:{},
     scope:{purpose:"millwright-aws-session-v1",instance:$instance,project:"garden",
       environment:"production",subject:"laptop",binding:$binding,operation:"laptop.observe"},
     aws:{profile:"observe",region:$region,role:$role,role_id:$id}}]}' >"$issuer/policy.json"
millwright gateway plan --home "$issuer"
```

For a second device, add its public identity under a distinct subject and another operation, for example `mini.observe`. Give it the same `aws.profile` to reuse the profile name. Use globally unique operation names and unique profile names per subject. Different clients may have different target roles. Review all clients and roles before approving the new plan.

The `ec2` source is for a dedicated trusted EC2 issuer with IMDSv2 and a narrowly scoped instance role. The [managed gateway host](gateway-aws.md) blocks instance metadata and refuses this source. Preserve that isolation. Check for the CLI in the actual service PATH before using any host.

**Optional Bitwarden source.** For an existing approved IAM access key limited to assuming the intended roles, replace `provider` with the [Bitwarden provider](credential-gateway.md) and add the exact vault item UUID as `secret` on each AWS operation. The item value is one JSON line with only `AccessKeyId` and `SecretAccessKey`. Use a read-only machine account restricted to that dedicated project. Enroll its token once in the protected issuer file `access-token`. Never send that file, the vault value, an SSO token or an AWS credentials file to clients. Use a separate issuer for each trust domain. Rotate the item in place. Each request reads it afresh. A vault error stops issuance.

3. Confirm the plan digest through the trusted operator channel, then serve that exact policy. After a policy change stop the old listener and start the newly approved one. Export the device's public binding in a separate trusted shell.

```sh
millwright gateway serve --home "$issuer" --approve "$APPROVED_DIGEST"
```

```sh
millwright gateway aws-client --home "$issuer" --approve "$APPROVED_DIGEST" \
  --subject laptop >laptop-public.json
```

4. Transfer the public binding intact to the intended device. Verify its server pin, roles, account, scope and client fingerprint independently. Keep its enclosing JSON. Use absolute, canonical paths. The optional `--executable` argument accepts a stable absolute link to this installation's binary, such as a verified `current/bin/millwright`, so upgrades can retain the profile. Without it, regenerate the config if the installation path changes.

```sh
umask 077
install -m 0600 laptop-public.json "$device/roles.json"
millwright gateway aws-profile --remote "$device/roles.json" >"$device/config.new" &&
  mv "$device/config.new" "$device/config"
```

5. In the trusted tool's startup environment point the [AWS credential process provider](https://docs.aws.amazon.com/sdkref/latest/guide/feature-process-credentials.html) at this isolated config. Keep the ordinary personal AWS configuration separate. Start with a clean environment. For a CLI identity check on the example profile, run the following in the authorized account.

```sh
env -i HOME="$HOME" PATH="$PATH" AWS_CONFIG_FILE="$device/config" \
  AWS_SHARED_CREDENTIALS_FILE=/dev/null AWS_EC2_METADATA_DISABLED=true \
  AWS_IGNORE_CONFIGURED_ENDPOINT_URLS=true AWS_PAGER="" \
  millwright factory discover --scope identity --profile mw-observe \
  --region "$REGION" --account "$EXPECTED_ACCOUNT"
```

Use the same environment with `AWS_PROFILE=mw-observe` for trusted SDK consumers. Remove higher-priority credentials, other providers and endpoint overrides. No human sign-in is involved. If the issuer is unavailable, the operator must hold work that depends on a fresh result. Never switch to an administrator profile automatically.

## Verify, rotate and revoke

The issuer checks both the AssumeRole response and GetCallerIdentity with the returned session. It verifies account, role name, RoleId, session name and expiry. A replaced role needs a new approval. In-place IAM policy changes take effect independently, so protect and audit role administration. The session name contains the client certificate fingerprint prefix and the gateway audit sequence. Keep AWS logging separate. An issuance receipt binds the role grant digest and client fingerprint. Its distinct purpose prevents it from satisfying a factory readiness check. Verify each downstream action independently.

Treat credential helper output as a secret. Never invoke it by hand, enable debug tracing, export credentials or save its output. Software with access to the key can obtain and retain a session. Protect client OS accounts accordingly. The SDK can reuse sessions in memory. A new CLI process can request a new session. An ambiguous delivery can leave an issued session valid until expiry.

Check both devices with human SSO unavailable. Verify a permitted operation, a cross-device denial, a refresh, and `millwright gateway audit --home "$issuer"`. Revoke a device by removing its subject and all operations, reviewing and restarting the policy, then checking that fresh issuance fails only there. To withdraw all access stop the issuer. Existing sessions can survive until expiry. For immediate containment follow the AWS owner's role-session revocation procedure as well. Renew device and server certificates before expiry and reissue affected public bindings. Keep private keys local.

Offline coverage runs with `PYTHONPATH=tests python3 -B -m unittest -v test_gateway_aws`. It uses real TLS and local AWS and Bitwarden CLI doubles. Live verification of the intended IAM trust and resource boundaries remains separate.
