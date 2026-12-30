"""Durable library passes and the operator progress report."""

import logging
import sqlite3
import time
from contextlib import closing
from hashlib import sha256
from pathlib import Path


PASS_RECHECK_SECONDS = 60 * 60
WORK_STATES = ("pending", "deferred")
SEARCH_ORDER = """
    WHERE pass_id = (SELECT max(id) FROM passes) AND state IN ('pending', 'deferred')
    ORDER BY deferred_at IS NULL, deferred_at, position
    LIMIT 1
"""
RECENT_SEARCH_ORDER = "ORDER BY searched_at DESC, movie_id DESC LIMIT 10"


def recent_searches(db):
    return db.execute("SELECT * FROM recent_searches " + RECENT_SEARCH_ORDER).fetchall()


def posting_key(guid):
    return sha256(guid.encode("utf-8")).hexdigest()


class ScanState:
    def __init__(self, directory: Path, radarr_url: str, logger: logging.Logger):
        self.logger = logger
        self.db = sqlite3.connect(directory / "rescanarr.sqlite3")
        self.db.row_factory = sqlite3.Row
        try:
            self.db.executescript("""
                CREATE TABLE IF NOT EXISTS worker (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    radarr_url TEXT NOT NULL,
                    next_search_at INTEGER NOT NULL DEFAULT 0,
                    next_pass_at INTEGER NOT NULL DEFAULT 0,
                    library_size INTEGER,
                    library_checked_at INTEGER,
                    status TEXT NOT NULL DEFAULT 'Waiting for the first scan'
                );
                CREATE TABLE IF NOT EXISTS passes (
                    id INTEGER PRIMARY KEY,
                    started_at INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS movies (
                    pass_id INTEGER NOT NULL,
                    movie_id INTEGER NOT NULL,
                    position INTEGER NOT NULL,
                    title TEXT NOT NULL,
                    title_slug TEXT,
                    state TEXT NOT NULL,
                    detail TEXT NOT NULL DEFAULT '',
                    changed_at INTEGER NOT NULL,
                    deferred_at INTEGER,
                    searched INTEGER NOT NULL DEFAULT 0,
                    errors INTEGER NOT NULL DEFAULT 0,
                    posting TEXT,
                    indexer_id INTEGER,
                    history_id INTEGER,
                    submitted_at INTEGER,
                    download_id TEXT,
                    PRIMARY KEY (pass_id, movie_id)
                );
                CREATE INDEX IF NOT EXISTS movies_by_state ON movies (state);
                CREATE TABLE IF NOT EXISTS recent_searches (
                    movie_id INTEGER PRIMARY KEY,
                    title TEXT NOT NULL,
                    title_slug TEXT,
                    year INTEGER,
                    searched_at INTEGER NOT NULL,
                    result TEXT NOT NULL
                );
            """)
            with self.db:
                columns = {column[1] for column in self.db.execute("PRAGMA table_info(movies)")}
                if "title_slug" not in columns:
                    self.db.execute("ALTER TABLE movies ADD COLUMN title_slug TEXT")
                worker_columns = {column[1] for column in self.db.execute("PRAGMA table_info(worker)")}
                for column in ("library_size", "library_checked_at"):
                    if column not in worker_columns:
                        self.db.execute(f"ALTER TABLE worker ADD COLUMN {column} INTEGER")
                self.db.execute("INSERT OR IGNORE INTO worker (id, radarr_url) VALUES (1, ?)",
                                (radarr_url,))
            saved = self.db.execute("SELECT radarr_url FROM worker").fetchone()[0]
            if saved != radarr_url:
                self.logger.error("Saved scan belongs to a different Radarr URL. Check the Radarr URL for this config mount.")
                raise ValueError("Saved scan belongs to a different Radarr URL")
            with self.db:
                if not self.db.execute("SELECT 1 FROM recent_searches LIMIT 1").fetchone():
                    # Legacy no-upgrade rows record when the release lookup finished.
                    self.db.execute("""
                        INSERT INTO recent_searches (movie_id, title, title_slug, searched_at, result)
                        SELECT movie_id, title, title_slug, changed_at, 'No suitable upgrade'
                        FROM (
                            SELECT movie_id, title, title_slug, changed_at,
                                row_number() OVER (PARTITION BY movie_id ORDER BY changed_at DESC, pass_id DESC) AS rank
                            FROM movies WHERE state = 'no_upgrade'
                        ) WHERE rank = 1 ORDER BY changed_at DESC, movie_id DESC LIMIT 10
                    """)
        except Exception:
            self.db.close()
            raise

    def close(self):
        self.db.close()

    @staticmethod
    def preview(directory, radarr_url):
        path = directory / "rescanarr.sqlite3"
        if not path.is_file():
            return None, []
        try:
            with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
                db.row_factory = sqlite3.Row
                saved = db.execute("SELECT radarr_url FROM worker").fetchone()
                if saved and saved[0] == radarr_url:
                    columns = {column[1] for column in db.execute("PRAGMA table_info(movies)")}
                    slug = "title_slug" if "title_slug" in columns else "NULL"
                    item = db.execute(f"SELECT movie_id, title, {slug} FROM movies " + SEARCH_ORDER).fetchone()
                    has_history = db.execute("SELECT 1 FROM sqlite_master WHERE name = 'recent_searches'").fetchone()
                    return item, recent_searches(db) if has_history else []
        except sqlite3.OperationalError as error:
            if "no such table" not in str(error):
                raise
        return None, []

    def next_movie(self):
        return self.db.execute("SELECT * FROM movies " + SEARCH_ORDER).fetchone()

    def outstanding(self):
        return self.db.execute("""
            SELECT * FROM movies
            WHERE state IN ('submitting', 'submission_unknown', 'grab_confirmed', 'import_unconfirmed')
            ORDER BY submitted_at
        """).fetchall()

    def awaiting_receipt(self):
        return self.db.execute("SELECT 1 FROM movies WHERE state = 'submitting' LIMIT 1").fetchone()

    def search_due(self):
        return self.db.execute("SELECT next_search_at FROM worker").fetchone()[0] <= time.time()

    def library_check_due(self):
        next_at = self.db.execute("SELECT next_pass_at FROM worker").fetchone()[0]
        return next_at <= time.time()

    def library_size_check_due(self):
        last_check = self.db.execute("SELECT library_checked_at FROM worker").fetchone()[0]
        return last_check is None or last_check + PASS_RECHECK_SECONDS <= time.time()

    def remember_library_size(self, size, checked_at):
        self.db.execute("UPDATE worker SET library_size = ?, library_checked_at = ?", (size, checked_at))

    def active_pass_id(self):
        row = self.db.execute("""
            SELECT pass_id FROM movies
            WHERE pass_id = (SELECT max(id) FROM passes)
              AND state IN ('pending', 'deferred', 'submitting', 'grab_confirmed')
            LIMIT 1
        """).fetchone()
        return row[0] if row else None

    def schedule_library_check(self, now):
        self.db.execute("UPDATE worker SET next_pass_at = ?", (now + PASS_RECHECK_SECONDS,))

    def insert_movies(self, pass_id, rows, now):
        self.db.executemany("""
            INSERT INTO movies (pass_id, movie_id, position, title, title_slug, state, detail, changed_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """, ((pass_id, movie_id, position, title, slug, "skipped" if reason else "pending",
               reason or "", now) for movie_id, position, title, slug, reason in rows))

    def snapshot(self, movies):
        now = int(time.time())
        blocked = {item["movie_id"] for item in self.outstanding()}
        rows = [
            (movie_id, position, title, slug,
             reason or ("An earlier submission still needs review" if movie_id in blocked else None))
            for position, (movie_id, title, reason, slug) in enumerate(movies)
        ]
        with self.db:
            self.db.executemany("UPDATE movies SET title_slug = ? WHERE movie_id = ? AND title_slug IS NULL",
                                ((slug, movie_id) for movie_id, _, _, slug, _ in rows if slug))
            # Keep the latest useful pass on screen while the library cools down.
            self.remember_library_size(len(movies), now)
            self.schedule_library_check(now)
            if all(row[-1] for row in rows) and self.db.execute("SELECT 1 FROM passes").fetchone():
                return
            pass_id = self.db.execute("INSERT INTO passes (started_at) VALUES (?)", (now,)).lastrowid
            self.insert_movies(pass_id, rows, now)
        self.logger.info("Library pass %d | %d movie(s), %d eligible",
                         pass_id, len(rows), sum(reason is None for *_, reason in rows))

    def append_new_movies(self, pass_id, movies):
        now = int(time.time())
        current = self.db.execute("SELECT movie_id, position FROM movies WHERE pass_id = ?", (pass_id,)).fetchall()
        excluded = {item["movie_id"] for item in current}
        excluded.update(item["movie_id"] for item in self.outstanding())
        next_position = max((item["position"] for item in current), default=-1) + 1
        eligible = [(movie_id, title, slug) for movie_id, title, reason, slug in movies
                    if reason is None and movie_id not in excluded]
        rows = [(movie_id, position, title, slug, None)
                for position, (movie_id, title, slug) in enumerate(eligible, next_position)]
        with self.db:
            self.insert_movies(pass_id, rows, now)
            self.remember_library_size(len(movies), now)
            self.schedule_library_check(now)
        if rows:
            self.logger.info("Library pass %d | Appended %d newly eligible movie(s)", pass_id, len(rows))

    def current_status(self):
        return self.db.execute("SELECT status FROM worker").fetchone()[0]

    def status(self, detail):
        if detail != self.current_status():
            with self.db:
                self.db.execute("UPDATE worker SET status = ?", (detail,))
            self.logger.info("%s", detail)

    def mark(self, item, state, detail, download_id=None):
        with self.db:
            changed = self.db.execute("""
                UPDATE movies
                SET state = ?, detail = ?, changed_at = ?, download_id = coalesce(?, download_id)
                WHERE pass_id = ? AND movie_id = ? AND (state != ? OR detail != ?)
            """, (state, detail, int(time.time()), download_id, item["pass_id"],
                  item["movie_id"], state, detail)).rowcount
        if changed:
            self.logger.info("Movie %d | %s | %s", item["movie_id"], item["title"], detail)

    def defer(self, item, detail):
        with self.db:
            self.db.execute("""
                UPDATE movies SET deferred_at = coalesce(deferred_at, (
                    SELECT coalesce(max(deferred_at), 0) + 1 FROM movies WHERE pass_id = ?
                ))
                WHERE pass_id = ? AND movie_id = ?
            """, (item["pass_id"], item["pass_id"], item["movie_id"]))
            self.mark(item, "deferred", detail)

    def begin_search(self, item, interval):
        with self.db:
            self.db.execute("""
                UPDATE movies SET searched = 1 WHERE pass_id = ? AND movie_id = ?
            """, (item["pass_id"], item["movie_id"]))
            self.set_cooldown(interval)
        self.logger.info("Searching movie %d | %s", item["movie_id"], item["title"])

    def record_recent_search(self, movie, result):
        with self.db:
            self.db.execute("""
                INSERT INTO recent_searches (movie_id, title, title_slug, year, searched_at, result)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(movie_id) DO UPDATE SET title = excluded.title, title_slug = excluded.title_slug,
                    year = excluded.year, searched_at = excluded.searched_at, result = excluded.result
            """, (movie["id"], movie.get("title") or "Unknown movie", movie.get("titleSlug"), movie.get("year"),
                  int(time.time()), result))
            self.db.execute("""
                DELETE FROM recent_searches WHERE movie_id NOT IN (
                    SELECT movie_id FROM recent_searches
            """ + RECENT_SEARCH_ORDER + ")")

    def set_cooldown(self, interval):
        self.db.execute("UPDATE worker SET next_search_at = ?", (int(time.time()) + interval,))

    def finish_search(self, item, interval):
        if self.db.execute("""
            SELECT searched FROM movies WHERE pass_id = ? AND movie_id = ?
        """, (item["pass_id"], item["movie_id"])).fetchone()[0]:
            with self.db:
                self.set_cooldown(interval)

    def record_search_error(self, item, error):
        attempts = item["errors"] + 1
        detail = f"Radarr read failed ({error}), attempt {attempts} of 3"
        with self.db:
            self.db.execute("UPDATE movies SET errors = ? WHERE pass_id = ? AND movie_id = ?",
                            (attempts, item["pass_id"], item["movie_id"]))
            if attempts >= 3:
                self.mark(item, "search_error", detail)
            else:
                self.defer(item, detail)

    def record_submission(self, item, release, history_id, interval):
        with self.db:
            self.db.execute("""
                UPDATE movies
                SET posting = ?, indexer_id = ?, history_id = ?, submitted_at = ?
                WHERE pass_id = ? AND movie_id = ?
            """, (posting_key(release["guid"]), release["indexerId"], history_id, int(time.time()),
                  item["pass_id"], item["movie_id"]))
            self.set_cooldown(interval)
            self.mark(item, "submitting", "Grab recorded before submission")

    def report_data(self):
        worker = self.db.execute("SELECT status, library_size FROM worker").fetchone()
        latest = self.db.execute("SELECT * FROM passes ORDER BY id DESC LIMIT 1").fetchone()
        pass_id = latest["id"] if latest else None
        counts = dict(self.db.execute("""
            SELECT state, count(*) FROM movies WHERE pass_id = ? GROUP BY state
        """, (pass_id,)))
        attention = self.db.execute("""
            SELECT * FROM movies
            WHERE state IN ('submitting', 'submission_unknown', 'grab_confirmed',
                            'import_unconfirmed', 'search_error', 'imported_elsewhere', 'failed')
            ORDER BY (pass_id = ?) DESC, changed_at DESC, position
        """, (pass_id,)).fetchall()
        imports = self.db.execute("""
            SELECT * FROM movies WHERE state = 'imported'
            ORDER BY changed_at DESC, pass_id DESC LIMIT 30
        """).fetchall()
        return dict(status=worker["status"], library_size=worker["library_size"], latest=latest,
                    counts=counts, attention=attention, imports=imports, next_movie=self.next_movie(),
                    searches=recent_searches(self.db))

    def remember_title_slug(self, movie):
        if movie and (slug := movie.get("titleSlug")):
            with self.db:
                self.db.execute("""
                    UPDATE movies SET title_slug = ?
                    WHERE movie_id = ? AND title_slug IS NOT ?
                """, (slug, movie["id"], slug))
