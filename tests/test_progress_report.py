import logging
import sqlite3
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from unittest.mock import patch

import app
from progress_report import Dashboard, PostProcessingSnapshot, QueueJob, QueueSnapshot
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
        dashboard.publish(self.config, queue, "Waiting for SABnzbd",
                          next_movie={"title": "The Game", "title_slug": "2649"}, searches=[
                              {"title": "Earlier <movie>", "year": 2026, "title_slug": "11",
                               "result": "No suitable upgrade", "searched_at": 1799999900},
                          ])
        html = dashboard.page.decode()
        self.assertIn("Showing 1 of 4 jobs", html)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", html)
        self.assertIn("https://radarr.example/radarr/movie/2649", html)
        self.assertIn("https://radarr.example/radarr/activity/queue", html)
        self.assertIn("https://sab.example/sab", html)
        self.assertIn("<h2>Rescanarr recent imports</h2>", html)
        self.assertIn("<h2>Rescanarr last 10 searches</h2>", html)
        self.assertIn("Earlier &lt;movie&gt; (2026)", html)
        self.assertIn("https://radarr.example/radarr/movie/11", html)
        self.assertIn("No suitable upgrade", html)
        self.assertIn("<h2>Rescanarr downloads</h2>", html)
        self.assertIn("<h2>Needs Review</h2>", html)
        self.assertIn('<section class="surface pass pass-summary">', html)
        self.assertIn("<h2>Preview</h2>", html)
        self.assertNotIn("<h2>Current pass</h2>", html)
        self.assertNotIn(ENV["SABNZBD_API_KEY"], html)
        self.assertNotIn(ENV["RADARR_API_KEY"], html)
        self.assertFalse((self.path / "progress.html").exists())

        dashboard.publish(self.config, QueueSnapshot(1800000060, "SABnzbd queue returned HTTP 503"),
                          "Waiting for SABnzbd")
        html = dashboard.page.decode()
        self.assertIn("Queue unavailable", html)
        self.assertIn("Last successful check", html)
        self.assertNotIn("4 jobs", html)

    def test_normal_mode_shows_compact_waiting_state_and_full_pass_details(self):
        dashboard = Dashboard()
        config = replace(self.config, execution="active")
        dashboard.publish(config, None, "Waiting")
        html = dashboard.page.decode()
        self.assertIn('<section class="surface pass pass-summary"><h2>Current pass</h2>', html)
        self.assertIn("Waiting for the first library snapshot", html)

        dashboard.publish(config, None, "Searching", latest={"id": 1, "started_at": 1800000000},
                          counts={"pending": 80, "no_upgrade": 20})
        html = dashboard.page.decode()
        self.assertIn('<section class="surface pass"><h2>Current pass</h2>', html)
        self.assertIn("of 100 eligible movies processed", html)
        self.assertIn('max="100" value="20"', html)

    def test_post_processing_status_and_jobs_have_their_own_panel(self):
        dashboard = Dashboard()
        queue = QueueSnapshot(1800000000, "SABnzbd downloads are paused", total=0, paused=True)
        post_processing = PostProcessingSnapshot(1800000001, 4, (
            QueueJob("Current <movie>", "movies", "Extracting", None, ""),
        ))
        dashboard.publish(self.config, queue, "Waiting", post_processing=post_processing)
        html = dashboard.page.decode()
        self.assertIn("Download queue is empty", html)
        self.assertIn("Post-processing", html)
        self.assertIn("Current &lt;movie&gt;", html)
        self.assertIn("Extracting", html)
        self.assertIn("Showing 1 of 4 jobs", html)

        dashboard.publish(self.config, queue, "Waiting", post_processing=PostProcessingSnapshot(1800000060, 0))
        self.assertIn("Post-processing queue is empty", dashboard.page.decode())

    def test_queue_filenames_are_rendered_in_full(self):
        dashboard = Dashboard()
        filename = "Long.Release." + "filename." * 22 + "End.mkv"
        job = QueueJob(filename, "movies", "Queued", None, "")
        dashboard.publish(self.config, QueueSnapshot(1800000000, "Busy", total=1, jobs=(job,)), "Waiting",
                          post_processing=PostProcessingSnapshot(1800000001, 1, (job,)))
        self.assertEqual(dashboard.page.decode().count(f'<strong class="job-title">{filename}</strong>'), 2)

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
