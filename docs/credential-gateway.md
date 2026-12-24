# Run a Bitwarden credential gateway

An agent can ask for a named operation such as `analytics.read`. The gateway retrieves one key from Bitwarden Secrets Manager, makes a fixed HTTPS GET and returns selected JSON fields. Only the gateway has the machine account token, API key and receipt signing key. Deployment is optional. It runs independently of the factory daemon, CI host, AWS and any agent harness.

Use a [local broker](ops.md#secret-enrollment) when the controller is already trusted to hold the credential. For a client with an existing external gateway, [bind its receipts](capabilities.md) directly. The bundled gateway currently supports **Bitwarden Secrets Manager**. An ordinary Password Manager login does not provide this machine account.

For a shared gateway across a factory and CI, use [private TLS and GitHub Actions identities](gateway-remote.md). See [optional AWS deployment](gateway-aws.md) and [private links](gateway-link.md). The following setup is for a local workload socket.

For a trusted operator that needs AWS CLI or SDK access, use a [dedicated AWS role issuer](aws-profiles.md). Keep its identities, listener and policy separate from read-only workloads.

## Establish the boundary

- Use one dedicated, trusted gateway OS account per client. Protect its installed programs, PATH, TLS roots, configuration, temporary storage, logs and process environment. Use encrypted storage outside repositories, worker mounts and factory backups. Keep the account independent of worker administration, Docker control and CI. Run the gateway without elevated privileges.
- Use a separate socket and private home for each workload identity. Anyone who can connect to that socket can invoke every operation on it. Use one exclusive client group or mount only the socket directory into a suitably isolated workload. A process with the gateway's host user privileges could read its keys. The subject and optional ticket are operator assertions about this isolation. The socket does not authenticate a claimed agent name or check ticket state.
- Use an authorized, read-only [machine account](https://bitwarden.com/help/machine-accounts/) limited to a dedicated Bitwarden project. Keep unrelated secrets out of that project. Scope the upstream API key independently. Approve only read-safe destinations trusted to receive that credential. Use a separate minimized diagnostics service for production data.
- Install the official [bws CLI](https://bitwarden.com/help/secrets-manager-cli/) on the gateway. Version 2.1.0 was exercised. Use OpenSSL 3 or newer. The examples use jq and assume canonical absolute paths. The owner and gateway can be on separate machines.

## 1. Establish a signing identity

As the gateway operator, start in a protected directory. Use an empty directory for the socket. The group in this example must be reserved for this workload. The gateway user needs permission to assign it. The client needs traversal access to the parent directories.

```sh
umask 077
state=/srv/gateway/metrics
run=/run/metrics-reader
millwright gateway init --home "$state" > gateway-public.json
mkdir "$run"
chgrp metrics-readers "$run"
chmod 0710 "$run"
```

Use `gateway public --home "$state"` to recover the same public key. Transfer only the verified public key to the controller owner. For a private owner-only socket, create the socket directory with mode 0700 and omit `client_gid` below.

## 2. Bind the expected result

On the owner controller, choose an enrolled project and a [mission capability](capabilities.md#declare-the-outcome). Bind the verified key before starting the service. Use the existing revision as `expected` for a deliberate replacement.

```sh
jq -c '{project:"garden",id:"analytics.read",environment:"prod",
        source:{kind:"gateway",subject:"metrics-reader",public:.result.public}}' gateway-public.json |
  millwright capability.bind - > binding.json
jq -e '.ok and .result.scope' binding.json
```

Return the exact scope to the gateway operator through a trusted channel. Compare the instance, project, environment, subject and operation with the actual assignment. Binding only selects trusted evidence. Authorization comes from the operator and provider.

## 3. Review a route

Set the three UUID variables to the approved Bitwarden organization, project and secret IDs. Configure the actual HTTPS endpoint and response fields. The following example reads a count from a response shaped like `{"metrics":{"views":42}}`.

```sh
jq --arg org "$ORG_ID" --arg project "$PROJECT_ID" --arg item "$SECRET_ID" \
   --arg socket "$run/read.sock" --argjson gid "$(stat -c %g "$run")" \
   --argjson expires "$(( $(date +%s) + 3600 ))" '
  {schema:1, socket:$socket, client_gid:$gid, expires:$expires,
   provider:{kind:"bitwarden",organization:$org,project:$project},
   operations:[{scope:.result.scope,secret:$item,auth:"bearer",
     url:"https://diagnostics.example.invalid/metrics",fields:{views:["metrics","views"]}}]}' \
  binding.json > "$state/policy.json"
chmod 0600 "$state/policy.json"
millwright gateway plan --home "$state" > plan.json
jq -e '.result' plan.json
```

On macOS replace `stat -c %g` with `stat -f %g`. The plan checks the local signer, routes, expiry and socket directory without reading the machine token or contacting either service. Review its contents. Never embed credentials in a URL, query string, identifier or policy. Choose a bounded expiry in Unix seconds. Add a top-level `ticket` for audit attribution if applicable.

- Omit `provider.server` for the default Bitwarden cloud. For EU use `https://vault.bitwarden.eu`. A self-hosted base must be a trusted HTTPS origin without a path or trailing slash. The CLI appends the API and identity paths.
- Each route requires its own binding. One socket serves one controller instance, project, subject and environment. Supported `auth` values are `bearer`, `token` and `x-api-key`. Requests never follow redirects. The worker cannot override the URL, method, headers or selection.
- Field paths use JSON object keys and zero-based array indices. Select only approved scalar leaves. An empty map checks HTTP success only. Limit responses to 1 MiB and the projected result to 16 KiB. A field selection cannot make untrusted content safe. Direct credential echoes are rejected, but transformed values and sensitive business data still require upstream controls.

## 4. Start and operate

Provision the machine account access token through the approved secret channel as a regular, single-link file named `access-token` in the private home, owned by the gateway user with mode 0600. Keep it out of commands, chat and environment files. Only the isolated bws subprocess receives it in its environment. Each call gets a fresh CLI home and checks all three returned IDs.

After authorization, run the following command in the foreground or under the gateway account's service manager. Pin the reviewed plan digest in the unit. Never recompute an approval during startup. Recreate the private runtime directory on boot. A stopped service leaves a socket path which the next start can replace under the directory lock.

```sh
millwright gateway serve --home "$state" --approve "$REVIEWED_SHA256"
```

In the isolated workload, use the mounted socket path.

```sh
millwright gateway list --socket /run/metrics-reader/read.sock
millwright gateway call --socket /run/metrics-reader/read.sock --operation analytics.read
```

For MCP launch `millwright gateway mcp --socket /run/metrics-reader/read.sock` over stdio. The only tools are `gateway_list` with no parameters and `gateway_call` with a string `operation`. The socket accepts one newline-terminated JSON request per connection, either `{"op":"list"}` or `{"op":"call","operation":"analytics.read"}`. Never forward a generic gateway admin shell to a worker.

## 5. Verify, rotate and revoke

On the gateway, inspect recent audit rows and export the latest signed observation. Only the controller owner imports it. Transfer the receipt without sharing the private home.

```sh
millwright gateway audit --home "$state"
millwright gateway receipt --home "$state" --operation analytics.read > receipt.json
# On the controller
millwright capability.observe - < receipt.json
millwright mission status --project garden --id insight
```

The receipt contains scope, sequence, times and outcome only. A 401 or 403 from the approved endpoint yields `denied`. Vault, TLS, redirect and projection failures yield `unavailable`. Unknown operations produce no evidence for the requested name. An interrupted request may remain pending. No success can be exported for that attempt. Observations expire within two minutes or at policy expiry, whichever comes first. Rebind the capability to invalidate previous evidence immediately. Status queries never contact Bitwarden.

Rotate the API key in Bitwarden under the same item ID. Rotate the access token by atomically replacing its protected file, then revoke the old token at the issuer. The gateway reads both on each call. Stop the service and withdraw socket access to revoke a workload. Removing or changing the policy also blocks subsequent calls until a reviewed restart. Already-sent requests cannot be recalled. Preserve the private ledger across restarts for monotonic receipt sequences. If state is lost, generate a new signer and rebind. For an incident, revoke provider access as well.

## Extend or test

New vault adapters implement validation and resolution in trusted installed code and join the gateway's provider registry. Keep the socket protocol, fixed routes, response selection and signed receipts independent. Project files cannot load plugins. Run `PYTHONPATH=tests python3 -B -m unittest -v test_credential_gateway test_ops.Recovery.test_bitwarden_tls` after building. These offline tests exercise the CLI contract, local TLS and denial paths. Verify a live deployment with an approved, disposable read before relying on it.
