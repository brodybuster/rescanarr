import logging
import sqlite3
import tempfile
import unittest
from contextlib import closing
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from unittest.mock import patch

import requests

import app
from progress_report import Dashboard, PostProcessingSnapshot, QueueJob, QueueSnapshot
from reporting import dashboard_outcomes, json_report
from scan_state import ScanState


ENV = {
    "RADARR_URL": "http://radarr:7878",
    "RADARR_API_KEY": "radarr-fixture-secret",
    "RADARR_WEB_URL": "https://radarr.example/radarr",
    "SABNZBD_URL": "http://sabnzbd:8080",
    "SABNZBD_API_KEY": "s" * 32,
    "SABNZBD_WEB_URL": "https://sab.example/sab",
}


class EnvironmentAndDashboardTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(folder)
        self.enterContext(patch.dict("os.environ", ENV, clear=True))
        self.config = app.load_config(self.path)

    def test_env_only_configuration_and_redaction(self):
        self.assertFalse((self.path / "config.yaml").exists())
        self.assertEqual(self.config.radarr_url, ENV["RADARR_URL"])
        self.assertEqual(self.config.radarr_web_url, ENV["RADARR_WEB_URL"])
        self.assertEqual(self.config.state_dir, self.path / "database")
        self.assertEqual(self.config.execution, "preview")
        self.assertEqual(self.config.web_port, 9898)
        self.assertNotIn(ENV["RADARR_API_KEY"], repr(app.config_to_dict(self.config)))
        self.assertNotIn(ENV["SABNZBD_API_KEY"], repr(app.config_to_dict(self.config)))

    def test_queue_and_movie_links_escape_data_and_keep_credentials_off_the_page(self):
        dashboard = Dashboard()
        queue = QueueSnapshot(1800000000, "Pending", 4, False, "0:18:00", (
            QueueJob("<script>alert(1)</script>", "tv", "Downloading", "68", "0:03:00"),
        ))
        self.config.state_dir.mkdir()
        with closing(ScanState(self.config.state_dir, self.config.radarr_url, logging.getLogger("test"))) as scan:
            scan.record_recent_search({"id": 11, "title": "Earlier <movie>", "year": 2026, "titleSlug": "11"},
                                      "No suitable upgrade")
        dashboard.publish(self.config, queue, "Waiting for SABnzbd",
                          next_movie={"title": "The Game", "title_slug": "2649"})
        html = dashboard.page.decode()
        self.assertIn("Showing 1 of 4 jobs", html)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", html)
        self.assertIn("https://radarr.example/radarr/movie/2649", html)
        self.assertIn("https://radarr.example/radarr/activity/queue", html)
        self.assertIn("https://sab.example/sab", html)
        self.assertIn("<h2>Activity</h2>", html)
        self.assertIn('data-activity-tab="searches"', html)
        self.assertIn('data-activity-tab="imports"', html)
        self.assertIn("Earlier &lt;movie&gt; (2026)", html)
        self.assertIn("https://radarr.example/radarr/movie/11", html)
        self.assertIn("No Suitable Upgrade", html)
        self.assertIn('data-activity-tab="downloads"', html)
        self.assertNotIn("<h2>Needs Review</h2>", html)
        self.assertIn("No tracked downloads in upgrade or recovery.", html)
        self.assertIn("No verified upgrade imports recorded yet.", html)
        self.assertIn('<section class="surface pass pass-summary">', html)
        self.assertIn("<h2>Preview</h2>", html)
        self.assertNotIn("<h2>Current Pass</h2>", html)
        self.assertNotIn(ENV["SABNZBD_API_KEY"], html)
        self.assertNotIn(ENV["RADARR_API_KEY"], html)
        self.assertFalse((self.path / "progress.html").exists())

        dashboard.publish(self.config, QueueSnapshot(1800000060, "SABnzbd queue returned HTTP 503"),
                          "Waiting for SABnzbd")
        html = dashboard.page.decode()
        self.assertIn("Queue Unavailable", html)
        self.assertIn("Last Successful Check", html)
        self.assertNotIn("4 jobs", html)

    def test_normal_mode_shows_compact_waiting_state_and_full_pass_details(self):
        dashboard = Dashboard()
        config = replace(self.config, execution="active")
        dashboard.publish(config, None, "Waiting")
        html = dashboard.page.decode()
        self.assertIn('<section class="surface pass pass-summary"><h2>Current Pass</h2>', html)
        self.assertIn("Waiting for the first library snapshot", html)

        self.config.state_dir.mkdir()
        with closing(ScanState(self.config.state_dir, self.config.radarr_url, logging.getLogger("test"))) as scan:
            with scan.db:
                scan.db.execute("INSERT INTO passes VALUES (1,1800000000)")
                rows = [(i, i, f"Fixture {i}", "pending" if i <= 80 else "no_upgrade")
                        for i in range(1, 101)]
                rows.append((101, 101, "Excluded fixture", "skipped"))
                scan.db.executemany("""
                    INSERT INTO movies (pass_id,movie_id,position,title,state,changed_at)
                    VALUES (1,?,?,?,?,1800000000)
                """, rows)
        dashboard.publish(config, None, "Searching", library={
            "library_size": 111, "file_count": 101, "library_checked_at": 1800000060,
            "recovery_pass_id": None, "outside_snapshot": None,
        })
        html = dashboard.page.decode()
        heading = html.split('data-live="page-heading">', 1)[1].split("<nav", 1)[0]
        self.assertRegex(heading, r"Library Progress.*Upgrade · Active.*Upgrade Snapshot Started on .*Radarr Library")
        self.assertNotIn("Upgrade · Active", html.split("</header>", 1)[0])
        card = html.split('<div class="dashboard-slot" data-live="progress">', 1)[1].split('</section>', 1)[0]
        self.assertIn('<section class="surface pass">', card)
        self.assertIn("<h2>Upgrade Pass 1</h2>", card)
        self.assertIn('class="pass-status in_progress">In Progress', card)
        self.assertIn("of 100 eligible movies processed", card)
        self.assertNotIn("Added Since Snapshot", card)
        self.assertNotIn("Snapshot Started", card)
        self.assertIn('max="100" value="20"', card)
        self.assertIn('class="pass-percentage">20.0%', card)
        self.assertIn("1 excluded or skipped", card)

    def test_only_the_active_mode_pass_uses_the_full_card_and_counts_review_movies(self):
        self.config.state_dir.mkdir()
        with closing(ScanState(self.config.state_dir, self.config.radarr_url, logging.getLogger("test"))) as scan:
            with scan.db:
                scan.db.execute("""
                    INSERT INTO recovery_passes (id,snapshotted_at,excluded_no_file) VALUES
                    (1,'2026-12-28T21:30:00Z',0),(2,'2026-12-29T21:30:00Z',0)
                """)
                scan.db.executemany("""
                    INSERT INTO recovery_movies (pass_id,id,title,year,state,outcome) VALUES (2,?,'Fixture',2025,?,?)
                """, [
                    (1, "searched", "download_succeeded"),
                    (2, "searched", "No eligible candidate returned"),
                    (3, "searched", "Grab recorded before submission"),
                    (4, "pending", None),
                    (5, "searched", "download_failed"),
                    (6, "searched", "Eligible candidate"),
                    (7, "skipped", None),
                ])
                scan.db.execute("""
                    INSERT INTO download_attempts
                      (mode,pass_id,id,movie_id,posting,title,indexer,requested_at,previous_event_id,state,updated_at)
                    VALUES ('recovery',2,1,3,'fixture','A release','fixture',1800000000,0,'queued',1800000000)
                """)
        dashboard = Dashboard()
        dashboard.publish(self.config, None, "Waiting")
        self.assertIn('<section class="surface pass pass-summary"><h2>Preview</h2>', dashboard.page.decode())

        for execution, count in (("active", 11), ("preview", 1), ("search-only", None)):
            with self.subTest(execution=execution):
                dashboard.publish(replace(self.config, mode="recovery", execution=execution), None, "Waiting",
                                  library={"library_size": 18, "file_count": 18, "library_checked_at": None,
                                           "recovery_pass_id": 2 if count is not None else 1,
                                           "outside_snapshot": count if count is not None else 11})
                html = dashboard.page.decode()
                card = html.split('<div class="dashboard-slot" data-live="progress">', 1)[1].split('</section>', 1)[0]
                self.assertIn('<section class="surface pass">', card)
                self.assertIn("<h2>Recovery Pass 2</h2>", card)
                self.assertIn('class="pass-status in_progress">In Progress', card)
                self.assertIn('max="7" value="5"', card)
                heading = html.split('data-live="page-heading">', 1)[1].split("<nav", 1)[0]
                self.assertRegex(heading, rf"Library Progress.*Recovery · {execution.title()}.*"
                                          r"Recovery Snapshot Started on .*Radarr Library")
                self.assertNotIn("Snapshot Started", card)
                if count is None:
                    self.assertNotIn("Added Since Snapshot", card)
                else:
                    noun = "Movies" if count == 11 else "Movie"
                    self.assertIn(f"{count} {noun} Added Since Snapshot", card)
                self.assertIn('class="pass-percentage">71.4%', card)
                self.assertIn('<dt>Remaining</dt><dd class="">2</dd>', card)
                self.assertIn('data-report="verified_import" data-pass="recovery:2" aria-label="Verified Imports, 1"', card)
                self.assertIn('data-report="outstanding" data-pass="recovery:2" aria-label="Outstanding Downloads, 1"', card)
                self.assertIn('data-report="needs-review" data-pass="recovery:2" aria-label="Needs Review, 2"', card)
                for href, label in (
                    ("diagnostics?download=1&amp;mode=recovery&amp;pass_id=2", "Full History"),
                    ("unsuccessful?download=1&amp;mode=recovery&amp;pass_id=2", "Failed History"),
                    ("passes?mode=recovery&amp;pass_id=2", "Summary"),
                ):
                    self.assertIn(f'href="api/v1/{href}" target="_blank" rel="noopener noreferrer">{label}</a>', html)
                self.assertIn('<template id="history-pass-recovery:1"><section class="surface pass">', html)
                self.assertNotIn('<template id="history-pass-recovery:2">', html)
                self.assertIn("Recovery Snapshot Started on <time", html.split('id="history-pass-recovery:1"')[1])
                self.assertIn("No recovery searches recorded yet.", html)
                self.assertIn("No verified recovery imports recorded yet.", html)

    def test_mode_specific_activity_includes_historical_recovery_and_cross_mode_downloads(self):
        self.config.state_dir.mkdir()
        with closing(ScanState(self.config.state_dir, self.config.radarr_url, logging.getLogger("test"))) as scan:
            with scan.db:
                scan.db.executescript("""
                    INSERT INTO passes VALUES (1,1800000000);
                    INSERT INTO movies (pass_id,movie_id,position,title,title_slug,state,detail,changed_at) VALUES
                      (1,1,1,'Upgrade imported','up-import','imported','Radarr confirmed the import',1800000100),
                      (1,2,2,'Upgrade outstanding','up-wait','grab_confirmed','Waiting',1800000101),
                      (1,3,3,'Upgrade failure',NULL,'failed','Failure evidence',1800000102);
                    INSERT INTO recovery_passes (id,snapshotted_at,excluded_no_file) VALUES
                      (1,'2027-01-15T08:00:00Z',0),(2,'2027-01-15T08:00:00Z',0);
                    INSERT INTO recovery_migration VALUES (1,'fixture',1,'[]');
                    INSERT INTO recovery_movies (pass_id,id,title,year,state,outcome,release_count,checked_at) VALUES
                      (1,10,'Migrated confirmed',2025,'searched','download_succeeded',3,'2027-01-15T08:00:00Z'),
                      (1,11,'Migrated unverified',2025,'searched','download_succeeded',1,'2027-01-15T08:00:00Z'),
                      (1,12,'Recovery outstanding',2025,'searched','Grab recorded before submission',2,'2027-01-15T08:00:00Z'),
                      (1,15,'Migrated later import',2025,'searched','radarr_download_succeeded',3,'2027-01-15T09:00:00Z'),
                      (2,13,'Manual recovery import',2025,'searched','radarr_download_succeeded',NULL,NULL),
                      (2,14,'Recovery failure',2025,'searched','post_processing_failed',1,'2027-01-15T08:00:00Z');
                    INSERT INTO retry_events (pass_id,movie_id,recorded_at,state,detail,download_id) VALUES
                      (2,13,1800000140,'searched','radarr_download_succeeded','MANUAL_FIXTURE');
                    INSERT INTO diagnostics (mode,pass_id,movie_id,execution,searched_at,outcome,data) VALUES
                      ('upgrade',1,1,'active',1800000299,'candidate_selected','{}'),
                      ('recovery',2,14,'active',1800000300,'candidate_selected','{}'),
                      ('recovery',2,14,'active',1800000301,'search_api_failure','{}'),
                      ('recovery',1,11,'active',1800000302,'candidate_selected','{}');
                    INSERT INTO download_attempts
                      (mode,pass_id,id,movie_id,posting,title,indexer,requested_at,previous_event_id,state,detail,
                       updated_at,download_id,imported_movie_id) VALUES
                      ('upgrade',1,2,2,'up-2','Upgrade release','Fixture',1800000040,0,'queued',
                       'Waiting',1800000101,'UP_FIXTURE',NULL),
                      ('recovery',1,1,10,'rec-10','Recovery release','Fixture',1800000040,0,'download_succeeded',
                       'Matching Radarr import event',1800000100,'REC_CONFIRMED',NULL),
                      ('recovery',1,2,11,'rec-11','Unverified release','Fixture',1800000040,0,'download_succeeded',
                       'SABnzbd completion reported by Radarr',1800000100,'REC_UNVERIFIED',NULL),
                      ('recovery',1,3,12,'rec-12','Recovery release','Fixture',1800000040,0,'awaiting_import',
                       'Waiting for verification',1800000101,'REC_OUTSTANDING',NULL),
                      ('recovery',2,1,14,'rec-14','Recovery release','Fixture',1800000040,0,'post_processing_failed',
                       'Unpack failed',1800000120,'REC_FAILED',NULL);
                """)
            scan.record_recent_search({"id": 1, "title": "Upgrade search"}, "Suitable release found")
            with scan.db:
                scan.db.execute("UPDATE recent_searches SET searched_at=1800000300")
            for mode, failed_id in (("upgrade", 3), ("recovery", 14)):
                result = json_report(scan.db, mode)
                review_ids = [movie["movie_id"] for entry in result["passes"]
                              for movie in entry["movies"] if movie["needs_review"]]
                self.assertEqual(review_ids, [failed_id])
                for entry in result["passes"]:
                    with self.subTest(mode=mode, pass_id=entry["pass_id"]):
                        expected = [dict(movie_id=movie["movie_id"], title=movie["title"],
                                         category=movie["category"], needs_review=movie["needs_review"],
                                         attempts=[{key: attempt[key] for key in ("id", "title", "state")}
                                                   for attempt in movie["attempts"]])
                                    for movie in entry["movies"] if movie["category"] != "search_pending"]
                        self.assertEqual(dashboard_outcomes(scan.db, mode, entry["pass_id"]), {"movies": expected})

        dashboard = Dashboard()
        for mode in ("upgrade", "recovery"):
            with self.subTest(mode=mode):
                dashboard.publish(replace(self.config, mode=mode), None, "Waiting")
                html = dashboard.page.decode()
                _, searches, downloads, imports = html.split('<div id="activity-')
                self.assertIn("<h2>Pass Reports</h2>", html)
                self.assertNotIn("<h2>Needs Review</h2>", html)
                self.assertIn("Upgrade outstanding", downloads)
                self.assertIn("Recovery outstanding", downloads)
                self.assertIn('<span class="outcome-tag warning-text">Queued for Download</span><time>', downloads)
                self.assertIn("Upgrade Pass 1", downloads)
                self.assertIn("Recovery Pass 1", downloads)
                self.assertIn('href="radarr/movie/12" target="_blank"', downloads)
                self.assertIn('href="api/v1/movies/12/attempts?mode=recovery&amp;pass_id=1" '
                              'target="_blank" rel="noopener noreferrer" '
                              'aria-label="Details for Recovery outstanding (2025)">Details</a>', downloads)
                self.assertIn(">Details</a>", imports)
                self.assertIn(">Details</a>", searches)
                self.assertNotIn("REC_OUTSTANDING", downloads)
                if mode == "recovery":
                    self.assertIn("Saved Recovery Check", searches)
                    self.assertEqual(searches.count(">Recovery failure (2025) "), 1)
                    self.assertIn('<span class="outcome-tag warning-text">Candidate Selected</span><time>', searches)
                    self.assertIn('<span class="outcome-tag neutral">Search API Failure</span><time>', searches)
                    self.assertNotIn("Upgrade search", searches)
                    self.assertIn("Migrated confirmed", imports)
                    self.assertIn("Manual recovery import", imports)
                    self.assertIn("Migrated later import", imports)
                    self.assertIn("Later Radarr Import", imports)
                    self.assertNotIn("Migrated later import", searches)
                    self.assertNotIn("Migrated unverified", imports)
                    self.assertNotIn("Upgrade imported", imports)
                else:
                    self.assertIn('href="api/v1/movies/1/attempts?mode=upgrade&amp;pass_id=1" '
                                  'target="_blank" rel="noopener noreferrer" '
                                  'aria-label="Details for Upgrade search">Details</a>', searches)
                    self.assertIn('<span class="outcome-tag warning-text">Suitable Release Found</span><time>', searches)
                    self.assertNotIn("Saved Recovery Check", searches)
                    self.assertIn("Upgrade imported", imports)
                    self.assertNotIn("Migrated confirmed", imports)

    def test_recovery_eta_waits_for_ten_distinct_verified_imports_from_the_current_pass(self):
        self.config.state_dir.mkdir()
        config = replace(self.config, mode="recovery", execution="active")
        dashboard = Dashboard()
        attempts = """
            INSERT INTO download_attempts
                (mode,pass_id,id,movie_id,posting,title,indexer,requested_at,previous_event_id,state,detail,
                 updated_at,imported_movie_id)
            VALUES (?,?,?, ?,?,'Release','Fixture',?,0,?,?,?,?)
        """
        with closing(ScanState(self.config.state_dir, self.config.radarr_url, logging.getLogger("test"))) as scan:
            with scan.db:
                scan.db.executescript("""
                    INSERT INTO passes VALUES (1,1800000000);
                    INSERT INTO recovery_passes (id,snapshotted_at,excluded_no_file)
                        VALUES (1,'2026-12-29T21:30:00Z',0),(2,'2026-12-30T21:30:00Z',0);
                    UPDATE recovery_passes SET completed_at=1800000000 WHERE id=1;
                    INSERT INTO recovery_movies (pass_id,id,title,year,state,outcome)
                        VALUES (1,1,'Older Import',2025,'searched','download_succeeded'),
                               (2,11,'Pending',2025,'pending',NULL),
                               (2,12,'Queued',2025,'searched','Grab recorded before submission'),
                               (2,13,'Manual Import',2025,'searched','radarr_download_succeeded');
                """)
                scan.db.executemany("""
                    INSERT INTO recovery_movies (pass_id,id,title,year,state,outcome)
                        VALUES (2,?,'Fixture',2025,'searched','download_succeeded')
                """, [(i,) for i in (*range(1, 11), 14, 15, 16)])
                scan.db.executemany(attempts, [
                    ("recovery", 2, i, i, str(i), 1800000000, "download_succeeded",
                     "Matching Radarr import event", 1800000600, None)
                    for i in range(1, 10)
                ])
                scan.db.executemany(attempts, [
                    ("recovery", 2, 20, 1, "duplicate", 1800000000, "download_succeeded", "", 1800000200, 1),
                    ("recovery", 2, 21, 12, "queued", 1800000000, "queued", "", 1800000600, None),
                    ("recovery", 2, 22, 13, "manual", 1800000000, "download_succeeded", "", 1800000600, 13),
                    ("recovery", 2, 23, 14, "unverified", 1800000000, "download_succeeded",
                     "SABnzbd completion reported by Radarr", 1800000600, None),
                    ("recovery", 2, 24, 15, "bad-time", 1800000600, "download_succeeded", "", 1800000000, 15),
                    ("recovery", 2, 25, 16, "wrong-movie", 1800000000, "download_succeeded", "", 1800000600, 17),
                    ("recovery", 1, 1, 1, "old-pass", 1800000000, "download_succeeded", "", 1800000600, 1),
                    ("upgrade", 2, 1, 10, "upgrade", 1800000000, "download_succeeded", "", 1800000600, 10),
                ])
            dashboard.publish(config, None, "Waiting")
            self.assertIn("Calculating… (9 of 10 Timed Imports)", dashboard.page.decode())

            with scan.db:
                scan.db.execute(attempts, ("recovery", 2, 10, 10, "tenth", 1800000000,
                                           "download_succeeded", "", 1800018000, 10))
            with patch("progress_report.time.time", return_value=1800020040):
                dashboard.publish(config, None, "Waiting")
            expected = datetime.fromtimestamp(1800021240).astimezone().isoformat()
            self.assertIn(f'Estimated Completion <strong><time datetime="{expected}">', dashboard.page.decode())
            self.assertNotIn("Calculating…", dashboard.page.decode())

            for inactive in (replace(config, execution="preview"), replace(config, execution="search-only"),
                             replace(config, mode="upgrade")):
                with self.subTest(mode=inactive.mode, execution=inactive.execution):
                    dashboard.publish(inactive, None, "Waiting")
                    self.assertNotIn("Estimated Completion", dashboard.page.decode())
            with scan.db:
                scan.db.execute("UPDATE recovery_passes SET completed_at=1800020040 WHERE id=2")
            dashboard.publish(config, None, "Waiting")
            self.assertNotIn("Estimated Completion", dashboard.page.decode())

    def test_post_processing_status_and_jobs_have_their_own_panel(self):
        dashboard = Dashboard()
        queue = QueueSnapshot(1800000000, "SABnzbd downloads are paused", total=0, paused=True)
        post_processing = PostProcessingSnapshot(1800000001, 4, (
            QueueJob("Current <movie>", "movies", "Extracting", None, ""),
        ))
        dashboard.publish(self.config, queue, "Waiting", post_processing=post_processing)
        html = dashboard.page.decode()
        self.assertIn("<strong>0 jobs</strong>", html)
        self.assertNotIn("Download queue is empty", html)
        self.assertIn("<h3>Post-Processing</h3>", html)
        self.assertIn("Current &lt;movie&gt;", html)
        self.assertIn("Extracting", html)
        self.assertIn('<div class="queue-note">Showing 1 of 4 jobs</div>', html)
        self.assertIn("Last Checked", html)
        self.assertNotIn("Checked", html.split('class="post-processing"', 1)[1].split("</section>", 1)[0])

        dashboard.publish(self.config, queue, "Waiting", post_processing=PostProcessingSnapshot(1800000060, None))
        html = dashboard.page.decode()
        self.assertIn("Post-processing queue unavailable.", html)
        self.assertNotIn("Checked", html.split('class="post-processing"', 1)[1].split("</section>", 1)[0])

        dashboard.publish(self.config, queue, "Waiting", post_processing=PostProcessingSnapshot(1800000060, 0))
        self.assertIn('<span class="section-count">0 jobs</span>', dashboard.page.decode())

    def test_queue_renders_filenames_above_progress_and_hides_only_movie_category(self):
        dashboard = Dashboard()
        filename = "Long.Release." + "filename." * 22 + "End.mkv"
        downloading = QueueJob(filename, "movies", "Downloading", 68, "0:03:00")
        queued = QueueJob("Another title", "tv", "Queued", None, "")
        extracting = QueueJob("Completed download", "movies", "Extracting", None, "")
        dashboard.publish(self.config,
                          QueueSnapshot(1800000000, "Busy", total=2, jobs=(downloading, queued)),
                          "Waiting", post_processing=PostProcessingSnapshot(1800000001, 2, (extracting, queued)))
        html = dashboard.page.decode()
        self.assertIn(f'<strong class="job-title">{filename}</strong><div class="job-meta">'
                      '<div class="job-progress"><progress max="100" value="68"', html)
        self.assertIn('<span>68% · 0:03:00</span>', html)
        self.assertNotIn('<span class="job-category">movies</span>', html)
        self.assertIn('<strong class="job-title">Completed download</strong><div class="job-meta">'
                      '<span class="queued">Extracting</span></div>', html)
        self.assertEqual(html.count('<span class="job-category">tv</span>'), 2)
        self.assertEqual(html.count('<span class="queued">Queued</span>'), 2)

    def test_web_server_serves_progress_and_does_not_serve_config_files(self):
        (self.path / "config.yaml").write_text("private-host-settings")
        dashboard = Dashboard()
        dashboard.publish(self.config, None, "Preview")
        server = dashboard.serve(0, logging.getLogger("test"), host="127.0.0.1")
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_port}"
        with urlopen(base + "/", timeout=3) as response:
            self.assertIn(b"Preview", response.read())
            self.assertEqual(response.headers["Cache-Control"], "no-store")
        with urlopen(Request(base + "/progress.html", method="HEAD"), timeout=3) as response:
            self.assertEqual(response.read(), b"")
        for path in ("/config.yaml", "/database/rescanarr.sqlite3", "/logs/", "/%2e%2e/config.yaml"):
            with self.assertRaises(HTTPError) as error:
                urlopen(base + path, timeout=3)
            self.assertEqual(error.exception.code, 404)
            error.exception.close()

    def test_radarr_movie_links_resolve_internal_ids_with_the_public_web_url(self):
        server = Dashboard().serve(0, logging.getLogger("test"), host="127.0.0.1", config=self.config,
                                   movie_slug_lookup=app.lookup_radarr_movie_slug)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_port}/radarr/movie/"
        with patch.object(app.RadarrClient, "movie", side_effect=[{"titleSlug": "slug with spaces"}, None,
                                                                 requests.Timeout("private fixture")]) as lookup:
            response = requests.get(base + "12", allow_redirects=False, timeout=3)
            self.assertEqual(response.status_code, 302)
            self.assertEqual(response.headers["Location"], "https://radarr.example/radarr/movie/slug%20with%20spaces")
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            lookup.assert_called_once_with(12)
            self.assertEqual(requests.get(base + "13", timeout=3).status_code, 404)
            unavailable = requests.get(base + "14", timeout=3)
            self.assertEqual(unavailable.status_code, 502)
            self.assertNotIn("private fixture", unavailable.text)
            self.assertEqual(requests.get(base + "invalid", timeout=3).status_code, 404)
            self.assertEqual(lookup.call_count, 3)

    def test_listener_never_serves_a_saved_progress_symlink(self):
        private = self.path / "secret.txt"
        private.write_text("private-host-settings")
        (self.path / "progress.html").symlink_to(private)
        server = Dashboard().serve(0, logging.getLogger("test"), host="127.0.0.1")
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        with urlopen(f"http://127.0.0.1:{server.server_port}/progress.html", timeout=3) as response:
            self.assertIn(b"Waiting for the first worker update", response.read())

    def test_pre_unification_database_requires_fresh_appdata(self):
        directory = self.config.state_dir
        directory.mkdir()
        with sqlite3.connect(directory / "rescanarr.sqlite3") as db:
            db.execute("CREATE TABLE worker (id INTEGER)")
        with self.assertRaisesRegex(ValueError, "fresh appdata"):
            ScanState(directory, self.config.radarr_url, logging.getLogger("test"))
