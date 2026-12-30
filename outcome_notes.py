"""Publish one NFO per resolved movie using the existing media basename."""
import os
from pathlib import Path
import re
import tempfile
from xml.etree import ElementTree as ET

from library_state import ACTIVE as ACTIVE_ATTEMPTS, SUCCESS, clean
CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]")


def owned(path, movie_id):
    try:
        return not path.is_symlink() and ET.parse(path).findtext("radarrid") == str(movie_id)
    except (FileNotFoundError, ET.ParseError):
        return False


def element(parent, name, value):
    if value is not None:
        ET.SubElement(parent, name).text = CONTROL.sub("", str(clean(value)))


def content(row, attempts, state):
    movie = ET.Element("movie")
    for name in ("title", "year", "basename"):
        element(movie, name, row[name])
    element(movie, "radarrid", row["id"])
    outcome = ET.SubElement(movie, "recovery")
    element(outcome, "status", state)
    element(outcome, "result", row["outcome"])
    element(outcome, "installed_cf_score", row["file_score"])
    if state == "post_processing_failed":
        element(outcome, "post_processing_reached", "true")
    for item in attempts:
        attempt = ET.SubElement(outcome, "attempt")
        for name in ("title", "indexer", "score", "state", "detail", "download_id", "requested_utc", "updated_utc"):
            element(attempt, name, item[name])
        element(attempt, "imported_movie_id", item["imported_movie_id"])
    ET.indent(movie)
    return ET.tostring(movie, encoding="utf-8", xml_declaration=True) + b"\n"


def publish(conn, pass_id, root, written):
    folders = {key: root / key for key in ("successful", "failed")}
    if root.is_symlink() or any(folder.is_symlink() for folder in folders.values()):
        raise ValueError("Outcome directories must not be symbolic links")
    if not root.exists():
        root.mkdir(mode=0o755, parents=True)
        root.chmod(0o755)
    for folder in folders.values():
        if not folder.exists():
            folder.mkdir(mode=0o755)
            folder.chmod(0o755)
    rows = conn.execute("""
        SELECT m.*, f.basename, r.state AS grab_state, r.updated_at AS grab_updated
        FROM recovery_movies m JOIN recovery_files f ON f.movie_id=m.id AND f.pass_id=m.pass_id
        LEFT JOIN download_attempts r ON r.mode='recovery' AND r.pass_id=m.pass_id AND r.movie_id=m.id
          AND r.id=(SELECT max(id) FROM download_attempts
                    WHERE mode='recovery' AND pass_id=m.pass_id AND movie_id=m.id)
        WHERE m.pass_id=?
    """, (pass_id,))
    for row in rows:
        marker = (row["state"], row["grab_state"], row["grab_updated"], row["checked_at"], row["outcome"])
        if written.get(row["id"]) == marker:
            continue
        basename = row["basename"].replace("\\", "/").rsplit("/", 1)[-1]
        if basename in ("", ".", ".."):
            continue
        filename = Path(basename).with_suffix(".nfo").name
        if (row["state"] not in ("searched", "error", "skipped") or row["grab_state"] in ACTIVE_ATTEMPTS
                or (not row["grab_state"] and row["outcome"] == "Eligible candidate")):
            for folder in folders.values():
                remove_owned(folder, row["id"], filename)
            written[row["id"]] = marker
            continue
        state = ("radarr_download_succeeded" if row["outcome"] == "radarr_download_succeeded"
                 else row["grab_state"] or "no_grab")
        bucket = "successful" if state in SUCCESS else "failed"
        directory = folders[bucket]
        path = directory / filename
        if path.is_symlink() or (path.exists() and not owned(path, row["id"])):
            directory = directory / str(row["id"])
            if directory.is_symlink():
                raise ValueError("Outcome directories must not be symbolic links")
            if not directory.exists():
                directory.mkdir(mode=0o755)
                directory.chmod(0o755)
            path = directory / filename
            if path.is_symlink() or (path.exists() and not owned(path, row["id"])):
                raise FileExistsError("The outcome directory contains a note not created by this worker")
        attempts = conn.execute("""
            SELECT *, datetime(requested_at,'unixepoch') AS requested_utc,
                datetime(updated_at,'unixepoch') AS updated_utc
            FROM download_attempts WHERE mode='recovery' AND pass_id=? AND movie_id=? ORDER BY id
        """, (pass_id, row["id"]))
        payload = content(row, attempts, state)
        if not path.exists() or path.read_bytes() != payload:
            with tempfile.NamedTemporaryFile(dir=directory, delete=False, prefix=".rescanarr-note-") as temp:
                temporary = Path(temp.name)
                try:
                    temp.write(payload)
                    temp.flush()
                    os.fsync(temp.fileno())
                    temporary.chmod(0o644)
                    os.replace(temporary, path)
                finally:
                    temporary.unlink(missing_ok=True)
        other = folders["failed" if bucket == "successful" else "successful"]
        remove_owned(other, row["id"], filename)
        written[row["id"]] = marker


def remove_owned(folder, movie_id, filename):
    subfolder = folder / str(movie_id)
    candidates = [folder / filename]
    if not subfolder.is_symlink():
        candidates.append(subfolder / filename)
    for path in candidates:
        if owned(path, movie_id):
            path.unlink(missing_ok=True)


_cached = {}


def outcome_root(db, directory, pass_id):
    root = directory / "outcomes"
    if root.is_symlink():
        raise ValueError("Outcome directories must not be symbolic links")
    migration = db.execute("SELECT pass_id FROM recovery_migration").fetchone()
    # Keep the original outcome directory layout for the first pass.
    return root if pass_id == (migration[0] if migration else 1) else root / f"pass-{pass_id}"


def publish_passes(db, directory):
    for row in db.execute("SELECT id FROM recovery_passes"):
        pass_id = row["id"]
        root = outcome_root(db, directory, pass_id)
        publish(db, pass_id, root, _cached.setdefault(root, {}))


def rebuild(db, directory, pass_id):
    root = outcome_root(db, directory, pass_id)
    publish(db, pass_id, root, {})
    return root
