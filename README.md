# Rescanarr

Rescanarr works through a Radarr library one movie at a time to look for upgrades. It waits for SABnzbd to be idle and shows progress in a local HTML report.

## How it works

About once a minute, Rescanarr reads SABnzbd’s full download queue. The queue must be empty across all categories and downloads must be unpaused. A paused queue, an unavailable API, or a response missing the total count holds the scan. SABnzbd’s global queue pause also reflects post-processing when **Pause downloading during post-processing** is enabled. [SABnzbd queue API](https://sabnzbd.org/wiki/configuration/5.2/api#full-queue-output) · [Post-processing settings](https://sabnzbd.org/wiki/configuration/5.2/switches#post-processing)

Rescanarr snapshots the library into a pass and records why movies were skipped. Eligible movies that have never been searched come first, followed by the oldest Radarr search timestamps, with file date and title as tie-breakers. Each search uses Radarr’s Interactive Search, takes the first approved downloadable Usenet release mapped to that movie, and rechecks the movie and its Radarr queue. A final SABnzbd check precedes the grab. A job arriving after that check can still overlap the grab.

If the queue fills while a suitable release is being prepared, Rescanarr defers the movie. Deferred movies resume in the order they were deferred, ahead of untouched movies. The worker searches the movie again to refresh the results. Its earlier lookup can advance Radarr’s search timestamp, so Rescanarr uses the saved deferral to continue that movie. Searches are paced at least one minute apart, including searches that find no upgrade.

A pass is finished when its movies have outcomes or are flagged for review. Rescanarr refreshes the Radarr library about once an hour during an active pass, even while SABnzbd is busy. Eligible movies absent from the pass are added behind the existing pending movies. Deferred movies keep their priority and existing results stay in the pass. Rescanarr also checks for eligible work about once an hour between passes. The last pass remains visible while no movies are eligible.

### Eligibility

A movie must be monitored, released, and free of the configured ignore tag. When available, the movie file’s `dateAdded` must be at least `minimum_age_days` old, and Radarr’s `lastSearchTime` must be at least `search_cooldown_days` old when the movie is first considered. Missing dates preserve the existing eligibility rules. A value of zero disables the corresponding age or search cooldown.

Interactive Search uses Radarr’s interactive-enabled indexers. Enable interactive search for the indexers Rescanarr should use. Radarr must have exactly one enabled Usenet client, using the SABnzbd instance that Rescanarr checks, and **Completed Download Handling** enabled. Radarr handles normal downloads and its own failure retries independently.

### Grab and import outcomes

Rescanarr saves each submission before sending it to Radarr. It looks for a newer matching grab event and tracks that download ID. Import success requires a Radarr import event for the intended movie. A failed download or an import into another movie is reported separately.

While a grab is awaiting a receipt, Rescanarr holds new searches for up to 15 minutes. A submission that remains ambiguous goes to review. Other movies can continue when SABnzbd allows, and the unresolved movie is held across future passes while Rescanarr continues looking for a receipt. A confirmed grab with no import or failure evidence after 24 hours is also flagged for review. A late matching import can still resolve the report. Rescanarr does not automatically repeat an ambiguous grab.

## Configuration with Compose

Copy [`.env.example`](.env.example) to `.env` beside the [Compose file](docker-compose.yml) and fill in the two API keys. Keep the real `.env` out of Git. Use the full SABnzbd API key. Edit the other settings directly in Compose. Recreate the container to apply changes to Compose or `.env`. Use `docker compose config --quiet` to validate the service without printing the resolved credentials.

| Environment variable | Use |
|---|---|
| `RADARR_URL`, `RADARR_API_KEY` | Radarr API base URL and key |
| `SABNZBD_URL`, `SABNZBD_API_KEY` | SABnzbd API base URL and full API key |
| `RADARR_WEB_URL`, `SABNZBD_WEB_URL` | Optional browser-facing URLs for dashboard links. Default to the API base URLs |
| `RESCANARR_IGNORE_TAG_NAME` | Radarr ignore tag. Defaults to `ignore` |
| `RESCANARR_MINIMUM_AGE_DAYS` | Minimum movie-file age. Defaults to 14 days in the Compose example and 0 for the standalone worker |
| `RESCANARR_SEARCH_COOLDOWN_DAYS` | Per-movie Radarr search cooldown. Defaults to 30 days |
| `RESCANARR_DRY_RUN` | Preview selection without a Radarr search, grab, or progress write. The Compose example defaults to `true` |
| `RESCANARR_REQUEST_TIMEOUT` | Radarr API timeout. Defaults to 60 seconds |
| `APPDATA_DIR` | Host root for the `rescanarr` bind mount. Defaults to `/mnt/disk.appdata` |
| `MEDIA_NETWORK` | Existing network Radarr and SABnzbd share. Defaults to `media_apps_default` |
| `PUID`, `PGID`, `TZ` | Container user, group, and time zone |

The default API URLs are `http://radarr:7878` and `http://sabnzbd:8080` on the shared network. If the browser uses a different host name or URL base, set the corresponding `*_WEB_URL` to the address you use to open the app. Use `ghcr.io/brodybuster/rescanarr:0.3.0` or a newer release for the queue worker and dashboard.

### Migrating from config.yaml

Copy your current age, cooldown, ignore tag, dry-run settings, and API URLs into the Compose service. Put both keys in `.env`, keep the existing `/config` bind mount, and publish the dashboard port. The new Compose service needs no SABnzbd key-file mount. Complete API environment settings select environment-only configuration even if an old YAML file is still mounted.

The worker still accepts the [legacy YAML format](config.yaml) for installations that use it directly. Environment values override individual YAML fields when the API settings are incomplete. A direct deployment can also set `SABNZBD_API_KEY_FILE` to a mounted key file. The old `cron`, `count`, and `max_queue_items` settings are ignored.

### Persistent storage

Rescanarr stores SQLite at `/config/database/rescanarr.sqlite3` inside the container. The Compose mount places it at `${APPDATA_DIR}/rescanarr/database/rescanarr.sqlite3` on the host. The worker also writes `progress.html` beside the database directory and rotates its logs under `logs/`. Keep the entire appdata mount on upgrades and restarts. Stop Rescanarr before copying the database to another location. Use separate config mounts for different Radarr instances.

### Dashboard and testing

Open `http://<docker-host>:9898/` on your LAN. Change the host port by editing the left side of `9898:9898` in Compose. Use `127.0.0.1:9898:9898` when an existing local reverse proxy serves the page. The dashboard shows the total SABnzbd download and post-processing queues across all categories, with up to three jobs from each queue. Post-processing uses SABnzbd’s read-only history API to display active and queued jobs and their reported stage. Scan eligibility still follows the download queue and its global pause, including SABnzbd’s pause during post-processing when enabled. [SABnzbd history API](https://sabnzbd.org/wiki/configuration/5.2/api#history-output)

The dashboard shows the total Radarr library size separately from the pass totals. That count refreshes about once an hour, including in dry run, and includes movies excluded by the file age or search cooldown. The pass and SABnzbd queues stack at full width, giving long filenames room to stay on one line when they fit. **Rescanarr last 10 searches** shows the latest actual lookup for each of the ten most recently searched movies, with its time and result. Dry run can display saved searches. **Rescanarr recent imports** shows only downloads that Rescanarr tracked and matched to the intended movie. Use Radarr History to see imports from all sources. Movie titles link to Radarr when the worker has their Radarr slug. Older entries gain links when the worker sees those movies again. The report also links directly to Radarr Queue, Radarr History, and SABnzbd.

The HTTP listener serves only the progress page. It does not serve files from the config directory or make requests on behalf of the browser. The page reloads every minute. A standalone deployment can set `RESCANARR_WEB_PORT=0` to turn off the HTTP listener and keep the HTML file.

Run one grab-enabled scanner at a time. For a side-by-side test, leave Library Scan active and set `RESCANARR_DRY_RUN: "true"` in Compose. The dashboard shows a dry-run preview above the SABnzbd queues. The preview is held in memory and does not create a database or write a report file. Before switching grab-enabled scanners, stop the current one and let its submitted Radarr work settle.

For rollback, stop the worker, review any unconfirmed submission in the report and Radarr, then restore the previous image and its configuration. Retain the appdata mount and Radarr database so the worker’s records and Radarr search timestamps survive.

## Development checks

Run from the repository root with Python 3.11 and [requirements.txt](requirements.txt) installed.

```sh
python3 -m unittest discover -s tests
python3 -m compileall -q app.py scan_state.py progress_report.py scheduler.py logging_setup.py
sh -n entrypoint.sh
git diff --check
```

| Contract | Implementation | Offline verification |
|---|---|---|
| Full SABnzbd queue gates search and grab | `Sabnzbd.wait_reason`, `process_movie` | Queue responses, post-search deferral, Radarr duplicate guard |
| Whole-library progress, eligibility, and FIFO resumption | `ordered_library`, `ScanState` | Pass snapshot, hourly refresh and library size, restart, cooldown, deferred ordering, and dry run |
| Submission and intended import outcomes | `record_submission`, `reconcile`, `Dashboard.publish` | Lost reply, late receipt, matching and mismatched imports, report output |
| Minute polling and Compose configuration | `load_config`, `scheduler.main` | Environment-only startup settings, legacy YAML, state directory, reload, and legacy scheduler contract |
| Read-only dashboard, recent searches, links, and queue display | `progress_report.py`, `ScanState.record_recent_search`, `Sabnzbd.read_queue`, `Sabnzbd.read_post_processing` | Download and post-processing status, recent-search retention, HTML escaping, secret redaction, and HTTP file isolation |

The test suite uses fixtures and temporary state. Live release selection and import depend on the operators’ Radarr and SABnzbd configuration.
