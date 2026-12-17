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
* `by_label` groups jobs by each distinct requested runner label. A job can belong to multiple groups, so use overall totals instead of adding groups. Missing labels appear under `null`. Treat labels as untrusted JSON data. Avoid passing them to shells. Keep reports private because repository and label names may identify internal systems.

For a before-and-after comparison use comparable workloads and sample sizes. Check failure counts and missing coverage alongside timing. A few long jobs can dominate p95 in a small window. The report alone cannot establish whether changing hosts caused a difference.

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

* **Coverage** uses the latest page of completed runs returned by GitHub, up to `--limit` runs (1–30, default 30). Push, pull request and other events are combined across branches. The API option `exclude_pull_requests` omits embedded PR details. It keeps PR-triggered runs. Each sampled run contributes its latest attempt. Check `runs_omitted` and `prior_attempts_outside_sample`. Runs can complete out of creation order. This bounded poll cannot establish full coverage of the time window.
* **Job timing** uses completion minus start for completed success, neutral, failure and timeout jobs. Zero counts. Failure and timeout also contribute one `failed` event per job. The report counts skipped jobs, cancelled jobs and timed jobs outside the rolling window separately. Only completion timestamps strictly after the lower bound qualify. Unlike the baseline report, a cancelled job never contributes a partial runtime.
* **Missing evidence** blocks a write. Examples include an empty or unreadable page, more than 100 jobs in one attempt, invalid timestamps, only skipped jobs, a failed run with no corresponding failed job, or a sample with no timed jobs in the window. A cancelled run with actual cancelled jobs can be excluded. If the last recorded head run has dropped off the page, preview reports `gap: true`. Increase the limit or explicitly accept the bounded gap with `--record --allow-gap`. This cannot recover the missed history.
* **Reuse** stores only a bounded projection of numeric job identities, conclusions, durations, completion times and run identifiers or digests under `MW_OPERATOR_HOME/.ci-observe`. Keep this directory private. It is scoped to the controller, project, source and objective revision. An unchanged attempt reuses its projection when the run ID, attempt, conclusion and update timestamp still match. Repeated recording resubmits stable event IDs to refresh the outcome without double-counting or skipping data after controller recovery.
* **Result** distinguishes this page's `duration_seconds` from `outcome`, the controller's rolling result returned after recording. Earlier recorded attempts within the time window remain in that result, including failures before a successful retry. Recording can activate the standing objective's existing guardrails. No schedule or recurring GitHub access is installed.
