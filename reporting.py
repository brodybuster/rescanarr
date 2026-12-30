"""Read-only diagnostic reports for the CLI and dashboard API."""
import json
import sqlite3
from contextlib import closing, contextmanager
from urllib.parse import parse_qs

from library_state import ACTIVE, SUCCESS, UNRESOLVED, sanitize
from recovery_worker import recovery_status

SCHEMA_VERSION = 1
DOWNLOAD_FAILURES = ("failed", "download_failed", "articles_unavailable", "post_processing_failed")
POSTING_FAILURES = ("nzb_unavailable", "indexer_fetch_failed")
INELIGIBLE = ("no_upgrade", "No search results returned", "No eligible candidate returned",
              "No untried eligible candidate")
UNRESOLVED_OUTCOMES = ("radarr_replacement_status_unknown", "radarr_replacement_failed_needs_review",
                       "earlier_submission_unresolved")
MOVIE_CSV = """
    SELECT m.id,m.title,m.year,m.state,m.attempts,m.outcome,m.quality,m.file_score,m.release_count,
        m.candidate_count,m.best_score,m.best_title,m.best_indexer,m.exact_last_grab,m.checked_at,
        (SELECT count(*) FROM download_attempts WHERE mode='recovery' AND pass_id=m.pass_id AND movie_id=m.id) AS grabs,
        a.state AS grab_state,a.detail AS grab_reason,a.download_id,a.imported_movie_id,
        datetime(a.updated_at,'unixepoch') AS grab_updated_utc
    FROM recovery_movies m LEFT JOIN download_attempts a
      ON a.mode='recovery' AND a.pass_id=m.pass_id AND a.movie_id=m.id
      AND a.id=(SELECT max(id) FROM download_attempts WHERE mode='recovery' AND pass_id=m.pass_id AND movie_id=m.id)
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
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        source = db.execute("SELECT radarr_url FROM worker").fetchone()
        ready = db.execute("SELECT 1 FROM sqlite_master WHERE name='download_attempts'").fetchone()
        yield db if source and source[0] == radarr_url and ready else None


def summaries(db, mode=None, pass_id=None):
    if db is None:
        return []
    result = []
    if mode in (None, "upgrade"):
        for row in db.execute("SELECT * FROM passes ORDER BY id DESC"):
            if pass_id is not None and row["id"] != pass_id:
                continue
            states = dict(db.execute("SELECT state,count(*) FROM movies WHERE pass_id=? GROUP BY state", (row["id"],)))
            remaining = states.get("pending", 0) + states.get("deferred", 0)
            outstanding = states.get("submitting", 0) + states.get("grab_confirmed", 0)
            total = sum(states.values())
            result.append(dict(row, pass_id=row["id"], mode="upgrade", total=total, processed=total - remaining,
                               remaining=remaining, outstanding=outstanding, successful=states.get("imported", 0),
                               states=states, status="in_progress" if remaining or outstanding else "complete"))
    if mode in (None, "recovery"):
        for row in db.execute("SELECT * FROM recovery_passes ORDER BY id DESC"):
            if pass_id is not None and row["id"] != pass_id:
                continue
            stats = recovery_status(db, row["id"])
            result.append(dict(row, **stats, pass_id=row["id"], mode="recovery",
                               status=("complete" if row["completed_at"] is not None else
                                       "reconciling" if not stats["remaining"] and stats["outstanding"] else
                                       "in_progress"),
                               late_reconciliation="enabled"))
    return result


def category(movie, attempts, searches):
    state, outcome = movie["state"], movie.get("outcome")
    latest = attempts[-1]["state"] if attempts else None
    if outcome in SUCCESS or state in SUCCESS:
        return "verified_import"
    if state == "waiting_radarr":
        return "native_retry"
    if latest in ACTIVE or state in ("submitting", "grab_confirmed"):
        return "outstanding"
    if state in ("pending", "searching", "deferred"):
        if searches and searches[-1]["execution"] == "search-only":
            return {
                "eligible_candidate": "candidate_found", "candidate_selected": "candidate_found",
                "search_api_failure": "search_error", "no_search_results": "no_search_results",
                "no_eligible_candidates": "no_eligible_release",
                "exhausted_eligible_candidates": "exhausted_candidates", "ineligible": "excluded",
            }.get(searches[-1]["outcome"], "search_pending")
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
        if searches and searches[-1]["outcome"] in ("no_search_results", "exhausted_eligible_candidates"):
            return {"no_search_results": "no_search_results",
                    "exhausted_eligible_candidates": "exhausted_candidates"}[searches[-1]["outcome"]]
        return "no_eligible_release"
    if outcome and "attempt limit" in outcome:
        return "exhausted_candidates"
    if outcome == "Eligible candidate" or (searches and searches[-1]["outcome"] == "eligible_candidate"):
        return "candidate_found"
    return "other_review"


def report_movies(db, mode, pass_id, movie_id=None, outcome=None, unsuccessful=False):
    if db is None:
        return []
    if mode == "upgrade":
        rows = db.execute("SELECT * FROM movies WHERE pass_id=? AND (? IS NULL OR movie_id=?) ORDER BY position",
                          (pass_id, movie_id, movie_id))
    else:
        rows = db.execute("""
            SELECT m.*,f.basename AS original_filename FROM recovery_movies m
            LEFT JOIN recovery_files f ON f.pass_id=m.pass_id AND f.movie_id=m.id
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
        group = category(movie, attempts, searches)
        if unsuccessful and group in ("verified_import", "search_pending", "outstanding", "native_retry",
                                      "candidate_found", "excluded"):
            continue
        if outcome and outcome not in (group, movie.get("outcome"), movie["state"],
                                       *(attempt["state"] for attempt in attempts),
                                       *(search["outcome"] for search in searches)):
            continue
        latest = searches[-1] if searches else {}
        installed = latest.get("installed") or {
            "quality": {"id": None, "name": movie.get("quality")}, "languages": None,
            "edition": None, "custom_format_score": movie.get("file_score"),
        }
        movie.update(
            year=movie.get("year", latest.get("year")), original_filename=movie.get("original_filename") or
            latest.get("original_filename"), installed=installed, searches=searches, attempts=attempts,
            native_retry_history=retries, category=group,
            diagnostics_availability=("captured" if any("candidates" in entry for entry in searches)
                                      else "historical_candidate_metadata_unavailable" if movie.get("checked_at")
                                      else "no_candidate_metadata_recorded"),
            resolution=("unresolved" if group in ("outstanding", "unresolved", "native_retry") else
                        "potentially_retryable" if group == "search_error" or movie["state"] in
                          ("pending","deferred","searching") else "terminal"),
            import_verification=("intended_movie" if group == "verified_import" else
                                 "different_movie" if group == "incorrect_movie_import" else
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
