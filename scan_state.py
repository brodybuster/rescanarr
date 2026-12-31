"""Durable library passes and the operator progress report."""

import logging
import sqlite3
import time
from pathlib import Path

from library_state import SCHEMA, blocked, clean, record_attempt


PASS_RECHECK_SECONDS = 60 * 60
SEARCH_ORDER = """
    WHERE pass_id = (SELECT max(id) FROM passes) AND state IN ('pending', 'deferred')
      AND NOT EXISTS (SELECT 1 FROM library_removals r
          WHERE r.mode='upgrade' AND r.pass_id=movies.pass_id AND r.movie_id=movies.movie_id)
    ORDER BY deferred_at IS NULL, deferred_at, position
    LIMIT 1
"""
RECENT_SEARCH_ORDER = "ORDER BY searched_at DESC, movie_id DESC LIMIT 10"


def library_metrics(db, movies, checked_at):
    installed = {movie["id"] for movie in movies if movie.get("hasFile") is True}
    recovery = db.execute("SELECT max(id) FROM recovery_passes").fetchone()[0] if db is not None else None
    outside = None
    if recovery is not None:
        snapshot = {row[0] for row in db.execute("SELECT id FROM recovery_movies WHERE pass_id=?", (recovery,))}
        outside = len(installed - snapshot)
    return dict(library_size=len(movies), library_checked_at=checked_at, file_count=len(installed),
                recovery_pass_id=recovery, outside_snapshot=outside)


class ScanState:
    def __init__(self, directory: Path, radarr_url: str, logger: logging.Logger):
        self.logger = logger
        self.secrets = ()
        self.db = sqlite3.connect(directory / "rescanarr.sqlite3")
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.execute("PRAGMA busy_timeout=5000")
        try:
            old = self.db.execute("""SELECT 1 FROM sqlite_master WHERE name='worker' AND
                NOT EXISTS (SELECT 1 FROM sqlite_master WHERE name='download_attempts')""").fetchone()
            if old:
                raise ValueError("Use a fresh appdata directory for unified Rescanarr")
            self.db.executescript("""
                BEGIN IMMEDIATE;
                CREATE TABLE IF NOT EXISTS worker (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    radarr_url TEXT NOT NULL,
                    next_search_at INTEGER NOT NULL DEFAULT 0,
                    next_pass_at INTEGER NOT NULL DEFAULT 0,
                    library_size INTEGER,
                    library_checked_at INTEGER,
                    status TEXT NOT NULL DEFAULT 'Waiting for the first scan'
                );
                CREATE TABLE IF NOT EXISTS library_counts (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    file_count INTEGER NOT NULL,
                    recovery_pass_id INTEGER,
                    outside_snapshot INTEGER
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
                CREATE TABLE IF NOT EXISTS recovery_review_tags (
                    pass_id INTEGER PRIMARY KEY REFERENCES recovery_passes(id) ON DELETE CASCADE,
                    review_ids TEXT NOT NULL,
                    pending_ids TEXT NOT NULL
                );
            """ + SCHEMA + "COMMIT;")
            with self.db:
                self.db.execute("INSERT OR IGNORE INTO worker (id, radarr_url) VALUES (1, ?)",
                                (radarr_url,))
            saved = self.db.execute("SELECT radarr_url FROM worker").fetchone()[0]
            if saved != radarr_url:
                self.logger.error("Saved scan belongs to a different Radarr URL. Check the Radarr URL for this config mount.")
                raise ValueError("Saved scan belongs to a different Radarr URL")
        except Exception:
            self.db.close()
            raise

    def close(self):
        self.db.close()

    def next_movie(self):
        return self.db.execute("SELECT * FROM movies " + SEARCH_ORDER).fetchone()

    def awaiting_receipt(self):
        return self.db.execute("""
            SELECT 1 FROM download_attempts WHERE state IN
            ('submitting','awaiting_confirmation','fetch_failed_pending') LIMIT 1
        """).fetchone()

    def search_due(self):
        return self.db.execute("SELECT next_search_at FROM worker").fetchone()[0] <= time.time()

    def library_check_due(self):
        next_at = self.db.execute("SELECT next_pass_at FROM worker").fetchone()[0]
        return next_at <= time.time()

    def library_size_check_due(self):
        last_check, needs_counts = self.db.execute("""
            SELECT w.library_checked_at,
                   c.id IS NULL OR c.recovery_pass_id IS NOT (SELECT max(id) FROM recovery_passes)
            FROM worker w LEFT JOIN library_counts c USING (id)
        """).fetchone()
        return needs_counts or last_check is None or last_check + PASS_RECHECK_SECONDS <= time.time()

    def reconcile_library(self, movies, lookup_movie):
        present = {movie["id"] for movie in movies}
        candidates = self.db.execute("""
            WITH current_movies(mode, pass_id, movie_id) AS (
                SELECT 'upgrade',pass_id,movie_id FROM movies WHERE pass_id=(SELECT max(id) FROM passes)
                UNION ALL
                SELECT 'recovery',pass_id,id FROM recovery_movies
                WHERE pass_id=(SELECT max(id) FROM recovery_passes)
            )
            SELECT * FROM current_movies m WHERE NOT EXISTS (
                SELECT 1 FROM library_removals r
                WHERE r.mode=m.mode AND r.pass_id=m.pass_id AND r.movie_id=m.movie_id
            )
        """).fetchall()
        missing = {movie_id for _, _, movie_id in candidates if movie_id not in present}
        confirmed = {movie_id for movie_id in sorted(missing) if lookup_movie(movie_id) is None}
        now = int(time.time())
        metrics = library_metrics(self.db, movies, now)
        with self.db:
            self.db.executemany("INSERT INTO library_removals VALUES (?,?,?,?)",
                                ((*row, now) for row in candidates if row["movie_id"] in confirmed))
            self.db.execute("UPDATE worker SET library_size=:library_size,library_checked_at=:library_checked_at",
                            metrics)
            self.db.execute("""
                INSERT INTO library_counts VALUES (1,:file_count,:recovery_pass_id,:outside_snapshot)
                ON CONFLICT(id) DO UPDATE SET file_count=excluded.file_count,
                    recovery_pass_id=excluded.recovery_pass_id,outside_snapshot=excluded.outside_snapshot
            """, metrics)

    def active_pass_id(self):
        row = self.db.execute("""
            SELECT pass_id FROM movies
            WHERE pass_id = (SELECT max(id) FROM passes)
              AND state IN ('pending', 'deferred', 'submitting', 'grab_confirmed')
              AND NOT EXISTS (SELECT 1 FROM library_removals r
                  WHERE r.mode='upgrade' AND r.pass_id=movies.pass_id AND r.movie_id=movies.movie_id)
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
        rows = [
            (movie_id, position, title, slug,
             reason or ("An earlier submission still needs review"
                        if blocked(self.db, movie_id) else None))
            for position, (movie_id, title, reason, slug) in enumerate(movies)
        ]
        with self.db:
            self.db.executemany("UPDATE movies SET title_slug = ? WHERE movie_id = ? AND title_slug IS NULL",
                                ((slug, movie_id) for movie_id, _, _, slug, _ in rows if slug))
            # Keep the latest useful pass on screen while the library cools down.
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
        next_position = max((item["position"] for item in current), default=-1) + 1
        eligible = [(movie_id, title, slug) for movie_id, title, reason, slug in movies
                    if reason is None and movie_id not in excluded and not blocked(self.db, movie_id)]
        rows = [(movie_id, position, title, slug, None)
                for position, (movie_id, title, slug) in enumerate(eligible, next_position)]
        with self.db:
            self.insert_movies(pass_id, rows, now)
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

    def mark(self, item, state, detail):
        with self.db:
            changed = self.db.execute("""
                UPDATE movies
                SET state = ?, detail = ?, changed_at = ?
                WHERE pass_id = ? AND movie_id = ? AND (state != ? OR detail != ?)
            """, (state, detail, int(time.time()), item["pass_id"],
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
            """, (movie["id"], clean(movie.get("title") or "Unknown movie", self.secrets),
                  clean(movie.get("titleSlug"), self.secrets), movie.get("year"),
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
        now = int(time.time())
        with self.db:
            attempt = record_attempt(self.db, "upgrade", item["pass_id"], item["movie_id"], release,
                                     history_id, None, self.secrets)
            self.set_cooldown(interval)
            self.db.execute("""
                UPDATE movies SET state='submitting', detail='Grab recorded before submission', changed_at=?
                WHERE pass_id=? AND movie_id=?
            """, (now, item["pass_id"], item["movie_id"]))
        return attempt

    def report_data(self):
        library = dict(self.db.execute("""
            SELECT w.status,w.library_size,w.library_checked_at,c.file_count,c.recovery_pass_id,c.outside_snapshot
            FROM worker w LEFT JOIN library_counts c USING (id)
        """).fetchone())
        return dict(status=library.pop("status"), library=library, next_movie=self.next_movie())

    def remember_title_slug(self, movie):
        if movie and (slug := movie.get("titleSlug")):
            with self.db:
                self.db.execute("""
                    UPDATE movies SET title_slug = ?
                    WHERE movie_id = ? AND title_slug IS NOT ?
                """, (slug, movie["id"], slug))
