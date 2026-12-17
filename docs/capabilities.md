# Can this project perform the operation?

A booking team needs to read conversion data in production. Its credential gateway holds the analytics key. Millwright can track whether the approved identity succeeded without obtaining that key. Use this check where the mission depends on the operation. Use an [objective](readiness.md) separately to check measurement quality.

## Find the existing access path

Run `millwright capability.inventory --project garden` on the owner controller. Review the declared uses, evidence bindings, route actions, protected check IDs and counts of owner read grants. Treat identifiers as visible metadata. Keep secrets out of identifiers, tickets and chat.

On creation, adoption or index refresh, Millwright counts possible environment and CI secret references in selected committed files. Inventory reports locations and counts without matched names, defaults or values. It skips private paths and limits discovery to 2,048 files, 256 KiB each, 8 MiB total and 64 locations. Review coverage and pins. Examples can match and dynamic access can be missed. These hints alone never require access or create work. Refresh older indexes with `project.refresh` using the current project revision.

For direct CLI sessions, add `{"kind":"embedded"}` to check the committed instructions and skill in each indexed repository. Missing mirrors or stale pins cannot establish readiness. Check host discovery separately.

## Declare the outcome

For an enrolled project, add a mission and review the result.

```sh
millwright mission.set '{"project":"garden","id":"insight","title":"Review booking conversion","needs":[{"kind":"capability","id":"analytics.read","environment":"prod"},{"kind":"capability","id":"analytics.delete","environment":"prod","expect":"restricted"}]}'
millwright mission status --project garden --id insight
```

A required operation without a binding is unknown. An agent should look for an existing path within its authority. A restricted operation creates no request for access. `restriction_declared` describes intent only. `restriction_observed` means a trusted gateway reported a recent denial. A successful observation for a restricted operation or conflicting requirements across missions need human review. Keep enforcing restrictions in the access system. Never attempt a destructive action to test a boundary.

## Choose a source

The owner binds one reviewed source per project, operation and environment. Verify that the source tests exactly that identity, operation and environment. A binding grants no access. The same observation can serve multiple missions.

```sh
millwright capability.bind '{"project":"garden","id":"analytics.read","environment":"prod","source":{"kind":"integration","id":"analytics","action":"sync"}}'
```

| Source | What establishes readiness |
| --- | --- |
| `{"kind":"integration","id":"analytics","action":"sync"}` | The named route's existing consent, authorization and receipt checks for this action. |
| `{"kind":"check","id":"analytics-contract"}` | A protected check passed on current project, policy and decision pins. Its meaning depends on what the check actually exercises. |
| `{"kind":"read","ref":"secret://analytics"}` | A fixed-endpoint owner read via `credential.use` returned HTTP 2xx within five minutes under the current grant and project revisions. Revocation, expiry and newer failed attempts invalidate success. A 2xx alone says nothing about the response contents. |
| `{"kind":"gateway","subject":"booking-reader","public":"BASE64_SPKI"}` | A current signed result from the approved gateway, as described below. |

To replace a source, include the current binding revision as top-level `expected`. Disconnect with `"source":{"kind":"none"}` and that revision. Rebinding a gateway rotates its scope. Status reads never probe an endpoint, resolve a secret, import receipts or authorize an action. The project MCP tool exposes operation, environment and verdict while omitting underlying evidence.

## Import a gateway observation

Use the optional [Bitwarden gateway](credential-gateway.md) to give agents named HTTPS reads through a separate OS account. The gateway can supply signed observations for mission readiness.

Configure the gateway or a trusted adapter outside Millwright. Pin its Ed25519 public key through a trusted channel. Use standard base64 of the DER SubjectPublicKeyInfo, obtainable with `openssl pkey -pubin -in gateway.pub -outform DER | openssl base64 -A`. Keep the signing key with the issuer. Replace BASE64_SPKI below and use the current revision if updating a binding.

```sh
millwright capability.bind '{"project":"garden","id":"analytics.read","environment":"prod","source":{"kind":"gateway","subject":"booking-reader","public":"BASE64_SPKI"}}'
```

Give the issuer the exact returned `result.scope`. It contains purpose, controller instance, project, operation, environment, subject and a random binding ID. The issuer must verify the mapping and independently observe the outcome for this identity. Signing a caller's assertion would defeat the check.

Copy the scope fields into a flat JSON object called `data`. Add only these fields.

- `sequence` is a strictly increasing positive integer below 2^63 per binding.
- `observed` and `expires` are integer Unix seconds. The observation must be current, with a lifetime of at most 300 seconds. Observation time cannot move backward.
- `result` is `succeeded`, `denied` or `unavailable`.

Sign the bytes of `json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")` with Ed25519, without a trailing newline. Send the owner a JSON object with exactly `data` and `signature`, where the latter is the standard base64 detached signature. Include no provider headers, tokens or response payloads.

```sh
millwright capability.observe - < receipt.json
millwright mission status --project garden --id insight
```

Only the owner can import an observation. Reimporting the identical current observation is safe. A new denial supersedes success, an expired result needs fresh evidence and loss of availability is an engineering gap. The issuer is trusted for the outcome. Millwright verifies provenance, scope and freshness. No vendor connection or secret transfer is required by this interface.
