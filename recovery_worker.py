"""Finite snapshot and recovery-only fallback policy."""
import time
from datetime import datetime, timezone
from pathlib import PurePosixPath

import requests

from downloads import (NATIVE_GRACE, IMPORT_TIMEOUT, classify, import_events, record_import, submit_recovery, unfinished_grab, update)
from library_state import ACTIVE, MAX_GRABS, SUCCESS, UNRESOLVED, api_error, blocked, clean, diagnostic, record_attempt, tried
from release_policy import empty_outcome, evaluate, search_report

INTERVAL = 60
DIAGNOSTIC_INTERVAL = 900
MAX_ERRORS = 3
API_ERRORS = (requests.RequestException, ValueError, KeyError, TypeError)


def utc(timestamp=None):
    return datetime.fromtimestamp(time.time() if timestamp is None else timestamp, timezone.utc).isoformat()


def latest_pass(db):
    return db.execute("SELECT * FROM recovery_passes ORDER BY id DESC LIMIT 1").fetchone()


def initialize(db, movies, secrets=()):
    previous = latest_pass(db)
    if previous and previous["completed_at"] is None:
        raise ValueError("The existing recovery pass still has search work")
    rows = [(m["id"], clean(m["title"], secrets), m["year"]) for m in movies if m["hasFile"] is True]
    with db:
        pass_id = db.execute("""
            INSERT INTO recovery_passes (snapshotted_at,excluded_no_file) VALUES (?,?)
        """, (utc(), len(movies) - len(rows))).lastrowid
        db.executemany("INSERT INTO recovery_movies (pass_id,id,title,year) VALUES (?,?,?,?)",
                       ((pass_id, *row) for row in rows))
    return pass_id


def recovery_status(db, pass_id):
    rows = db.execute("""
        SELECT m.state,m.outcome,r.movie_id IS NOT NULL AS removed,count(*) AS count
        FROM recovery_movies m LEFT JOIN library_removals r
          ON r.mode='recovery' AND r.pass_id=m.pass_id AND r.movie_id=m.id
        WHERE m.pass_id=? GROUP BY m.state,m.outcome,removed
    """, (pass_id,)).fetchall()
    counts = {}
    for state, _, _, count in rows:
        counts[state] = counts.get(state, 0) + count
    outstanding = db.execute("""
        SELECT count(*) FROM download_attempts a WHERE a.mode='recovery' AND a.pass_id=? AND a.state IN
          ('submitting','awaiting_confirmation','fetch_failed_pending','queued','failure_pending','awaiting_import')
        AND NOT EXISTS (SELECT 1 FROM library_removals r
            WHERE r.mode=a.mode AND r.pass_id=a.pass_id AND r.movie_id=a.movie_id)
    """, (pass_id,)).fetchone()[0]
    remaining = sum(count for state, outcome, removed, count in rows if not removed
                    and (state in ("pending", "searching", "waiting_radarr") or outcome == "Eligible candidate"))
    total = sum(counts.values())
    return dict(total=total, processed=total - remaining, remaining=remaining,
                outstanding=outstanding, states=counts,
                removed=sum(count for _, _, removed, count in rows if removed),
                successful=sum(count for _, outcome, _, count in rows if outcome in SUCCESS))


def next_movie(db, pass_id, search_only=False, busy_movies=()):
    if search_only:
        return db.execute("""
            SELECT m.*,count(d.id) AS diagnostic_attempts FROM recovery_movies m
            LEFT JOIN diagnostics d ON d.mode='recovery' AND d.pass_id=m.pass_id
              AND d.movie_id=m.id AND d.execution='search-only'
            WHERE m.pass_id=? AND m.state IN ('pending','searching')
              AND NOT EXISTS (SELECT 1 FROM library_removals r
                WHERE r.mode='recovery' AND r.pass_id=m.pass_id AND r.movie_id=m.id)
            GROUP BY m.pass_id,m.id
            HAVING count(d.id)<3 AND sum(CASE WHEN d.outcome!='search_api_failure' THEN 1 ELSE 0 END)=0
            ORDER BY diagnostic_attempts, (m.state='searching') DESC, m.attempts, m.id LIMIT 1
        """, (pass_id,)).fetchone()
    rows = db.execute("""
        SELECT m.* FROM recovery_movies m WHERE m.pass_id=? AND m.state IN ('pending','searching')
          AND NOT EXISTS (SELECT 1 FROM library_removals r
            WHERE r.mode='recovery' AND r.pass_id=m.pass_id AND r.movie_id=m.id)
        ORDER BY (state='searching') DESC, attempts, id
    """, (pass_id,))
    return next((row for row in rows if row["id"] not in busy_movies and not blocked(db, row["id"])), None)


def store(db, item, **values):
    values["checked_at"] = utc()
    fields = ", ".join(f"{field}=?" for field in values)
    db.execute(f"UPDATE recovery_movies SET {fields} WHERE pass_id=? AND id=?",
               (*values.values(), item["pass_id"], item["id"]))


def file_name(row):
    path = row.get("relativePath")
    return PurePosixPath(path.replace("\\", "/")).name if isinstance(path, str) else None


def process(config, scan, client, sab, item, client_id=None):
    db, movie_id, pass_id = scan.db, item["id"], item["pass_id"]
    active = config.execution == "active"
    current, report = {}, {}
    try:
        if active and (client.has_queue_item(movie_id) or movie_id in client.active_searches()):
            return "Waiting for Radarr to finish work for the recovery movie"
        now = int(time.time())
        interval = INTERVAL if active else DIAGNOSTIC_INTERVAL
        with db:
            scan.set_cooldown(interval)
            if active:
                db.execute("UPDATE recovery_passes SET next_at=? WHERE id=?", (now + interval, pass_id))
                db.execute("UPDATE recovery_movies SET state='searching',attempts=attempts+1 WHERE pass_id=? AND id=?",
                           (pass_id, movie_id))
        movie = client.movie(movie_id)
        if not movie or not movie.get("hasFile"):
            outcome = "Movie removed from Radarr" if not movie else "No installed file at time of scan"
            if active:
                with db:
                    store(db, item, state="skipped", outcome=outcome)
            else:
                diagnostic(db, config, pass_id, movie_id, "ineligible", {"reason": outcome})
            return outcome
        current = client.get(f"moviefile/{movie['movieFileId']}")
        if type(current.get("customFormatScore")) is not int:
            raise ValueError("Current Custom Format score unavailable")
        basename = file_name(current)
        if active and basename and basename not in (".", ".."):
            with db:
                db.execute("INSERT OR IGNORE INTO recovery_files VALUES (?,?,?)",
                           (pass_id, movie_id, clean(basename, scan.secrets)))
        history = client.movie_history(movie_id)
        used = tried(db, "recovery", pass_id, movie_id)
        limit = db.execute("""
            SELECT count(*) FROM download_attempts WHERE mode='recovery' AND pass_id=? AND movie_id=?
        """, (pass_id, movie_id)).fetchone()[0] >= MAX_GRABS
        ranked, rows = evaluate("recovery", movie_id, current, client.releases(movie_id), history, used)
        report = search_report("recovery", current, ranked, rows)
        report.update(original_filename=basename, year=item["year"], posting_limit_reached=limit)
        result = dict(quality=(current["quality"]["quality"].get("name")), file_score=current["customFormatScore"],
                      release_count=len(rows), candidate_count=report["eligible_candidate_count"])
        outcome = empty_outcome(report)
        if ranked:
            best, info = ranked[0]
            result.update(best_score=best["customFormatScore"], best_title=clean(best.get("title"), scan.secrets),
                          best_indexer=clean(best.get("indexer"), scan.secrets),
                          exact_last_grab=int(info["latest_grab_match"]))
            if not active:
                report["selected"] = info
                outcome = "eligible_candidate"
        if not active or not ranked or limit:
            if limit:
                outcome = "exhausted_eligible_candidates"
            diagnostic(db, config, pass_id, movie_id, outcome, report)
            if active:
                descriptions = {"no_search_results": "No search results returned",
                                "no_eligible_candidates": "No eligible candidate returned",
                                "exhausted_eligible_candidates": "No untried eligible candidate"}
                with db:
                    store(db, item, state="searched", outcome=descriptions[outcome], **result)
            return outcome
        selected = None
        for release, info in ranked:
            try:
                parsed = client.get("parse", title=release["title"])
            except requests.HTTPError as error:
                if error.response is None or error.response.status_code != 404:
                    raise
                parsed = None
            parsed_id = ((parsed or {}).get("movie") or {}).get("id")
            if parsed_id and parsed_id != movie_id:
                info["reasons"].append("independent_title_parse_mismatch")
                info["parsed_movie_id"] = parsed_id
                continue
            selected = release, info
            break
        report["remaining_eligible_candidates"] = sum(not info["reasons"] for _, info in ranked)
        if selected is None:
            diagnostic(db, config, pass_id, movie_id, "no_eligible_candidates", report)
            with db:
                store(db, item, state="searched", outcome="No eligible candidate returned", **result)
            return "No candidate passed the independent title check"
        release, info = selected
        report["selected"] = info
        report["selection_reason"] = ("verified_original" if info["verified_original"] and
                                      release["customFormatScore"] <= current["customFormatScore"] else
                                      "higher_score" if release["customFormatScore"] > current["customFormatScore"] else
                                      "eligible_equal_score")
        fresh = client.movie(movie_id)
        reason = None
        if not fresh or not fresh.get("hasFile") or movie["movieFileId"] != fresh.get("movieFileId"):
            reason = "Installed file changed during search"
        else:
            fresh_file = client.get(f"moviefile/{fresh['movieFileId']}")
            if any(fresh_file.get(key) != current.get(key)
                   for key in ("quality", "customFormatScore", "languages", "edition")):
                reason = "Installed quality, score, language, or edition changed during search"
        fresh_history = client.movie_history(movie_id)
        if native_import(scan, item, fresh_history):
            diagnostic(db, config, pass_id, movie_id, "radarr_download_succeeded", report)
            return "Radarr imported a native replacement"
        if not reason and (client.has_queue_item(movie_id) or movie_id in client.active_searches()
                           or blocked(db, movie_id) or unfinished_grab(db, movie_id, fresh_history)):
            reason = "Radarr or Rescanarr already has work for this movie"
        reason = reason or sab.wait_reason()
        if reason:
            report["deferred_reason"] = reason
            diagnostic(db, config, pass_id, movie_id, "deferred", report)
            with db:
                store(db, item, state="pending", outcome=reason, **result)
            return reason
        result.update(best_score=release["customFormatScore"], best_title=clean(release.get("title"), scan.secrets),
                      best_indexer=clean(release.get("indexer"), scan.secrets),
                      exact_last_grab=int(info["latest_grab_match"]))
        report["remaining_eligible_candidates"] -= 1
        diagnostic(db, config, pass_id, movie_id, "candidate_selected", report)
        with db:
            started = int(time.time())
            attempt = record_attempt(db, "recovery", pass_id, movie_id, release,
                                     max((e["id"] for e in fresh_history), default=0),
                                     config.allow_radarr_retries, scan.secrets)
            store(db, item, state="searched", outcome="Grab recorded before submission", **result)
            db.execute("UPDATE recovery_passes SET next_at=max(next_at,?) WHERE id=?", (started + INTERVAL, pass_id))
            scan.set_cooldown(INTERVAL)
        submit_recovery(scan, client, attempt, release, client_id)
        return "Tracking recovery submission"
    except API_ERRORS as error:
        report.update(api_error(error))
        diagnostic(db, config, pass_id, movie_id, "search_api_failure", report)
        if active:
            with db:
                store(db, item, state="error" if item["attempts"] + 1 >= MAX_ERRORS else "pending",
                      outcome=type(error).__name__)
        return "Recovery search encountered a Radarr error"


def recovery_attempts(db, item):
    return db.execute("""
        SELECT * FROM download_attempts WHERE mode='recovery' AND pass_id=? AND movie_id=? ORDER BY id DESC
    """, (item["pass_id"], item["id"])).fetchall()


def native_import(scan, movie, history):
    attempts = recovery_attempts(scan.db, movie)
    if not attempts:
        return False
    known = {a["download_id"] for a in attempts}
    expected = [event for event in history if event.get("movieId") == movie["id"]
                and event.get("downloadId") and event["downloadId"] not in known]
    imported = import_events(expected, attempts[0])
    if imported:
        record_native(scan.db, movie, "searched", "radarr_download_succeeded", imported["downloadId"])
    return imported is not None


def record_native(db, movie, state, outcome, download_id=None, *, observed_state=None):
    with db:
        if observed_state is None:
            store(db, movie, state=state, outcome=outcome)
        key = movie["pass_id"], movie["id"]
        previous = db.execute("""
            SELECT state,detail,download_id FROM retry_events WHERE pass_id=? AND movie_id=? ORDER BY id DESC LIMIT 1
        """, key).fetchone()
        observed = observed_state or state, outcome, download_id
        if not previous or tuple(previous) != observed:
            db.execute("""
                INSERT INTO retry_events (pass_id,movie_id,recorded_at,state,detail,download_id) VALUES (?,?,?,?,?,?)
            """, (*key, int(time.time()), *observed))


def settle_native(scan, client):
    db = scan.db
    movies = db.execute("""
        SELECT m.* FROM recovery_movies m WHERE m.state='waiting_radarr'
        AND NOT EXISTS (SELECT 1 FROM library_removals r
          WHERE r.mode='recovery' AND r.pass_id=m.pass_id AND r.movie_id=m.id)
    """).fetchall()
    if not movies:
        return
    searching = client.active_searches()
    queue = list(client.queue_items())
    now = time.time()
    for movie in movies:
        attempts = recovery_attempts(db, movie)
        if not attempts or now - attempts[0]["updated_at"] < NATIVE_GRACE:
            continue
        if movie["id"] in searching:
            record_native(db, movie, None, "Radarr is searching for a replacement", observed_state="native_search")
            continue
        history = client.movie_history(movie["id"])
        if native_import(scan, movie, history):
            continue
        known = {item["download_id"] for item in attempts}
        new_grabs = [e for e in history if e["id"] > attempts[0]["previous_event_id"]
                     and e.get("eventType") == "grabbed" and e.get("downloadId")
                     and e["downloadId"] not in known]
        grab = max(new_grabs, key=lambda e: e["id"], default=None)
        running = next((row for row in queue if row.get("movieId") == movie["id"]
                        and row.get("downloadId") not in known and row.get("status") != "failed"), None)
        if running:
            record_native(db, movie, None, "Radarr is handling a replacement", running.get("downloadId"),
                          observed_state="native_download")
            continue
        if grab:
            download_id = grab["downloadId"]
            failure = max((e for e in history if e["id"] > grab["id"] and e["eventType"] == "downloadFailed"
                           and e.get("downloadId") == download_id), key=lambda e: e["id"], default=None)
            elapsed = now - datetime.fromisoformat((failure or grab)["date"]).timestamp()
            if elapsed < (NATIVE_GRACE if failure else IMPORT_TIMEOUT):
                continue
            if not failure:
                record_native(db, movie, "searched", "radarr_replacement_status_unknown", download_id)
                continue
            message = (failure.get("data") or {}).get("message") or ""
            if classify(message) != "articles_unavailable":
                record_native(db, movie, "searched", "radarr_replacement_failed_needs_review", download_id)
                continue
        if len(attempts) >= MAX_GRABS:
            record_native(db, movie, "searched", "Radarr found no replacement and the scanner attempt limit was reached")
        else:
            record_native(db, movie, "pending", "Radarr retry found no successful replacement; fallback pending")


def reconcile_late(scan, client):
    db = scan.db
    now = int(time.time())
    for recovery_pass in db.execute("SELECT * FROM recovery_passes").fetchall():
        pass_id, checkpoint = recovery_pass["id"], recovery_pass["reconciliation_at"]
        if checkpoint and now - checkpoint < NATIVE_GRACE:
            continue
        tracked = db.execute("""
            SELECT * FROM download_attempts WHERE mode='recovery' AND pass_id=? AND download_id IS NOT NULL
            AND (state IN ('queued','awaiting_import','failure_pending','import_unconfirmed','needs_review')
             OR (state='download_succeeded' AND detail='SABnzbd completion reported by Radarr'
                    AND imported_movie_id IS NULL))
        """, (pass_id,)).fetchall()
        failures = {row["id"]: row for row in db.execute(f"""
            SELECT m.*,a.updated_at AS attempt_updated FROM recovery_movies m
            LEFT JOIN download_attempts a ON a.mode='recovery' AND a.pass_id=m.pass_id AND a.movie_id=m.id
              AND a.id=(SELECT max(id) FROM download_attempts WHERE mode='recovery'
                        AND pass_id=m.pass_id AND movie_id=m.id)
            WHERE m.pass_id=? AND m.state IN ('searched','error','skipped') AND m.checked_at IS NOT NULL
              AND NOT EXISTS (SELECT 1 FROM library_removals r
                WHERE r.mode='recovery' AND r.pass_id=m.pass_id AND r.movie_id=m.id)
              AND coalesce(m.outcome,'') NOT IN ({','.join('?' for _ in SUCCESS)})
              AND coalesce(a.state,'') NOT IN ({','.join('?' for _ in ACTIVE)})
              AND coalesce(m.outcome,'') NOT IN ('Eligible candidate','Grab recorded before submission')
        """, (pass_id, *SUCCESS, *ACTIVE))}
        if not (tracked or failures):
            continue
        legacy = any(item["state"] == "download_succeeded" for item in tracked)
        since = recovery_pass["snapshotted_at"] if not checkpoint or legacy else utc(checkpoint - 60)
        events = client.get("history/since", date=since, eventType="DownloadFolderImported")
        by_download, by_movie = {}, {}
        for event in events:
            if event.get("eventType") != "downloadFolderImported":
                continue
            if event.get("downloadId"):
                by_download.setdefault(event["downloadId"].casefold(), []).append(event)
            if event.get("movieId"):
                by_movie.setdefault(event["movieId"], []).append(event)
        for attempt in tracked:
            eligible = [event for event in by_download.get(attempt["download_id"].casefold(), [])
                        if datetime.fromisoformat(event["date"]).timestamp() >= attempt["requested_at"]]
            if imported := import_events(eligible, attempt):
                record_import(scan, attempt, imported)
            elif attempt["state"] == "download_succeeded":
                expired = now - attempt["updated_at"] >= IMPORT_TIMEOUT
                update(scan, attempt, "import_unconfirmed" if expired else "awaiting_import",
                       "SABnzbd completion reported by Radarr; matching import not found")
        for movie_id, failed in failures.items():
            if db.execute("SELECT outcome FROM recovery_movies WHERE pass_id=? AND id=?",
                          (pass_id, movie_id)).fetchone()[0] in SUCCESS:
                continue
            after = max(datetime.fromisoformat(failed["checked_at"]).timestamp(), failed["attempt_updated"] or 0)
            eligible = [event for event in by_movie.get(movie_id, [])
                        if datetime.fromisoformat(event["date"]).timestamp() > after]
            if eligible:
                event = max(eligible, key=lambda e: (datetime.fromisoformat(e["date"]), e["id"]))
                file_id = (event.get("data") or {}).get("fileId")
                current = client.movie(movie_id) if file_id else None
                if current and current.get("hasFile") and str(current.get("movieFileId")) == str(file_id):
                    record_native(db, failed, "searched", "radarr_download_succeeded", event.get("downloadId"))
        with db:
            db.execute("UPDATE recovery_passes SET reconciliation_at=? WHERE id=?", (now, pass_id))


def finish_pass(db, recovery_pass):
    if recovery_pass["completed_at"] is not None:
        return True
    pass_id = recovery_pass["id"]
    report = recovery_status(db, pass_id)
    if report["remaining"] or report["outstanding"]:
        return False
    with db:
        db.execute("UPDATE recovery_passes SET completed_at=? WHERE id=?", (int(time.time()), pass_id))
    return True


def tick(config, scan, client, sab, reason):
    db = scan.db
    recovery_pass = latest_pass(db)
    if not recovery_pass:
        scan.status("Initialize or migrate a recovery snapshot")
        return
    if finish_pass(db, recovery_pass):
        scan.status("Recovery pass complete · monitoring late imports")
        return
    if reason:
        scan.status(reason)
        return
    if not scan.search_due() or recovery_pass["next_at"] > time.time():
        return
    active = config.execution == "active"
    if active:
        with db:
            db.execute("""
                UPDATE recovery_movies SET state='pending',attempts=0,outcome='Active recovery pending'
                WHERE pass_id=? AND state='searched' AND outcome='Eligible candidate'
                  AND NOT EXISTS (SELECT 1 FROM library_removals r WHERE r.mode='recovery'
                                  AND r.pass_id=recovery_movies.pass_id AND r.movie_id=recovery_movies.id)
                  AND NOT EXISTS (SELECT 1 FROM download_attempts a WHERE a.mode='recovery'
                                  AND a.pass_id=recovery_movies.pass_id AND a.movie_id=recovery_movies.id)
            """, (recovery_pass["id"],))
        # A pass can finish with older ambiguous work flagged for review. The
        # original attempt stays in reconciliation and remains a submission hold.
        marks = ",".join("?" for _ in UNRESOLVED)
        with db:
            db.execute(f"""
                UPDATE recovery_movies AS m SET state='searched', outcome='earlier_submission_unresolved', checked_at=?
                WHERE m.pass_id=? AND m.state IN ('pending','searching')
                  AND NOT EXISTS (SELECT 1 FROM library_removals r
                    WHERE r.mode='recovery' AND r.pass_id=m.pass_id AND r.movie_id=m.id)
                  AND (EXISTS (SELECT 1 FROM download_attempts a
                               WHERE a.movie_id=m.id AND a.state IN ({marks}))
                       OR EXISTS (SELECT 1 FROM recovery_movies old WHERE old.id=m.id
                                  AND old.outcome='radarr_replacement_status_unknown'))
            """, (utc(), recovery_pass["id"], *UNRESOLVED))
        if finish_pass(db, recovery_pass):
            scan.status("Recovery pass complete · monitoring late imports")
            return
    busy = (client.active_searches() | {row.get("movieId") for row in client.queue_items()}) if active else ()
    item = next_movie(db, recovery_pass["id"], search_only=not active, busy_movies=busy)
    if item is None:
        scan.status("Waiting for recovery downloads, retries, or remaining search work")
        return
    if config.execution == "active":
        try:
            client_id = client.recovery_client(config.allow_radarr_retries)
        except ValueError as error:
            scan.status(str(error))
            return
    else:
        client_id = None
    scan.status(process(config, scan, client, sab, item, client_id))
    if not scan.search_due():
        with db:
            scan.set_cooldown(INTERVAL if active else DIAGNOSTIC_INTERVAL)
    finish_pass(db, recovery_pass)
