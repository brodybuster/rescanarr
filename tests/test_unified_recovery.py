import hashlib
import json
import logging
import sqlite3
import tempfile
import unittest
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock, call, patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import requests

import app
from app import RadarrClient
from downloads import classify
from library_state import posting_key
from migration import ATTEMPT_COLUMNS, MOVIE_COLUMNS, migrate, read_source
from progress_report import Dashboard
from recovery_worker import initialize, recovery_status
from release_policy import evaluate
from reporting import dashboard_downloads, json_report, open_report
from scan_state import PASS_RECHECK_SECONDS, ScanState

QUALITY = {"quality": {"id": 30, "name": "Remux-1080p"}}
CURRENT = {"id": 17, "quality": QUALITY, "languages": [{"id": 1}], "edition": "",
           "customFormatScore": 100, "relativePath": "Movie [original].mkv"}
TIE = "Existing file on disk has an equal or higher Custom Format score: 100"


def release(title, score=110, **fields):
    return dict({"title": title, "guid": title, "indexerId": 2, "indexer": "Fixture",
                 "quality": QUALITY, "languages": [{"id": 1}], "edition": "",
                 "mappedMovieId": 3, "protocol": "usenet", "downloadAllowed": True,
                 "approved": score > 100, "rejected": score <= 100,
                 "temporarilyRejected": False, "rejections": [TIE] if score <= 100 else [],
                 "customFormatScore": score}, **fields)


def legacy_source(path):
    with sqlite3.connect(path) as db:
        db.executescript("""
            CREATE TABLE scan (snapshotted_at,excluded_no_file,next_at);
            CREATE TABLE movies (id,title,year,state,attempts,outcome,quality,file_score,release_count,
              candidate_count,best_score,best_title,best_indexer,exact_last_grab,checked_at);
            CREATE TABLE recovery (id,movie_id,posting,title,indexer,score,requested_at,
              previous_event_id,state,detail,download_id,updated_at,imported_movie_id);
            CREATE TABLE source_files (movie_id,basename);
            CREATE TABLE import_reconciliation (id,checked_at);
            CREATE TABLE settings (name);
            INSERT INTO scan VALUES ('2026-12-17T20:23:40+00:00',19,1798648986);
            INSERT INTO settings VALUES ('recovery-enabled');
            INSERT INTO import_reconciliation VALUES (1,1798649226);
            INSERT INTO movies VALUES (3,'Movie',2000,'searched',1,'download_succeeded',
              'Remux-1080p',100,4,1,110,'original','Fixture',1,'2026-12-17T22:00:00+00:00');
            INSERT INTO movies VALUES (4,'Second Movie',2001,'pending',2,'Fallback pending',
              'Remux-1080p',100,5,1,NULL,NULL,NULL,NULL,'2026-12-17T22:05:00+00:00');
            INSERT INTO source_files VALUES (3,'Movie [original].mkv');
        """)
        db.execute("INSERT INTO recovery VALUES (1,3,?,'original','Fixture',110,1798648980,2,"
                   "'download_succeeded','Matching Radarr import event','SAB_1',1798649000,NULL)",
                   (posting_key(2, "original"),))


class RecoveryWorkerTests(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.config = app.AppConfig(
            "http://radarr.test", "fixture-secret", "http://sab.test", state_dir=directory / "database",
            report_dir=directory, sabnzbd_api_key="a" * 32, mode="recovery", execution="active"
        )
        self.config.state_dir.mkdir()
        self.logger = Mock(spec=logging.Logger)
        self.now = self.enterContext(patch("app.time.time", return_value=1_800_000_000))
        self.radarr = self.enterContext(patch("app.RadarrClient")).return_value
        self.sab = self.enterContext(patch("app.Sabnzbd")).return_value
        self.sab.poll.return_value = None
        self.sab.wait_reason.return_value = None
        self.sab.read_key.return_value = self.config.sabnzbd_api_key
        self.sab.failure_detail.return_value = None
        self.movie = {"id": 3, "title": "Movie", "year": 2000, "movieFileId": 17, "hasFile": True,
                      "monitored": False, "status": "released", "movieFile": CURRENT}
        self.radarr.movie.return_value = self.movie
        self.radarr.movies.return_value = [self.movie]
        self.radarr.has_queue_item.return_value = False
        self.radarr.active_searches.return_value = set()
        self.radarr.queue_items.return_value = []
        self.radarr.movie_history.return_value = []
        self.radarr.download_history.return_value = []
        self.radarr.recovery_client.return_value = 7
        self.radarr.check_download_client.return_value = None
        self.radarr.tag_recovery_review.side_effect = set
        self.radarr.get.side_effect = self.get
        self.radarr.releases.return_value = [release("original")]

    def get(self, path, **query):
        if path == "moviefile/17":
            return CURRENT
        if path == "parse":
            return {"movie": {"id": 3}}
        if path in ("history/since", "tag"):
            return []
        raise AssertionError(path)

    def database(self):
        return closing(ScanState(self.config.state_dir, self.config.radarr_url, self.logger))

    def initialize(self):
        with self.database() as scan:
            return initialize(scan.db, [self.movie, {"hasFile": False}])

    def tick(self, seconds=0, **settings):
        self.now.return_value += seconds
        app.run_once(replace(self.config, **settings), self.logger)

    def attempt_states(self):
        with self.database() as scan:
            return [tuple(row) for row in scan.db.execute(
                "SELECT mode,state,download_id,imported_movie_id FROM download_attempts ORDER BY id")]

    def event(self, download_id="SAB_1", movie=3, event_id=3, kind="downloadFolderImported", **data):
        return {"id": event_id, "eventType": kind, "downloadId": download_id,
                "movieId": movie, "date": "2027-01-15T09:00:00+00:00", "data": data}

    def grab(self, title="original", download_id="SAB_1"):
        return self.event(download_id, event_id=2, kind="grabbed", guid=title, indexerId=2, downloadClient="SABnzbd")

    def test_review_tags_only_follow_new_transitions_and_retry_after_restart(self):
        self.initialize()
        self.sab.poll.return_value = "Paused"
        with self.database() as scan, scan.db:
            scan.db.execute("UPDATE recovery_movies SET state='searched',outcome='download_failed'")
            scan.db.execute("INSERT INTO recovery_movies (pass_id,id,title,year) VALUES (1,4,'New Movie',2001)")
        self.tick()
        self.tick(60)
        self.radarr.tag_recovery_review.assert_not_called()

        with self.database() as scan, scan.db:
            scan.db.execute("UPDATE recovery_movies SET state='searched',outcome='download_failed' WHERE id=4")
        self.tick(60, execution="search-only")
        self.radarr.tag_recovery_review.assert_not_called()
        self.radarr.tag_recovery_review.side_effect = [requests.Timeout(), {4}, {4}]
        self.tick(60)
        self.tick(60)
        self.tick(60)
        self.assertEqual([call.args for call in self.radarr.tag_recovery_review.call_args_list], [({4},), ({4},)])

        with self.database() as scan, scan.db:
            scan.db.execute("UPDATE recovery_movies SET outcome='radarr_download_succeeded' WHERE id=4")
        self.tick(60)
        self.assertEqual(self.radarr.tag_recovery_review.call_count, 2)
        with self.database() as scan, scan.db:
            scan.db.execute("UPDATE recovery_movies SET outcome='post_processing_failed' WHERE id=4")
        self.tick(60)
        self.assertEqual(self.radarr.tag_recovery_review.call_count, 3)

    def test_radarr_review_tag_is_created_once_and_added_in_bulk(self):
        client = RadarrClient("http://radarr.test", "fixture-key")
        tag = {"id": 7, "label": "needs-review"}
        replies = [[], tag, [{"id": 3, "tags": [5, 7]}], [tag], [{"id": 4, "tags": [7]}]]
        with patch.object(client, "request", side_effect=replies) as request:
            self.assertEqual(client.tag_recovery_review({3, 4}), {3})
            self.assertEqual(client.tag_recovery_review({4}), {4})
        self.assertEqual(request.call_args_list, [
            call("GET", "tag", params={}),
            call("POST", "tag", json={"label": "needs-review"}),
            call("PUT", "movie/editor", json={"movieIds": [3, 4], "tags": [7], "applyTags": "add"}),
            call("GET", "tag", params={}),
            call("PUT", "movie/editor", json={"movieIds": [4], "tags": [7], "applyTags": "add"}),
        ])

    def test_preview_is_read_only_and_recovery_requires_initialization(self):
        app.run_once(replace(self.config, execution="preview"), self.logger)
        self.assertFalse((self.config.state_dir / "rescanarr.sqlite3").exists())
        self.tick()
        self.radarr.releases.assert_not_called()
        self.initialize()
        database = self.config.state_dir / "rescanarr.sqlite3"
        before = database.read_bytes()
        self.tick(60, execution="preview")
        self.assertEqual(database.read_bytes(), before)
        self.radarr.releases.assert_not_called()

    def test_live_inventory_and_snapshot_scope_use_the_last_successful_library_check(self):
        self.sab.poll.return_value = "SABnzbd downloads are paused"
        self.radarr.movies.return_value = [self.movie, dict(self.movie, id=4), dict(self.movie, id=5, hasFile=False)]
        self.tick()
        self.initialize()
        self.tick(60)
        with self.database() as scan:
            expected = dict(library_size=3, file_count=2, library_checked_at=1_800_000_060,
                            recovery_pass_id=1, outside_snapshot=1)
            self.assertEqual(scan.report_data()["library"], expected)
            self.assertEqual(recovery_status(scan.db, 1)["total"], 1)
        dashboard = (self.config.report_dir / "progress.html").read_text()
        self.assertIn("Radarr Library · <strong>3</strong> movies · <strong>2</strong> with files", dashboard)
        self.assertIn("1 Movie Added Since Snapshot", dashboard)
        self.assertIn('class="library-checked"', dashboard)
        self.assertNotIn("Filter by title", dashboard)
        self.radarr.movies.side_effect = requests.Timeout
        self.tick(PASS_RECHECK_SECONDS, mode="upgrade")
        dashboard = (self.config.report_dir / "progress.html").read_text()
        self.assertIn("Radarr Library · <strong>3</strong> movies · <strong>2</strong> with files", dashboard)
        self.assertNotIn("Added Since Snapshot", dashboard)
        with self.database() as scan:
            self.assertEqual(scan.report_data()["library"], expected)

    def test_library_removal_preserves_history_and_reconciles_submitted_downloads(self):
        with self.database() as scan, scan.db:
            initialize(scan.db, [dict(self.movie, id=movie_id) for movie_id in (3, 4, 5, 6)])
            scan.db.executescript("""
                INSERT INTO passes VALUES (1,1799999990);
                INSERT INTO movies(pass_id,movie_id,position,title,state,detail,changed_at) VALUES
                    (1,3,1,'Pending upgrade','pending','',1799999990),
                    (1,4,2,'Failed upgrade','failed','Upgrade failure detail',1799999990),
                    (1,5,3,'Imported upgrade','imported','Verified Radarr import',1799999990);
                UPDATE recovery_movies SET state='searched',outcome='post_processing_failed' WHERE id=4;
                UPDATE recovery_movies SET state='searched',outcome='download_succeeded' WHERE id=5;
                UPDATE recovery_movies SET state='searched',outcome='Grab recorded before submission' WHERE id=6;
                INSERT INTO recovery_files VALUES (1,4,'Failed movie.mkv'),(1,5,'Recovered movie.mkv');
                INSERT INTO diagnostics(mode,pass_id,movie_id,execution,searched_at,outcome,data)
                  VALUES ('recovery',1,4,'active',1799999990,'candidate_selected','{}');
                INSERT INTO download_attempts
                  (mode,pass_id,id,movie_id,posting,title,indexer,requested_at,previous_event_id,
                   state,detail,download_id,updated_at,imported_movie_id) VALUES
                    ('recovery',1,1,4,'failure','Failed release','Fixture',1799999910,0,
                     'post_processing_failed','Historical unpack failure','SAB_FAIL',1799999990,NULL),
                    ('recovery',1,2,5,'success','Imported release','Fixture',1799999910,0,
                     'download_succeeded','Matching Radarr import event','SAB_SUCCESS',1799999990,5),
                    ('recovery',1,3,6,'queued','Pending release','Fixture',1799999910,0,
                     'queued','Radarr confirmed the grab','SAB_QUEUED',1799999990,NULL);
                UPDATE worker SET library_checked_at=1800000000;
                INSERT INTO library_counts VALUES (1,4,1,0);
            """)
        self.radarr.movies.return_value = []
        self.radarr.movie.return_value = None
        self.sab.poll.return_value = "SABnzbd downloads are paused"
        self.tick(PASS_RECHECK_SECONDS - 1)
        self.radarr.movies.assert_not_called()
        self.tick(1)
        self.radarr.movies.assert_called_once()
        self.assertEqual([entry.args for entry in self.radarr.movie.call_args_list], [(3,), (4,), (5,), (6,)])
        self.radarr.releases.assert_not_called()
        self.radarr.override.assert_not_called()

        with self.database() as scan:
            for mode, total in (("upgrade", 3), ("recovery", 4)):
                report = json_report(scan.db, mode)["passes"][0]
                self.assertEqual((report["total"], report["processed"], report["removed"]), (total, total, total))
                self.assertEqual((report["remaining"], report["outstanding"], report["needs_review"]), (0, 0, 0))
                self.assertEqual((report["successful"], report["status"]), (1, "complete"))
                self.assertEqual(len(json_report(scan.db, mode, outcome="removed")["passes"][0]["movies"]), total)
                self.assertEqual(json_report(scan.db, mode, unsuccessful=True)["passes"][0]["movies"], [])
                self.assertTrue(all(row["category"] == "removed" for row in report["movies"]))
            self.assertIsNone(scan.next_movie())
            details = json_report(scan.db, "recovery", movie_id=4)["passes"][0]["movies"][0]
            self.assertEqual(details["outcome"], "post_processing_failed")
            self.assertEqual(details["original_filename"], "Failed movie.mkv")
            self.assertEqual(details["searches"][0]["outcome"], "candidate_selected")
            self.assertEqual(details["attempts"][0]["detail"], "Historical unpack failure")
            self.assertEqual(dashboard_downloads(scan.db)[0]["download_id"], "SAB_QUEUED")
        html = (self.config.report_dir / "progress.html").read_text()
        self.assertNotIn("4 removed from Radarr", html)
        self.assertIn("Recovery Pass 1 · Removed from Radarr", html)
        self.assertIn("api/v1/movies/6/attempts?mode=recovery&amp;pass_id=1", html)
        self.assertNotIn("SAB_QUEUED", html)

        event = self.event("SAB_QUEUED", movie=6, event_id=4, kind="downloadFailed", message="Missing articles")
        self.radarr.download_history.return_value = [event]
        self.tick(60, mode="upgrade")
        self.assertEqual(self.attempt_states()[-1], ("recovery", "articles_unavailable", "SAB_QUEUED", None))
        with self.database() as scan:
            queued = json_report(scan.db, "recovery", movie_id=6)["passes"][0]["movies"][0]
            self.assertEqual(queued["category"], "removed")
            self.assertEqual(queued["outcome"], "Grab recorded before submission")
            self.assertIn("queued: Radarr confirmed the grab", [e["detail"] for e in queued["attempts"][0]["evidence"]])
        self.radarr.movies.assert_called_once()
        self.radarr.releases.assert_not_called()

    def test_removed_movie_can_still_receive_an_import_confirmation_for_its_submission(self):
        self.initialize()
        self.tick()
        self.radarr.override.assert_called_once()
        self.radarr.movies.return_value = []
        self.radarr.movie.return_value = None
        self.radarr.movie_history.return_value = [self.grab()]
        self.radarr.download_history.return_value = [self.event()]
        self.tick(PASS_RECHECK_SECONDS)
        self.assertEqual(self.attempt_states(), [("recovery", "download_succeeded", "SAB_1", 3)])
        self.radarr.override.assert_called_once()
        with self.database() as scan:
            details = json_report(scan.db, "recovery", movie_id=3)["passes"][0]["movies"][0]
            self.assertEqual((details["category"], details["import_verification"]), ("removed", "intended_movie"))
            self.assertEqual(details["outcome"], "Grab recorded before submission")

    def test_library_absence_needs_confirmation_and_missing_media_is_not_removal(self):
        self.initialize()
        self.sab.poll.return_value = "SABnzbd downloads are paused"
        self.radarr.movies.side_effect = requests.Timeout
        self.tick()
        self.radarr.movie.assert_not_called()
        self.radarr.movies.side_effect = None
        self.radarr.movies.return_value = []
        self.radarr.movie.side_effect = requests.HTTPError
        self.tick(60)
        with self.database() as scan:
            self.assertEqual(recovery_status(scan.db, 1)["removed"], 0)
            self.assertTrue(scan.library_size_check_due())

        self.radarr.movie.side_effect = None
        self.radarr.movie.return_value = dict(self.movie, hasFile=False)
        self.tick(60)
        with self.database() as scan:
            self.assertEqual(recovery_status(scan.db, 1)["removed"], 0)
        self.radarr.movie.reset_mock()
        self.radarr.movies.return_value = [dict(self.movie, hasFile=False)]
        self.tick(PASS_RECHECK_SECONDS)
        self.radarr.movie.assert_not_called()
        with self.database() as scan:
            self.assertEqual(recovery_status(scan.db, 1)["remaining"], 1)
            self.assertEqual(recovery_status(scan.db, 1)["removed"], 0)

    def test_preview_reads_existing_database_before_removal_schema_is_initialized(self):
        self.initialize()
        with self.database() as scan, scan.db:
            scan.db.execute("DROP TABLE library_removals")
        database = self.config.state_dir / "rescanarr.sqlite3"
        before = database.read_bytes()
        with open_report(self.config.state_dir, self.config.radarr_url) as db:
            self.assertEqual(json_report(db, "recovery")["passes"][0]["removed"], 0)
        self.tick(execution="preview")
        self.assertEqual(database.read_bytes(), before)

    def test_search_only_keeps_budget_then_active_searches_and_submits(self):
        self.initialize()
        self.tick(execution="search-only")
        self.radarr.override.assert_not_called()
        with self.database() as scan:
            self.assertEqual(tuple(scan.db.execute("SELECT state,attempts FROM recovery_movies").fetchone()),
                             ("pending", 0))
            self.assertEqual(scan.db.execute("SELECT count(*) FROM download_attempts").fetchone()[0], 0)
            self.assertEqual(scan.db.execute("SELECT outcome FROM diagnostics").fetchone()[0], "eligible_candidate")
        self.tick(899)
        self.radarr.override.assert_not_called()
        self.tick(1)
        self.radarr.override.assert_called_once()
        self.assertEqual(self.radarr.releases.call_count, 2)

    def test_lost_response_mode_switch_and_late_import_keep_submitting_policy(self):
        self.initialize()
        self.radarr.override.side_effect = requests.Timeout("fixture-secret")
        self.tick(allow_radarr_retries=True)
        self.tick(901, mode="upgrade", execution="search-only")
        self.assertEqual(self.attempt_states(), [("recovery", "submission_unknown", None, None)])
        self.radarr.movie_history.return_value = [self.grab()]
        self.radarr.download_history.return_value = [self.event()]
        self.tick(60, mode="upgrade")
        self.assertEqual(self.attempt_states(), [("recovery", "download_succeeded", "SAB_1", 3)])
        self.tick(60)
        self.radarr.override.assert_called_once()
        self.radarr.grab.assert_not_called()
        with self.database() as scan:
            row = scan.db.execute("SELECT native_retries FROM download_attempts").fetchone()
            self.assertEqual(row[0], 1)
            self.assertEqual(recovery_status(scan.db, 1)["successful"], 1)

    def test_wrong_movie_import_and_finite_pass_with_explicit_next_snapshot(self):
        self.initialize()
        self.tick()
        self.radarr.movie_history.return_value = [self.grab()]
        self.radarr.download_history.return_value = [self.event(movie=99)]
        self.tick(60)
        self.assertEqual(self.attempt_states(), [("recovery", "imported_elsewhere", "SAB_1", 99)])
        self.tick(4000)
        self.radarr.override.assert_called_once()
        self.radarr.movie_history.return_value = []
        self.radarr.download_history.return_value = []
        self.assertEqual(self.initialize(), 2)
        self.tick(60)
        self.assertEqual(self.radarr.override.call_count, 2)
        with self.database() as scan:
            report = json_report(scan.db, "recovery")
            self.assertEqual([entry["pass_id"] for entry in report["passes"]], [2, 1])
            self.assertEqual(report["passes"][1]["movies"][0]["category"], "incorrect_movie_import")

    def test_three_fallbacks_and_cross_mode_canonical_suppression(self):
        self.initialize()
        self.radarr.releases.return_value = [release("original"), release("second", 105), release("third", 101),
                                             release("fourth", 100)]
        response = requests.Response()
        response.status_code = 410
        response._content = b"NZB no longer available"
        self.radarr.override.side_effect = requests.HTTPError(response=response)
        self.tick()
        self.tick(60)
        self.tick(60)
        self.tick(60)
        self.assertEqual(self.radarr.override.call_count, 3)
        self.assertEqual([row[1] for row in self.attempt_states()], ["nzb_unavailable"] * 3)
        self.movie["monitored"] = True
        self.radarr.releases.return_value = [release("original")]
        self.tick(60, mode="upgrade")
        self.radarr.grab.assert_not_called()
        with self.database() as scan:
            report = json_report(scan.db, "upgrade")
            search = report["passes"][0]["movies"][0]["searches"][0]
            self.assertEqual(search["outcome"], "exhausted_eligible_candidates")
            self.assertIn("previously_attempted", search["candidates"][0]["reasons"])

    def test_native_retry_keeps_first_chance_and_uses_replacement_receipt(self):
        self.initialize()
        self.tick(allow_radarr_retries=True)
        self.radarr.movie_history.return_value = [self.grab()]
        self.radarr.download_history.return_value = [
            self.event(kind="downloadFailed", message="Repair failed, not enough repair blocks")]
        self.tick(60, mode="upgrade", execution="search-only")
        self.radarr.active_searches.return_value = {3}
        self.tick(900)
        self.radarr.override.assert_called_once()
        self.radarr.active_searches.return_value = set()
        self.radarr.movie_history.return_value = [self.grab(), self.event("native", event_id=5)]
        self.tick(60)
        with self.database() as scan:
            row = scan.db.execute("SELECT outcome FROM recovery_movies").fetchone()
            self.assertEqual(row[0], "radarr_download_succeeded")
        self.radarr.override.assert_called_once()

    def test_late_import_resolves_completed_no_candidate_only_with_installed_file(self):
        self.initialize()
        self.radarr.releases.return_value = []
        self.tick()
        with self.database() as scan:
            self.assertIsNotNone(scan.db.execute("SELECT completed_at FROM recovery_passes").fetchone()[0])
        def history(path, **query):
            if path == "history/since":
                return [dict(self.event("later", fileId=18),
                             date="2027-01-15T10:00:00+00:00")]
            return self.get(path, **query)
        self.radarr.get.side_effect = history
        self.tick(900, mode="upgrade", execution="search-only")
        with self.database() as scan:
            self.assertEqual(recovery_status(scan.db, 1)["successful"], 0)
        self.movie["movieFileId"] = 18
        self.tick(900)
        with self.database() as scan:
            self.assertEqual(recovery_status(scan.db, 1)["successful"], 1)
        self.radarr.override.assert_not_called()

    def test_manual_import_after_failed_download_survives_restart_without_outcome_files(self):
        self.initialize()
        self.tick()
        self.radarr.movie_history.return_value = [self.grab()]
        self.radarr.download_history.return_value = [self.event(kind="downloadFailed", message="Unpacking failed")]
        self.tick(60)
        outcomes = self.config.report_dir / "outcomes"
        self.assertFalse(outcomes.exists())
        with self.database() as scan:
            before = json_report(scan.db, "recovery")["passes"][0]["movies"][0]
            self.assertEqual(before["outcome"], "post_processing_failed")
            self.assertEqual(before["attempts"][0]["download_id"], "SAB_1")
            self.assertEqual(before["original_filename"], CURRENT["relativePath"])

        import_time = datetime.fromtimestamp(self.now.return_value + 120, timezone.utc).isoformat()
        manual = dict(self.event("MANUAL_NZB", fileId=18), date=import_time)

        def history(path, **query):
            return [manual] if path == "history/since" else self.get(path, **query)

        self.movie["movieFileId"] = 18
        self.radarr.get.side_effect = history
        self.tick(900, mode="upgrade", execution="search-only")
        self.tick(60)
        self.radarr.override.assert_called_once()
        self.assertFalse(outcomes.exists())
        with self.database() as scan:
            report = json_report(scan.db, "recovery")["passes"][0]
            after = report["movies"][0]
            self.assertEqual(report["successful"], 1)
            self.assertEqual(after["outcome"], "radarr_download_succeeded")
            self.assertEqual(after["import_verification"], "intended_movie")
            self.assertEqual(after["attempts"], before["attempts"])
            self.assertEqual(after["original_filename"], before["original_filename"])
            self.assertEqual(after["native_retry_history"][-1]["download_id"], "MANUAL_NZB")

    def test_worker_leaves_existing_outcome_files_in_place(self):
        self.initialize()
        legacy = self.config.report_dir / "outcomes" / "failed" / "Movie.nfo"
        legacy.parent.mkdir(parents=True)
        legacy.write_bytes(b"existing outcome")
        self.radarr.releases.return_value = []
        self.tick()
        self.tick(60)
        self.assertEqual(legacy.read_bytes(), b"existing outcome")
        self.assertEqual(list(legacy.parent.parent.rglob("*.nfo")), [legacy])

    def test_queue_failure_waits_for_a_specific_sab_reason_before_fallback(self):
        self.initialize()
        self.tick()
        self.radarr.movie_history.return_value = [self.grab()]
        self.radarr.queue_items.return_value = [{"movieId": 3, "downloadId": "SAB_1", "status": "failed",
                                                 "statusMessages": [{"title": "Job failed"}]}]
        self.tick(60)
        self.assertEqual(self.attempt_states()[0][1], "failure_pending")
        self.sab.failure_detail.return_value = "Repair failed, not enough repair blocks"
        self.radarr.queue_items.return_value = []
        self.radarr.download_history.return_value = [self.event(kind="downloadFailed", message="Job failed")]
        self.radarr.releases.return_value = [release("original"), release("fallback", 103)]
        self.tick(60)
        self.assertEqual(self.attempt_states()[0][1], "articles_unavailable")
        self.assertEqual(self.radarr.override.call_args.args[1]["title"], "fallback")
        with self.database() as scan:
            movie = json_report(scan.db, "recovery")["passes"][0]["movies"][0]
            sources = {row["source"] for row in movie["attempts"][0]["evidence"]}
            self.assertEqual(sources, {"radarr_submission", "radarr_grab_history", "radarr_queue",
                                       "radarr_failure_history", "sabnzbd_history"})

    def test_wrong_title_parse_uses_the_next_candidate(self):
        self.initialize()
        self.radarr.releases.return_value = [release("wrong", 111), release("right", 110)]
        def parse(path, **query):
            if path == "parse" and query["title"] == "wrong":
                return {"movie": {"id": 99}}
            return self.get(path, **query)
        self.radarr.get.side_effect = parse
        self.tick()
        self.assertEqual(self.radarr.override.call_args.args[1]["title"], "right")
        with self.database() as scan:
            record = json_report(scan.db, "recovery")["passes"][0]["movies"][0]["searches"][0]
            self.assertIn("independent_title_parse_mismatch", record["candidates"][0]["reasons"])
            self.assertEqual(record["selected"]["title"], "right")

    def test_upgrade_search_only_own_timestamp_still_allows_active_upgrade(self):
        self.movie["monitored"] = True
        self.tick(mode="upgrade", execution="search-only")
        self.radarr.grab.assert_not_called()
        from recovery_worker import utc
        self.movie["lastSearchTime"] = utc(self.now.return_value)
        # Eligibility compares to the host calendar, which is earlier than this fixture clock.
        self.tick(60, mode="upgrade")
        self.radarr.grab.assert_called_once()
        self.assertEqual(self.attempt_states()[0][0], "upgrade")

    def test_recent_radarr_grab_without_queue_row_defers_both_policies(self):
        self.initialize()
        self.radarr.movie_history.return_value = [dict(self.grab(), date=None)]
        self.tick()
        self.radarr.override.assert_not_called()
        self.movie["monitored"] = True
        self.tick(60, mode="upgrade")
        self.radarr.grab.assert_not_called()
        self.radarr.movie_history.return_value.append(self.event())
        self.tick(60)
        self.radarr.override.assert_called_once()

    def test_older_ambiguous_attempt_is_reviewed_without_reopening_finished_passes(self):
        self.initialize()
        self.tick()
        self.tick(901)
        self.assertEqual(self.attempt_states()[0][1], "submission_unknown")
        self.assertEqual(self.initialize(), 2)
        self.tick(60)
        self.tick(3600)
        self.radarr.override.assert_called_once()
        with self.database() as scan:
            report = json_report(scan.db, "recovery")
            self.assertEqual([entry["status"] for entry in report["passes"]], ["complete", "complete"])
            self.assertEqual(report["passes"][0]["movies"][0]["category"], "unresolved")

    def test_active_sab_gate_and_queue_recheck(self):
        self.initialize()
        self.sab.poll.return_value = "Paused"
        self.tick()
        self.radarr.releases.assert_not_called()
        self.sab.poll.return_value = None
        self.sab.wait_reason.return_value = "New job"
        self.tick(60)
        self.radarr.releases.assert_called_once()
        self.radarr.override.assert_not_called()
        self.sab.wait_reason.return_value = None
        self.tick(60)
        self.radarr.override.assert_called_once()

    def test_api_routes_filter_redact_and_have_no_mutation(self):
        self.initialize()
        self.radarr.releases.return_value = [
            release(f"Candidate {index} https://fixture.test/?apikey=fixture-secret",
                    approved=False, rejected=True, rejections=["Blocklisted; token=private"])
            for index in range(400)
        ]
        self.tick(execution="search-only")
        with self.database() as scan, scan.db:
            scan.db.execute("UPDATE recovery_movies SET title='Film fixture-secret' WHERE id=3")
        database = self.config.state_dir / "rescanarr.sqlite3"
        before = hashlib.sha256(database.read_bytes()).digest()
        server = Dashboard().serve(0, logging.getLogger("test"),
                                   host="127.0.0.1", config=self.config)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_port}"
        url = base + "/api/v1/movies/3/attempts?mode=recovery&pass_id=1&download=1"
        with urlopen(url, timeout=3) as response:
            raw = response.read()
            self.assertIn("attachment", response.headers["Content-Disposition"])
        self.assertNotIn(b"fixture-secret", raw)
        self.assertNotIn(b"token=private", raw)
        report = json.loads(raw)
        self.assertEqual(report["schema_version"], 1)
        full_movie = report["passes"][0]["movies"][0]
        self.assertEqual(full_movie["searches"][0]["release_count"], 400)
        compact_url = base + "/api/v1/dashboard/outcomes?mode=recovery&pass_id=1"
        with urlopen(compact_url, timeout=3) as response:
            compact = response.read()
        self.assertLess(len(compact), len(raw) // 100)
        self.assertEqual(json.loads(compact), {"movies": [{
            "movie_id": 3, "title": "Film [redacted]", "category": "no_eligible_release",
            "needs_review": False, "attempts": [],
        }]})
        self.assertEqual(full_movie["category"], json.loads(compact)["movies"][0]["category"])
        with urlopen(Request(compact_url, method="HEAD"), timeout=3) as response:
            self.assertEqual(int(response.headers["Content-Length"]), len(compact))
            self.assertEqual(response.read(), b"")
        for query, status in (("mode=recovery", 400), ("mode=recovery&pass_id=1&download=1", 400),
                              ("mode=recovery&pass_id=99", 404)):
            with self.assertRaises(HTTPError) as invalid:
                urlopen(base + "/api/v1/dashboard/outcomes?" + query, timeout=3)
            self.assertEqual(invalid.exception.code, status)
            invalid.exception.close()
        with self.assertRaises(HTTPError) as error:
            urlopen(Request(url, method="POST"), timeout=3)
        error.exception.close()
        self.assertEqual(error.exception.code, 501)
        self.assertEqual(hashlib.sha256(database.read_bytes()).digest(), before)


class MigrationAndRankingTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.source = self.folder / "backup.sqlite3"
        legacy_source(self.source)
        self.scan = self.enterContext(closing(ScanState(self.folder, "http://radarr.test", logging.getLogger())))
        self.destination = self.folder / "rescanarr.sqlite3"

    def test_migration_round_trip_and_reports_preserve_unavailable_facts(self):
        before = self.source.read_bytes()
        self.assertEqual(migrate(self.scan.db, self.source, self.destination), (1, True))
        self.assertEqual(migrate(self.scan.db, self.source, self.destination), (1, False))
        self.assertEqual(self.source.read_bytes(), before)
        self.assertEqual(self.scan.db.execute("SELECT count(*) FROM passes").fetchone()[0], 0)
        pass_data = self.scan.db.execute("SELECT next_at,reconciliation_at FROM recovery_passes").fetchone()
        self.assertEqual(tuple(pass_data), (1798648986, 1798649226))
        report = json_report(self.scan.db, "recovery")
        first = report["passes"][0]["movies"][0]
        self.assertEqual(first["diagnostics_availability"], "historical_candidate_metadata_unavailable")
        self.assertIsNone(first["attempts"][0]["imported_movie_id"])
        self.assertEqual(first["original_filename"], "Movie [original].mkv")
        self.assertEqual((first["movie_id"], first["title"], first["year"], first["outcome"], first["file_score"]),
                         (3, "Movie", 2000, "download_succeeded", 100))
        self.assertFalse((self.folder / "outcomes").exists())
        source = read_source(self.source)
        with closing(ScanState(self.folder, "http://radarr.test", logging.getLogger())) as restarted:
            for table, columns, original in (
                ("recovery_movies", MOVIE_COLUMNS, "movies"),
                ("download_attempts", ATTEMPT_COLUMNS, "recovery"),
                ("recovery_files", ("movie_id", "basename"), "source_files"),
            ):
                rows = restarted.db.execute(f"SELECT {','.join(columns)} FROM {table} ORDER BY 1")
                self.assertEqual([tuple(row) for row in rows], source[original])
            saved = json_report(restarted.db, "recovery")
            self.assertEqual(saved, report)
            attempt = saved["passes"][0]["movies"][0]["attempts"][0]
            self.assertEqual(tuple(attempt[field] for field in ATTEMPT_COLUMNS), source["recovery"][0])

    def test_unknown_source_columns_refused_before_import(self):
        with sqlite3.connect(self.source) as source:
            source.execute("ALTER TABLE recovery ADD COLUMN new_history_field TEXT")
        with self.assertRaisesRegex(ValueError, "unsupported recovery schema"):
            migrate(self.scan.db, self.source, self.destination)
        self.assertEqual(self.scan.db.execute("SELECT count(*) FROM recovery_passes").fetchone()[0], 0)

    def test_migration_rolls_back_partial_write_and_refuses_different_backups(self):
        self.scan.db.executescript("""
            CREATE TRIGGER corrupt_import AFTER INSERT ON recovery_movies
            BEGIN UPDATE recovery_movies SET title='changed' WHERE pass_id=NEW.pass_id AND id=NEW.id; END;
        """)
        with self.assertRaisesRegex(ValueError, "differ"):
            migrate(self.scan.db, self.source, self.destination)
        self.assertEqual(self.scan.db.execute("SELECT count(*) FROM recovery_passes").fetchone()[0], 0)
        self.scan.db.execute("DROP TRIGGER corrupt_import")
        migrate(self.scan.db, self.source, self.destination)
        with sqlite3.connect(self.source) as source:
            source.execute("UPDATE movies SET title='different valid backup' WHERE id=3")
        with self.assertRaisesRegex(ValueError, "already contains"):
            migrate(self.scan.db, self.source, self.destination)

    def test_multiple_rejection_reasons_and_verified_original_priority(self):
        offers = [release("tie", 100, languages=[{"id": 7}]), release("original", 90), release("better", 112),
                  release("blocked", 100, languages=[{"id": 7}], edition="Extended",
                          quality={"quality": {"id": 2}}, rejections=[TIE, "Blocklisted"]),
                  release("language-rejected", 100, languages=[{"id": 7}],
                          rejections=[TIE, "Language Dutch is not wanted in profile"])]
        history = [
            {"id": 1, "date": "2026-12-02", "eventType": "grabbed", "downloadId": "last",
             "data": {"indexerId": 2, "guid": "original"}},
            {"id": 2, "date": "2026-12-03", "eventType": "downloadFolderImported", "downloadId": "last",
             "data": {"fileId": 17}},
        ]
        ranked, details = evaluate("recovery", 3, CURRENT, offers, history)
        self.assertEqual([row["title"] for row, _ in ranked], ["better", "original", "tie"])
        self.assertTrue(details[1]["verified_original"])
        self.assertEqual(details[0]["languages"], [7])
        self.assertEqual(set(details[3]["reasons"]),
                         {"quality_mismatch", "edition_mismatch", "radarr_rejected"})
        self.assertEqual(details[4]["reasons"], ["radarr_rejected"])
        self.assertEqual(classify("Aborted, cannot be completed"), "articles_unavailable")
        self.assertEqual(classify("Unpacking failed"), "post_processing_failed")
        self.assertEqual(classify("Unknown error"), "download_failed")
