# Connect an enrolled repository to GitHub

For projects that require [independent code review](code-review.md), publishing a
review branch lets an App examine it. Merge still requires signed coverage of
the candidate, even when GitHub reports every required context as successful.

Use this optional setup when the factory should work with GitHub independently of a workstation. The controller can fetch source, synchronize issues, publish verified changes and check a PR. You can grant issue editing and merging separately. Skip this step for local work or an existing connector. An agent needs no GitHub login to make a local commit.

Use one private GitHub App for this trust boundary. Keep the runner registration App separate. The credential gateway holds access to the signing key in Bitwarden Secrets Manager. Only a dedicated controller identity can request a short-lived [installation token](https://docs.github.com/en/apps/creating-github-apps/authenticating-with-a-github-app/generating-an-installation-access-token-for-a-github-app). Keep that identity out of workers, CI, project checkouts, and backup exports. Anyone with the client key and access to the private gateway could request the approved permissions.

## Choose the work

Use the same Millwright version on the operator machine, controller and gateway. [Enroll the GitHub repository](operator.md) on its default branch first. For a remote factory, verify `factory status` and the pinned operator SSH connection. For an existing local controller, replace `--factory forge` with `--local`. Run operator commands from a private directory outside the checkout.

```sh
umask 077
millwright factory github --example | jq -e .result > github.json
```

Set `project` and `repo` to the enrolled project and repository alias. Pick a fresh `id` for the connection, Git remote and integration route. The example uses read-only access and inherits the project's [issue ownership](operator.md#who-owns-issue-triage) on first setup.

| Desired selection | Fields to add to the example |
| --- | --- |
| Project default, initially all issues | Leave both fields out |
| Factory triages every issue | `"issue_ownership":"factory"` |
| People and the factory share triage | `"issue_ownership":"shared"` |
| Shared queue with a specific label | `"issue_ownership":"shared", "label":"agent ready"` |

Shared intake uses `millwright` unless you select a different label. An existing `label` alone still selects shared intake. Choose a label that exists on the repository. The factory does not create it during setup. A sync reads open and closed issues and skips pull requests. With issue writes enabled, the factory also applies the selected label to issues it opens and checks it before editing. To keep the queue disconnected, omit `sync`, `issues`, `reports`, `issue_ownership` and `label`. Intake by itself enables no scheduling, execution, publishing or merging.

### Choose the primary queues

By default a GitHub connection can supply issues alongside local work. To make the selected issues a primary queue of the project, set `"hosted": true` with `sync` in the connection file. Preview the change before applying it. A primary queue requires a fresh successful sync and a matching source revision for ordinary work. A local ticket with a copied issue ID cannot stand in for a linked ticket.

Changing the primary binding changes the project revision. Finish active work first, then fetch and sync again. A subsequent setup that omits `hosted` keeps the choice. Disabling the App blocks new work from that queue until it is available again. Setup never displaces another primary queue. The choice adds no GitHub permissions and leaves dispatch and merge authority unchanged.

**A project in several repositories can trust the issue list of each.** Connect every repository with its own ID and `"hosted": true`. The preview shows under `beside` which lists it joins. They may be in different places, such as two repositories on GitHub and a team in another tracker.

- A ticket waits only for the list that it came from. When one list cannot be read, work from the others goes on. `explain` names the list a ticket waits for, and the readiness report shows each list on its own line.
- Equal issue numbers stay apart, because every ticket carries the ID of its list. The same issues cannot be connected twice.
- The agent learns in which repository the issue was written. That is a hint. The ticket's scope decides what may change, and one change may touch several repositories.
- Work without an issue of its own, such as a release the owner asked for, needs one list that was read lately.
- To take one list out, preview its setup with `"hosted": false`. Its tickets then wait, and `leaves` shows the lists that go on. The only list cannot be taken out this way, so that its tickets never start unchecked.

For a list outside GitHub, `integrations.configure` takes `hosted`, and `repo` when the list belongs to one repository. A project with one primary queue needs no change. Adding or taking out a list changes the project revision, like any change of the primary binding, so finish active work first.

After going back to an older version, the first list goes on and tickets from the others wait. Nothing is lost, and they continue after the next update. 1.40.56 and older refuse `github.disable` for the App of another list (`authority_conflict`). Run its setup with `"hosted": false` there first.

Existing connections keep their selection on upgrade and when both fields are omitted. To change it, keep the same connection ID and set the desired fields explicitly. Remove `label` when switching to factory. Review `previous_intake`, the proposed selection and permissions before approving. Then sync again. Existing tickets keep their IDs and wait for reconciliation. Tickets outside the new selection remain disputed. Confirm the result with `github inventory` or `factory github --check`.

| Action in `actions` | What it enables | Additional requirements |
| --- | --- | --- |
| `fetch` | Read source into the private mirror | Contents read |
| `sync` | Read GitHub issues | Issues read |
| `issues` | Create, edit, close and reopen issues | `sync` and Issues write |
| `reports` | Report approved incidents with a persistent writer | `sync` and Issues write |
| `attempts` | Observe one completed push at a reviewed caller revision | Actions read and Contents read |
| `publish` | Push a verified branch and open a PR | `fetch`, Contents write and Pull requests write |
| `checks` | Inspect PR and check results | Contents, Pull requests, Checks and Commit statuses read |
| `merge` | Request a protected merge after separate review | `publish` and `checks` |
| `pipeline` | Send and merge a change to files under `.github/workflows`, where [the owner allows it](ticket-start.md#let-agents-change-the-pipeline) | `publish` and Workflows write |

Millwright uses separate tokens to push the verified commit and open the PR. The push token gets Contents write. The PR token gets Contents read to resolve the two branches and Pull requests write to create the PR. Both tokens use the same repository and existing installation grants.

GitHub uses [Contents write for merging](https://docs.github.com/en/rest/pulls/pulls#merge-a-pull-request). Even with that permission, Millwright requires explicit merge authority. **The right for pipeline files is rarely used.** Whoever changes these files can change what is checked and what gets which credentials. So most connections do without `pipeline`. Adding it is not enough by itself: GitHub asks a person to accept the new right of the App, and the owner has to allow it in `start.set`. Even then the gateway is asked for it only for the push or the merge of a change that touches such files. All other tokens go without it. Update the gateway before you add it, because an older one refuses the whole connection. For the same reason take `pipeline` out again before you go back to an older gateway.

Keep branch and ruleset protections in force. Leave the App off bypass lists. Check for workflows that spend money or deploy before authorizing publication or a merge.

### Replace an earlier issue reader

When a project changes connectors, the same GitHub issue can appear under two route IDs. A sync that encounters this overlap stops with `github_handoff_required` before importing anything. If the original connection is a dedicated, non-hosted GitHub reader with only `sync` access, the owner can transfer its ticket links. To change a filter on a single connection, keep its ID and use the setup preview above.

```sh
millwright integrations handoff --from-route old-reader --id garden-web
millwright integrations handoff --from-route old-reader --id garden-web --approve REVIEWED_SHA256 --request handoff-garden-1
millwright integrations sync --id garden-web
```

Review the controller, project, repository, routes, issue numbers and ticket revisions. The destination must return every linked issue with the same revision, title, body digest and state. Only the same origin or a local bridge handing over to a verified GitHub App is supported. Reconcile mismatches and finish any active attempts before trying again. The approved operation moves the links together, preserves ticket IDs, history, holds and authority, retires the old reader and invalidates previous sync results. Old signed alerts can still identify their tickets. Revoke any obsolete credentials separately. Reuse the request ID on a lost acknowledgement. Check that the new sync completed before assigning work.

For a backlog of open work, use `millwright integrations sync --id garden-web --open-only`. This option skips previously unseen closed issues and reports `excluded_closed`. It still checks the full selection to reconcile closures and reopenings. Repeat the flag on later manual syncs to keep excluding closed history. A regular sync includes historical issues.

## Register and install the App

After editing `actions`, use the [GitHub registration form](https://docs.github.com/en/apps/sharing-github-apps/registering-a-github-app-using-url-parameters). This offline command builds a link. It sends no request to GitHub. For a personal account, omit `--organization`.

```sh
millwright factory github --manifest github.json --organization Orchard |
  jq -e '.result | {registration_url, permissions}'
```

Open the link as the repository owner. Choose a unique name, confirm private visibility and the exact permissions, and leave webhooks and user authorization off. [Install on only the selected repository](https://docs.github.com/en/apps/using-github-apps/installing-your-own-github-app). The gateway checks the installation permissions against the plan, allowing GitHub's implicit read-only metadata access. Enter the numeric App ID and installation ID in `github.json`. The client ID serves a different purpose.

### Use a narrower binding on an existing installation

If the private App already serves other selected repositories, a new project may only need to fetch code and read issues. Set `actions` to `["fetch","sync"]`. In that repository's connection file, set `installation_permissions` to the exact existing App permission map, omitting automatic metadata read. Copy the full reviewed `github` object from the plan into that specific gateway operation. Assign each repository its own operation and project.

The gateway checks the live installation against the declared map. It restricts token requests to the binding's own action permissions and verifies the exact requested subset and single repository in the response. A changed installation, additional token permission or second repository blocks the request. Omitting the map keeps the original exact-match rule. The registration link for a new App always uses only the actions requested.

[Generate the App's private key](https://docs.github.com/en/apps/creating-github-apps/authenticating-with-a-github-app/managing-private-keys-for-github-apps) on a trusted administrative machine. Store the complete PEM as a single line of standard base64 in a dedicated Bitwarden secret. Treat the encoded value as the private key. Use an approved private import channel, remove temporary copies, and keep all credentials out of commands, chat and configuration JSON.

## Bind the gateway

Use the [private TLS gateway](gateway-remote.md) on an approved private route. On the factory as the controller owner, create a fresh mTLS identity in a dedicated 0700 directory. Use an absolute path you own. Keep `client.key`, `client.pem` and `client.json` there with mode 0600. The example assumes `gateway-public.json` contains the verified gateway signing public key and `server.pem` contains its independently verified TLS certificate.

```sh
umask 077
client=/srv/github-client
millwright gateway identity --home "$client" > client-public.json
jq -n --rawfile cert server.pem --arg ip "$PRIVATE_IP" \
  '{kind:"mtls",address:$ip,port:8443,subject:"garden-owner",certificate:$cert}' > "$client/client.json"
jq -c '{project:"garden",id:"garden-web-installation",environment:"prod",
        source:{kind:"gateway",subject:"garden-owner",public:.result.public}}' gateway-public.json |
  millwright capability.bind - > binding.json
```

Transfer only `client-public.json` and `binding.json` to the gateway operator. This evidence binding provides the operation scope. It grants no access and cannot prove GitHub availability. Keep the subject and Bitwarden secret separate from generic gateway operations and GitHub Actions identities.

On the operator machine, set `gateway` in `github.json` to the **controller's** absolute path to `client.json`. Set `operation` to the binding's operation ID. Review the preview, including the controller instance, repository name and ID, branch, project revision, actions, label, and gateway identity.

```sh
millwright factory github --factory forge --config github.json > app-plan.json
jq -e '.ok and .result.identity != null' app-plan.json
jq .result app-plan.json
```

A preview before the client files exist can show the GitHub configuration. Its identity is null. Repeat the preview with the identity in place before approval.

Give the gateway operator the reviewed `result.github`. The following builds a **new** schema 2 policy with a dedicated Bitwarden project and read-only machine account. Set the three UUIDs, gateway private address and authorized Unix expiry. The gateway requires more than one hour of policy lifetime remaining to issue a token. For an existing service, preserve unrelated operations and identities. Use the separate `github_provider` slot described below to keep the signing project isolated on the same gateway.

```sh
umask 077
jq -n --slurpfile client client-public.json --slurpfile binding binding.json \
  --slurpfile plan app-plan.json --arg ip "$PRIVATE_IP" --arg org "$ORG_ID" \
  --arg project "$PROJECT_ID" --arg item "$SECRET_ID" --argjson expires "$EXPIRES" '
  {schema:2, expires:$expires, provider:{kind:"bitwarden",organization:$org,project:$project},
   remote:{address:$ip,port:8443,clients:{"garden-owner":$client[0].result}},
   operations:[{scope:$binding[0].result.scope,auth:"github-app",fields:{},
                secret:$item,github:$plan[0].result.github}]}' > policy.json
```

Review the exact policy, including the mTLS certificate, controller scope and App installation. Use [gateway plan and activation](credential-gateway.md#4-start-and-operate) or [AWS activation](gateway-aws.md#configure-the-service). Gateway approval is separate from controller approval. Generic gateway calls and MCP tools cannot retrieve tokens.

## Enable, check and withdraw

After scope and cost authorization, supply the controller preview's reviewed digest. The owner command probes GitHub before enabling a binding. The App connects to the selected repository without turning on dispatch.

```sh
millwright factory github --factory forge --config github.json --approve "$APP_PLAN_SHA256"
millwright factory github --factory forge --check garden-web | jq -e '.ok and .result.available'
```

Check `result.available` even when the request succeeds. This live read checks identity and repository access. It leaves write permissions unexercised. If an acknowledgment is lost, inspect status and audit history. Repeating an identical approved request can return a historical receipt.

To withdraw access, review the removal plan and supply its digest separately.

```sh
millwright factory github --factory forge --disable garden-web
millwright factory github --factory forge --disable garden-web --approve "$REMOVAL_SHA256"
```

Disablement stops controller use. Also remove the gateway authorization and revoke access at GitHub for a compromise or permanent retirement. Already issued tokens can remain valid until expiry. For rotation, review any changed policy and repeat setup after a client identity or permission change.

## Use the connection

The App is independent of the runner. Leave GitHub-hosted Actions in place or configure a separate CI service. Give the factory no runner administration, workflow editing or bypass permission. A Git commit is local. Remote access happens in the trusted controller. The project MCP tool `github_inventory` reports the last observation without contacting GitHub. Run `github status` for a fresh check.

For a second repository in the same organization, add just that repository to the installation after approval. Enroll it, choose a new binding ID and operation, and review its own plan and policy. The same App, installation and Bitwarden key can serve many bindings. The reviewed App permissions must match the installation. Each token request further restricts permissions to the operation and repository ID. Separate Apps suit repositories that need different permission ceilings. Check the size of the reviewed gateway policy as the installation grows.

A shared gateway can keep the signing project separate from its ordinary read vault. Set an additional top-level `github_provider` with the same Bitwarden configuration shape and its own project UUID. In this mode only App operations use the protected `github-access-token` file. The default provider still serves ordinary reads. Use a dedicated read-only machine account. On managed AWS use `millwright gateway aws enroll vault --github --approve "$POLICY_SHA256"` for that slot. Never substitute the ordinary vault token.

### Plan for the last hour of a policy

The issuer requires strictly more than 3,600 seconds of policy life. Subtract 3,600 from the policy's Unix `expires` timestamp to find the first second when new requests will be refused. The returned token must also fit within the policy after provider latency. A policy expiring at noon UTC stops covering new requests at 11:00 UTC, even if the gateway and its other operations are healthy. Plan a separately authorized successor before that cutoff or account for the interruption. Respect the end of any temporary grants.

A matching controller and gateway report `github_policy_expiring` on an authorized sync request during this window. Older installations can report `github_credential_unavailable`. Verify the timing against the reviewed policy before attributing a generic error. The signed receipt still reports `unavailable`. A failed open-only sync preserves `open_only: true`, even before the first page. Full syncs omit the flag, as do older failure records. Treat missing scope on historical failures as unknown. A failed fetch supplies no trustworthy count.

Check `health` for `sync_incomplete` on enabled routes and `integrations.status` for the last result and retry time. Respect backoff. A healthy process or a successful timer exit can coexist with an incomplete snapshot. Confirm a later complete sync with the requested scope and a fresh timestamp before relying on intake again.

Run the following on the controller or through a trusted owner session. Choose only authorized steps. A manual sync creates unapproved tickets and leaves other trackers alone. Refresh before selecting work. Removing the selected label makes an existing ticket disputed.

```sh
millwright github inventory --project garden
millwright integrations sync --id garden-web
millwright git fetch --id garden-web --expected REMOTE_REVISION
```

Check each binding's `actions`, `permissions` and `revision` before selecting a route. The offline inventory shows the repository permissions the binding can request. Disabled bindings report an empty permission map. A live probe, ticket authorization and the remote's revision are separate checks. An installation shared across projects may have broader access.

For example, `publish` supports a verified branch and PR but the App cannot write GitHub Actions workflows. When a route lacks a capability, check whether an existing authorized operator route covers the same repository, change and protections. Keep operator credentials outside the factory. Check for pending or completed effects before changing routes, preserve the verified base and patch, and read back the branch and PR. An available login alone grants no authority. Escalate any remaining gap in permission or budget before acting.

Read the remote revision with `millwright record --kind git_remote --id garden-web`. To publish, use an explicitly authorized ticket with `run --ticket TICKET --until verify`. Confirm that independent verification passed and the attempt is still current. The following call pushes only the verified agent branch and opens its PR. Review the result of both operations. Check the PR number on GitHub.

```sh
millwright git publish --id garden-web --candidate CANDIDATE --expected REMOTE_REVISION --route garden-web
millwright github checks --id garden-web --number 42
```

If the change is checked again after its push, the merge answers `proof_required`. Repeat the same `git publish` call. The push and the pull request then name the later check, and `earlier_proofs` in the push keeps the others. Nothing is pushed again and no second pull request is opened. Only Millwright's own part of the text changes, and what people wrote around it stays. If `text` in the answer says `outdated`, `reason` says why. Repeat the call to try again. With `changed_by_hand`, somebody rewrote Millwright's part, so it stays as they left it. None of this holds up the merge. A merge that was approved with the earlier check needs a new approval.

For an issue synced through the GitHub App, Millwright adds a line such as `Work-Item: orchard/garden#42` to its commits and to the end of the pull request body in that repository. This lets repository checks trace the change to its issue. The subject retains the Millwright ticket ID. The first line of the PR body retains the evidence and retry marker. The reference comes from the saved issue link and enrolled repository identity. A title or a manually entered issue number cannot create that link. The line does not close the issue or grant additional permissions.

When upstream work has landed outside the factory, run `git fetch` through Millwright before starting a ticket. Repeat the fetch after upgrading or changing the connection, even if the local mirror is current. The controller records the exact default branch, remote revision and commit it observed. A candidate based on that observation can run its normal checks and open a pull request. If upstream changes during review, fetch again and verify a new candidate against the new base.

Look for `review_only` in the check plan and PR disclosure. It means the candidate can be published for review while factory landing and release stay blocked. Missing or changed fetch evidence leaves unaccounted history blocked with `untracked_commit`.

### Send a finished change that waits

The factory can [send finished changes by itself](ticket-start.md#when-the-project-lives-in-a-repository-elsewhere). Where the owner has not turned that on, a ticket that runs by itself stops with `not_sent` once its change is finished and checked. `millwright health` lists these tickets under `not_sent` with the state `waiting`. To send one:

1. `millwright record --kind ticket --id TICKET` names its `candidate`.
2. `millwright git publish`, as above, pushes it and opens the pull request. The ticket then waits with `sent` until somebody merges it. `git fetch` takes that in, and the ticket is done.

If something else was merged meanwhile, run `git fetch` first. If `git publish` answers `rebase_required`, `proof_required`, `stale_intent` or `stale_attempt`, something has changed that the check did not see. Then `millwright run --ticket TICKET --until verify` brings the change onto what is in the project now and checks it there. It starts no agent, unless the ticket or a rule has changed since, or somebody else has changed the same file. But the ticket has to be one that may start now: it is refused with `ineligible` while it is held, while no agent is enrolled for the project, or while the limits of the day are used up. Publish the `candidate` from its answer.

If nobody sends it before the time of that run is over, or somebody holds the ticket meanwhile, it waits again and nothing is lost.

When no connection to the repository has the right to publish, `next` says so. Give the right back to send the change. If the project lives only in the factory from now on, `millwright git disconnect --id garden-web --expected REMOTE_REVISION` ends the connection, and what waited lands here by itself.

**After that, leave the ticket alone.** It waits for the merge, even if you go on with it by `run` with `--continue`. To land a change in the factory's copy on purpose, use `run` with `--until land`. If it was sent before, then merge its pull request with a merge commit. After a squash or a rebase, or if it was never sent, every later fetch needs the steps below first.

### When the copy has changes of its own

Before this rule, a ticket that ran by itself landed its change only in the factory's copy. `health` lists those tickets under `not_sent` with the state `only_here`. From then on, `git fetch` fails with `git_remote_error` and `merge-base`, because the copy has commits that the project's repository lacks. The same happens when a change that landed here is squashed or rebased there. Nothing is lost, and nothing repairs itself. To bring both together:

1. `millwright record --kind project --id garden` shows under `mirrors` where the copy is.
2. Push its branch under a new name, with a login of your own that may do so: `git -C MIRROR push https://github.com/orchard/garden.git refs/heads/main:refs/heads/factory-changes`.
3. Open a pull request for it, look at what it brings, and let the project's checks run.
4. Merge it **with a merge commit**. After a squash or a rebase, the two sides still do not fit together.
5. `millwright git fetch` works again, and the tickets disappear from `health`.

### Stop at a verified review request

An owner can limit an implementation to review before the first attempt. Set
`review_target` in `ticket.revise` alongside the authorized scope, tests and
budget. Use the remote and PR route of the same approved GitHub App binding.
Pin both revisions.

```json
{"review_target":{"remote":"garden-web","revision":2,"route":"garden-web","route_revision":2}}
```

The scope must fit that one repository. A PRD or a release assignment
cannot use this endpoint. Submit the request without execution authority,
then revise it. A review target on submission is an error. After an
unsuccessful check, an owner can refresh the same binding's revisions
before publication.

Run the ticket. It stops after verification. While the lease is active,
request a preview using the current remote revision and verified candidate.

```sh
millwright git publish '{"id":"garden-web","route":"garden-web","expected":2,"candidate":"CANDIDATE"}'
```

Inspect the destination, disclosure, proof, head and base. To approve, repeat
the call with `approve` set to its `plan_sha256`. Only a review assignment
uses this two-step form. The controller records the intent before pushing,
sends the PR and reads it back while the lease is still valid. It requires
the open request on the same repository with the exact revisions and
disclosure, ready for review with automatic merge off.

A confirmed `review_handoff` releases the slot, holds the ticket in
`observing` and withdraws execution authority. Read the ticket after a lost
reply. With the same active lease, repeat only the identical approved call.
An approval covers one check. If the change is checked again before the pull
request was sent, ask for a new preview and have that one approved.
A delivered request is read back without a second POST. An uncertain send,
a moved base or an expired lease can leave a `review_submission` without a
witness. Reconcile externally. An expired attempt cannot be revived or
charged a second reservation for this request. An upstream dependency
still needs landed evidence. Review acceptance, integration, deployment
and user outcomes need their own evidence and authority. Use a separate
assignment for follow-up work.

### Verify an upstream base for a protected pull request

For a single-repository change on independently maintained history, use `millwright check baseline --project garden` after a verified fetch. Inspect the passing measurement for the exact base commits and all registered local checks. When the candidate has its own successful proof, publication and independent review, request a preview with `millwright github merge --id garden-web --number 42 --baseline BASELINE_ID`. Inspect the measured pins, upstream history digest, prior release, publication, head, check results and reviews. To authorize just that plan repeat the command with `--approve DIGEST`.

This path requires checks that the baseline can actually run. Missing local commands, remote or browser requirements, failed tests, stale inputs, changed bindings and replaced CI results invalidate approval. A lost acknowledgement calls for readback with the same approved arguments. A confirmed merge records the external commit separately. It grants no factory release credit or deployment receipt. Verify any downstream deployment independently.

### Inspect one workflow attempt

The owner can opt into `["attempts"]` on a separate binding. Existing
connections retain their grants. Review the workflow at the push head and
calculate the SHA-256 of the exact file bytes. Use those pins in a request
like this one, replacing all the example values.

```sh
millwright github attempt '{
  "id":"garden-observer", "workflow":14, "run":25, "attempt":2,
  "path":".github/workflows/build.yml",
  "head":"1111111111111111111111111111111111111111",
  "caller_sha256":"2222222222222222222222222222222222222222222222222222222222222222",
  "groups":{"build":{"name":"Compile","children":true},"ship":{"name":"Publish"}}
}'
```

The controller reads the [specific attempt](https://docs.github.com/en/rest/actions/workflow-runs#get-a-workflow-run-attempt),
checks the [calling file](https://docs.github.com/en/rest/repos/contents#get-repository-content)
on the enrolled branch at that head, reads [the jobs for that attempt](https://docs.github.com/en/rest/actions/workflow-jobs#list-jobs-for-a-workflow-run-attempt)
and checks the attempt again. The basic cost is four GET requests plus
pagination for larger runs. It accepts up to 1,000 jobs. Each group matches
the exact job name. With `children`, it can instead match jobs below that
name followed by ` / `. A skipped caller can appear as a single job. An
overlapping match or a mixed parent and children stops the observation.

Check `groups`, `missing` and the number of `other` jobs before interpreting
any count. A cancellation without jobs has basis `empty_cancelled`. A
successful attempt can retain one queued job that was superseded. Only
when a later job of the same name succeeded and every finished job was
successful or skipped does the controller also check the latest projection.
It must agree on the same attempt and all finished records. The result
then shows basis `latest` and one `superseded` job. Other unfinished jobs
or unsupported conclusions stop the read.

The receipt binds the group rules and job evidence by digest. It omits
job names, workflow bodies, step output and commit text. `skip_ci` indicates
only the literal `[skip ci]` in the head message, ignoring case. Review the
actual caller conditions, referenced workflow revisions and independent
checks. Counts alone cannot establish which steps ran or who may report.
This read cannot approve, rerun, publish or confer ownership of an incident.

### Report an incident

Only the controller owner can use this optional action. Use `["sync","reports"]`
for issue intake and reporting without granting general edits. The App
requires [Issues write](https://docs.github.com/en/rest/issues/issues#create-an-issue).
The operator still has to establish that the failure happened, determine
which approved caller owns it and stop competing writers before any cutover.
No workflow, listener, scheduler or issue policy is installed by this option.

Review `report_writer` in the setup preview. Applying the plan reserves the
repository for that controller, connection and App installation in the
[shared writer directory](ops.md). Keep this private directory on independent
durable storage with working POSIX locks and sync. All possible replacements
must see the same files. Preserve the log across upgrades, rollback,
withdrawal and restore. Its size grows with reports. Disabling and
reconnecting a binding does not transfer its reservation to another owner.

Choose a stable event key from the source run and attempt. Keep it unchanged
across retries and transfers. Supply public text only. For example, preview
a report and inspect outstanding events with

```sh
millwright github report '{"id":"garden-web","key":"run-128-1","title":"Release failed","body":"Run 128 failed during publication.","labels":["bug"]}'
millwright github reports --id garden-web
```

The preview shows `create` or `append`. Inspect the repository, selected
issue number and body before applying the same inputs with `approve` set to
`plan_sha256`. The controller matches an exact open issue title, skips pull
requests and requires the shared intake label when configured. It checks
closed history before creating or changing threads. Multiple open matches,
an unreadable previous target, a locked thread or an exhausted page budget
can block the report. Optional labels apply only at creation. They must
already exist. Shared intake adds its label automatically.

For a report based on a completed push, you can bind the approval to the
evidence you reviewed. Pass an `observed_attempt` object with two fields.

| Field | Value |
| --- | --- |
| `query` | The exact JSON request to `github attempt`, including the observer ID and groups |
| `evidence_sha256` | The digest returned by that request |

The writer and observer must refer to the same project, local repository,
GitHub repository and branch. They may use different Apps. Each needs
its own permissions. The preview includes the digest of both fields in
`scope.observed_attempt`. Removing or changing the condition requires
another preview. Reports without this input keep their existing behavior.

The controller reads the attempt on preview, on approval and again
immediately before sending. A different job can invalidate the approval
even when the group counts are unchanged. Allow for these additional
reads, including pagination. GitHub does not provide an atomic operation
that checks a workflow and posts an issue. The result could change after
the last read. The owner still decides whether that workflow and its jobs
justify a report.

The writer records the intent before sending, then checks the response
against a separate read of the marker, content, IDs and App attribution.
Use a fresh RPC request ID with the same event and original approval to
recover a lost response. An existing intent allows only readback. GitHub
can omit App attribution. A crash before the write can also leave an
uncertain event with no delivery. `github reports` lists unresolved keys as
digests. A pending event blocks another report on that title. Reconcile
with independent provider evidence and retain the original event.

A failed final attempt check before any write can leave a `withheld`
entry in `github reports`. The writer records that refusal durably. Keep
the same key, query and message. Reinvestigate the cause, read current
evidence and get a fresh preview before approving a retry. The previous
approval cannot be reused. If the sender stopped before this refusal
was recorded, treat the event as pending. A possibly accepted write can
only be reconciled by reading the issue or comment with the original
arguments. This readback can proceed with the observer offline.

Restoring a controller disables saved GitHub App connections and Git
remotes. Reconnect the writer explicitly and inspect pending reports
even if the snapshot predates the incident. Reconnect the observer
separately before evaluating another attempt. Stop on a lost or
rolled-back writer directory. The snapshot alone cannot establish that a
report was never sent. GitHub offers no atomic title match and write.
A different writer, an independent copy of the directory or simultaneous
loss of both histories falls outside this protection.

### Manage issues and merges

Create a new issue with an explicit delivery key. Reuse that key on retries. Ask for an edit preview with the numeric issue number. Updates support `title`, `body`, and `state` set to `open` or `closed`.

```sh
millwright integrations send '{"route":"garden-web","action":"issue","key":"garden-17","body":{"title":"Keep a saved reservation visible"}}'
millwright github issue '{"id":"garden-web","number":17,"changes":{"state":"closed"}}'
```

Review the revision and digest. Add `approve` with the exact `plan_sha256` to the edit request only within that authority. Sync again after the change. Check the external result after an uncertain write. To reconcile, supply the same approved operation with a fresh RPC request ID. Never invent another delivery key to resolve uncertainty.

An owner can report a recurrence on an open, unlocked issue using the
existing `issues` action. This adds no automatic reporting. Each write
requires an approved preview. Use one stable event key per repository.
A run and its attempt number make a useful key. Keep the text free of
credentials and private logs.

```sh
millwright github comment '{"id":"garden-web","number":12,"key":"run-128-1","body":"The release check failed again on run 128."}'
```

Inspect the preview, then repeat with `approve` set to `plan_sha256`. The
controller commits the intent, checks for a changed issue, posts once
and verifies the exact text, event marker, issue and App on readback.
The controller saves the returned comment ID before fetching the issue.
The issue and comment IDs must be positive integers. Every listed comment
must have a distinct ID and a readable text body to check for duplicates.
A malformed ID or a different ID on readback prevents confirmation, even
across restarts. If the reply is lost before the ID is saved, repeat
the identical approved call. An existing intent allows only readback.
GitHub can omit App attribution or return it as null. Even a successful
post then stays unconfirmed. The same applies to missing, ambiguous or
edited comments. Inspect the original comment and avoid a new key
for that event, even if the first call timed out. Only one writer should
own these reports. GitHub cannot atomically check issue state and append,
and a separate controller or other writer can race this operation.

### Inspect required results

`github checks` reports `skipped` and `neutral` check names separately from failures and missing checks. If a protected base requires checks, `positive` requires a successful result from at least one required context, including the specified GitHub App when pinned. An unrelated notification alone cannot qualify. With no named requirements the controller still needs a positive result.

Some checks apply only to particular changes. GitHub [can accept skipped or neutral results](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/managing-protected-branches/about-protected-branches). For an indispensable result, the owner can add `"required_success": {"Independent review": 71}` to the GitHub setup JSON. Use the exact check name and numeric ID of the **reporting App**. This requires exactly one completed successful check run on the proposed head. A same-name status, another App or two competing runs leave the check in `unproven` and prevent merge. This proves the provider's reported disposition. Assess the actual review evidence separately.

Inspect the setup preview and authorize its digest. Omitting this field on a later update preserves the binding. To remove all pins, explicitly supply an empty object and review the previous pins in the new preview. This policy grants no additional GitHub permissions. A repository file alone cannot set or relax it.

### Require a specific Actions step

A successful job can contain a skipped check. To require specific steps in a GitHub Actions job, pin its check and issuing App with `required_success`, then list the exact step names. For example, if the observed App ID is 15368 and the check is named `CI / browser`, add these fields to the binding.

```json
{
  "required_success": {"CI / browser": 15368},
  "required_steps": {"CI / browser": ["Run browser tests", "Compare screenshots"]}
}
```

With checks enabled, this adds [Actions read](https://docs.github.com/en/rest/actions/workflow-jobs#get-a-job-for-a-workflow-run) to the preview. Keep the installation and its operation grants consistent. Only enable it where authorized. Omitting a previously supplied step policy preserves it, including while checks are disabled. Set `required_steps` to an empty object in the approved replacement to remove all step requirements.

The controller reads the named jobs from the enrolled repository. It binds the check, workflow run, attempt, job, commit and unique step numbers in `step_proofs`. Each named step must complete successfully. A missing or ambiguous result keeps the check in `unproven`. Provider errors stop the read. The controller rechecks pinned evidence before a merge request. GitHub enforces its own branch protections at merge. Step names are not proof of script content, coverage or outcome. Keep independent verification for those properties.

### Merge a verified change

Merge is a separate action. Use `millwright github merge --id garden-web --number 42 --method merge` for a preview while the verified attempt is still valid. Only an authorized owner can apply that plan with `--approve DIGEST`. Confirm current green checks, reviews, the protected base and both revisions. A merge can trigger deployment. The controller requires a matching publication and proof, then asks GitHub to merge the exact head. GitHub enforces the head SHA atomically. Issue revisions and the base branch can still change between readback and the write. Keep GitHub’s own merge protections in force.

### Confirm a downstream deployment

For an integrating ticket, a merge preview includes `handoff` with the current attempt, candidate and acceptance digest. After confirmation the ticket enters `observing` and the worker is free. A failed or missing production observation leaves it there. An uncertain reply must be reconciled with the same approval. A late reply cannot finish another attempt.

After independently inspecting the deployment and user outcome, record `metrics.deployment` with the project, service, exact merged commit as `deployment`, production timestamps and a digest of the evidence. An owner can complete the ticket with `millwright github delivery --id garden-web --number 42 --merge MERGE_RECEIPT_ID --service SERVICE --proof EVIDENCE_SHA256`. The command compares the supplied digest and commit with the current successful production measurement for that service. The operator is responsible for the truth of the observation. No website inspection or issue closure occurs in this command.
