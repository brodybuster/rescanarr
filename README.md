# Rescanarr

Rescanarr runs one Radarr library worker, one SQLite database and one read-only dashboard. Both operating modes use the same Radarr and SABnzbd clients and record download intent before submission.

## Operating modes

| Mode | Behavior |
| --- | --- |
| `upgrade` | Repeatedly checks monitored, released movies. Applies the ignore tag, the age of the installed file when known, and Radarr’s last-search cooldown. Searches never-searched movies first, then oldest search, file date, and title. Every hour the worker refreshes the library and appends newly eligible titles. Deferred movies retain their order. Selects the first approved, downloadable Usenet response mapped to the intended movie and submits it through Radarr’s normal approval path. |
| `recovery` | Works through an explicitly initialized or imported snapshot of all movies with existing files, including unmonitored titles. Exact quality ID, language set and normalized edition must match. Takes eligible higher scores first, then the verified original posting, then other eligible ties. The only rejection eligible for override is the single existing-file equal-or-higher-score rejection for a tie or verified original. Scoped recovery behavior and completion are described in the [recovery guide](docs/recovery.md). |

## Execution levels

| Level | Behavior |
| --- | --- |
| `preview` | Inspects the library, full SABnzbd queue, and saved work. Leaves persistent progress untouched and performs no Interactive Search or submission. |
| `search-only` | Performs Interactive Search and persists diagnostic results. It can update Radarr’s `lastSearchTime`. The worker preserves active recovery search and posting budgets. Upgrade also recognizes recent successful lookups that its own search-only execution recorded in the same pass. |
| `active` | Searches and submits using the selected operating mode. The full SABnzbd download queue must be empty and globally unpaused before a search and again immediately before submission. API errors and malformed queue responses hold active searches. A job submitted by another application after the final check can still overlap. |

During active and search-only execution, the worker reconciles previously submitted attempts in both modes. A lost POST reply remains associated with its saved posting and movie. The worker can confirm it from later Radarr history. A SABnzbd finish or Radarr grab receipt leaves import verification open. Success requires a matching Radarr import into the intended movie. An incorrect destination and an unconfirmed submission or import are reported separately.

## Configure and run

Copy [`.env.example`](.env.example) to `.env` and supply keys for your Radarr and SABnzbd instances. Use a full SABnzbd API key. Keep `.env` out of Git. Set the unified image tag explicitly. For a local build, run `docker build -t rescanarr:1.0.0-local .`. Select an existing Docker network for the service. The [Compose example](docker-compose.yml) defaults to `upgrade` and `preview` and uses a fresh `./appdata` bind mount.

| Setting | Default and purpose |
| --- | --- |
| `RESCANARR_MODE` | `upgrade`. Also accepts `recovery`. |
| `RESCANARR_EXECUTION` | `preview`. Also accepts `search-only` and `active`. |
| `RADARR_URL`, `RADARR_API_KEY` | Required. Radarr base URL and API key. |
| `SABNZBD_URL`, `SABNZBD_API_KEY` | Required. SABnzbd base URL and full API key. Set `SABNZBD_API_KEY_FILE` to use a mounted key file instead of the key variable. |
| `RADARR_WEB_URL`, `SABNZBD_WEB_URL` | Optional browser URLs for dashboard shortcuts. Default to the API base URLs. |
| `RESCANARR_IGNORE_TAG_NAME` | `ignore`. Upgrade only. |
| `RESCANARR_MINIMUM_AGE_DAYS` | `0` in the worker and `14` in the Compose example. Upgrade only. Zero disables the age check. |
| `RESCANARR_SEARCH_COOLDOWN_DAYS` | `30`. Upgrade only. Zero disables the per-movie calendar cooldown. The shared worker still paces searches. |
| `RESCANARR_ALLOW_RADARR_RETRIES` | `false`. Set to `true` to retain Radarr’s native interactive retry in recovery. |
| `RESCANARR_REQUEST_TIMEOUT` | `60` seconds for Radarr requests. |
| `RESCANARR_WEB_PORT` | `9898` inside the container. Zero disables the HTTP server. |
| `RESCANARR_PORT_BINDING` | Compose host-to-container port mapping. Defaults to `9898:9898`. |
| `RESCANARR_IMAGE`, `RESCANARR_APPDATA`, `MEDIA_NETWORK` | Compose image tag, host appdata directory, and external network. Default appdata is `./appdata` and network is `media_apps_default`. |
| `PUID`, `PGID`, `TZ` | Container user, group and timezone. |

Only environment settings configure the worker. Unsupported `RESCANARR_*` names fail startup. In Compose, use `docker compose config --quiet` to validate configuration without displaying resolved credentials. Recreate the container to apply environment changes while retaining the same appdata mount. Start with a fresh mount when upgrading from the standalone tools. For the cutover and rollback procedures, see the [migration guide](docs/migration.md).

Use the dashboard at `http://<docker-host>:9898/` or bind the published port to loopback when running a local reverse proxy. The appliance shows the full download queue and post-processing totals across all SABnzbd categories and up to three jobs from each queue. The post-processing view uses the SABnzbd history response. SABnzbd’s download pause applies during post-processing when configured on that server. Dashboard and [diagnostic API](docs/diagnostics.md) share the same LAN or reverse-proxy boundary. Place proxy authentication in front of the dashboard and API when access should be restricted.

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
| Full SABnzbd gate and existing upgrade eligibility, refresh and pacing | `app.py`, `scan_state.py` | Queue parser, polling, FIFO, cooldown, post-search recheck, progress | [Operating modes](#operating-modes) |
| Finite recovery, candidate ranking, posting budgets, native retry and mode switching | `recovery_worker.py`, `release_policy.py`, `downloads.py` | Recovery search-only transition, ranking and multiple reasons, retry cap, native replacement, ambiguous/wrong import, explicit second pass | [Recovery](docs/recovery.md) |
| Migration and outcome NFOs | `migration.py`, `outcome_notes.py` | Schema validation, row parity, transactional rollback, repeatability and NFO reconstruction | [Migration](docs/migration.md) |
| Diagnostic JSON, dashboard and API isolation | `reporting.py`, `progress_report.py` | Filters, redaction, pagination-free pass retrieval, read-only HTTP, saved historical pass, queue rendering | [Diagnostics](docs/diagnostics.md) |
| Configuration and container | `app.load_config`, `scheduler.py`, `Dockerfile` | Startup validation and shared scheduler regression. Container smoke requires a Docker host. | [Configure and run](#configure-and-run) |

Live Radarr and SABnzbd behavior depends on installed versions, indexer results, and operator configuration.
