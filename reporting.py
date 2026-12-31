"""Read-only diagnostic reports for the CLI and dashboard API."""
import json
import sqlite3
from collections import defaultdict
from contextlib import closing, contextmanager
from urllib.parse import parse_qs

from library_state import ACTIVE, SUCCESS, UNRESOLVED, sanitize
from recovery_worker import recovery_status

SCHEMA_VERSION = 1
DOWNLOAD_FAILURES = ("failed", "download_failed", "articles_unavailable", "post_processing_failed")
POSTING_FAILURES = ("nzb_unavailable", "indexer_fetch_failed")
UPGRADE_REVIEW_STATES = ("submission_unknown", "import_unconfirmed", "search_error", "imported_elsewhere", "failed")
REVIEW_CATEGORIES = {"download_failure", "posting_failure", "no_eligible_release", "no_search_results",
                     "search_error", "unresolved", "incorrect_movie_import", "exhausted_candidates", "other_review"}
INELIGIBLE = ("no_upgrade", "No search results returned", "No eligible candidate returned",
              "No untried eligible candidate")
UNRESOLVED_OUTCOMES = ("radarr_replacement_status_unknown", "radarr_replacement_failed_needs_review",
                       "earlier_submission_unresolved")
MOVIE_CSV = """
    SELECT m.id,m.title,m.year,m.state,m.attempts,m.outcome,m.quality,m.file_score,m.release_count,
        m.candidate_count,m.best_score,m.best_title,m.best_indexer,m.exact_last_grab,m.checked_at,
        (SELECT count(*) FROM download_attempts WHERE mode='recovery' AND pass_id=m.pass_id AND movie_id=m.id) AS grabs,
        a.state AS grab_state,a.detail AS grab_reason,a.download_id,a.imported_movie_id,
        datetime(a.updated_at,'unixepoch') AS grab_updated_utc,r.removed_at
    FROM recovery_movies m LEFT JOIN download_attempts a
      ON a.mode='recovery' AND a.pass_id=m.pass_id AND a.movie_id=m.id
      AND a.id=(SELECT max(id) FROM download_attempts WHERE mode='recovery' AND pass_id=m.pass_id AND movie_id=m.id)
    LEFT JOIN library_removals r ON r.mode='recovery' AND r.pass_id=m.pass_id AND r.movie_id=m.id
    WHERE m.pass_id=? ORDER BY m.id
"""
ATTEMPT_CSV = """
    SELECT a.id,a.movie_id,m.title AS movie,a.title AS release,a.indexer,a.score,
        datetime(a.requested_at,'unixepoch') AS requested_utc,a.state,a.detail,a.download_id,a.imported_movie_id,
        datetime(a.updated_at,'unixepoch') AS updated_utc
    FROM download_attempts a JOIN recovery_movies m ON m.pass_id=a.pass_id AND m.id=a.movie_id
    WHERE a.mode='recovery' AND a.pass_id=? ORDER BY a.id
"""


@contextmanager
def open_report(directory, radarr_url):
    path = directory / "rescanarr.sqlite3"
    if path.is_symlink() or not path.is_file():
        yield None
        return
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        # Preview can read a pre-upgrade database before the writable worker initializes its schema.
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='library_removals'").fetchone():
            db.execute("""CREATE TEMP VIEW library_removals AS
                          SELECT NULL AS mode,NULL AS pass_id,NULL AS movie_id,NULL AS removed_at WHERE 0""")
        db.execute("PRAGMA query_only=ON")
        source = db.execute("SELECT radarr_url FROM worker").fetchone()
        ready = db.execute("SELECT 1 FROM sqlite_master WHERE name='download_attempts'").fetchone()
        yield db if source and source[0] == radarr_url and ready else None


def dashboard_searches(db, mode):
    if mode == "upgrade":
        return db.execute("""
            SELECT s.movie_id,s.title,s.title_slug,s.year,s.searched_at AS recorded_at,s.result,
                (SELECT d.pass_id FROM diagnostics d WHERE d.mode='upgrade' AND d.movie_id=s.movie_id
                 AND d.searched_at<=s.searched_at ORDER BY d.searched_at DESC,d.id DESC LIMIT 1) AS pass_id
            FROM recent_searches s ORDER BY s.searched_at DESC,s.movie_id DESC LIMIT 10
        """).fetchall()
    return db.execute("""
        WITH checks AS (
            SELECT m.id AS movie_id,m.title,m.year,d.searched_at AS recorded_at,d.outcome AS result,
                   0 AS historical,m.pass_id,d.id AS sequence
            FROM diagnostics d JOIN recovery_movies m ON m.pass_id=d.pass_id AND m.id=d.movie_id
            WHERE d.mode='recovery' AND d.outcome!='ineligible'
            UNION ALL
            SELECT m.id,m.title,m.year,unixepoch(m.checked_at),m.outcome,1,m.pass_id,0
            FROM recovery_movies m JOIN recovery_migration migrated ON migrated.pass_id=m.pass_id
            WHERE m.release_count IS NOT NULL AND unixepoch(m.checked_at) IS NOT NULL
              AND coalesce(m.outcome,'') NOT IN ('radarr_download_succeeded','earlier_submission_unresolved')
              AND NOT EXISTS (SELECT 1 FROM retry_events e WHERE e.pass_id=m.pass_id AND e.movie_id=m.id)
              AND NOT EXISTS (SELECT 1 FROM diagnostics d WHERE d.mode='recovery'
                  AND d.pass_id=m.pass_id AND d.movie_id=m.id AND d.outcome!='ineligible')
        ), latest AS (
            SELECT *,row_number() OVER (
                PARTITION BY movie_id ORDER BY recorded_at DESC,historical,pass_id DESC,sequence DESC
            ) AS rank FROM checks
        )
        SELECT movie_id,pass_id,title,NULL AS title_slug,year,recorded_at,result,historical
        FROM latest WHERE rank=1 ORDER BY recorded_at DESC,movie_id DESC LIMIT 10
    """).fetchall()


def dashboard_downloads(db):
    states = (*ACTIVE, *UNRESOLVED)
    placeholders = ",".join("?" for _ in states)
    return db.execute(f"""
        SELECT a.mode,a.pass_id,a.movie_id,coalesce(u.title,r.title,a.title) AS title,
               u.title_slug,r.year,a.updated_at AS recorded_at,a.state,a.detail,a.download_id,x.removed_at
        FROM download_attempts a
        LEFT JOIN movies u ON a.mode='upgrade' AND u.pass_id=a.pass_id AND u.movie_id=a.movie_id
        LEFT JOIN recovery_movies r ON a.mode='recovery' AND r.pass_id=a.pass_id AND r.id=a.movie_id
        LEFT JOIN library_removals x ON x.mode=a.mode AND x.pass_id=a.pass_id AND x.movie_id=a.movie_id
        WHERE a.state IN ({placeholders})
        ORDER BY (a.state IN ({','.join('?' for _ in ACTIVE)})) DESC,a.updated_at DESC,a.mode,a.pass_id DESC,a.id DESC
    """, (*states, *ACTIVE)).fetchall()


def dashboard_imports(db, mode):
    if mode == "upgrade":
        return db.execute("""
            SELECT movie_id,pass_id,title,title_slug,NULL AS year,changed_at AS recorded_at
            FROM movies WHERE state='imported' ORDER BY changed_at DESC,pass_id DESC,movie_id DESC LIMIT 30
        """).fetchall()
    return db.execute("""
        SELECT m.id AS movie_id,m.pass_id,m.title,NULL AS title_slug,m.year,
               m.outcome='radarr_download_succeeded' AS later_import,
               CASE WHEN m.outcome='radarr_download_succeeded'
                    THEN coalesce(e.recorded_at,unixepoch(m.checked_at))
                    ELSE a.updated_at END AS recorded_at,
               CASE WHEN m.outcome='radarr_download_succeeded' THEN e.download_id
                    ELSE a.download_id END AS download_id
        FROM recovery_movies m
        LEFT JOIN download_attempts a ON a.mode='recovery' AND a.pass_id=m.pass_id AND a.movie_id=m.id
             AND a.id=(SELECT max(id) FROM download_attempts WHERE mode='recovery'
                       AND pass_id=m.pass_id AND movie_id=m.id AND state='download_succeeded'
                       AND (imported_movie_id=m.id OR (imported_movie_id IS NULL AND detail IN
                            ('Matching Radarr import event','Radarr confirmed the import for this movie'))))
        LEFT JOIN retry_events e ON e.pass_id=m.pass_id AND e.movie_id=m.id
             AND e.id=(SELECT max(id) FROM retry_events WHERE pass_id=m.pass_id AND movie_id=m.id
                       AND detail='radarr_download_succeeded')
        WHERE m.outcome='radarr_download_succeeded' OR (m.outcome='download_succeeded' AND a.id IS NOT NULL)
        ORDER BY recorded_at DESC,m.pass_id DESC,m.id DESC LIMIT 30
    """).fetchall()


def recovery_import_durations(db, pass_id):
    """Use the 30 most recent timed, verified recovery imports, one per movie."""
    return [row[0] for row in db.execute("""
        WITH verified AS (
            SELECT a.updated_at AS confirmed_at,a.updated_at-a.requested_at AS seconds,
                   row_number() OVER (PARTITION BY a.movie_id ORDER BY a.updated_at DESC,a.id DESC) AS rank
            FROM download_attempts a
            JOIN recovery_movies m ON m.pass_id=a.pass_id AND m.id=a.movie_id
            WHERE a.mode='recovery' AND a.pass_id=? AND a.state='download_succeeded'
              AND m.outcome='download_succeeded' AND a.requested_at>0 AND a.updated_at>a.requested_at
              AND (a.imported_movie_id=m.id OR (a.imported_movie_id IS NULL AND a.detail IN
                   ('Matching Radarr import event','Radarr confirmed the import for this movie')))
        )
        SELECT seconds FROM verified WHERE rank=1 ORDER BY confirmed_at DESC LIMIT 30
    """, (pass_id,))]


def needs_review(mode, state, group):
    if mode == "upgrade":
        return state in UPGRADE_REVIEW_STATES
    return state not in ("pending", "searching", "waiting_radarr") and group in REVIEW_CATEGORIES


def recovery_review_count(db, pass_id):
    rows = db.execute("""
        SELECT m.state,m.outcome,a.state,count(*)
        FROM recovery_movies m
        LEFT JOIN download_attempts a ON a.mode='recovery' AND a.pass_id=m.pass_id AND a.movie_id=m.id
            AND a.id=(SELECT max(id) FROM download_attempts WHERE mode='recovery'
                      AND pass_id=m.pass_id AND movie_id=m.id)
        WHERE m.pass_id=? AND m.state NOT IN ('pending','searching','waiting_radarr')
          AND NOT EXISTS (SELECT 1 FROM library_removals r
                WHERE r.mode='recovery' AND r.pass_id=m.pass_id AND r.movie_id=m.id)
        GROUP BY m.state,m.outcome,a.state
    """, (pass_id,))
    return sum(count for state, outcome, latest, count in rows
               if needs_review("recovery", state, category(state, outcome, latest)))


def summaries(db, mode=None, pass_id=None):
    if db is None:
        return []
    result = []
    if mode in (None, "upgrade"):
        for row in db.execute("SELECT * FROM passes ORDER BY id DESC"):
            if pass_id is not None and row["id"] != pass_id:
                continue
            rows = db.execute("""
                SELECT m.state,r.movie_id IS NOT NULL,count(*) FROM movies m
                LEFT JOIN library_removals r ON r.mode='upgrade' AND r.pass_id=m.pass_id AND r.movie_id=m.movie_id
                WHERE m.pass_id=? GROUP BY 1,2
            """, (row["id"],)).fetchall()
            live = {state: count for state, removed, count in rows if not removed}
            states = live.copy()
            for state, removed, count in rows:
                if removed:
                    states[state] = states.get(state, 0) + count
            remaining = live.get("pending", 0) + live.get("deferred", 0)
            outstanding = live.get("submitting", 0) + live.get("grab_confirmed", 0)
            total = sum(states.values())
            result.append(dict(row, pass_id=row["id"], mode="upgrade", total=total, processed=total - remaining,
                               remaining=remaining, outstanding=outstanding, successful=states.get("imported", 0),
                               removed=total - sum(live.values()), states=states,
                               needs_review=sum(live.get(state, 0) for state in UPGRADE_REVIEW_STATES),
                               status="in_progress" if remaining else "reconciling" if outstanding else "complete"))
    if mode in (None, "recovery"):
        for row in db.execute("SELECT * FROM recovery_passes ORDER BY id DESC"):
            if pass_id is not None and row["id"] != pass_id:
                continue
            stats = recovery_status(db, row["id"])
            result.append(dict(row, **stats, pass_id=row["id"], mode="recovery",
                               status=("complete" if row["completed_at"] is not None else
                                       "reconciling" if not stats["remaining"] and stats["outstanding"] else
                                       "in_progress"),
                               needs_review=recovery_review_count(db, row["id"]), late_reconciliation="enabled"))
    return result


def category(state, outcome, latest, search=None):
    if outcome in SUCCESS or state in SUCCESS:
        return "verified_import"
    if state == "waiting_radarr":
        return "native_retry"
    if latest in ACTIVE or state in ("submitting", "grab_confirmed"):
        return "outstanding"
    if state in ("pending", "searching", "deferred"):
        if search and search["execution"] == "search-only":
            return {
                "eligible_candidate": "candidate_found", "candidate_selected": "candidate_found",
                "search_api_failure": "search_error", "no_search_results": "no_search_results",
                "no_eligible_candidates": "no_eligible_release",
                "exhausted_eligible_candidates": "exhausted_candidates", "ineligible": "excluded",
            }.get(search["outcome"], "search_pending")
        return "search_pending"
    if state == "skipped":
        return "excluded"
    if outcome == "imported_elsewhere" or latest == "imported_elsewhere":
        return "incorrect_movie_import"
    if outcome in UNRESOLVED or latest in UNRESOLVED or outcome in UNRESOLVED_OUTCOMES:
        return "unresolved"
    if outcome in DOWNLOAD_FAILURES or latest in DOWNLOAD_FAILURES:
        return "download_failure"
    if outcome in POSTING_FAILURES or latest in POSTING_FAILURES:
        return "posting_failure"
    if state in ("search_error", "error"):
        return "search_error"
    if state in INELIGIBLE or outcome in INELIGIBLE:
        if search and search["outcome"] in ("no_search_results", "exhausted_eligible_candidates"):
            return {"no_search_results": "no_search_results",
                    "exhausted_eligible_candidates": "exhausted_candidates"}[search["outcome"]]
        return "no_eligible_release"
    if outcome and "attempt limit" in outcome:
        return "exhausted_candidates"
    if outcome == "Eligible candidate" or (search and search["outcome"] == "eligible_candidate"):
        return "candidate_found"
    return "other_review"


def dashboard_outcomes(db, mode, pass_id):
    """Project one pass into the fields rendered by the dashboard."""
    recovery = mode == "recovery"
    table, movie_id, order, outcome = (
        ("recovery_movies", "id", "id", "m.outcome") if recovery
        else ("movies", "movie_id", "position", "NULL")
    )
    pass_table = "recovery_passes" if recovery else "passes"
    if db is None or db.execute(f"SELECT 1 FROM {pass_table} WHERE id=?", (pass_id,)).fetchone() is None:
        raise LookupError
    attempts = defaultdict(list)
    for row in db.execute("""
        SELECT movie_id,id,title,state FROM download_attempts
        WHERE mode=? AND pass_id=? ORDER BY id
    """, (mode, pass_id)):
        attempt = dict(row)
        attempts[attempt.pop("movie_id")].append(attempt)
    searches = {row["movie_id"]: row for row in db.execute("""
        SELECT movie_id,execution,outcome FROM diagnostics WHERE id IN (
            SELECT max(id) FROM diagnostics WHERE mode=? AND pass_id=? GROUP BY movie_id
        )
    """, (mode, pass_id))}
    movies = []
    for row in db.execute(f"""
        SELECT m.{movie_id} AS movie_id,m.title,m.state,{outcome} AS outcome,r.movie_id IS NOT NULL AS removed
        FROM {table} m LEFT JOIN library_removals r
          ON r.mode=? AND r.pass_id=m.pass_id AND r.movie_id=m.{movie_id}
        WHERE m.pass_id=? ORDER BY m.{order}
    """, (mode, pass_id)):
        key = row["movie_id"]
        history = attempts.get(key, [])
        group = "removed" if row["removed"] else category(
            row["state"], row["outcome"], history[-1]["state"] if history else None, searches.get(key))
        if group != "search_pending":
            movies.append(dict(movie_id=key, title=row["title"], category=group, attempts=history,
                               needs_review=group != "removed" and needs_review(mode, row["state"], group)))
    return {"movies": movies}


def report_movies(db, mode, pass_id, movie_id=None, outcome=None, unsuccessful=False):
    if db is None:
        return []
    if mode == "upgrade":
        rows = db.execute("""
            SELECT m.*,r.removed_at FROM movies m
            LEFT JOIN library_removals r ON r.mode='upgrade' AND r.pass_id=m.pass_id AND r.movie_id=m.movie_id
            WHERE m.pass_id=? AND (? IS NULL OR m.movie_id=?) ORDER BY m.position
        """, (pass_id, movie_id, movie_id))
    else:
        rows = db.execute("""
            SELECT m.*,f.basename AS original_filename,r.removed_at FROM recovery_movies m
            LEFT JOIN recovery_files f ON f.pass_id=m.pass_id AND f.movie_id=m.id
            LEFT JOIN library_removals r ON r.mode='recovery' AND r.pass_id=m.pass_id AND r.movie_id=m.id
            WHERE m.pass_id=? AND (? IS NULL OR m.id=?) ORDER BY m.id
        """, (pass_id, movie_id, movie_id))
    result = []
    for row in rows:
        movie = dict(row)
        key = movie.get("movie_id", movie.get("id"))
        movie.update(movie_id=key, mode=mode)
        attempts = [dict(attempt) for attempt in db.execute("""
            SELECT * FROM download_attempts WHERE mode=? AND pass_id=? AND movie_id=? ORDER BY id
        """, (mode, pass_id, key))]
        for attempt in attempts:
            attempt["evidence"] = [dict(row) for row in db.execute("""
                SELECT observed_at,source,detail FROM attempt_evidence
                WHERE mode=? AND pass_id=? AND attempt_id=? ORDER BY observed_at,rowid
            """, (mode, pass_id, attempt["id"]))]
        searches = []
        for search in db.execute("""
            SELECT id,execution,searched_at,outcome,data FROM diagnostics
            WHERE mode=? AND pass_id=? AND movie_id=? ORDER BY id
        """, (mode, pass_id, key)):
            entry = dict(search)
            entry.update(json.loads(entry.pop("data")))
            searches.append(entry)
        retries = [dict(retry) for retry in db.execute("""
            SELECT recorded_at,state,detail,download_id FROM retry_events WHERE pass_id=? AND movie_id=? ORDER BY id
        """, (pass_id, key))] if mode == "recovery" else []
        latest = searches[-1] if searches else {}
        group = category(movie["state"], movie.get("outcome"), attempts[-1]["state"] if attempts else None, latest)
        removed = movie["removed_at"] is not None
        if unsuccessful and (removed or group in ("verified_import", "search_pending", "outstanding",
                                                   "native_retry", "candidate_found", "excluded")):
            continue
        if outcome and outcome not in ("removed" if removed else group, group, movie.get("outcome"), movie["state"],
                                       *(attempt["state"] for attempt in attempts),
                                       *(search["outcome"] for search in searches)):
            continue
        import_group = group
        if removed and group != "verified_import" and attempts:
            destination = attempts[-1]["imported_movie_id"]
            if destination is not None:
                import_group = "verified_import" if destination == key else "incorrect_movie_import"
        installed = latest.get("installed") or {
            "quality": {"id": None, "name": movie.get("quality")}, "languages": None,
            "edition": None, "custom_format_score": movie.get("file_score"),
        }
        movie.update(
            year=movie.get("year", latest.get("year")), original_filename=movie.get("original_filename") or
            latest.get("original_filename"), installed=installed, searches=searches, attempts=attempts,
            native_retry_history=retries, category="removed" if removed else group,
            needs_review=not removed and needs_review(mode, movie["state"], group),
            diagnostics_availability=("captured" if any("candidates" in entry for entry in searches)
                                      else "historical_candidate_metadata_unavailable" if movie.get("checked_at")
                                      else "no_candidate_metadata_recorded"),
            resolution=("terminal" if removed else "unresolved" if group in ("outstanding", "unresolved", "native_retry") else
                        "potentially_retryable" if group == "search_error" or movie["state"] in
                          ("pending","deferred","searching") else "terminal"),
            import_verification=("intended_movie" if import_group == "verified_import" else
                                 "different_movie" if import_group == "incorrect_movie_import" else
                                 "unconfirmed" if group in ("outstanding", "unresolved") else "no_import_evidence"),
        )
        # Keep unavailable fields explicit. An outcome category is a classification of recorded evidence.
        movie["unavailable"] = [name for name, value in (
            ("installed.quality.id", installed["quality"].get("id")),
            ("installed.languages", installed["languages"]), ("installed.edition", installed["edition"]),
            ("installed.custom_format_score", installed["custom_format_score"]),
            ("original_filename", movie["original_filename"]), ("year", movie["year"]),
            ("candidate_metadata", True if any("candidates" in entry for entry in searches) else None),
        ) if value is None]
        result.append(movie)
    return result


def json_report(db, mode=None, pass_id=None, movie_id=None, outcome=None, *,
                unsuccessful=False, summary_only=False, secrets=()):
    passes = summaries(db, mode, pass_id)
    if not summary_only:
        for entry in passes:
            entry["movies"] = report_movies(db, entry["mode"], entry["pass_id"], movie_id, outcome, unsuccessful)
    return sanitize({"schema_version": SCHEMA_VERSION, "passes": passes}, secrets)


def request_report(path, query, directory, radarr_url, secrets):
    parts = path.strip("/").split("/")
    if parts[:2] != ["api", "v1"]:
        raise LookupError
    filters = parse_qs(query, max_num_fields=8, keep_blank_values=True)
    if any(key not in {"mode", "pass_id", "outcome", "download"} or len(values) != 1
           for key, values in filters.items()):
        raise ValueError("Invalid report filters")
    mode = filters.get("mode", [None])[0]
    if mode not in (None, "upgrade", "recovery"):
        raise ValueError("Invalid mode")
    raw_pass = filters.get("pass_id", [None])[0]
    pass_id = int(raw_pass) if raw_pass is not None else None
    if pass_id is not None and not 0 < pass_id < 2**63:
        raise ValueError("Invalid pass ID")
    movie_id = None
    route = parts[2:]
    if route == ["dashboard", "outcomes"]:
        if set(filters) != {"mode", "pass_id"}:
            raise ValueError("A dashboard report requires one mode and pass ID")
        with open_report(directory, radarr_url) as db:
            report = sanitize(dashboard_outcomes(db, mode, pass_id), secrets)
        return json.dumps(report, ensure_ascii=False, separators=(",", ":")).encode(), False
    if len(route) == 3 and route[0] == "movies" and route[2] == "attempts":
        movie_id = int(route[1])
        if not 0 < movie_id < 2**63:
            raise ValueError("Invalid movie ID")
    elif route not in (["passes"], ["unsuccessful"], ["diagnostics"]):
        raise LookupError
    with open_report(directory, radarr_url) as db:
        report = json_report(db, mode, pass_id, movie_id, filters.get("outcome", [None])[0],
                             unsuccessful=route == ["unsuccessful"], summary_only=route == ["passes"],
                             secrets=secrets)
        if movie_id is not None:
            report["passes"] = [entry for entry in report["passes"] if entry["movies"]]
            if not report["passes"]:
                raise LookupError
    return json.dumps(report, ensure_ascii=False, separators=(",", ":")).encode(), filters.get("download") == ["1"]
