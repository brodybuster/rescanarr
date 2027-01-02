# Changelog

## 1.0.15 (2027-01-02)

- Use Radarr’s language eligibility decisions for recovery releases.

## 1.0.14 (2027-01-02)

- Open Details and pass-level diagnostic links in a new tab.

## 1.0.13 (2027-01-02)

- Open movie titles in Radarr from Pass Reports and Activity, with a separate Details link for each movie’s JSON diagnostics.

## 1.0.12 (2026-12-31)

- Add the Radarr `needs-review` tag when a movie newly enters Needs Review during active recovery.

## 1.0.11 (2026-12-31)

- Show an estimated recovery completion time after 10 timed, verified imports in the current pass.

## 1.0.10 (2026-12-31)

- Show mode, execution level, and snapshot start under Library Progress before the current Radarr counts.
- Shorten the recovery snapshot comparison and use Title Case for dashboard headings, controls, and status labels.

## 1.0.9 (2026-12-31)

- Show the SABnzbd check time once in the status banner.

## 1.0.8 (2026-12-31)

- Show the removal count in Pass reports and omit it from the progress card.
- Style Activity search results as status badges, aligned with download and import statuses.
- Give SABnzbd filenames a full row, show download progress underneath, and omit the redundant movie category label.

## 1.0.7 (2026-12-31)

- Align Activity dates and status badges on narrow portrait screens. Open diagnostics from movie titles in Activity and Pass reports, and keep download IDs and attempt counts in the diagnostic record.
- Match the heights of the progress and SABnzbd cards on desktop. Show the live Radarr movie and file-bearing movie counts, the last successful check, and the number of installed movies outside the dated recovery snapshot.
- Explain what each Pass reports outcome count includes and remove the title filter.

## 1.0.6 (2026-12-30)

- Refresh Pass reports using compact outcomes and attempt summaries. Full candidate evidence remains available in diagnostics.
- Add Full history, Failed history, and Summary links for the selected pass.

## 1.0.5 (2026-12-30)

- Align Activity timestamps and Details links beneath each entry on narrow portrait screens.

## 1.0.4 (2026-12-30)

- Give pass progress and the SABnzbd queue equal width on desktop. Place the last-checked time beneath the worker status and keep the cards stacked on smaller screens.

## 1.0.3 (2026-12-30)

- Put live SABnzbd work alongside pass progress on wider screens. Link progress counts to pass reports and add a movie-title filter.
- Show Searches, Downloads, and Imports in a compact Activity card with links to diagnostics. Show later Radarr imports under Imports without presenting them as new searches.

## 1.0.2 (2026-12-30)

- Exclude movies confirmed removed from Radarr from current upgrade and recovery work and Needs Review. Keep the original pass totals, saved outcomes, and download tracking.

## 1.0.1 (2026-12-30)

- Refresh dashboard data in the background and keep the selected pass, open report groups, and scroll position when the page refreshes.
- Show searches and verified imports for the current mode, include saved recovery history, and track outstanding downloads across modes. Group Needs Review outcomes in Pass reports.

- Stop writing recovery NFOs and remove the NFO rebuild command. Recovery results stay in SQLite and are available through diagnostic reports. Existing files stay in place.

- Show upgrade and recovery progress in the same responsive card, including the pass status, completion bar, and Needs Review count. Use the same layout for historical pass summaries.

- Make every operator setting configurable in a single Compose example, with defaults documented in `.env.example`. Mode and execution changes reuse the same volumes and network.
- Align the worker's default minimum upgrade age with Compose at 14 days and set the Compose time zone default to UTC.

## 1.0.0 (2026-12-30)

- Add finite recovery alongside continuous upgrade scanning, with a shared download ledger and cross-mode import reconciliation.
- Add environment-only mode and execution settings. New installations start in upgrade preview.
- Add recovery progress, historical passes, attempt history, diagnostic JSON and read-only API endpoints to the dashboard.
- Check recent Radarr grab receipts before submitting, including receipts that appear before the queue. Keep older ambiguous attempts in review without holding a later recovery pass open.
- Rebuild outcome notes from committed progress and remove stale notes when a movie is explicitly requeued.

## 0.3.7 (2026-12-30)

- Show the last 10 movies Rescanarr searched, including lookups that found no suitable upgrade.
- Place each pass total directly below its label so adjacent counts are easier to distinguish.

## 0.3.6 (2026-12-30)

- Stack the pass and SABnzbd queues at full width in normal mode and keep the first-snapshot waiting state compact.

## 0.3.5 (2026-12-30)

- Refresh Radarr’s library about once an hour and append eligible movies to the active pass without resetting its progress.
- Show the total Radarr library size separately from the current pass, including in dry run.

## 0.3.4 (2026-12-30)

- Display a compact dry-run preview above the full-width SABnzbd queue instead of an empty pass card beside it.

## 0.3.3 (2026-12-30)

- Label the dashboard’s import, download, and attention sections as Rescanarr activity.

## 0.3.2 (2026-12-30)

- Give SABnzbd download and post-processing filenames more room on the dashboard and wrap them on narrow screens.

## 0.3.1 (2026-12-30)

- Show queued and active SABnzbd post-processing jobs alongside the download queue.

## 0.3.0 (2026-12-30)

- Replace timed batches with one-movie searches gated by SABnzbd’s full, unpaused download queue.
- Preserve library passes, deferred movie order, and submission evidence in SQLite across restarts.
- Publish a local HTML progress report with pass totals, confirmed imports, and failures or unresolved attempts.
- Add `sabnzbd_url` and `sabnzbd_api_key_file` for legacy YAML configurations. Store SQLite under the persistent `/config` mount. The previous batch settings are ignored.
- Keep dry run available for observing the queue and movie selection without searching or writing scan progress.
- Serve the progress dashboard over HTTP with SABnzbd queue status, Radarr activity and movie links, and a read-only dry-run preview.
- Read API keys from `.env` and configure the browser-facing URLs and port in Compose. Legacy YAML remains available for existing installations.
