"""Copy one Scanner backup into a unified database without contacting any service."""
import json
import re
import sqlite3
from contextlib import closing
from datetime import datetime
from hashlib import sha256

MOVIE_COLUMNS = ("id", "title", "year", "state", "attempts", "outcome", "quality", "file_score",
                 "release_count", "candidate_count", "best_score", "best_title", "best_indexer",
                 "exact_last_grab", "checked_at")
ATTEMPT_COLUMNS = ("id", "movie_id", "posting", "title", "indexer", "score", "requested_at",
                   "previous_event_id", "state", "detail", "download_id", "updated_at", "imported_movie_id")
REQUIRED = {
    "scan": ("snapshotted_at", "excluded_no_file", "next_at"),
    "movies": MOVIE_COLUMNS,
    "recovery": ATTEMPT_COLUMNS[:-1],
    "source_files": ("movie_id", "basename"),
    "import_reconciliation": ("id", "checked_at"),
    "settings": ("name",),
}


def read_source(source_path):
    with closing(sqlite3.connect(source_path.resolve().as_uri() + "?mode=ro", uri=True)) as source:
        source.execute("PRAGMA query_only=ON")
        source.execute("PRAGMA trusted_schema=OFF")
        source.execute("BEGIN")
        if source.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise ValueError("Scanner backup failed SQLite integrity_check")
        data = {}
        for name, columns in REQUIRED.items():
            schema = source.execute("SELECT type FROM sqlite_master WHERE name=?", (name,)).fetchone()
            actual = {row[1] for row in source.execute(f"PRAGMA table_info({name})")}
            allowed = {*columns, "imported_movie_id"} if name == "recovery" else set(columns)
            if schema != ("table",) or not set(columns) <= actual <= allowed:
                raise ValueError(f"Scanner backup has an unsupported {name} schema")
            select = list(columns)
            if name == "recovery":
                select.append("imported_movie_id" if "imported_movie_id" in actual else "NULL")
            data[name] = source.execute(f"SELECT {', '.join(select)} FROM {name} ORDER BY 1").fetchall()
    validate(data)
    return data


def validate(data):
    if len(data["scan"]) != 1:
        raise ValueError("Scanner backup must contain exactly one snapshot")
    stamp, excluded, next_at = data["scan"][0]
    if datetime.fromisoformat(stamp).tzinfo is None or any(type(n) is not int or n < 0 for n in (excluded, next_at)):
        raise ValueError("Invalid snapshot timestamp or scheduling value")
    known = set()
    for movie_id, title, year, state, errors, *rest in data["movies"]:
        if (type(movie_id) is not int or movie_id <= 0 or movie_id in known or not isinstance(title, str)
                or type(year) is not int or state not in ("pending", "searching", "searched", "waiting_radarr",
                                                       "error", "skipped")
                or type(errors) is not int or errors < 0):
            raise ValueError("Invalid Scanner movie state")
        if rest[-1] is not None:
            datetime.fromisoformat(rest[-1])
        known.add(movie_id)
    ids, postings, counts, download_ids = set(), set(), {}, set()
    for row in data["recovery"]:
        row_id, movie_id, posting, _, _, _, requested, history_id, status, _, download_id, updated, imported = row
        if (movie_id not in known or row_id in ids or not isinstance(posting, str)
                or not re.fullmatch("[0-9a-f]{64}", posting) or (movie_id, posting) in postings
                or not isinstance(status, str) or any(type(n) is not int or n < 0
                                                      for n in (row_id, requested, history_id, updated))
                or (imported is not None and (type(imported) is not int or imported <= 0))
                or (download_id is not None and not isinstance(download_id, str))):
            raise ValueError("Invalid Scanner attempt or movie relationship")
        if download_id:
            if download_id.casefold() in download_ids:
                raise ValueError("Scanner backup has duplicate download IDs")
            download_ids.add(download_id.casefold())
        ids.add(row_id)
        postings.add((movie_id, posting))
        counts[movie_id] = counts.get(movie_id, 0) + 1
        if counts[movie_id] > 3:
            raise ValueError("A Scanner movie exceeds the posting attempt limit")
    files = data["source_files"]
    if (len({row[0] for row in files}) != len(files)
            or any(movie_id not in known or not isinstance(name, str) or not name or
                   name in (".", "..") or "/" in name or "\\" in name or "\x00" in name
                   for movie_id, name in files)):
        raise ValueError("Invalid Scanner filename or movie relationship")
    checkpoint = data["import_reconciliation"]
    if len(checkpoint) > 1 or any(key != 1 or type(value) is not int or value < 0 for key, value in checkpoint):
        raise ValueError("Invalid Scanner import reconciliation checkpoint")


def migrate(db, source_path, destination_path):
    if source_path.resolve() == destination_path.resolve() or (
            destination_path.exists() and source_path.samefile(destination_path)):
        raise ValueError("Source and destination must be different database files")
    data = read_source(source_path)
    digest = sha256(json.dumps(data, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    stamp, excluded, next_at = data["scan"][0]
    checkpoint = data["import_reconciliation"][0][1] if data["import_reconciliation"] else None
    with db:
        db.execute("BEGIN IMMEDIATE")
        existing = db.execute("SELECT digest,pass_id FROM recovery_migration").fetchone()
        if existing and existing["digest"] == digest:
            return existing["pass_id"], False
        if existing or db.execute("SELECT 1 FROM recovery_passes LIMIT 1").fetchone():
            raise ValueError("Destination already contains recovery data")
        pass_id = db.execute("""
            INSERT INTO recovery_passes (snapshotted_at,excluded_no_file,next_at,reconciliation_at) VALUES (?,?,?,?)
        """, (stamp, excluded, next_at, checkpoint)).lastrowid
        for source, table, columns, extra in (
            ("movies", "recovery_movies", MOVIE_COLUMNS, {}),
            ("source_files", "recovery_files", REQUIRED["source_files"], {}),
            ("recovery", "download_attempts", ATTEMPT_COLUMNS, {"mode": "recovery"}),
        ):
            values = (*extra.values(), pass_id)
            names = (*extra, "pass_id", *columns)
            db.executemany(f"INSERT INTO {table} ({','.join(names)}) VALUES ({','.join('?' for _ in names)})",
                           ((*values, *row) for row in data[source]))
            where = " AND ".join(f"{name}=?" for name in (*extra, "pass_id"))
            result = db.execute(f"SELECT {','.join(columns)} FROM {table} WHERE {where} ORDER BY {columns[0]}",
                                values).fetchall()
            if [tuple(row) for row in result] != data[source]:
                raise ValueError(f"Migrated {source} values or counts differ from the backup")
        snapshot = db.execute("""
            SELECT snapshotted_at,excluded_no_file,next_at,reconciliation_at FROM recovery_passes WHERE id=?
        """, (pass_id,)).fetchone()
        if tuple(snapshot) != (stamp, excluded, next_at, checkpoint) or db.execute("PRAGMA foreign_key_check").fetchone():
            raise ValueError("Migrated snapshot metadata or schema relationships failed validation")
        db.execute("UPDATE worker SET next_search_at=max(next_search_at,?)", (next_at,))
        db.execute("INSERT INTO recovery_migration VALUES (1,?,?,?)",
                   (digest, pass_id, json.dumps(data["settings"])))
    return pass_id, True
