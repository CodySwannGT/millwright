# Deliver a change across branches

A lane pairs a branch with a project. Work starts from that project's current branch tip and lands on that branch. A follow-up moves the change to another project with its own branch, checks, budget, approval and release state. This supports a promotion path or a hotfix that needs to travel in the opposite direction. A release reaching production and a fix reaching every required branch are different outcomes.

Existing projects keep their single branch. Use the lane operations below only when the project owner wants a branch assessment or has approved the extra targets. Each lane needs a distinct project and branch, the same named source repositories and an independently reviewed project policy. Each uses its own managed mirror. Select an explicit deployment target for each project that deploys. A branch name never confers permission to deploy.

## Before the first adoption or configuration

* Check the **whole controller home**. Applying either operation raises its minimum reader to 5. Subsequent backups use archive schema 6, even for unrelated projects on that controller. A preview leaves the home unchanged.
* Use two different healthy, signed installations that both support lanes, reader 5 and restore 6. An initial upgrade with an older rollback copy cannot enable lanes. Each installation needs a recorded restart, scheduler check and audit result from its local probe. A pending switch, a failed or pinned fallback, a changed installation or a missing attestation also stops the operation. During approval the controller takes a shared installer lock through the database commit. If the installer is busy, wait for it to settle and review the pair again.
* Exercise restore with the actual recovery tools, including any separately pinned recovery guest, before enabling this feature. The installed check verifies the local pair only. A source checkout is for development and cannot certify a recovery environment. Keep a pre-change backup. Never lower the database version to force an older reader to accept the home.

## Assess the evidence

Run the following examples from a private owner shell. The [control reference](control.md) describes CLI arguments, the matching schema-1 RPC envelope, the controller identity and retry IDs. For an existing project, use `lanes.assess` first. It reads the project mirrors and the supplied rule snapshot. It has no approval mode.

```sh
millwright lanes assess - <<'JSON'
{"project":"dev"}
JSON
```

To add forge evidence, an authorized operator can read a single GitHub repository with the existing GitHub CLI login.

```sh
millwright enroll --branch-rules src=Builder/Garden
```

This returns a component name, repository, heads and `rules`. It does not enroll the source or change GitHub. It reads [active branch rules](https://docs.github.com/en/rest/repos/rules#get-rules-for-a-branch) and [classic branch protection](https://docs.github.com/en/rest/branches/branch-protection#get-branch-protection). An incomplete or changing listing, or inaccessible protection details on a protected branch, can stop collection. This includes installations where only rulesets apply and the classic endpoint cannot confirm protection. Treat missing information as unknown.

Compare the repository and heads with the intended source. Collect each component separately. Supply the combined `rules` map, keyed by component, to `lanes.assess` or `lanes.adopt`. Other forges can supply the same shape. Each value contains `default` and a `branches` map covering all observed local branch names. Each branch entry has a boolean `protected` and a `rules` digest of the observed policy. Keep the underlying records with the reviewer. The controller receives these observations from the owner and does not authenticate the forge independently.

Review the proposed base and target pairs, workflow triggers, environment clues, contribution guidance and recent first-parent merges. The `basis` field records the evidence for each branch in each component. A proposed target must exist across all components. Each must have a reason to include it, such as selection, default status, protection or an observed deployment trigger. Topic branches and partial matches remain visible for review.

Adoption and configuration retain the observed branch names. Creating a worktree in a mirror leaves this evidence unchanged. Refresh observes upstream names again, including any using the same prefix as ticket branches. Verification also checks the proposed commit’s workflow and guide files. A single protected default branch can qualify for `single_branch` with a direct push trigger and a deployment job that declares both a literal environment and an action. A comment about deployment cannot establish this. Changes to workflow or guide file modes also require review. Multiple branches, unclear triggers, missing evidence or production indicators prompt review. This is a conservative inventory, so inspect custom scripts, dynamic expressions and delegated deployment systems separately.

For a new project, preview `lanes.adopt` with `project`, `expected: 0`, ordinary local adoption `settings` including `repos`, `branch` and `policy`, and the rule snapshot. Issue ownership defaults to shared. Inspect the reported branch, heads, reasons, policy inputs and reader pair. For any operation that returns `applied: false` and `approve`, apply only the exact authorized scope by adding its `approve` value to the same inputs in a new request. A change needs a fresh preview. An approved adoption with unresolved questions records the project with delivery held. Resolve those questions through lane configuration. Production requires explicit policy and ticket decisions.

## Define the obligations

Here three projects named `dev`, `qa` and `live` share the same source. Their existing policies already define and require the named checks. This example shows the shape of `lanes.configure` for an owner who has reviewed the branches locally without a forge snapshot. For previously recorded forge evidence, also supply `rules` keyed by lane name, with each value the corresponding component map.

```json
{
  "project": "dev",
  "expected": 0,
  "lanes": {
    "dev":  {"project":"dev",  "branch":"develop", "checks":["unit"], "production":false, "follow":["qa"]},
    "qa":   {"project":"qa",   "branch":"staging", "checks":["load"], "production":false, "follow":["live"]},
    "live": {"project":"live", "branch":"main",    "checks":["unit"], "production":true,  "follow":["dev"]}
  }
}
```

Preview before applying. The group identifier must be one of its projects. For changes use the current group revision from `lanes.status`. Existing lane names and destinations stay fixed. The configured checks are a required subset of each destination's full policy. The group cannot remove a required check. Keep work settled when changing policy.

## Run and account for a change

1. Use `lanes.submit` with the group `project`, current group revision in `expected`, `lane` and a normal implementation `ticket` object without authority or destination overrides. The result is unapproved.
2. Preview `lanes.grant` with the group `project`, `lane`, ticket ID in `ticket`, current **ticket** revision in `expected` and the exact boolean `production`. Check the source, destination, bases and policy. Apply the reviewed digest only within the approved scope. Holds, budgets, worker permissions and release requirements still apply. A changed base requires review again.
3. Run the usual [verification and delivery](delivery.md). Landing creates a linked ticket for each new destination. A destination is assigned at most once per originating change, so a hotfix landing on `live` can travel to `dev` and `qa` without an endless loop. Review and grant each child independently. The child uses the original change and must satisfy the destination's checks.
4. Inspect `lanes.status` with the group `project` and a `ticket` in the chain. Check the root, state, pending flag and every obligation. A released parent can stay `sync_pending` until the last required landing or waiver. A branch landing alone provides no evidence of a successful deployment. Verify each release separately.
5. Before granting a follow-up, inspect its `review` in `lanes.status`. If a touched file differs on the destination, the view reports `lane_conflict` and asks for review. Reading it leaves the obligation pending. A grant checks the current files again even when the earlier report was clear. If the owner explicitly excuses an unlanded obligation, preview `lanes.waive` with the group `project`, child `ticket`, child revision in `expected` and a nonempty `reason`. Check the exact obligation before approving. A waiver records the actor and reason. Cancellation by itself does not count as a waiver.

Supply the refreshed component map as `branch_rules` on `project.refresh`. A changed policy, rules, branch set, workflow or guide can hold delivery until reviewed again. A missing previously supplied rule snapshot also stops work. During reviewed setup, the controller clones into a temporary directory and compares the result with the preview. A refused comparison leaves the destination free for a new attempt. After an interruption, inspect the project and any retained mirror before submitting a new request. The controller checks the candidate against the approved boundary before landing. Handle changes to that boundary as a separate policy review. After an interrupted request read status and the original receipt before retrying.

If two branches require the same destination for the same change, the first landing reserves it. A second landing that would compete for it stops before moving a ref with `lane_landing_pending`. Recover the earlier landing from its recorded candidate first. Check the original ticket's obligations before continuing. The destination should appear once. Restore checks the saved destinations against the landed Git receipts and preserves unfinished work, including landings interrupted after moving a ref.

Use `lanes.readiness` for one project. A project-scoped quality MCP client can call `lanes_readiness` without arguments. It reports the mode, drift, incoming count and number of landings awaiting follow-up. Other projects' names, ticket details and approvals stay private. Submitting, configuring, granting and waiving belong to the owner interface.

## When a lane uses a primary issue queue

Each branch keeps its project's issue requirements. Sync the primary list before granting work. An ordinary ticket must have the source link from that sync. A ticket with the same issue number alone is insufficient. A stale or incomplete primary list on an earlier leg also stops its follow-ups. Refresh the affected list and review the original ticket again.

If `lanes.status` reports `lane_issue_required`, select an unstarted, unapproved issue in the destination project. Check the issue title and requirements against the original change. The issue must come from the current primary queue and still have its initial empty scope and checks. Preview the transfer with the group, the pending follow-up ID and revision, and the local ticket ID and revision of the synced issue.

```sh
millwright lanes bind - <<'JSON'
{"project":"dev","ticket":"MW-port","expected":2,"issue":"MW-synced","issue_expected":2}
JSON
```

Check the issue link, target, original proof, scope, risk and required checks. Supply the returned `approve` with the same arguments to move that obligation onto the issue. The original follow-up is cancelled with a link to its successor. The issue keeps its tracker identity. The obligation remains pending and the issue still needs its own `lanes.grant`, including the explicit production decision where applicable. After a lost reply, call `lanes.status` with the original follow-up ID. The `successor` field identifies the bound ticket. Check its state and the root's remaining obligations before proceeding.

### When an earlier issue reopens

Closing a tracked issue stops further ports of its change. If it reopens after landing, sync the primary queue and check the original issue, title and body against the approved change. If the requirements differ, keep the ports pending and review the change separately. For an unchanged issue in `sync_pending`, the owner can preview using the landing as a source again.

```sh
millwright lanes confirm - <<'JSON'
{"project":"dev","lane":"qa","ticket":"MW-synced","expected":9,"production":false,"reason":"The issue reopened with the same requirements. Carry the verified fix to live."}
JSON
```

Use the landed ticket's current revision and its lane's production setting. Check the issue revision, body hash, candidate, verification run and remaining ports. Include any attempt already under way in that review. Confirm by passing the returned `approve` with the same arguments. Read `last_confirmation` from `lanes.status` for this ticket if the reply is lost.

Confirmation leaves the landed ticket unauthorized for new work. It allows an existing attempt to continue under its own checks. For work that has yet to start, preview and approve each remaining grant, binding or waiver again. A new close or requirements change stops the ports again. Holds, withdrawals and stale queues still block delivery.
