# Measure GitHub Actions before changing runners

Use this optional read-only report for one authorized GitHub.com repository. It needs GitHub CLI (`gh`) with existing Actions read access. No AWS account, factory or runner is required. Run it outside CI if an extra workflow run would distort the sample.

```sh
millwright ci baseline OWNER/REPO --limit 10
```

The default is 10 completed runs and the range is 1–30. The command requests one [workflow runs page](https://docs.github.com/en/rest/actions/workflow-runs#list-workflow-runs-for-a-repository) and up to one [jobs page per attempt](https://docs.github.com/en/rest/actions/workflow-jobs#list-jobs-for-a-workflow-run-attempt). It uses the attempt number observed on each run, with up to 100 jobs per run. Earlier attempts are outside this sample. All requests use GET. The command never downloads logs, triggers reruns, edits workflows or installs a runner.

## Read the JSON

Start with `result.runs`, `jobs` and the coverage counts. A successful command can return an incomplete sample.

* `runs_omitted` counts runs outside the window according to GitHub's total. `jobs_omitted_on_readable_pages` counts jobs beyond the first page. Unreadable attempts have unknown job counts and appear under `runs_unreadable`. Empty pages are recorded separately in `runs_without_jobs`.
* `queue_seconds` is job creation to start. It can include scheduling delays beyond runner capacity. `duration_seconds` is start to completion. Each reports observed and missing samples plus nearest-rank p50 and p95. The rank is the percentile times the sample size, rounded up. Zero is a measurement. Missing, invalid and reversed timestamps are excluded from the affected metric. No observations yields `null`.
* `total_job_minutes` sums observed durations before rounding to three decimals. Concurrent jobs each contribute their full time. This measures job runtime. It does not estimate wall time, charges or savings.
* `run_failures` and `failures` count literal failure conclusions on runs and jobs respectively. Timeouts, cancellations and skipped jobs have separate counts. Skipped and unfinished jobs are excluded from both timing metrics. A timed-out or cancelled job can still have measured runtime.
* A cancelled job can have a synthetic start at creation while it waits for a runner. If GitHub also reports both runner identifiers as zero, both names as empty strings and an empty step list, the full valid interval counts as waiting, with zero execution seconds. A cancellation with an assigned runner retains its measured runtime. If a partial rerun copies an entire earlier execution under a new job ID, the copy adds a record but no new timing samples.
* `by_label` groups jobs by each distinct requested runner label. A job can belong to multiple groups, so use overall totals instead of adding groups. Missing labels appear under `null`. Treat labels as untrusted JSON data. Avoid passing them to shells. Keep reports private because repository and label names may identify internal systems.

For a before-and-after comparison use comparable workloads and sample sizes. Check failure counts and missing coverage alongside timing. A few long jobs can dominate p95 in a small window. The report alone cannot establish whether changing hosts caused a difference.

To see how checks changed over eight weeks, and whether anyone acts when they fail, use `millwright ci history` for an enrolled project. See [how the project's own checks really ran](guardrails.md#look-report-offer).

## Observe a standing job-duration objective

`millwright ci observe` reads GitHub.com through the operator's authenticated GitHub CLI. A fine-grained token needs Actions read access to the selected repository. It never requests logs or job steps separately. The GitHub calls are GET only. Run it on the operator machine with `MW_HOME` pointing to an existing local controller and a private `MW_OPERATOR_HOME` for the cache.

First define the objective on that controller for an existing project. The following example tracks one workflow over seven days. Choose the baseline, target, window length, minimum sample, freshness and acceptable failure count for the project.

```sh
millwright objective set '{
  "id":"checks-runtime","project":"garden","metric":"duration_seconds",
  "source":"github-actions:example/garden:checks.yml",
  "direction":"minimize","cohort":"ci","denominator":"jobs","window":0,
  "standing":{"seconds":604800,"statistic":"p95"},
  "min_sample":5,"baseline":282,"target":300,"freshness":86400,
  "guardrails":{"failed":0},"privacy":"Private, minimized job timings",
  "stop":"Investigate failed or timed-out jobs before changing runners"
}'
millwright ci observe Example/Garden --project garden --objective checks-runtime --workflow checks.yml
```

The source is `github-actions:owner/repo` with the owner and repository lowercased. For one workflow append a colon and the exact case-sensitive filename and pass the same filename to `--workflow`. Omitting both selects all workflows. The adapter checks the source, project and objective definition before contacting GitHub. It checks the returned repository and workflow and binds the write to the same controller and objective revision.

Preview is the default. It may warm the private cache and never appends measurements or advances the last recorded run. After reviewing coverage, opt into a fresh read and local write.

```sh
millwright ci observe Example/Garden --project garden --objective checks-runtime --workflow checks.yml --record
```

* **Coverage** uses the latest page of completed runs returned by GitHub, up to `--limit` runs (1–100, default 30). Push, pull request and other events are combined across branches. The API option `exclude_pull_requests` omits embedded PR details. It keeps PR-triggered runs. Each sampled run contributes its latest attempt. Check `runs_omitted` and `prior_attempts_outside_sample`. Runs can complete out of creation order. This bounded poll cannot establish full coverage of the time window.
* **Optional lookback** keeps the usual sample size and extends it through the previous recorded run when needed. Use `--limit 30 --lookback 1000` to search up to 1,000 runs **in total**. The ceiling must be at least `--limit` and at most 1,000, which is what GitHub lists. With no prior recording the command reads only the usual page. Otherwise it reads run summaries, up to 100 at a time, until it reaches the previous run. More than one page counts only when a second look shows the same runs. When they keep changing, it returns `ci_runs_changed_while_reading` and you can simply repeat it. If the previous run is 88th, it samples 88 runs, including that run, and leaves older jobs unread. Each uncached attempt can cost one additional read, which takes about half a second. Reading 1,000 runs after a very long pause can therefore take ten minutes, once. `runs_omitted` counts everything outside the selected sample, including unused rows from the page.
* **Lookback results** report the latest run ID in `coverage.head`, the prior recorded ID in `coverage.previous_head`, its one-based `position`, the number of summaries read in `page_runs` and the requested `lookback`. A missing position means a first observation, an unreached head, or a head that is no longer listed because somebody deleted it or started it again. In the last case runs from before it still prove the overlap. Check `gap` to distinguish them. Repeat the same options with `--record` after review. Each invocation reads the page again, so a new run can move the head outside the ceiling.
* **A gap stops nothing.** When even the ceiling does not reach the previous head, every run that can be seen is sampled. With `--record` the observation is written, `gap` is `true`, and the next one starts from the new head. The gap stays on record: `objective result` lists the last 20 under `observation.gaps`, with the run before and the run after each. Whoever needs unbroken evidence, such as a release, checks `gap` in the answer.
* **A failed observation is shown.** With `--record`, a reading that fails is reported to the controller. `health` lists `observation_failed` with the objective and the reason, or `observation_gap`, until an observation succeeds without a gap. What was read before the failure is kept, so a repeat reads only the rest.
* **Job timing** uses completion minus start for completed success, neutral, failure and timeout jobs. Zero counts. Failure and timeout also contribute one `failed` event per job. The report counts skipped jobs, cancelled jobs and timed jobs outside the rolling window separately. Only completion timestamps strictly after the lower bound qualify. Unlike the baseline report, a cancelled job never contributes a partial runtime.
* **Partial reruns** need the job creation time. A result that finished before the new job was created goes in `excluded.carried`. A copied failure cannot supply evidence of a fresh failure. Cached results from an older collector are refreshed for reruns. The previous coverage anchor stays in place. Earlier observations already recorded against a standing objective stay in its history.
* **Missing evidence** blocks a write. Examples include an empty or unreadable page, more than 100 jobs in one attempt, invalid timestamps, only skipped jobs, a failed run with no corresponding failed job, or a sample with no timed jobs in the window. A cancelled run with actual cancelled jobs can be excluded. GitHub can also cancel a queued run before it creates any job, for example when a newer push supersedes it. It counts under `excluded.cancelled_before_jobs`. A run that waited for an approval or that no runner took never ran either. It counts under `excluded.never_ran`. A run that could not start, mostly because its workflow file is broken, fails without a single job. It counts under `excluded.could_not_start`. When the newest run that says anything is such a run, the answer names it in `newest_could_not_start`, and after `--record` so does `health`, until a later run starts. Only these may have an empty job list. They add no time and no outcome, are never cached and are read again on every observation. An empty list for any other conclusion still blocks. A page counts only when its rows are a JSON array and its total is a number; a positive total with no rows is incomplete. If the last recorded head run has dropped off the page, preview reports `gap: true`. Preview again with a larger limit or opt into lookback. Without `--lookback`, recording over a gap needs `--allow-gap`. It advances the head without recovering those observations.
* **Reuse** stores only a bounded projection of numeric job identities, conclusions, durations, completion times and run identifiers or digests under `MW_OPERATOR_HOME/.ci-observe`. Keep this directory private. It is scoped to the controller, project, source and objective revision. An unchanged attempt reuses its projection when the run ID, attempt, conclusion and update timestamp still match. Repeated recording resubmits stable event IDs to refresh the outcome without double-counting or skipping data after controller recovery.
* **Result** distinguishes this page's `duration_seconds` from `outcome`, the controller's rolling result returned after recording. Earlier recorded attempts within the time window remain in that result, including failures before a successful retry. Recording can activate the standing objective's existing guardrails. No schedule or recurring GitHub access is installed.

## Collect all observed attempts for local performance queries

Use `ci collect` to measure a repository's job queue, execution time and repeated work across retries. The older bounded baseline and standing objective retain their sampling semantics. Collection is optional. Run from an authorized operator account with GitHub CLI and [Actions read](https://docs.github.com/en/rest/actions/workflow-jobs#list-jobs-for-a-workflow-run-attempt). The command reads GitHub.com with GET requests. It never reruns a workflow or fetches logs.

Use the enrolled repository's immutable numeric ID. The first command previews counts. The second checks the controller's GitHub source binding and records observations in that project.

```sh
millwright ci collect Example/Garden --repository-id 1234 --project garden --days 7
millwright ci collect Example/Garden --repository-id 1234 --project garden --days 7 --record
millwright metrics query --project garden --metric ci.queue_seconds --group-by runner
millwright metrics query --project garden --metric ci.job_seconds --group-by suite
millwright metrics query --project garden --metric ci.retry
```

* **Window.** The current UTC date and preceding dates up to `--days` (1–29, default 7) select runs by **creation**. An older run retried outside that window requires a wider window. The collector follows every page of jobs in each completed attempt, preserves earlier attempts while the latest is active and splits high-volume run searches at GitHub's [filtered search limit](https://docs.github.com/en/rest/actions/workflow-runs#list-workflow-runs-for-a-repository).
* **Budget.** `--requests` bounds metadata requests per invocation (default 30). The private operator home accounts for up to 150 per repository per UTC day across previews, signed exports and local writes. Conditional reads also count toward this local cap. Authentication and interactive PR inspections have separate costs. On throttling, wait for the provider's reset or retry interval. No schedule is installed.
* **Resume.** `pending` means more pages remain. Repeat a recording or signed-export command with the same scope and day count. Preview never advances the cursor. A completed window can still have `complete: false` when open runs or missing timing data prevent complete coverage. An unchanged complete window may return zero new observations. Empty results cannot establish fast or reliable CI. Scope and protect `MW_OPERATOR_HOME` separately from the worker. The private cursor is capped at 1 MiB. Use `--rescan` to reread a smaller window after a changed page or restore. The signed sequence and daily allowance survive a rescan. Identical event IDs are idempotent. A conflicting event requires explicit reconciliation.
* **Interpretation.** Sum `ci.job_seconds` for observed job effort and `ci.retry` for attempts beyond the first. `ci.span_seconds` measures the span from first included job creation to last completion. `ci.first_failure_seconds` ends at the first failing job completion. Neither establishes agent idle time, the dependency graph or a bill. Skipped jobs contribute only to `ci.job`. A cancelled job can still consume compute. Missing or reversed times leave unknown durations. Opaque runner-label and suite digests avoid exporting names. Use numeric repository, workflow, run, attempt and job IDs to link back to authorized evidence. Never assign an entire provider invoice to a single PR.

When a runner was never assigned, the collector uses the same timing rule as the baseline. A partial rerun retains the provider record for a copied execution without charging its time again. To revisit earlier cancellations, run the updated collector with `--rescan` inside the original project and retention window. Review the preview before recording. New timing facts bind both the old and corrected observations. A matching original can be revised once. Different or independently corrected records still conflict, and repeated collection adds no work. Update the receiving controller before importing corrected pages.

### Transfer observations from a separate CI host

Use this only after authorizing the observer and its data destination. Put the issuer and collector outside build jobs. Keep the runner App signing key on its trusted host. The issuer and collector exchange an [installation token scoped to one repository and Actions read](https://docs.github.com/en/apps/creating-github-apps/authenticating-with-a-github-app/generating-an-installation-access-token-for-a-github-app). Only the signed timing pages travel to the factory. For CI without a runner App, the signed export can use the operator's GitHub CLI by omitting the issuer and `--app-stdin`.

1. Create a private Ed25519 signing key dedicated to the collector and an empty private outbox. Use a new producer ID for each repository and key. Preserve the issuer's policy in its own protected directory. It contains `app_id`, `installation_id`, `repository_id` (integers), `repository` (OWNER/REPO) and `private_key` (absolute path on the **issuer**). The selected-repository runner installation must have Actions read and Administration write. The issuer restricts the token to Actions read and rejects any additional permission except automatic Metadata read. It refuses to print the token to a terminal or regular file.
2. Pin the producer's verified public key at the destination. The parent directories must be private to their respective owners.

```sh
# On the collector, once
umask 077
mkdir -m 700 "$HOME/ci-observer" "$HOME/ci-observer/outbox"
openssl genpkey -algorithm ed25519 -out "$HOME/ci-observer/observer.pem"
openssl pkey -in "$HOME/ci-observer/observer.pem" -pubout -out "$HOME/ci-observer/observer.pub"

# On the destination after private transfer and identity verification
jq -n --rawfile public observer.pub '{
  project:"garden",source:"github-actions",producer:"garden-ci",repository_id:1234,
  public:$public,expected:0
}' | millwright metrics trust -
```

3. Deliver the grant through a private pipe from `python3 -IB /absolute/installation/scripts/ci_token.py /absolute/issuer/policy.json` to the following collector command as separate service identities. Keep administrative key access out of the collector's account. Never forward either side of this pipe to a logger, interactive terminal or workflow.

```sh
millwright ci collect Example/Garden --repository-id 1234 --project garden \
  --app-stdin --producer garden-ci --sign-key "$HOME/ci-observer/observer.pem" \
  --outbox "$HOME/ci-observer/outbox"
```

4. Transfer signed files through a private authorized transport. Import in sequence order. Verify each response's sequence and acknowledgment before retiring that file. A lost acknowledgment can be recovered by resending the last page. Preserve the cursor and unacknowledged pages together. The outbox pauses at 32 MiB. A lost sequence requires restoring the transfer state or enrolling a new producer. Never give the CI account a shell on the controller.

```sh
jq '{project:"garden", envelope:.}' "$PAGE" | millwright metrics import -
millwright metrics query --project garden --metric ci.span_seconds
```

## Observe pull request reviews separately

A scoped factory App with the existing `checks` action can inspect PR timing without Actions access. Use the enrolled connection ID. Only the second invocation adds observations.

```sh
millwright github observe --id garden-github --number 42
millwright github observe --id garden-github --number 42 --record
millwright metrics query --project garden --metric review.wait_seconds --group-by actor
```

The reader checks the PR head and update time around its [timeline](https://docs.github.com/en/rest/issues/timeline), [reviews](https://docs.github.com/en/rest/pulls/reviews) and current-head check runs. A changing head, missing page or excessive history prevents recording. It omits comment bodies, names and credentials. A PR-level round starts at initial readiness, transition out of draft or an explicit request after the previous decision. Multiple outstanding requests share that round. `review.wait_seconds` ends at the first independent approval or change request. Pending, dismissed, self-authored and comment-only reviews do not qualify. A skipped check earns no review credit. The actor is a provider account type. A user account alone cannot establish human effort.

Read `open_seconds` and `author_seconds` from the inspection for unfinished waits. `review.author_seconds` measures the interval from requested changes to a new explicit request or readiness. `review.approval_seconds` spans first readiness to first approval. `review.merge_seconds` uses an approval on the merged head. Scope historical decisions by reviewed commit. Check duration is a separate view of the check and may overlap a CI job. Neither a query nor a timing receipt can approve a review, mark a check green or authorize a merge.

### Partial retries

GitHub can retain a job from a previous attempt under a new job ID. When the
entire execution ended before the new retry record was created, Millwright
keeps the provider record in `ci.job` and counts the workflow retry. It excludes
that earlier interval from the new wait, execution, failure and span estimates.
A count of records can exceed the number of executions. Historical receipts
remain unchanged. Reconcile previously imported timing corrections explicitly.
Use billing evidence to measure actual cost.
