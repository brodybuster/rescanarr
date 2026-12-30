"""Offline migration, recovery pass operations and diagnostic exports."""
import argparse
import csv
import json
import logging
import os
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

from app import CONFIG_PATH, RadarrClient, load_config
from library_state import sanitize, state_lock
from migration import migrate
from outcome_notes import rebuild
from recovery_worker import initialize, latest_pass, recovery_status
from reporting import ATTEMPT_CSV, MOVIE_CSV, json_report, open_report
from scan_state import ScanState


def arguments():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config-dir", type=Path, default=CONFIG_PATH)
    commands = parser.add_subparsers(dest="group", required=True)
    recovery = commands.add_parser("recovery")
    operations = recovery.add_subparsers(dest="operation", required=True)
    migration = operations.add_parser("migrate")
    migration.add_argument("--source", type=Path, required=True)
    operations.add_parser("init")
    for name in ("status", "report", "attempt-report", "rebuild-nfos", "retry-errors"):
        command = operations.add_parser(name)
        command.add_argument("--pass-id", type=int)
    export = commands.add_parser("diagnostics")
    export.add_argument("--mode", choices=("upgrade", "recovery"))
    export.add_argument("--pass-id", type=int)
    export.add_argument("--outcome")
    return parser.parse_args()


def resolve_pass(db, pass_id):
    row = latest_pass(db) if pass_id is None else db.execute(
        "SELECT * FROM recovery_passes WHERE id=?", (pass_id,)).fetchone()
    if not row:
        raise ValueError("Recovery snapshot not found")
    return row["id"]


def main():
    args = arguments()
    os.umask(0o077)
    config = load_config(args.config_dir)
    secrets = (config.api_key, config.sabnzbd_api_key)
    if config.sabnzbd_api_key_file and not config.sabnzbd_api_key:
        try:
            secrets += (config.sabnzbd_api_key_file.read_text(encoding="utf-8").strip(),)
        except (OSError, UnicodeError):
            pass
    if args.group == "diagnostics" or args.operation in ("status", "report", "attempt-report"):
        with open_report(config.state_dir, config.radarr_url) as db:
            if args.group == "diagnostics":
                print(json.dumps(json_report(db, args.mode, args.pass_id, outcome=args.outcome, secrets=secrets),
                                 ensure_ascii=False))
                return
            if db is None:
                raise ValueError("Recovery snapshot not found")
            pass_id = resolve_pass(db, args.pass_id)
            if args.operation == "status":
                print(json.dumps(recovery_status(db, pass_id)))
            else:
                rows = db.execute(MOVIE_CSV if args.operation == "report" else ATTEMPT_CSV, (pass_id,))
                writer = csv.writer(sys.stdout)
                writer.writerow([column[0] for column in rows.description])
                writer.writerows(sanitize([list(row) for row in rows], secrets))
        return

    if args.operation == "migrate":
        destination = config.state_dir / "rescanarr.sqlite3"
        if args.source.resolve() == destination.resolve() or (
                destination.exists() and args.source.samefile(destination)):
            raise ValueError("Source and destination must be different database files")
        if not args.source.is_file():
            raise ValueError("Scanner backup file does not exist")
    with state_lock(config.state_dir), closing(ScanState(config.state_dir, config.radarr_url,
                                                        logging.getLogger("rescanarr"))) as scan:
        if args.operation == "migrate":
            pass_id, imported = migrate(scan.db, args.source, destination)
            print(json.dumps({"pass_id": pass_id, "imported": imported, **recovery_status(scan.db, pass_id)}))
        elif args.operation == "init":
            client = RadarrClient(config.radarr_url, config.api_key, config.request_timeout)
            print(f"Initialized recovery pass {initialize(scan.db, client.movies(), secrets)}")
        else:
            pass_id = resolve_pass(scan.db, args.pass_id)
            if args.operation == "rebuild-nfos":
                print(rebuild(scan.db, config.report_dir, pass_id))
            else:
                if pass_id != resolve_pass(scan.db, None):
                    raise ValueError("Only the latest recovery pass can retry search errors")
                with scan.db:
                    rows = scan.db.execute("""
                        UPDATE recovery_movies SET state='pending',attempts=0 WHERE pass_id=? AND state='error'
                    """, (pass_id,)).rowcount
                    if rows:
                        scan.db.execute("UPDATE recovery_passes SET completed_at=NULL WHERE id=?", (pass_id,))
                print(f"Requeued {rows} recovery search errors")


if __name__ == "__main__":
    try:
        main()
    except BlockingIOError:
        sys.exit("Another Rescanarr process holds the state lock. Retry when it is idle.")
    except (ValueError, sqlite3.Error, OSError) as error:
        sys.exit(str(error))
