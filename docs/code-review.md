# Require an independent code review

A green check can mean the reviewer was rate limited. For agent changes, a project can
require a separate, signed answer covering every changed file at the reviewed commits.
This is for a reviewer outside the factory. Inside it, [another agent looks at every
finished change](ticket-start.md#another-agent-looks-at-every-finished-change) already, without
a signature and only where tickets start by themselves.

No provider is enabled by default. Millwright never orders a review, buys inference,
posts to GitHub or grants access as a result of this configuration.

## Choose a reviewer

Keep the reviewer and signing gateway independent of the worker. Keep the signing
key outside the repository, model environment and controller. Bind the gateway's
Ed25519 public key as base64 DER SubjectPublicKeyInfo. For each approved provider
send an owner request like this to `millwright rpc`. Replace the example IDs and key.
Use a unique request ID for each write. After a lost reply, read back the result.

```json
{"schema":1,"op":"capability.bind","args":{"project":"shop","id":"millwright.code-review","environment":"codex","expected":0,"source":{"kind":"gateway","subject":"reviewer","public":"BASE64_DER_PUBLIC_KEY"}}}
```

In the current project policy, append `millwright.code-review` to `required` and add
the following field. Preserve all existing checks and use the current revision when
applying the policy. The required entry also blocks older controllers that cannot
execute this check. Configuration does not change the database reader version.

```json
{"code_review":{"providers":["coderabbit","claude-app","claude","codex"],"effort":"high"}}
```

Only list providers allowed for this project. The first provider with a gateway
binding gets the request. Effort is `low`, `medium` or `high`. A refusal, skip,
timeout or finding never selects a different reviewer. To replace a gateway,
update the binding at its current revision or disconnect it with `{"kind":"none"}`.
Rotation invalidates previous approval. A request for changes still blocks the
candidate after rotation.

## Review an integrating change

1. Run the ticket. After checks pass, `run` can return `integrating` with a
   `code_review` state of `waiting` or `unavailable`. A verified review branch can
   still be published under its existing authorization. Neither the merge nor
   the release can proceed without approval. Existing review-only restrictions
   still apply. A release of already integrated pins has no new diff.
2. Save the private response to the first request below as `packet.json`.
   Use the second to inspect progress. These are separate owner RPC calls.

```json
{"schema":1,"op":"review.request","args":{"candidate":"CANDIDATE"}}
```

```json
{"schema":1,"op":"review.status","args":{"candidate":"CANDIDATE"}}
```

The packet covers the pinned changes and applicable `AGENTS.md` and `CLAUDE.md` files
from the base. An edit to a rule is part of the diff. Omitted inputs stay private.
Binary content, detected secrets, more than 256 changed paths or a packet over
1 MiB stop preparation. These checks cannot discover every secret. Only transfer
material to a reviewer authorized for the project.

3. In an isolated reviewer environment with a trusted installation, run
   `millwright review prompt packet.json > task.json`. It reads only the
   files it is given: no controller, home directory, network or Python. Provide
   this document to the authorized reviewer. No extra checklist is needed.
   For headless Claude or Codex use an independent read-only job, select the
   requested effort explicitly, and capture its structured answer and run ID.
   A CI job using Claude's code review command can use the same contract.
   Keep the key and controller credentials out of that job.
4. The signing gateway authenticates the job, verifies actual effort and file
   coverage against independent provider evidence, and rejects skipped, incomplete
   or rate-limited runs. A model echoing hashes alone cannot attest to its work.
   The gateway receives its own copy of the original packet. For a headless job
   save the JSON answer as `report.json`. The answer must contain the request
   digest, provider, effort, pins, coverage mapping each reviewed path to its
   diff hash, verdict and findings. Each finding has a changed `path`, positive
   `line` and short `summary`. Use `approved` with no findings or
   `changes_requested` with at least one finding.

```sh
umask 077
millwright review attest packet.json report.json \
  --provider codex --subject reviewer --reference "$REVIEW_RUN_ID" \
  --key "$REVIEW_KEY" > receipt.json
```

Spell the options of `millwright review` in full. `scripts/reviewer.py` is their
Python engine, which they run when the operator chooses Python
([engine.md](engine.md)). It gives the same results and goes with the Python engine.

For a licensed CodeRabbit or Claude GitHub App integration, bind subject
`github-47` with the actual numeric bot user ID in place of 47. The gateway must
retrieve the review from the correct repository and pull request using an
authenticated connection. Supply that review JSON as the report and omit
`--reference`. The bridge checks actor, review ID, state and exact commit for
a single repository. Its body must contain the same structured answer. An ordinary
comment, a check run or an App that cannot supply this evidence is ineligible.
Never synthesize coverage from the PR file list.

5. Send the resulting receipt to the private controller with `millwright rpc < receipt.json`.
   Read back `review.status` and continue the original live attempt with its fence.
   The first valid answer for this request is immutable. Replaying it is safe.
   A different answer conflicts. Findings return the ticket to repair as untrusted
   context. A changed candidate needs a new review. Review never renews the lease.

```json
{"schema":1,"op":"run","args":{"ticket":"BUG","continue":"ORIGINAL_FENCE"}}
```

## Measure detection on old changes

Freeze the original base and proposed head before looking at the fix. Label real
defects independently from a later regression test, incident or correction.
Include clean comparisons and withhold the labels and subsequent history from
the reviewer. Use a private, trusted local repository and full commit IDs.

```sh
millwright review history "$REPO" "$BASE" "$HEAD" \
  --provider codex --effort high > example.json
millwright review prompt example.json > task.json
millwright review score "$REPO" study.json
```

The study contains `cases` and `arms` arrays. Each case has `base`, `head` and
`defects` mapping stable defect IDs to changed paths such as `repo/lib/start.py`.
Each arm has `provider`, `effort` and `runs` keyed by every head. Use null for a
skipped review. Otherwise provide the validated answer as `data` including its
run `reference`, and an independently adjudicated `matches` map. Its keys are
SHA-256 digests of individual findings serialized with Python
`json.dumps(finding, sort_keys=True, separators=(",", ":")).encode()`.
Values are defect IDs or null for dismissed findings. Check the substance of
each match, including the failure it predicts. A path match alone is insufficient.

Compare detected and missed defects, skips, dismissed findings and duplicates
on the same cases. A skip counts against detection. Review the per-case differences,
severity and actual costs. Keep a provider or higher effort only after replicating
a useful improvement on held-out changes within the authorized budget. A historical
packet cannot approve a candidate. Scoring never changes live routing.
