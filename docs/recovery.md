# Recovery operation

A recovery pass uses the installed-file library snapshot saved by `recovery init` or `recovery migrate`. New movies remain outside that pass. The same pass resumes after a restart and after switching from upgrade back to recovery. The console and dashboard show when search work is exhausted, some downloads remain outstanding, or the pass is complete. Late import checks continue through subsequent passes and while running either operating mode with active or search-only execution.

## Eligibility and ranking

The release must target the same movie, use Usenet, be downloadable normally, match exact installed quality ID, match the set of installed language IDs, and match normalized edition. Other Radarr rejections, including a blocklist and a profile score minimum, exclude a release. The existing-file score rejection can be overridden only on a tie or for the verified original posting. Ranking checks higher scores first, then the original if the history verifies it, then other equal scores. The original is resolved from the latest successful import and matching grab. The Scanner’s stable posting and metadata checks still recognize supported indexer ID or proxy host changes. Ties consider the latest matching grab and Radarr release weight.

Before active submission, Radarr independently parses the release title. A different mapped movie disqualifies the candidate. Rescanarr refreshes the installed file and its quality, custom format score, languages and edition. It also checks the movie-specific Radarr queue and active searches, and rechecks the global SABnzbd download queue. Use one enabled Usenet download client configured as the SABnzbd instance Rescanarr queries, with Completed Download Handling on.

## Retry, pacing and reconciliation

An active recovery movie can submit at most three distinct postings in its pass. Missing NZBs, confirmed indexer-fetch failures without a grab receipt, and unavailable Usenet articles or repair blocks can permit fallback. Unpack or post-processing failure, unexplained failure, and ambiguous receipts are flagged for review. The worker waits for a clearer history record when the Radarr queue first reports a generic failure. Most recovery attempts retain a check interval of at least a minute. Search-only recovery uses 15-minute slots. Startup respects the saved next search time, so missed slots never run in a burst.

Keep Radarr’s native interactive retry enabled by setting `RESCANARR_ALLOW_RADARR_RETRIES=true`. After an availability failure, the worker gives Radarr at least 15 minutes as well as the time needed for a visible native search or replacement download. It resumes fallback only when the recorded evidence permits it. The retry policy is saved with each new attempt. For unresolved migrated attempts whose old backup lacks this setting, the first reconciliation records the current operator setting. Set it to match the Radarr configuration used by the old worker.

Imports must correlate to the submitted download and the intended movie. Independent later Radarr imports can resolve certain recovery outcomes when the imported file ID still matches the installed file. These updates leave earlier failed attempts in history. A known or ambiguous ongoing job blocks another Rescanarr submission for that movie in both modes. An explicit future recovery pass may revisit resolved historical postings. Current cross-mode work still takes precedence. If an earlier attempt remains ambiguous when the worker reaches that movie, the later pass records it for review and can finish without resubmitting it. The original attempt remains eligible for reconciliation.

## Commands

Use the same Compose project and appdata mount as the worker. For maintenance writes, use `exec` against an idle or preview worker, or use `run --rm --no-deps` during maintenance with the worker stopped. The command reports a busy lock if a worker tick is in progress.

```sh
docker compose exec -T rescanarr python /app/cli.py recovery status
docker compose exec -T rescanarr python /app/cli.py recovery report --pass-id 1 > recovery-movies.csv
docker compose exec -T rescanarr python /app/cli.py recovery attempt-report --pass-id 1 > recovery-attempts.csv
docker compose exec -T rescanarr python /app/cli.py recovery rebuild-nfos --pass-id 1
docker compose exec -T rescanarr python /app/cli.py recovery retry-errors
docker compose exec -T rescanarr python /app/cli.py recovery init
```

`retry-errors` requeues search/API errors in the latest snapshot and retains all posting history. It does not requeue terminal download failures. `init` reads the current Radarr library and refuses to replace an unfinished pass. Once initialized, the new pass has its own ID and posting budget. Omit `--pass-id` to use the latest recovery pass.

NFOs use the captured original basename. The first pass uses `outcomes/successful` and `outcomes/failed`. Later passes get a separate `outcomes/pass-<id>` directory. A matching import can move a note from the failed folder to successful. The failed folder follows the Scanner’s historical layout and also contains some records that had no suitable posting or need review. Read the NFO status or the [diagnostic report](diagnostics.md) to tell those apart.
