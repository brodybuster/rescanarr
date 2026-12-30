# Changelog

## 1.0.0 (release pending)

- Add finite recovery alongside continuous upgrade scanning, with a shared download ledger and cross-mode import reconciliation.
- Add environment-only mode and execution settings. New installations start in upgrade preview.
- Import the standalone Scanner’s SQLite history into fresh unified appdata and reconstruct original-filename NFOs.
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
