"""Shared attempt history and finite recovery state."""
import fcntl
import json
import re
import time
from contextlib import contextmanager
from hashlib import sha256

ACTIVE = ("submitting", "awaiting_confirmation", "fetch_failed_pending", "queued",
          "failure_pending", "awaiting_import")
UNRESOLVED = ("needs_review", "import_unconfirmed", "submission_unknown")
SUCCESS = ("download_succeeded", "radarr_download_succeeded", "imported")
MAX_GRABS = 3
NATIVE_GRACE = 900
URL = re.compile(r"(?:[a-z][a-z0-9+.-]*://|www\.)[^\s<>]+", re.I)
CREDENTIAL = re.compile(
    r"(?i)\b(?:api[_ -]?key|access[_ -]?token|token|password|authorization)\s*[:=]\s*"
    r"(?:bearer\s+)?[^\s,;&\"'<>]+"
)


def clean(value, secrets=()):
    if not isinstance(value, str):
        return value
    for secret in secrets:
        if secret:
            value = value.replace(secret, "[redacted]")
    value = URL.sub("[URL removed]", value)
    value = CREDENTIAL.sub("[credential removed]", value)
    return re.sub(r"(?is)<nzb\b.*", "[NZB removed]", value)[:4096]


def sanitize(data, secrets=()):
    if isinstance(data, dict):
        return {key: sanitize(value, secrets) for key, value in data.items()}
    if isinstance(data, (list, tuple)):
        return [sanitize(value, secrets) for value in data]
    return clean(data, secrets)


def posting_key(indexer_id, guid):
    return sha256(f"{indexer_id}\0{guid}".encode()).hexdigest()


@contextmanager
def state_lock(directory):
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (directory / "rescanarr.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


SCHEMA = """
        CREATE TABLE IF NOT EXISTS recovery_passes (
            id INTEGER PRIMARY KEY, snapshotted_at TEXT NOT NULL, excluded_no_file INTEGER NOT NULL,
            next_at INTEGER NOT NULL DEFAULT 0, reconciliation_at INTEGER, completed_at INTEGER
        );
        CREATE TABLE IF NOT EXISTS recovery_movies (
            pass_id INTEGER NOT NULL REFERENCES recovery_passes(id),
            id INTEGER NOT NULL, title TEXT NOT NULL, year INTEGER NOT NULL,
            state TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0,
            outcome TEXT, quality TEXT, file_score INTEGER, release_count INTEGER,
            candidate_count INTEGER, best_score INTEGER, best_title TEXT,
            best_indexer TEXT, exact_last_grab INTEGER, checked_at TEXT,
            PRIMARY KEY (pass_id, id)
        );
        CREATE TABLE IF NOT EXISTS recovery_files (
            pass_id INTEGER NOT NULL, movie_id INTEGER NOT NULL, basename TEXT NOT NULL,
            PRIMARY KEY (pass_id, movie_id),
            FOREIGN KEY (pass_id,movie_id) REFERENCES recovery_movies(pass_id,id)
        );
        CREATE TABLE IF NOT EXISTS library_removals (
            mode TEXT NOT NULL CHECK (mode IN ('upgrade','recovery')),
            pass_id INTEGER NOT NULL, movie_id INTEGER NOT NULL, removed_at INTEGER NOT NULL,
            PRIMARY KEY (mode,pass_id,movie_id)
        );
        CREATE TABLE IF NOT EXISTS download_attempts (
            mode TEXT NOT NULL CHECK (mode IN ('upgrade','recovery')),
            pass_id INTEGER NOT NULL, id INTEGER NOT NULL, movie_id INTEGER NOT NULL,
            posting TEXT NOT NULL, title TEXT NOT NULL, indexer TEXT NOT NULL, score INTEGER,
            requested_at INTEGER NOT NULL, previous_event_id INTEGER NOT NULL, state TEXT NOT NULL,
            detail TEXT NOT NULL DEFAULT '', download_id TEXT, updated_at INTEGER NOT NULL,
            imported_movie_id INTEGER, native_retries INTEGER,
            PRIMARY KEY (mode,pass_id,id), UNIQUE (mode,pass_id,movie_id,posting)
        );
        CREATE INDEX IF NOT EXISTS download_attempts_movie ON download_attempts(movie_id,posting);
        CREATE INDEX IF NOT EXISTS download_attempts_state ON download_attempts(state);
        CREATE INDEX IF NOT EXISTS download_attempts_id ON download_attempts(download_id);
        CREATE TABLE IF NOT EXISTS attempt_evidence (
            mode TEXT NOT NULL, pass_id INTEGER NOT NULL, attempt_id INTEGER NOT NULL,
            observed_at INTEGER NOT NULL, source TEXT NOT NULL, detail TEXT NOT NULL,
            UNIQUE(mode,pass_id,attempt_id,source,detail),
            FOREIGN KEY (mode,pass_id,attempt_id) REFERENCES download_attempts(mode,pass_id,id)
        );
        CREATE TABLE IF NOT EXISTS recovery_migration (
            id INTEGER PRIMARY KEY CHECK (id=1), digest TEXT NOT NULL, pass_id INTEGER NOT NULL
                REFERENCES recovery_passes(id), settings TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS diagnostics (
            id INTEGER PRIMARY KEY, mode TEXT NOT NULL, pass_id INTEGER NOT NULL,
            movie_id INTEGER NOT NULL, execution TEXT NOT NULL, searched_at INTEGER NOT NULL,
            outcome TEXT NOT NULL, data TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS diagnostics_movie ON diagnostics(mode,pass_id,movie_id,execution);
        CREATE TABLE IF NOT EXISTS retry_events (
            id INTEGER PRIMARY KEY, pass_id INTEGER NOT NULL, movie_id INTEGER NOT NULL,
            recorded_at INTEGER NOT NULL, state TEXT NOT NULL, detail TEXT, download_id TEXT
        );
    """


def blocked(db, movie_id):
    states = ",".join("?" for _ in (*ACTIVE, *UNRESOLVED))
    return db.execute(f"""
        SELECT 1 FROM download_attempts WHERE movie_id=? AND state IN ({states})
        UNION ALL SELECT 1 FROM recovery_movies WHERE id=? AND (state='waiting_radarr' OR outcome='radarr_replacement_status_unknown')
        LIMIT 1
    """, (movie_id, *ACTIVE, *UNRESOLVED, movie_id)).fetchone() is not None


def tried(db, mode, pass_id, movie_id):
    # An explicit new recovery pass can revisit resolved postings from older passes.
    if mode == "upgrade":
        return {row[0] for row in db.execute(
            "SELECT posting FROM download_attempts WHERE movie_id=?", (movie_id,))}
    return {row[0] for row in db.execute("""
        SELECT posting FROM download_attempts WHERE movie_id=? AND
         ((mode='recovery' AND pass_id=?) OR
          (mode='upgrade' AND requested_at >= (SELECT unixepoch(snapshotted_at)
           FROM recovery_passes WHERE id=?)))
    """, (movie_id, pass_id, pass_id))}


def record_attempt(db, mode, pass_id, movie_id, release, event_id, native, secrets=()):
    now = int(time.time())
    attempt_id = db.execute("""
        SELECT coalesce(max(id),0)+1 FROM download_attempts WHERE mode=? AND pass_id=?
    """, (mode, pass_id)).fetchone()[0]
    db.execute("""
        INSERT INTO download_attempts (mode,pass_id,id,movie_id,posting,title,indexer,score,
          requested_at,previous_event_id,state,updated_at,native_retries)
        VALUES (?,?,?,?,?,?,?,?,?,?,'submitting',?,?)
    """, (mode, pass_id, attempt_id, movie_id, posting_key(release["indexerId"], release["guid"]),
          clean(release.get("title") or "", secrets), clean(release.get("indexer") or "", secrets),
          release.get("customFormatScore"), now, event_id, now, native))
    return db.execute("""SELECT * FROM download_attempts WHERE mode=? AND pass_id=? AND id=?""",
                      (mode, pass_id, attempt_id)).fetchone()


def api_error(error):
    details = {"api_error": type(error).__name__}
    response = getattr(error, "response", None)
    if response is not None:
        details["http_status"] = response.status_code
        try:
            payload = response.json()
        except ValueError:
            payload = None
        if isinstance(payload, dict) and isinstance(payload.get("message"), str):
            details["api_message"] = payload["message"]
    return details


def diagnostic(db, config, pass_id, movie_id, outcome, data):
    config_secrets = (config.api_key, config.sabnzbd_api_key)
    if config.sabnzbd_api_key_file and not config.sabnzbd_api_key:
        try:
            config_secrets += (config.sabnzbd_api_key_file.read_text(encoding="utf-8").strip(),)
        except (OSError, UnicodeError):
            pass
    with db:
        db.execute("""
            INSERT INTO diagnostics (mode,pass_id,movie_id,execution,searched_at,outcome,data)
            VALUES (?,?,?,?,?,?,?)
        """, (config.mode, pass_id, movie_id, config.execution, int(time.time()), outcome,
              json.dumps(sanitize(data, config_secrets), ensure_ascii=False)))
