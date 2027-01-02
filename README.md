# Rescanarr

Rescanarr checks a Radarr library for upgrades or compatible replacement releases. It uses SABnzbd queue status to pace downloads, saves progress and submission records in SQLite, and displays results in a read-only dashboard.

## Operating modes

| Mode | Behavior |
| --- | --- |
| `upgrade` | Repeatedly checks monitored, released movies. Applies the ignore tag, the age of the installed file when known, and Radarr’s last-search cooldown. Searches never-searched movies first, then oldest search, file date, and title. Every hour the worker refreshes the library and appends newly eligible titles. Deferred movies retain their order. Selects the first approved, downloadable Usenet response mapped to the intended movie and submits it through Radarr’s normal approval path. |
| `recovery` | Works through an explicitly initialized snapshot of all movies with existing files, including unmonitored titles. Exact quality ID and normalized edition must match. Radarr handles language eligibility. Takes eligible higher scores first, then the verified original posting, then other eligible ties. The only rejection eligible for override is the single existing-file equal-or-higher-score rejection for a tie or verified original. Scoped recovery behavior and completion are described in the [recovery guide](docs/recovery.md). |

## Execution levels

| Level | Behavior |
| --- | --- |
| `preview` | Inspects the library, full SABnzbd queue, and saved work. Leaves persistent progress untouched and performs no Interactive Search or submission. |
| `search-only` | Performs Interactive Search and persists diagnostic results. It can update Radarr’s `lastSearchTime`. The worker preserves active recovery search and posting budgets. Upgrade also recognizes recent successful lookups that its own search-only execution recorded in the same pass. |
| `active` | Searches and submits using the selected operating mode. The full SABnzbd download queue must be empty and globally unpaused before a search and again immediately before submission. API errors and malformed queue responses hold active searches. A job submitted by another application after the final check can still overlap. |

During active and search-only execution, the worker reconciles previously submitted attempts in both modes. A lost POST reply remains associated with its saved posting and movie. The worker can confirm it from later Radarr history. A SABnzbd finish or Radarr grab receipt leaves import verification open. Success requires a matching Radarr import into the intended movie. An incorrect destination and an unconfirmed submission or import are reported separately.

## Configure and run

1. Download [`docker-compose.yml`](docker-compose.yml) and [`.env.example`](.env.example) into the same directory. Copy `.env.example` to `.env`.
2. Set `MEDIA_NETWORK` to an existing Docker network that can reach Radarr and SABnzbd. Set `RADARR_API_KEY` and the full `SABNZBD_API_KEY`. Keep `.env` out of Git.
3. Run the commands below to validate Compose and start Rescanarr in upgrade preview. Check the dashboard before enabling searches or downloads.

```sh
docker compose config --quiet
docker compose up -d
```

Every setting can be supplied in `.env` or as a literal value in the Compose file. Exported shell variables override values used for Compose interpolation from `.env`. Compose checks the Radarr key and network, and Rescanarr checks the SABnzbd credential at startup. The standard deployment uses both API keys from the environment.

| Setting | Default and purpose |
| --- | --- |
| `RESCANARR_MODE` | `upgrade`. Also accepts `recovery`. |
| `RESCANARR_EXECUTION` | `preview`. Also accepts `search-only` and `active`. |
| `RADARR_URL` | Compose defaults to `http://radarr:7878`. Use an API address reachable from the container. |
| `SABNZBD_URL` | Compose defaults to `http://sabnzbd:8080`. Use an API address reachable from the container. |
| `RADARR_API_KEY`, `SABNZBD_API_KEY` | Supply a Radarr key and a full SABnzbd key. |
| `SABNZBD_API_KEY_FILE` | Optional alternative to `SABNZBD_API_KEY`. Set it to a mounted container path, or a file relative to `/config`. The environment key takes precedence when set. |
| `RADARR_WEB_URL`, `SABNZBD_WEB_URL` | Optional browser URLs for dashboard shortcuts. Empty values use the corresponding API URL. |
| `RESCANARR_IGNORE_TAG_NAME` | `ignore`. Upgrade only. |
| `RESCANARR_MINIMUM_AGE_DAYS` | `14`. Upgrade only. Zero disables the age check. |
| `RESCANARR_SEARCH_COOLDOWN_DAYS` | `30`. Upgrade only. Zero disables the per-movie calendar cooldown. The worker still paces searches. |
| `RESCANARR_ALLOW_RADARR_RETRIES` | `false`. Set to `true` to retain Radarr’s native interactive retry in recovery. |
| `RESCANARR_REQUEST_TIMEOUT` | `60` seconds for Radarr requests. |
| `RESCANARR_WEB_PORT` | `9898` inside the container. Zero disables the dashboard listener. |
| `RESCANARR_PORT_BINDING` | `9898:9898` on the host. When you choose a different nonzero listener port, set the binding’s target port to match. |
| `RESCANARR_IMAGE` | `ghcr.io/brodybuster/rescanarr:1.0.15`. To use a local build, run `docker build -t rescanarr:1.0.15-local .` and set that tag here. |
| `RESCANARR_APPDATA` | `./appdata` on the host, mounted at `/config`. |
| `MEDIA_NETWORK` | Required. The existing Docker network shared with your API services. |
| `PUID`, `PGID`, `TZ` | Container user ID, group ID, and time zone. Defaults are `1000`, `1000`, and `UTC`. |

To switch mode or execution level, change only `RESCANARR_MODE` or `RESCANARR_EXECUTION` and run `docker compose up -d` again. Both modes use the same appdata, network, ports, and credentials. Before you enable recovery searches, use the [recovery pass commands](docs/recovery.md#commands) to initialize a snapshot.

## Dashboard

Use the dashboard at `http://<docker-host>:9898/` or bind the published port to loopback when running a local reverse proxy. The progress card shows the current mode's pass, its status, and the number and percentage of movies processed. Select a progress count to open that part of **Pass Reports**. Choose a pass to view its reports. Under **Library Progress**, the dashboard shows the operating mode and execution level, the current snapshot start date, and the current Radarr movie and file counts with the library check time. In recovery, **Movies Added Since Snapshot** counts current Radarr movies with files outside the fixed snapshot. The **Activity** card shows up to five rows initially for Searches, Downloads, or Imports, with a **Show More** option. Recent searches and verified imports follow the active operating mode. Recovery can show saved checks from its older records. The downloads panel includes tracked attempts from either mode and labels each by pass. Movies confirmed removed from Radarr appear separately in Pass reports. See [library removals](docs/recovery.md#library-removals) for timing and accounting. The dashboard shows the full download queue and post-processing totals across all SABnzbd categories and up to three jobs from each queue. Download progress sits beneath the filename. Both panels label non-movie categories. The post-processing view uses the SABnzbd history response. SABnzbd’s download pause applies during post-processing when configured on that server. Dashboard and [diagnostic API](docs/diagnostics.md) share the same LAN or reverse-proxy boundary. Place proxy authentication in front of the dashboard and API when access should be restricted.

For an active recovery pass, **Estimated Completion** uses the median time from a grab request to verified Radarr import confirmation for up to the 30 most recent timed imports in that pass. It shows **Calculating…** until 10 distinct movies have usable timings. The forecast applies that pace to remaining movies and outstanding downloads. Pauses, retries, search time, and queue load can shift the finish time.

## Development checks

Use Python 3.11 and the dependencies in [requirements.txt](requirements.txt). The suite uses temporary appdata, mocked Radarr and SABnzbd, and ephemeral loopback HTTP listeners.

```sh
python3 -m unittest discover -s tests -v
python3 -m compileall -q *.py tests
sh -n entrypoint.sh
git diff --check
```

With a local Docker Engine, `python3 tests/docker_smoke.py` builds a uniquely tagged image and runs preview, search-only, active recovery, import reconciliation and restart against HTTP fixtures on an internal Docker network. It uses a temporary volume and cleans up its named resources. This check requires Docker Engine and build access to the base image and dependencies.

| Contract | Implementation | Offline coverage | Reference |
| --- | --- | --- | --- |
| Full SABnzbd gate and upgrade eligibility, refresh and pacing | `app.py`, `scan_state.py` | Queue parser, polling, FIFO, cooldown, post-search recheck, progress | [Operating modes](#operating-modes) |
| Finite recovery, candidate ranking, posting budgets, native retry and mode switching | `recovery_worker.py`, `release_policy.py`, `downloads.py` | Recovery search-only transition, Needs Review tag transitions, ranking, Radarr language rejections and multiple reasons, retry cap, native replacement, ambiguous/wrong import, explicit second pass | [Recovery](docs/recovery.md) |
| Persistent recovery reports | `migration.py`, `recovery_worker.py`, `reporting.py` | Field parity for saved filenames and attempts, late import reconciliation, and restart without report files | [Recovery](docs/recovery.md#commands) |
| Library removal reconciliation | `app.py`, `scan_state.py`, `reporting.py` | Pending, failed, imported, and tracked downloads across modes, plus incomplete library responses and read-only preview | [Library removals](docs/recovery.md#library-removals) |
| Diagnostic JSON, dashboard and API isolation | `reporting.py`, `progress_report.py` | Filters, redaction, pagination-free pass retrieval, read-only HTTP, mode-aware activity, verified import history, cross-mode downloads, pass links, mode and snapshot header, recovery completion estimate, queue rendering, new-tab Radarr movie and diagnostic links, compact report parity and candidate-heavy response size | [Diagnostics](docs/diagnostics.md) |
| Configuration and container | `app.load_config`, `scheduler.py`, `Dockerfile` | Startup validation, Compose interpolation, and shared scheduler regression. Container smoke requires a Docker host. | [Configure and run](#configure-and-run) |

Live Radarr and SABnzbd behavior depends on installed versions, indexer results, and operator configuration.
