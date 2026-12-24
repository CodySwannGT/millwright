# Give factory and CI separate access to one gateway

A gateway can hold the only Bitwarden machine token and use an API key on behalf of more than one workload. Each client can list and call its own named operations. The operator sets the exact destination, credential and response fields. Workloads cannot ask for a secret, an arbitrary URL or an administrative action.

Use the [local socket](credential-gateway.md) for an isolated local workload. For remote access use a private IPv4 path, TLS 1.3 and a pinned server certificate. The optional [AWS host](gateway-aws.md) and [private routes](gateway-link.md) are independent of factory and CI placement. A hosted runner needs its own authorized private route. Do not open the gateway to public ingress.

Use the smallest credential that does the work. Prefer the GitHub job's own [limited token](https://docs.github.com/en/actions/security-for-github-actions/security-guides/automatic-token-authentication) for GitHub operations. For AWS tools use a separate, scoped [OIDC role](https://docs.github.com/en/actions/how-tos/secure-your-work/security-harden-deployments/oidc-in-aws) with a verified audience and subject, short session and protected workflow. Keep cloud deployment permission separate from this read gateway. An existing runner registration key stays with the CI administrator. Ordinary reads never export credentials. The optional [GitHub App issuer](factory-github.md) can return a short-lived, single-repository installation token exclusively to its dedicated mTLS controller. CI identities and ordinary clients cannot call that operation.

A separate [AWS role issuer](aws-profiles.md) can use the same private TLS protocol for trusted operator devices. It accepts only dedicated mTLS clients and never shares a policy with these reads or CI.

## 1. Establish identities

For an independent host, follow the [gateway setup](credential-gateway.md) through signing and binding. On the gateway, use the service account to generate a server identity in its private home. Skip this step on the managed AWS host. Pin the public certificate on the clients through a trusted channel.

```sh
umask 077
cd /srv/mw-gateway
openssl req -newkey rsa:3072 -nodes -x509 -days 365 -sha256 -subj /CN=millwright \
  -addext "subjectAltName=IP:$PRIVATE_IP" -addext 'basicConstraints=critical,CA:FALSE' \
  -addext 'extendedKeyUsage=serverAuth' -keyout tls.key -out tls.pem
```

On the factory, as the trusted client OS user, create a fresh private directory outside the checkout. Use a separate identity per trust boundary.

```sh
millwright gateway identity --home /srv/reader >reader-public.json
```

Give the gateway operator only the resulting public JSON. Keep `client.key` and `client.pem` in place. A process with access to this key can perform the approved operations. For less trusted workers, use an isolated client process and expose only its scoped tool interface.

For GitHub Actions, specify a distinct audience per client and verify repository and owner IDs through the GitHub API. Pin the workflow file and exact reviewed commit before authorizing it. Use a dedicated job with only `id-token: write`, no untrusted inputs, code or dependencies, and no unrelated steps. Every step that can mint an ID token for the same claims shares that authority. Separate workflows for distinct permissions. A change to the workflow revision requires fresh review.

## 2. Bind and approve operations

Use a different operation ID for each binding. Use the exact subject returned in the [controller scope](capabilities.md). This example takes a factory binding with subject `reader` and a job binding with subject `build`. Both check whether the approved item can be read. A successful check proves only a vault read. To exercise an API, use the full HTTPS route in the local guide.

```sh
jq -n --slurpfile reader reader-public.json --slurpfile f factory-binding.json \
  --slurpfile j job-binding.json --arg ip "$PRIVATE_IP" --arg org "$ORG_ID" \
  --arg project "$PROJECT_ID" --arg item "$SECRET_ID" --arg sha "$WORKFLOW_SHA" \
  --argjson expires "$(( $(date +%s) + 3600 ))" '
  {schema:2, expires:$expires, provider:{kind:"bitwarden",organization:$org,project:$project},
   remote:{address:$ip,port:8443,clients:{
     reader:$reader[0].result,
     build:{kind:"github",audience:"urn:millwright:garden:build",claims:{
       repository:"garden/api",repository_id:"12345",repository_owner_id:"67890",
       repository_visibility:"private",runner_environment:"self-hosted",
       ref:"refs/heads/main",event_name:"push",workflow_sha:$sha,
       workflow_ref:"garden/api/.github/workflows/check.yml@refs/heads/main"}}}},
   operations:([$f[0].result.scope,$j[0].result.scope] |
     map({scope:.,secret:$item,auth:"verify",fields:{}}))}' >policy.json
```

Replace example values. For an environment-protected job include `environment`. For a reusable workflow also pin `job_workflow_ref` and `job_workflow_sha`. Supported events are push, workflow dispatch and schedule. The verifier requires GitHub's issuer, signature, exact claims and a default branch, tag or environment subject, including GitHub's ID-bearing format. Customized subjects and pull request events are denied. See the [claim reference](https://docs.github.com/en/actions/reference/security/oidc). Keep clocks synchronized and allow outbound HTTPS to GitHub's public signing keys. Each ID token is redeemable once, even across service restarts. After an uncertain result inspect the audit before retrying.

Each named operation has one binding. The policy has a default vault provider and can specify a separate GitHub signing vault. A separate vault trust boundary needs its own service. All routes that use a secret specify the exact item UUID. A fixed HTTPS read with `auth:"none"` omits `secret` and never sends credentials. Use `provider:{"kind":"public"}` when every route is unauthenticated. No automatic downgrade occurs when a credential is missing. Both `verify` and `github-app` omit the URL and require empty fields. The latter uses GitHub’s fixed API origin.

Use `gateway plan` and `gateway serve` as in the local guide, or use [AWS policy activation](gateway-aws.md#configure-the-service). Schema 2 replaces the socket with a TLS listener and binds the server certificate fingerprint into the approval. A policy change requires a reviewed restart. Renew certificates before expiry and repin the new public data. Stop the service and revoke any compromised identity at its source.

## 3. Verify from each client

On the factory, install the verified server PEM in a private location. Save the following configuration next to the generated client key.

```sh
jq -n --rawfile cert server.pem --arg ip "$PRIVATE_IP" \
  '{kind:"mtls",address:$ip,port:8443,subject:"reader",certificate:$cert}' >/srv/reader/client.json
millwright gateway list --remote /srv/reader/client.json
millwright gateway call --remote /srv/reader/client.json --operation "$FACTORY_OP"
millwright gateway mcp --remote /srv/reader/client.json
```

For Actions use the [standalone job client](../examples/gateway/README.md) or a reviewed Millwright installation. For the latter set `kind` to `github`, use the job subject, and include the exact `audience` alongside the address, port and server certificate. The client requests a new token for each call. Keep all config outside untrusted revisions. Never log the token or pass it in arguments.

Check that the other workload's operation is denied. Inspect `gateway audit` on the host. The actor records the client certificate hash or GitHub repository ID, run ID and attempt. Import the [signed receipt](credential-gateway.md#5-verify-rotate-and-revoke) within two minutes. The controller trusts only the bound scope and signed result. No credential or response fields enter that receipt.

The server handles one bounded request at a time. It accepts one newline-terminated JSON frame up to 34,816 bytes per TLS connection. Send `subject`, the local protocol's `request`, and only for a job, `token`. TLS client authentication applies to factory clients. The response format matches the socket. Limit network admission to trusted peers and monitor service latency and disk growth.
