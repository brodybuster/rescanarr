"""Render and serve the read-only Rescanarr progress dashboard."""

import tempfile
from dataclasses import dataclass
from datetime import datetime
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from urllib.parse import quote, urlsplit

import reporting


LABELS = {
    "submitting": "Waiting for grab receipt",
    "submission_unknown": "Submission needs review",
    "grab_confirmed": "Awaiting import",
    "import_unconfirmed": "Import unconfirmed",
    "imported": "Import confirmed",
    "imported_elsewhere": "Imported into a different movie",
    "failed": "Download failed",
    "search_error": "Search needs review",
}
REVIEW = ("submission_unknown", "import_unconfirmed", "search_error", "imported_elsewhere", "failed")
TRACKING = ("submitting", "grab_confirmed")
MAX_REPORT_AGE = 150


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


def link(url, label):
    return f'<a href="{escape(url, quote=True)}" target="_blank" rel="noopener noreferrer">{escape(label)} <span aria-hidden="true">↗</span></a>'


def movie_link(row, radarr_url, title=None):
    title = row["title"] if title is None else title
    if slug := row["title_slug"]:
        return link(f"{radarr_url}/movie/{quote(str(slug), safe='')}", title)
    return escape(title)


def outcome_list(rows, radarr_url, fallback):
    items = []
    for row in rows:
        state = row["state"]
        tone = "positive" if state == "imported" else "failure-text" if state in REVIEW else "warning-text"
        items.append(f"""<li>
          <div><strong>{movie_link(row, radarr_url)}</strong><p>{escape(row["detail"])}</p></div>
          <div class="outcome-status"><span class="outcome-tag {tone}">{LABELS[state]}</span>
          <time>{timestamp(row["changed_at"])}</time></div>
        </li>""")
    if not items:
        return f'<p class="empty">{escape(fallback)}</p>'
    return '<ul class="outcome-list">' + "".join(items) + "</ul>"


def search_list(rows, radarr_url):
    items = []
    for row in rows:
        title = f'{row["title"]} ({row["year"]})' if row["year"] else row["title"]
        items.append(f"""<li>
          <div><strong>{movie_link(row, radarr_url, title)}</strong><p>{escape(row["result"])}</p></div>
          <time>{timestamp(row["searched_at"])}</time>
        </li>""")
    if not items:
        return '<p class="empty">No searches recorded yet.</p>'
    return '<ul class="outcome-list">' + "".join(items) + "</ul>"


def queue_job(job):
    caption = escape(job.status[:50])
    progress = ""
    try:
        percent = max(0, min(100, int(float(job.percent))))
    except (TypeError, ValueError, OverflowError):
        percent = None
    if job.status.casefold() == "downloading" and percent is not None:
        eta = f" · {escape(job.eta[:30])}" if job.eta else ""
        progress = (f'<div class="job-progress"><progress max="100" value="{percent}" '
                    f'aria-label="Job progress">{percent}%</progress><span>{percent}%{eta}</span></div>')
    if not progress:
        progress = f'<span class="queued">{caption}</span>'
    return (f'<li><strong class="job-title">{escape(job.title)}</strong>'
            f'<span class="job-category">{escape(job.category[:50])}</span>'
            f'{progress}</li>')


def queue_panel(queue, last_good, sab_url):
    header = (f'<div class="section-heading"><h2>SABnzbd queue</h2>'
              f'{link(sab_url, "Open SABnzbd")}</div>')
    if queue is None:
        return header + '<p class="empty">Waiting for the first queue check.</p>'
    checked = timestamp(queue.checked_at)
    if queue.total is None:
        last_seen = f'Last successful check {timestamp(last_good)}' if last_good is not None else "No successful check yet"
        return (header + '<p class="empty"><strong>Queue unavailable</strong><br>'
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
        jobs = '<p class="empty">No jobs shown.</p>' if queue.total else '<p class="empty">Download queue is empty.</p>'
    sample = f"Showing {len(queue.jobs)} of {queue.total} jobs. " if len(queue.jobs) < queue.total else ""
    return f'{header}{summary}{jobs}<div class="queue-note">{sample}All categories · Checked {checked}</div>'


def post_processing_panel(snapshot):
    heading = '<h3>Post-processing</h3>'
    if not isinstance(snapshot, PostProcessingSnapshot):
        return heading + '<p class="empty">Waiting for the first check.</p>'
    checked = timestamp(snapshot.checked_at)
    if snapshot.total is None:
        return heading + f'<p class="empty">Post-processing queue unavailable.</p><div class="queue-note">Checked {checked}</div>'
    total = snapshot.total
    count = f'{total:,} job{"s" if total != 1 else ""}'
    header = f'<div class="section-heading">{heading}<span class="section-count">{count}</span></div>'
    if snapshot.jobs:
        jobs = '<ul class="job-list">' + ''.join(queue_job(job) for job in snapshot.jobs) + '</ul>'
    else:
        message = 'Job details unavailable.' if total else 'Post-processing queue is empty.'
        jobs = f'<p class="empty">{message}</p>'
    sample = f'Showing {len(snapshot.jobs)} of {total} jobs · ' if len(snapshot.jobs) and len(snapshot.jobs) < total else ''
    return f'{header}{jobs}<div class="queue-note">{sample}Checked {checked}</div>'


def pass_panel(latest, counts, preview):
    if preview and not latest:
        return '<h2>Preview</h2><p class="empty">No searches or grabs are submitted.</p>'
    if not latest:
        return '<h2>Current pass</h2><p class="empty">Waiting for the first library snapshot.</p>'
    skipped = counts.get("skipped", 0)
    eligible = sum(counts.values()) - skipped
    pending = counts.get("pending", 0) + counts.get("deferred", 0)
    visited = eligible - pending
    progress = round(100 * visited / eligible) if eligible else 0
    meter = (f'<div class="pass-meter"><progress aria-label="Eligible movies processed" '
             f'max="{eligible}" value="{visited}">{progress}%</progress><strong>{progress}%</strong></div>'
             if eligible else "")
    tracking = sum(counts.get(state, 0) for state in TRACKING)
    review = sum(counts.get(state, 0) for state in REVIEW)
    return f"""<h2>Current pass</h2>
      <div class="pass-value"><strong>{visited:,}</strong><span>of {eligible:,} eligible movies processed</span></div>
      {meter}
      <div class="pass-note">{pending:,} pending · {skipped:,} excluded or skipped</div>
      <dl class="pass-counts">
        <div><dt>No suitable upgrade</dt><dd>{counts.get("no_upgrade", 0):,}</dd></div>
        <div><dt>Confirmed imports</dt><dd class="positive">{counts.get("imported", 0):,}</dd></div>
        <div><dt>Tracking grab or import</dt><dd>{tracking:,}</dd></div>
        <div><dt>Needs Review</dt><dd class="warning-text">{review:,}</dd></div>
      </dl>"""


def recovery_panel(entry):
    if not entry:
        return '<h2>Recovery pass</h2><p class="empty">Initialize or migrate a recovery snapshot.</p>'
    status = {"complete": "Complete · monitoring late imports", "reconciling": "Waiting for downloads or imports",
              "in_progress": "Search work remains"}[entry["status"]]
    return f"""<h2>Recovery pass · {status}</h2>
        <div class="pass-value"><strong>{entry["processed"]:,}</strong><span>of {entry["total"]:,} movies processed</span></div>
        <dl class="pass-counts">
          <div><dt>Remaining</dt><dd>{entry["remaining"]:,}</dd></div>
          <div><dt>Verified imports</dt><dd class="positive">{entry["successful"]:,}</dd></div>
          <div><dt>Outstanding downloads</dt><dd>{entry["outstanding"]:,}</dd></div>
        </dl>"""


def history_controls(passes, mode):
    if not passes:
        return ""
    passes.sort(key=lambda entry: entry["mode"] != mode)
    options = "".join(f'<option value="{entry["mode"]}:{entry["pass_id"]}">'
                      f'{entry["mode"].title()} pass {entry["pass_id"]} · '
                      f'{entry["status"].replace("_", " ")}</option>' for entry in passes)
    return f"""<section class="surface outcomes">
    <h2>Pass reports</h2>
    <label for="history-pass">Pass</label> <select id="history-pass">{options}</select>
    <p><a id="history-download" href="api/v1/diagnostics?download=1">Download diagnostics</a>
    · <a id="history-summary" href="api/v1/passes">JSON summary</a></p>
    <div id="history-outcomes" aria-live="polite"></div>
    </section>"""


STYLE = Path(__file__).with_name("progress.css").read_text(encoding="utf-8")
WAITING_PAGE = b"<!doctype html><title>Rescanarr progress</title><p>Waiting for the first worker update.</p>"


class Dashboard:
    def __init__(self):
        self.page = None
        self.last_good_queue = None
        self.queue_url = None
        self.config = None

    def publish(self, config, queue, status, latest=None, counts=None, attention=(), imports=(), next_movie=None,
                post_processing=None, library_size=None, searches=()):
        self.config = config
        counts = counts or {}
        if not isinstance(queue, QueueSnapshot):
            queue = None
        if self.queue_url != config.sabnzbd_url:
            self.queue_url = config.sabnzbd_url
            self.last_good_queue = None
        if queue and queue.total is not None:
            self.last_good_queue = queue.checked_at
        radarr = config.radarr_web_url or config.radarr_url
        sab = config.sabnzbd_web_url or config.sabnzbd_url
        next_title = movie_link(next_movie, radarr) if next_movie else "None"
        movie_label = "Current movie" if status == "Searching Radarr" else "Next movie"
        preview = config.execution == "preview"
        mode = f"{config.mode.title()} · {config.execution}"
        pass_class = "surface pass pass-summary" if preview or latest is None else "surface pass"
        pass_time = f'Upgrade pass {latest["id"]} · Started {timestamp(latest["started_at"])}' if latest else mode
        with reporting.open_report(config.state_dir, config.radarr_url) as db:
            pass_rows = reporting.summaries(db)
        recovery = next((row for row in pass_rows if row["mode"] == "recovery"), None)
        if config.mode == "recovery":
            pass_time = f'Recovery pass {recovery["pass_id"]}' if recovery else "Recovery snapshot required"
        current_panel = (recovery_panel(recovery) if config.mode == "recovery"
                         else pass_panel(latest, counts, preview))
        library = f'<p>Radarr library · <strong>{library_size:,}</strong> movies</p>' if library_size is not None else ""
        if queue:
            check_time = f'<time data-checked="{queue.checked_at}">{timestamp(queue.checked_at)}</time>'
        else:
            check_time = "Not checked"
        html = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="refresh" content="60">
<title>Rescanarr progress</title>
<style>{STYLE}</style>
</head>
<body>
<main id="rescanarr-progress">
<header class="topbar"><div class="brand"><span class="brand-icon" aria-hidden="true">↻</span>Rescanarr</div><span class="sample">{mode}</span></header>
<div class="content">
  <div class="page-heading">
    <div><h1>Library progress</h1><p>{pass_time}</p>{library}</div>
    <nav aria-label="Radarr shortcuts">
      {link(radarr + "/activity/queue", "Radarr queue")}
      {link(radarr + "/activity/history", "Radarr history")}
    </nav>
  </div>
  <section class="worker" aria-label="Worker status">
    <span class="worker-icon" aria-hidden="true">◷</span>
    <div class="worker-message"><strong>{escape(status)}</strong><p>{movie_label} {next_title}</p></div>
    <div class="worker-time"><span>Last checked</span><strong>{check_time}</strong><span id="rescanarr-stale" hidden>Update overdue</span></div>
  </section>
  <div class="overview">
    <section class="{pass_class}">{current_panel}</section>
    <section class="surface queue">
      {queue_panel(queue, self.last_good_queue, sab)}
      <section class="post-processing">{post_processing_panel(post_processing)}</section>
    </section>
  </div>
  {history_controls(pass_rows, config.mode)}
  <section class="surface outcomes"><h2>Needs Review</h2>{outcome_list((row for row in attention if row["state"] in REVIEW), radarr, "No failures or unresolved movies.")}</section>
  <section class="surface outcomes"><h2>Rescanarr last 10 searches</h2>{search_list(searches, radarr)}</section>
  <section class="surface outcomes"><h2>Rescanarr downloads</h2>{outcome_list((row for row in attention if row["state"] in TRACKING), radarr, "No grabs awaiting confirmation or import.")}</section>
  <section class="surface outcomes imports"><h2>Rescanarr recent imports</h2>{outcome_list(imports, radarr, "No confirmed imports yet.")}</section>
</div>
</main>
<script>
const lastCheck = document.querySelector("time[data-checked]");
if (lastCheck && Date.now() / 1000 - Number(lastCheck.dataset.checked) > {MAX_REPORT_AGE}) {{
  document.getElementById("rescanarr-stale").hidden = false;
}}
const selector = document.getElementById("history-pass");
if (selector) {{
  const labels = {{
    download_failure: "Download failures", posting_failure: "NZB or indexer fetch failures",
    no_eligible_release: "No eligible release",
    no_search_results: "No search results", candidate_found: "Candidates found in search-only execution",
    search_error: "Search errors", unresolved: "Unconfirmed submissions or imports",
    incorrect_movie_import: "Incorrect import destination", excluded: "Excluded or removed",
    exhausted_candidates: "Eligible postings exhausted", other_review: "Other recorded outcomes",
    outstanding: "Outstanding downloads", verified_import: "Verified imports",
    native_retry: "Radarr native retry"
  }};
  let loadNumber = 0;
  async function showPass() {{
    const requestNumber = ++loadNumber;
    const [mode, pass] = selector.value.split(":");
    const filters = new URLSearchParams({{mode, pass_id: pass}});
    document.getElementById("history-download").href = "api/v1/diagnostics?download=1&" + filters;
    document.getElementById("history-summary").href = "api/v1/passes?" + filters;
    const target = document.getElementById("history-outcomes");
    target.textContent = "Loading pass outcomes";
    try {{
      const response = await fetch("api/v1/diagnostics?" + filters);
      if (!response.ok) throw Error(response.status);
      const report = await response.json();
      if (requestNumber !== loadNumber) return;
      target.replaceChildren();
      const movies = report.passes[0]?.movies || [];
      for (const [category, label] of Object.entries(labels)) {{
        const group = movies.filter(movie => movie.category === category);
        if (!group.length) continue;
        const section = document.createElement("details");
        const heading = document.createElement("summary");
        heading.textContent = label + " (" + group.length + ")";
        section.append(heading);
        const list = document.createElement("ul");
        section.append(list);
        for (const movie of group) {{
          const item = document.createElement("li");
          const link = document.createElement("a");
          link.href = "api/v1/movies/" + movie.movie_id + "/attempts?" + filters;
          link.textContent = movie.title + " · " + movie.attempts.length + " attempt(s)";
          item.append(link);
          if (movie.attempts.length) {{
            const history = document.createElement("ul");
            for (const attempt of movie.attempts) {{
              const row = document.createElement("li");
              row.textContent = [attempt.title, attempt.state.replaceAll("_", " "), attempt.download_id]
                .filter(Boolean).join(" · ");
              history.append(row);
            }}
            item.append(history);
          }}
          list.append(item);
        }}
        target.append(section);
      }}
      if (!target.children.length) target.textContent = "No recorded outcomes yet.";
    }} catch (_) {{
      if (requestNumber === loadNumber) target.textContent = "Could not load the pass report.";
    }}
  }}
  selector.addEventListener("change", showPass);
  showPass();
}}
</script>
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

    def serve(self, port, logger, host="0.0.0.0", config=None):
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

            def send_report(self, url, send_body):
                active = dashboard.config or config
                if active is None:
                    self.send_error(404)
                    return
                secrets = (active.api_key, active.sabnzbd_api_key)
                if active.sabnzbd_api_key_file and not active.sabnzbd_api_key:
                    try:
                        secrets += (active.sabnzbd_api_key_file.read_text(encoding="utf-8").strip(),)
                    except (OSError, UnicodeError):
                        pass
                try:
                    payload, attachment = reporting.request_report(
                        url.path, url.query, active.state_dir, active.radarr_url, secrets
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
