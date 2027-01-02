# Continuous delivery from a trusted installation

Every successful push to main in Millwright's Checks workflow records a candidate in the job summary. The job has read access. A separate, trusted operator service checks the GitHub run and decides whether to promote the exact reviewed tree. A release grant covers one project, tree, parent, version, expiry and list of deployment targets. Leave ordinary merges unapproved to batch work. A published release also installs itself on every factory that [follows updates](factory-updates.md), so review it as a deployment to all of them. A changed parent or tree requires a new plan.

## Provision a release

Keep a private directory per release outside the checkout and the installation being replaced. Run the supervisor from a pinned, independently installed copy. The directory, driver and every input must be trusted. The digest protects against drift after review. It cannot establish trust in arbitrary files. Isolate candidate builders from the operator account, signing service and publisher.

Create a mode 0700 directory and store a reviewed Python adapter named driver.py and a promotion.json in it. For example, replace these sample identifiers and set a current expiry in UTC seconds.

```json
{
  "repository": "example/garden",
  "version": "1.4.0",
  "parent": "1111111111111111111111111111111111111111",
  "tree": "2222222222222222222222222222222222222222",
  "targets": ["garden-canary", "garden"],
  "until": 1800000000,
  "inputs": ["driver.py", "promotion.py", "promotion_driver.py", "promotion_github.py"]
}
```

Copy the three named helper modules from the trusted installation's scripts directory. List all other scripts, configuration, notes templates and independent checks the adapter uses. Keep credential material in separate protected services. The executing supervisor is also bound by hash.

```sh
millwright cd plan --directory "$release"
millwright cd approve --directory "$release" --digest "$reviewed_digest"
millwright cd run --directory "$release"
millwright cd status --directory "$release"
```

Use launchd or systemd to invoke the pinned supervisor periodically with `python3 -IB /trusted/promotion.py run --directory "$release"`. On a Mac set `ProcessType` to `Interactive` in the launchd agent, or macOS runs the release and its tests at about half speed. Serialize releases per product. Run processes lock the individual directory. A second worker receives busy. Use `tick` to advance one step. Status can be read during an operation. Use `hold` to stop before the next action and `resume --digest "$reviewed_digest"` to clear that hold. In-flight calls can finish. Inspect a pending action before retiring a grant. Rollback and inspection remain possible after expiry. Never delete a journal to retry an uncertain effect.

## Implement the trusted adapter

The supervisor starts Python in isolated mode and passes either apply or inspect as the argument. The working directory is the private release directory. The JSON request on stdin contains phase, plan digest, commit, artifact, failed phase and a stable request ID. Keep stdout exclusively for the response. Stderr goes into promotion.log. Use the protected helper to persist each receipt before acknowledging it.

```python
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
from promotion_driver import respond, serve

def inspect(job):
    # Replace with independent provider lookups by request, revision or release ID.
    return respond(job, "unknown")

def apply(job):
    # A new adapter must fail closed until its protected operations are implemented.
    return respond(job, "wait")

serve(apply, inspect)
```

Each passed or failed response includes the request ID and a SHA-256 digest of retained evidence. Return the qualified commit on success, and from verify onward the same artifact digest, such as the hash of a verified multi-platform manifest. The supervisor never interprets returned data as code. A driver is a trusted component, responsible for validating actual evidence and enforcing its exact deployment targets.

| Phase | Required evidence |
|---|---|
| qualify | Independently check approved repository, parent, tree, protected checks and exact main push. Use GitHub.ready with the pinned workflow ID, job and step names. |
| build, verify | Compare independently built artifacts, run the installed suites and verify signatures, coverage, compatibility and release notes. |
| draft, publish | Check the latest eligible revision again. Verify draft identity, body, target and every remote digest before publication. Use GitHub.release for readback. |
| readback | Download from the public tag and independently verify, install and exercise those bytes. |
| canary, observe | Install on the approved first target. Check real health, work and recovery before expanding. |
| deploy, health | Apply to the remaining authorized targets. Confirm the running revision and outcome on each. |
| rollback | Reconcile and reverse only this rollout. For Millwright prefixes use promotion_driver.recover with the old and failed digests. A public release remains visible. |
| finish | Retain deployment receipts, actual outcomes, interventions and costs for the next improvement decision. |

The GitHub reader can repeat one lookup of the main branch or an exact commit if the TLS handshake to that endpoint times out. Both attempts share the original 90-second budget. The reader still validates the commit and run and checks main again before qualification. This retry does not apply to release operations or other errors.

Return wait only before starting an action. After an interruption inspect receives the same request ID. Return absent only after proving that the effect never occurred and no earlier invocation is still in flight. Otherwise return the existing result or unknown. Run stops on unknown and performs inspection on the next invocation. A known failure in canary, observe, deploy or health triggers rollback. A failed verification stops before draft. A failed or recovered run exits nonzero and remains terminal. Inspect promotion-state.json and the private evidence before preparing a replacement.

Never run privileged code selected by a PR. The candidate may supply data and artifacts but cannot grant publication, suppress independent checks or select a rollback target. Keep a working [recovery installation](ops.md) and verify that the previous version can read the active data before enabling unattended upgrades.
