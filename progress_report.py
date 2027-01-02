"""Render and serve the read-only Rescanarr Progress dashboard."""

import re
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime
from html import escape
from math import ceil
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from statistics import median
from threading import Thread
from urllib.parse import quote, urlsplit

import reporting


TRACKING_LABELS = {
    "submitting": "Waiting for Grab Receipt",
    "awaiting_confirmation": "Waiting for Grab Receipt",
    "fetch_failed_pending": "Checking Grab Receipt",
    "queued": "Queued for Download",
    "failure_pending": "Checking Download Result",
    "awaiting_import": "Awaiting Import",
    "submission_unknown": "Submission Unconfirmed",
    "import_unconfirmed": "Import Unconfirmed",
    "needs_review": "Needs Review",
}


@dataclass(frozen=True)
class QueueJob:
    title: str
    category: str
    status: str
    percent: object
    eta: str


@dataclass(frozen=True)
class QueueSnapshot:
    checked_at: int
    reason: str | None
    total: int | None = None
    paused: bool = False
    eta: str = ""
    jobs: tuple[QueueJob, ...] = ()


@dataclass(frozen=True)
class PostProcessingSnapshot:
    checked_at: int
    total: int | None
    jobs: tuple[QueueJob, ...] = ()


def timestamp(value):
    return datetime.fromtimestamp(value).astimezone().strftime("%b %d, %I:%M %p %Z")


def title_case(label):
    words = re.split(r"([\s-]+)", label)
    small_words = {"a", "an", "and", "at", "for", "from", "in", "of", "on", "or", "the", "to", "with"}
    acronyms = {"api": "API", "http": "HTTP", "nzb": "NZB", "sabnzbd": "SABnzbd"}
    for index in range(0, len(words), 2):
        word = words[index]
        lower = word.lower()
        if index and lower in small_words:
            words[index] = lower
        else:
            words[index] = acronyms.get(lower, word[:1].upper() + word[1:])
    return "".join(words)


def link(url, label):
    return f'<a href="{escape(url, quote=True)}" target="_blank" rel="noopener noreferrer">{escape(label)} <span aria-hidden="true">↗</span></a>'


def radarr_movie_url(radarr_url, slug):
    return f"{radarr_url}/movie/{quote(str(slug), safe='')}"


def movie_link(row, radarr_url, title=None):
    title = row["title"] if title is None else title
    if row.get("removed_at") is None:
        if slug := row.get("title_slug"):
            return link(radarr_movie_url(radarr_url, slug), title)
        if movie_id := row.get("movie_id"):
            return link(f"radarr/movie/{movie_id}", title)
    return escape(title)


def activity_panel(key, rows, radarr_url, empty_message):
    items = []
    for index, row in enumerate(rows):
        title = f'{row["title"]} ({row["year"]})' if row.get("year") else row["title"]
        title_link = movie_link(row, radarr_url, title)
        details_link = ""
        if href := row.get("report_url"):
            details_link = (f'<a class="movie-details" href="{escape(href, quote=True)}" target="_blank" '
                            f'rel="noopener noreferrer" '
                            f'aria-label="Details for {escape(title, quote=True)}">Details</a>')
        detail = f'<p>{escape(row["detail"])}</p>' if row.get("detail") else ""
        badge = (f'<span class="outcome-tag {row["tone"]}">{escape(row["label"])}</span>'
                 if row.get("label") else "")
        when = (f'<time>{timestamp(row["recorded_at"])}</time>' if row["recorded_at"] is not None else "")
        visibility = ' data-extra hidden' if index >= 5 else ''
        items.append(f'<li{visibility}><div><strong>{title_link}</strong>{detail}</div>'
                     f'<div class="outcome-status">{badge}{when}{details_link}</div></li>')
    body = ('<ul class="outcome-list">' + "".join(items) + '</ul>' if items else
            f'<p class="empty">{escape(empty_message)}</p>')
    if len(items) > 5:
        body += '<button type="button" class="show-activity" aria-expanded="false">Show More</button>'
    hidden = ' hidden' if key != "searches" else ''
    return f'<div id="activity-{key}" data-live="activity-{key}" data-activity-panel="{key}"{hidden}>{body}</div>'


def activity_panels(db, mode, radarr_url, secrets):
    searches = reporting.sanitize([dict(row) for row in reporting.dashboard_searches(db, mode)], secrets) if db else []
    downloads = reporting.sanitize([dict(row) for row in reporting.dashboard_downloads(db)], secrets) if db else []
    imports = reporting.sanitize([dict(row) for row in reporting.dashboard_imports(db, mode)], secrets) if db else []
    for row in searches:
        result = (row["result"] or "Result unavailable").replace("_", " ")
        row["label"] = title_case(result)
        row["tone"] = ("warning-text" if result.casefold() in ("candidate selected", "suitable release found")
                       else "neutral")
        if row.get("historical"):
            row["detail"] = "Saved Recovery Check"
    for row in downloads:
        removed = row["removed_at"] is not None
        row["detail"] = f'{row["mode"].title()} Pass {row["pass_id"]}'
        if removed:
            row["detail"] += " · Removed from Radarr"
        row["label"] = ("Download Result Unresolved" if removed and row["state"] == "needs_review"
                        else TRACKING_LABELS[row["state"]])
        row["tone"] = "warning-text"
    for row in imports:
        row.update(label="Later Radarr Import" if row.get("later_import") else "Import Confirmed", tone="positive")
    for row in (*searches, *downloads, *imports):
        if pass_id := row.get("pass_id"):
            row["report_url"] = (f'api/v1/movies/{row["movie_id"]}/attempts'
                                 f'?mode={row.get("mode", mode)}&pass_id={pass_id}')
    tabs = "".join(
        f'<button type="button" data-activity-tab="{key}" aria-controls="activity-{key}" '
        f'aria-pressed="{str(key == "searches").lower()}">{key.title()}</button>'
        for key in ("searches", "downloads", "imports")
    )
    panels = "".join((
        activity_panel("searches", searches, radarr_url, f"No {mode} searches recorded yet."),
        activity_panel("downloads", downloads, radarr_url, "No tracked downloads in upgrade or recovery."),
        activity_panel("imports", imports, radarr_url, f"No verified {mode} imports recorded yet."),
    ))
    return (f'<section class="surface activity" id="activity"><div class="section-heading"><h2>Activity</h2>'
            f'<div class="activity-tabs" role="group" aria-label="Activity View">{tabs}</div></div>{panels}</section>')


def report_secrets(config):
    secrets = (config.api_key, config.sabnzbd_api_key)
    if config.sabnzbd_api_key_file and not config.sabnzbd_api_key:
        try:
            secrets += (config.sabnzbd_api_key_file.read_text(encoding="utf-8").strip(),)
        except (OSError, UnicodeError):
            pass
    return secrets


def queue_job(job):
    caption = escape(title_case(job.status[:50]))
    progress = ""
    try:
        percent = max(0, min(100, int(float(job.percent))))
    except (TypeError, ValueError, OverflowError):
        percent = None
    if job.status.casefold() == "downloading" and percent is not None:
        eta = f" · {escape(job.eta[:30])}" if job.eta else ""
        progress = (f'<div class="job-progress"><progress max="100" value="{percent}" '
                    f'aria-label="Job Progress">{percent}%</progress><span>{percent}%{eta}</span></div>')
    if not progress:
        progress = f'<span class="queued">{caption}</span>'
    category = job.category.strip()
    label = (f'<span class="job-category">{escape(category[:50])}</span>'
             if category and category.casefold() != "movies" else "")
    return (f'<li><strong class="job-title">{escape(job.title)}</strong>'
            f'<div class="job-meta">{progress}{label}</div></li>')


def queue_panel(queue, last_good, sab_url):
    header = (f'<div class="section-heading"><h2>SABnzbd Queue</h2>'
              f'{link(sab_url, "Open SABnzbd")}</div>')
    if queue is None:
        return header + '<p class="empty">Waiting for the first queue check.</p>'
    if queue.total is None:
        last_seen = f'Last Successful Check {timestamp(last_good)}' if last_good is not None else "No successful check yet"
        return (header + '<p class="empty"><strong>Queue Unavailable</strong><br>'
                f'{escape(queue.reason or "")}</p><div class="queue-note">{last_seen}</div>')
    state = "Paused" if queue.paused else "Active" if queue.total else "Idle"
    eta = (f'<span class="queue-eta">ETA {escape(queue.eta[:40])}</span>'
           if queue.total and not queue.paused and queue.eta not in ("", "0:00:00") else "")
    count = f"{queue.total:,} job{'s' if queue.total != 1 else ''}"
    summary = (f'<div class="queue-summary"><strong>{count}</strong>'
               f'<span class="{"pause" if queue.paused else ""}"><span class="dot" aria-hidden="true"></span>{state}</span>{eta}</div>')
    if queue.jobs:
        jobs = '<ul class="job-list">' + "".join(queue_job(job) for job in queue.jobs) + '</ul>'
    else:
        jobs = '<p class="empty">Job details unavailable.</p>' if queue.total else ''
    sample = (f'<div class="queue-note">Showing {len(queue.jobs)} of {queue.total} jobs across all categories</div>'
              if len(queue.jobs) < queue.total else '')
    return f'{header}{summary}{jobs}{sample}'


def post_processing_panel(snapshot):
    heading = '<h3>Post-Processing</h3>'
    if not isinstance(snapshot, PostProcessingSnapshot):
        return heading + '<p class="empty">Waiting for the first check.</p>'
    if snapshot.total is None:
        return heading + '<p class="empty">Post-processing queue unavailable.</p>'
    total = snapshot.total
    count = f'{total:,} job{"s" if total != 1 else ""}'
    header = f'<div class="section-heading">{heading}<span class="section-count">{count}</span></div>'
    if snapshot.jobs:
        jobs = '<ul class="job-list">' + ''.join(queue_job(job) for job in snapshot.jobs) + '</ul>'
    else:
        jobs = '<p class="empty">Job details unavailable.</p>' if total else ''
    sample = (f'<div class="queue-note">Showing {len(snapshot.jobs)} of {total} jobs</div>'
              if 0 < len(snapshot.jobs) < total else "")
    return f'{header}{jobs}{sample}'


def snapshot_start(entry):
    mode = entry["mode"]
    started = (datetime.fromisoformat(entry["snapshotted_at"]) if mode == "recovery"
               else datetime.fromtimestamp(entry["started_at"]))
    local = started.astimezone()
    return (f'{mode.title()} Snapshot Started on '
            f'<time datetime="{local.isoformat()}">{local:%b %d, %Y}</time>')


def recovery_eta(work, durations):
    minimum_samples = 10
    if len(durations) < minimum_samples:
        estimate = f"Calculating… ({len(durations)} of {minimum_samples} Timed Imports)"
    else:
        minutes = ceil(work * median(durations) / 60)
        finish = datetime.fromtimestamp((int(time.time() // 60) + minutes) * 60).astimezone()
        estimate = (f'<time datetime="{finish.isoformat()}">'
                    f'{finish:%b %d, %Y at %I:%M %p %Z}</time>')
    return (f'<p class="pass-eta" title="Based on recent verified imports at the current pace. '
            f'Pauses, retries, and queue load can change the finish time.">'
            f'Estimated Completion <strong>{estimate}</strong></p>')


def pass_card(entry, outside_snapshot=None, *, historical=False, eta=""):
    mode = entry["mode"]
    pass_key = f'{mode}:{entry["pass_id"]}'
    excluded = entry["states"].get("skipped", 0) if mode == "upgrade" else 0
    processed = entry["processed"] - excluded
    total = entry["total"] - excluded
    percent = 100 * processed / total if total else 0
    status = entry["status"]
    status_label = {"in_progress": "In Progress", "reconciling": "Reconciling", "complete": "Complete"}[status]
    notes = [snapshot_start(entry)] if historical else []
    if mode == "upgrade":
        notes.append(f"{excluded:,} excluded or skipped")
        if no_upgrade := entry["states"].get("no_upgrade", 0):
            notes.append(f"{no_upgrade:,} with no suitable upgrade")
    elif status == "complete":
        notes.append("Monitoring Late Imports")
    elif status == "reconciling":
        notes.append("Waiting for Downloads or Imports")
    note = '<p class="pass-note">' + "".join(f"<span>{item}</span>" for item in notes) + "</p>" if notes else ""
    metrics = [
        ("Remaining", entry["remaining"], "", ""),
        ("Verified Imports", entry["successful"], "positive", "verified_import"),
        ("Outstanding Downloads", entry["outstanding"], "", "outstanding"),
        ("Needs Review", entry["needs_review"], "warning-text", "needs-review"),
    ]
    counts = []
    for label, count, tone, report in metrics:
        value = f"{count:,}"
        if report and count:
            value = (f'<a href="#pass-reports" data-report="{report}" data-pass="{pass_key}" '
                     f'aria-label="{label}, {value}">{value}</a>')
        counts.append(f'<div><dt>{label}</dt><dd class="{tone}">{value}</dd></div>')
    scope = "eligible movies" if mode == "upgrade" else "movies"
    snapshot_note = ""
    if outside_snapshot is not None:
        noun = "Movie" if outside_snapshot == 1 else "Movies"
        snapshot_note = (f'<p class="pass-snapshot" title="Counts current Radarr movies with files outside this snapshot">'
                         f'{outside_snapshot:,} {noun} Added Since Snapshot</p>')
    return f"""<section class="surface pass">
      <div class="pass-heading">
        <h2>{mode.title()} Pass {entry["pass_id"]}</h2>
        <span class="pass-status {status}">{status_label}</span>
      </div>
      <div class="pass-progress">
        <div class="pass-value"><strong>{processed:,}</strong><span>of {total:,} {scope} processed</span></div>
        <strong class="pass-percentage">{percent:.1f}%</strong>
        <progress aria-label="{scope.capitalize()} processed" max="{max(total, 1)}" value="{processed}"></progress>
        {snapshot_note}
        {eta}
      </div>
      <dl class="pass-counts">{"".join(counts)}</dl>
      {note}
    </section>"""


def empty_pass(mode, preview):
    if mode == "recovery":
        title, detail = "Recovery Pass", "Initialize a recovery snapshot to see progress."
    elif preview:
        title, detail = "Preview", "No searches or grabs are submitted."
    else:
        title, detail = "Current Pass", "Waiting for the first library snapshot."
    return f'<section class="surface pass pass-summary"><h2>{title}</h2><p class="empty">{detail}</p></section>'


def history_controls(passes, mode, current):
    if not passes:
        return ""
    passes = sorted(passes, key=lambda entry: entry["mode"] != mode)
    selected = passes[0]
    filters = f'mode={selected["mode"]}&amp;pass_id={selected["pass_id"]}'
    options = []
    cards = []
    for entry in passes:
        key = f'{entry["mode"]}:{entry["pass_id"]}'
        options.append(f'<option value="{key}">{entry["mode"].title()} Pass {entry["pass_id"]}</option>')
        if entry is not current:
            cards.append(f'<template id="history-pass-{key}">{pass_card(entry, historical=True)}</template>')
    return f"""<section class="surface pass-history" id="pass-reports">
    <div class="section-heading"><h2>Pass Reports</h2>
      <div class="history-picker"><label for="history-pass">Pass</label>
        <select id="history-pass">{"".join(options)}</select></div>
    </div>
    <div class="history-links">
      <a id="history-download" href="api/v1/diagnostics?download=1&amp;{filters}" target="_blank" rel="noopener noreferrer">Full History</a>
      <a id="history-unsuccessful" title="Includes unsuccessful and unresolved outcomes" href="api/v1/unsuccessful?download=1&amp;{filters}" target="_blank" rel="noopener noreferrer">Failed History</a>
      <a id="history-summary" href="api/v1/passes?{filters}" target="_blank" rel="noopener noreferrer">Summary</a>
    </div>
    <div id="history-card" hidden></div>
    <div id="history-outcomes" aria-live="polite"></div>
    <div id="history-templates" hidden>{"".join(cards)}</div>
    </section>"""


STYLE = Path(__file__).with_name("progress.css").read_text(encoding="utf-8")
SCRIPT = Path(__file__).with_name("progress.js").read_text(encoding="utf-8")
WAITING_PAGE = b"<!doctype html><title>Rescanarr Progress</title><p>Waiting for the first worker update.</p>"


def library_header(library):
    if not library or library["library_size"] is None:
        return ""
    installed = library["file_count"]
    with_files = f" · <strong>{installed:,}</strong> with files" if installed is not None else ""
    checked = library["library_checked_at"]
    checked_note = (f'<p class="library-checked">Checked <time datetime="{datetime.fromtimestamp(checked).astimezone().isoformat()}">{timestamp(checked)}</time></p>'
                    if checked is not None else "")
    return f'<p>Radarr Library · <strong>{library["library_size"]:,}</strong> movies{with_files}</p>{checked_note}'


class Dashboard:
    def __init__(self):
        self.page = None
        self.last_good_queue = None
        self.queue_url = None
        self.config = None

    def publish(self, config, queue, status, next_movie=None, post_processing=None, library=None):
        self.config = config
        if not isinstance(queue, QueueSnapshot):
            queue = None
        if self.queue_url != config.sabnzbd_url:
            self.queue_url = config.sabnzbd_url
            self.last_good_queue = None
        if queue and queue.total is not None:
            self.last_good_queue = queue.checked_at
        radarr = config.radarr_web_url or config.radarr_url
        sab = config.sabnzbd_web_url or config.sabnzbd_url
        next_title = movie_link(dict(next_movie), radarr) if next_movie else "None"
        movie_label = "Current Movie" if status == "Searching Radarr" else "Next Movie"
        preview = config.execution == "preview"
        mode = f"{config.mode.title()} · {title_case(config.execution)}"
        eta = ""
        with reporting.open_report(config.state_dir, config.radarr_url) as db:
            pass_rows = reporting.summaries(db)
            activity = activity_panels(db, config.mode, radarr, report_secrets(config))
            current = next((entry for entry in pass_rows if entry["mode"] == config.mode), None)
            if (current and config.mode == "recovery" and config.execution == "active"
                    and current["status"] != "complete"):
                work = current["remaining"] + current["outstanding"]
                if work:
                    eta = recovery_eta(work, reporting.recovery_import_durations(db, current["pass_id"]))
        outside_snapshot = (library["outside_snapshot"] if library and current and config.mode == "recovery"
                            and library["recovery_pass_id"] == current["pass_id"] else None)
        current_panel = pass_card(current, outside_snapshot, eta=eta) if current else empty_pass(config.mode, preview)
        snapshot_status = f'<p class="snapshot-start">{snapshot_start(current)}</p>' if current else ""
        library_status = library_header(library)
        if queue:
            check_time = f'<time data-checked="{queue.checked_at}">{timestamp(queue.checked_at)}</time>'
        else:
            check_time = "Not Checked"
        html = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Rescanarr Progress</title>
<style>{STYLE}</style>
</head>
<body>
<main id="rescanarr-progress">
<header class="topbar"><div class="brand"><span class="brand-icon" aria-hidden="true">↻</span>Rescanarr</div></header>
<div class="content">
  <div class="page-heading" data-live="page-heading">
    <div><h1>Library Progress</h1><p class="operating-mode">{mode}</p>{snapshot_status}{library_status}</div>
    <nav aria-label="Radarr Shortcuts">
      {link(radarr + "/activity/queue", "Radarr Queue")}
      {link(radarr + "/activity/history", "Radarr History")}
    </nav>
  </div>
  <div class="overview">
    <div class="dashboard-slot" data-live="progress">{current_panel}</div>
    <section class="surface queue" data-live="live-work">
      <div class="worker" aria-label="Worker Status">
        <div class="worker-message"><strong>{escape(title_case(status))}</strong><p>{movie_label} {next_title}</p></div>
        <div class="worker-time"><span>Last Checked</span><strong>{check_time}</strong><span id="rescanarr-stale" hidden>Update Overdue</span></div>
      </div>
      {queue_panel(queue, self.last_good_queue, sab)}
      <section class="post-processing">{post_processing_panel(post_processing)}</section>
    </section>
  </div>
  <div class="dashboard-slot" id="history-region">{history_controls(pass_rows, config.mode, current)}</div>
  {activity}
</div>
</main>
<script>{SCRIPT}</script>
</body>
</html>
"""
        self.page = html.encode("utf-8")
        if not preview:
            target = config.report_dir / "progress.html"
            with tempfile.NamedTemporaryFile(dir=target.parent, prefix=".progress-", suffix=".tmp",
                                             delete=False) as stream:
                temporary = Path(stream.name)
                try:
                    stream.write(self.page)
                    stream.close()
                    temporary.replace(target)
                finally:
                    temporary.unlink(missing_ok=True)

    def serve(self, port, logger, host="0.0.0.0", config=None, movie_slug_lookup=None):
        dashboard = self

        class ReportHandler(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_page()

            def do_HEAD(self):
                self.send_page(send_body=False)

            def send_page(self, send_body=True):
                url = urlsplit(self.path)
                if url.path.startswith("/api/"):
                    self.send_report(url, send_body)
                    return
                if match := re.fullmatch(r"/radarr/movie/([1-9][0-9]{0,9})", url.path):
                    self.redirect_movie(int(match[1]))
                    return
                if url.path not in ("/", "/progress.html"):
                    self.send_error(404)
                    return
                payload = dashboard.page or WAITING_PAGE
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                if send_body:
                    self.wfile.write(payload)

            def redirect_movie(self, movie_id):
                active = dashboard.config or config
                if active is None or movie_slug_lookup is None:
                    self.send_error(404)
                    return
                try:
                    slug = movie_slug_lookup(active, movie_id)
                except ConnectionError:
                    self.send_error(502, "Radarr movie lookup unavailable")
                    return
                if not slug:
                    self.send_error(404, "Radarr movie unavailable")
                    return
                self.send_response(302)
                self.send_header("Location", radarr_movie_url(active.radarr_web_url or active.radarr_url, slug))
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", "0")
                self.end_headers()

            def send_report(self, url, send_body):
                active = dashboard.config or config
                if active is None:
                    self.send_error(404)
                    return
                try:
                    payload, attachment = reporting.request_report(
                        url.path, url.query, active.state_dir, active.radarr_url, report_secrets(active)
                    )
                except LookupError:
                    self.send_error(404)
                    return
                except (ValueError, OverflowError):
                    self.send_error(400, "Invalid report request")
                    return
                except reporting.sqlite3.Error:
                    self.send_error(503, "Report unavailable")
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                if attachment:
                    self.send_header("Content-Disposition", 'attachment; filename="rescanarr-diagnostics-v1.json"')
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                if send_body:
                    self.wfile.write(payload)

            def log_message(self, _format, *_args):
                pass

        server = ThreadingHTTPServer((host, port), ReportHandler)
        Thread(target=server.serve_forever, daemon=True, name="rescanarr-dashboard").start()
        logger.info("Progress dashboard listening on TCP port %d", server.server_port)
        return server


DASHBOARD = Dashboard()
