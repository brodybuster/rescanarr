# Diagnostic reports

Rescanarr records sanitized candidate evidence from the original Interactive Search. Reports distinguish observed Radarr approval and rejection text, release fields, history events and IDs from Rescanarr’s outcome classifications and comparisons. A classifier such as `articles_unavailable` describes the observed messages. It does not determine the indexer or Usenet provider’s underlying cause.

## Retrieve a report

The CLI needs the same appdata mount and Radarr URL as the worker. Export one mode, one pass, a specific outcome, or all passes.

```sh
docker compose exec -T rescanarr python /app/cli.py diagnostics --mode recovery --pass-id 1 > recovery-pass-1.json
docker compose exec -T rescanarr python /app/cli.py diagnostics --mode upgrade --outcome no_search_results > empty-upgrade-searches.json
```

The dashboard’s **Pass reports** selector includes historical passes and groups each pass’s **Needs Review** items using the movie-level `needs_review` flag. Each outcome group explains what its count includes. Each movie with recorded outcomes links to its searches and attempt history. The dashboard refreshes queue status, pass progress, and outcomes in the background every minute. Pass reports fetch a compact list of movie outcomes and attempt summaries for the selected pass. The browser fetches candidate records when you open movie details or export diagnostics. The browser tab remembers the selected pass, expanded groups, activity view, and scroll position across automatic and manual refreshes. Select a movie title in Activity or Pass reports to open the movie in Radarr. Select **Details** to open that movie’s JSON diagnostics for the selected pass. Movie and diagnostic links open in a new tab. Movies marked as removed in Pass reports retain their Details links. The record includes attempt counts and download IDs. Later Radarr imports appear in Imports. When the migration’s saved timestamp reflects a later import, it is omitted from Searches.

The three links in **Pass reports** use the selected pass:

- **Full history** downloads every movie in the pass and its captured evidence.
- **Failed history** downloads only unsuccessful or unresolved outcomes, including their captured evidence.
- **Summary** opens a JSON view of the status and counts.

The read-only HTTP API is available on the dashboard server. Methods are `GET` and `HEAD`. Filters are `mode=upgrade|recovery`, numeric `pass_id`, and `outcome`. Outcome filtering matches a movie outcome category, a saved state or outcome, or one of its search or attempt outcomes. `download=1` adds an attachment header. Pass IDs are scoped to operating mode. Combine both filters to select one exact pass.

| Endpoint | Result |
| --- | --- |
| `/api/v1/dashboard/outcomes` | Compact outcome groups and attempt summaries for one pass. Requires both `mode` and `pass_id`. Omits release candidates and raw evidence. |
| `/api/v1/passes` | Pass summaries, without nested movie records. Use mode and pass ID to narrow the list. |
| `/api/v1/unsuccessful` | Pass summaries with nested unsuccessful or unresolved movie outcomes. Successful imports, excluded movies, in-progress work and search-only candidates are omitted. |
| `/api/v1/movies/{movie_id}/attempts` | The Radarr movie’s captured searches, candidate metadata, attempts and native retry events in matching passes. Returns 404 if the movie has no matching records. |
| `/api/v1/diagnostics` | Full diagnostic export of matching passes. |

```sh
curl --fail --silent --show-error 'http://localhost:9898/api/v1/passes?mode=recovery'
curl --fail --silent --show-error 'http://localhost:9898/api/v1/unsuccessful?mode=recovery&pass_id=1&download=1' -o recovery-review.json
movie_id=123 # Replace with the Radarr movie ID you want to inspect.
curl --fail --silent --show-error "http://localhost:9898/api/v1/movies/${movie_id}/attempts?mode=recovery&pass_id=1"
```

The [version 1 JSON Schema](diagnostic-report-v1.schema.json) describes the envelope and the core pass, movie, search and attempt fields. Timestamps with `_at` are Unix seconds except the historical ISO strings `snapshotted_at` and `checked_at`. A pass summary may include recovery’s saved `next_at`, `reconciliation_at` and `completed_at` values. “Processed” counts movies that are no longer awaiting a search, including submitted work that has yet to import. “Outstanding” tracks active downloads separately. “Needs Review” counts upgrade errors or unresolved attempts, and recovery outcomes that need attention. The recovery count includes unsuccessful searches and excludes work still pending or downloading. Pass summaries include a `removed` count. A removed movie has `category=removed` and a Unix `removed_at` timestamp in the report and a timestamp in the movie CSV. Recorded states, outcomes, and posting evidence stay available. Removed movies count as processed and are excluded from remaining, outstanding, and Needs Review counts. The downloads panel can still show tracked submissions for those movies. Upgrade dashboard progress uses eligible movies and shows exclusions separately.

For individual search records, compare `installed` with candidate `quality`, `languages`, `edition` and `custom_format_score`. `radarr_rejections` preserves the sanitized reasons returned by Radarr. `reasons` holds Rescanarr rule codes and can contain multiple reasons for one release. `eligible_before_attempt_history`, `previously_attempted`, `verified_original`, `rank`, `ranking_policy` and `selected` show how the decision was made. `remaining_eligible_candidates` reflects the search when it was run. It can change with later Radarr data. For example, a search with candidate rows can still report `no_eligible_candidates` or `exhausted_eligible_candidates`; neither is a download failure.

The attempt `state`, `detail`, `download_id`, `imported_movie_id` and movie `import_verification` describe the relationship between request, receipt and import. The attempt’s `evidence` array identifies the source, observation time and sanitized details for captured Radarr or SABnzbd events. An empty array means the worker has no separately captured observations for that record. The movie record includes the saved `original_filename`, recovery `outcome`, and installed custom format score. Attempt timestamps are available as Unix seconds in JSON and formatted as UTC in the recovery attempt CSV. An attempt state of `post_processing_failed` identifies a failure that reached post-processing. Native retry events are stored separately. The movie’s `resolution` describes whether its current state is terminal, unresolved or potentially retryable under the existing policy. External analysis cannot change that policy or requeue work.

## Analyze offline

- Export an unsuccessful pass to ChatGPT or Codex to group no-result and no-eligible cases by candidate rejection reason. Keep zero-result searches separate from quality, language, edition, score and Radarr policy rejections. Use `diagnostics_availability` and `unavailable` to identify missing evidence. A “No eligible candidate returned” outcome by itself does not explain which comparison rejected it.
- For download analysis, group attempt classifications by indexer and posting history. Review only attempts with a saved receipt when comparing actual download failures. Follow the individual history for missing NZBs, unavailable articles, unpack failures, unconfirmed imports and wrong destinations.
- Review `native_retry_history` before considering an action on a recovery movie. A successful independent later Radarr import can resolve a movie while its earlier failed attempt remains in the report.

Reports include library titles and filenames. Keep diagnostic exports within your intended audience. The worker excludes raw release URLs, credentials and NZB content, and the HTTP handlers do not serve the appdata filesystem or proxy browser requests.
