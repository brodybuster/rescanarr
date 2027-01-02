# Recovery operation

A recovery pass uses the installed-file library snapshot created by `recovery init`. The dashboard labels the pass total with its snapshot date. New movies remain outside that pass, so the original total can differ from the current Radarr library. The header reports the current number of Radarr movies and how many have files, as of the most recent successful library check. The current recovery card counts movies that have files at that check and whose Radarr IDs are outside its snapshot. That count can include movies that were in Radarr without a file when the snapshot was created. The same pass resumes after a restart and after switching from upgrade back to recovery. The console and dashboard show when search work is exhausted, some downloads remain outstanding, or the pass is complete. Late import checks continue through subsequent passes and while running either operating mode with active or search-only execution.

## Needs Review in Radarr

Active recovery adds the `needs-review` tag in Radarr when a movie enters **Needs Review**. Use that tag to filter movies in Radarr. The first check records any existing review items without tagging them. A restart keeps that baseline, and failed tag updates retry while the movie still needs review. Clear the tag in Radarr when you are done. A movie that leaves and later re-enters Needs Review can be tagged again.

## Library removals

Once an hour during active or search-only execution, the worker checks the current snapshots for both modes against Radarr’s library. A movie counts as removed when it is absent from a valid library response and its movie endpoint returns HTTP 404. Movies still listed without a media file remain in the snapshot. A failed library check or an inconclusive movie response leaves the saved results unchanged and is retried on a later worker tick. Preview displays saved removals.

A confirmed removal counts as processed in the original snapshot and appears under **Pass reports → Other outcomes → Removed from Radarr**. The movie leaves the search list and Needs Review. Rescanarr keeps the original outcome, filename, searches, and attempted downloads. Previously submitted downloads remain in reconciliation and can appear in the downloads panel. Completed import counts retain imports verified before removal.

## Eligibility and ranking

The release must target the same movie, use Usenet, be downloadable normally, match the exact installed quality ID, and match the normalized edition. Radarr handles language eligibility. Diagnostics retain the advertised and installed languages for review. Other Radarr rejections, including a blocklist and a profile score minimum, exclude a release. The existing-file score rejection can be overridden only on a tie or for the verified original posting. Ranking checks higher scores first, then the original if the history verifies it, then other equal scores. The original is resolved from the latest successful import and matching grab. Rescanarr compares posting identities and metadata to recognize supported indexer ID or proxy host changes. Ties consider the latest matching grab and Radarr release weight.

Before active submission, Radarr independently parses the release title. A different mapped movie disqualifies the candidate. Rescanarr refreshes the installed file and its quality, custom format score, languages and edition. It also checks the movie-specific Radarr queue and active searches, and rechecks the global SABnzbd download queue. Use one enabled Usenet download client configured as the SABnzbd instance Rescanarr queries, with Completed Download Handling on.

## Retry, pacing and reconciliation

An active recovery movie can submit at most three distinct postings in its pass. Missing NZBs, confirmed indexer-fetch failures without a grab receipt, and unavailable Usenet articles or repair blocks can permit fallback. Unpack or post-processing failure, unexplained failure, and ambiguous receipts are flagged for review. The worker waits for a clearer history record when the Radarr queue first reports a generic failure. Most recovery attempts retain a check interval of at least a minute. Search-only recovery uses 15-minute slots. Startup respects the saved next search time, so missed slots never run in a burst.

Keep Radarr’s native interactive retry enabled by setting `RESCANARR_ALLOW_RADARR_RETRIES=true`. After an availability failure, the worker gives Radarr at least 15 minutes as well as the time needed for a visible native search or replacement download. It resumes fallback only when the recorded evidence permits it. The retry policy is saved with each new attempt.

Imports must correlate to the submitted download and the intended movie. Later Radarr imports, including manual downloads, can resolve certain recovery outcomes when the imported file ID still matches the installed file. These updates leave earlier failed attempts in history. A known or ambiguous ongoing job blocks another Rescanarr submission for that movie in both modes. An explicit future recovery pass may revisit resolved historical postings. Current cross-mode work still takes precedence. If an earlier attempt remains ambiguous when the worker reaches that movie, the later pass records it for review and can finish without resubmitting it. The original attempt remains eligible for reconciliation.

## Commands

Use the same Compose project and appdata mount as the worker. For maintenance writes, use `exec` against an idle or preview worker, or use `run --rm --no-deps` during maintenance with the worker stopped. The command reports a busy lock if a worker tick is in progress.

```sh
docker compose exec -T rescanarr python /app/cli.py recovery status
docker compose exec -T rescanarr python /app/cli.py recovery report --pass-id 1 > recovery-movies.csv
docker compose exec -T rescanarr python /app/cli.py recovery attempt-report --pass-id 1 > recovery-attempts.csv
docker compose exec -T rescanarr python /app/cli.py recovery retry-errors
docker compose exec -T rescanarr python /app/cli.py recovery init
```

`retry-errors` requeues search/API errors in the latest snapshot and retains all posting history. It does not requeue terminal download failures. `init` reads the current Radarr library and refuses to replace an unfinished pass. Once initialized, the new pass has its own ID and posting budget. Omit `--pass-id` to use the latest recovery pass.

The movie and attempt CSVs show saved recovery results and posting history. The [diagnostic report](diagnostics.md) also includes captured original filenames, download IDs, failure evidence, and late import history.
