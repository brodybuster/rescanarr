import logging
import sqlite3
import tempfile
import unittest
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock, patch

import requests

import app
from reporting import dashboard_searches
import scheduler
from scan_state import ScanState


RELEASE = {
    "guid": "posting", "indexerId": 8, "mappedMovieId": 1,
    "approved": True, "downloadAllowed": True, "rejected": False,
    "temporarilyRejected": False, "protocol": "usenet",
}


def movie(movie_id=1, **changes):
    return {
        "id": movie_id, "title": f"Movie {movie_id}", "monitored": True,
        "status": "released", "tags": [], "movieFileId": 10,
        **changes,
    }


class SabnzbdTests(unittest.TestCase):
    def test_post_processing_uses_history_prefix_and_never_changes_download_gate(self):
        sab = app.Sabnzbd("http://sab.test", None, "a" * 32)
        queue = Mock(status_code=200)
        queue.json.return_value = {"queue": {"paused": False, "slots": [], "noofslots_total": 0}}
        history = Mock(status_code=200)
        history.json.return_value = {"history": {"ppslots": 2, "slots": [
            {"name": "Current", "category": "movies", "status": "Extracting", "loaded": True},
            {"name": "Waiting", "category": "tv", "status": "Queued", "loaded": False},
            {"name": "Archived result", "category": "movies", "status": "Completed"},
        ]}}
        with patch("app.requests.get", side_effect=[queue, history, queue, requests.Timeout(), queue]) as get:
            self.assertIsNone(sab.poll())
            self.assertEqual(sab.post_processing.total, 2)
            self.assertEqual([(job.title, job.status) for job in sab.post_processing.jobs],
                             [("Current", "Extracting"), ("Waiting", "Queued")])
            self.assertIsNone(sab.poll())
            self.assertIsNone(sab.post_processing.total)
            self.assertIsNone(sab.wait_reason())
            self.assertEqual([call.kwargs["params"]["mode"] for call in get.call_args_list],
                             ["queue", "history", "queue", "history", "queue"])

    def test_full_queue_contract(self):
        with tempfile.TemporaryDirectory() as folder:
            key = Path(folder) / "key"
            fixture_key = "a" * 32
            key.write_text(fixture_key)
            sab = app.Sabnzbd("http://sab.test", key)
            empty = {"paused": False, "slots": [], "noofslots_total": 0}
            cases = [
                ({"queue": empty}, True),
                ({"queue": {**empty, "paused": True}}, False),
                ({"queue": {**empty, "paused_all": True}}, False),
                ({"queue": {**empty, "slots": [{"cat": "tv"}]}}, False),
                ({"queue": {**empty, "noofslots_total": 3}}, False),
                ({"queue": {**empty, "noofslots_total": False}}, False),
                ({"queue": {"paused": False, "slots": []}}, False),
                ({"queue": {**empty, "noofslots_total": 0.0}}, False),
                ({"queue": {**empty, "paused": "false"}}, False),
                ({"queue": {**empty, "slots": None}}, False),
                ({"error": "API key incorrect"}, False),
                ({"status": False, "queue": empty}, False),
                (None, False),
            ]
            with patch("app.requests.get") as get:
                get.return_value.status_code = 200
                for payload, ready in cases:
                    with self.subTest(payload=payload):
                        get.return_value.json.return_value = payload
                        self.assertEqual(sab.wait_reason() is None, ready)
                self.assertEqual(get.call_args.kwargs["params"],
                                 {"mode": "queue", "output": "json", "limit": 3, "apikey": fixture_key})
                self.assertFalse(get.call_args.kwargs["allow_redirects"])
                get.return_value.json.side_effect = ValueError("Malformed JSON")
                self.assertIsNotNone(sab.wait_reason())
                get.return_value.status_code = 403
                self.assertIn("403", sab.wait_reason())
                get.side_effect = requests.Timeout(f"URL containing the fixture key {fixture_key}")
                self.assertNotIn(fixture_key, sab.wait_reason())
                get.reset_mock()
                key.unlink()
                self.assertIsNotNone(sab.wait_reason())
                get.assert_not_called()


class WorkerTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(folder)
        self.config = app.AppConfig("http://radarr.test", "fixture", "http://sab.test",
                                    self.path / "key", state_dir=self.path / "database",
                                    report_dir=self.path, execution="active")
        self.logger = Mock(spec=logging.Logger)
        self.client = self.enterContext(patch("app.RadarrClient")).return_value
        self.sab = self.enterContext(patch("app.Sabnzbd")).return_value
        self.clock = self.enterContext(patch("app.time.time", return_value=1_800_000_000))
        self.enterContext(patch("app.preview_cache", None))
        self.movies = {1: movie(1, title="<Movie One>"), 2: movie(2)}
        self.client.movies.side_effect = lambda: list(self.movies.values())
        self.client.movie.side_effect = lambda movie_id: self.movies[movie_id].copy()
        self.client.get.return_value = [{"id": 5, "label": "ignore"}]
        self.client.check_download_client.return_value = None
        self.client.has_queue_item.return_value = False
        self.client.active_searches.return_value = set()
        self.client.movie_history.return_value = []
        self.client.download_history.return_value = []
        lookup = self.client.releases
        lookup.return_value = [RELEASE]
        lookup.side_effect = lambda movie_id: [{**release, "mappedMovieId": movie_id}
                                                for release in lookup.return_value]
        self.sab.wait_reason.return_value = None
        self.sab.poll.side_effect = lambda: self.sab.wait_reason()

    def tick(self, advance=0, **changes):
        self.clock.return_value += advance
        app.run_once(replace(self.config, **changes), self.logger)

    def rows(self):
        db = sqlite3.connect(self.config.state_dir / "rescanarr.sqlite3")
        db.row_factory = sqlite3.Row
        try:
            return db.execute("SELECT * FROM movies ORDER BY pass_id, position").fetchall()
        finally:
            db.close()

    def test_deferral_resumes_first_even_after_radarr_updates_search_time(self):
        self.sab.wait_reason.side_effect = [None, "SABnzbd download queue has jobs"]
        self.tick()
        self.client.grab.assert_not_called()
        self.assertEqual([row["state"] for row in self.rows()], ["deferred", "pending"])
        self.assertIn("SABnzbd Download Queue Has Jobs", (self.path / "progress.html").read_text())
        self.movies[1]["lastSearchTime"] = datetime.now(timezone.utc).isoformat()
        self.sab.wait_reason.side_effect = ["SABnzbd downloads are paused"]
        self.tick(60)
        self.client.releases.assert_called_once_with(1)
        self.sab.wait_reason.side_effect = None
        self.tick(60)
        self.assertEqual([call.args[0] for call in self.client.releases.call_args_list], [1, 1])
        self.client.grab.assert_called_once_with(RELEASE)

    def test_fifo_survives_reopen_and_repeated_deferral(self):
        self.sab.wait_reason.return_value = "paused"
        self.tick()
        with closing(ScanState(self.config.state_dir, self.config.radarr_url, self.logger)) as scan, scan.db as db:
            # Seed multiple deferred titles in an order different from the snapshot.
            db.execute("INSERT INTO passes (started_at) VALUES (0)")
            db.executemany("""
                INSERT INTO movies (pass_id, movie_id, position, title, state, changed_at, deferred_at)
                VALUES (1, ?, ?, 'Movie', 'deferred', 0, ?)
            """, [(1, 0, 2), (2, 1, 1)])
        self.sab.wait_reason.side_effect = [None, "busy", None, "busy"]
        self.tick()
        self.tick(60)
        self.assertEqual([call.args[0] for call in self.client.releases.call_args_list], [2, 2])
        self.assertEqual([row["deferred_at"] for row in self.rows()], [2, 1])

    def test_no_release_observes_cooldown_and_preserves_snapshot(self):
        self.client.releases.return_value = []
        self.movies[2] = movie(2, tags=[5])
        self.movies[3] = movie(3, lastSearchTime=datetime.now(timezone.utc).isoformat())
        self.movies[4] = movie(4, title="Z")
        self.tick()
        self.assertEqual([(r["movie_id"], r["state"]) for r in self.rows()],
                         [(1, "no_upgrade"), (2, "skipped"), (4, "pending"), (3, "skipped")])
        self.movies[5] = movie(5)
        self.tick(59)
        self.client.releases.assert_called_once_with(1)
        self.tick(1)
        self.assertEqual([c.args[0] for c in self.client.releases.call_args_list], [1, 4])

    def test_hourly_refresh_appends_eligible_titles_while_sabnzbd_is_busy(self):
        self.client.releases.return_value = []
        self.tick()
        lookup = self.client.releases
        lookup.return_value = [RELEASE]
        lookup.side_effect = lambda movie_id: [{**release, "mappedMovieId": movie_id}
                                                for release in lookup.return_value]
        self.sab.wait_reason.side_effect = [None, "Busy"]
        self.tick(60)
        self.sab.wait_reason.side_effect = None
        self.sab.wait_reason.return_value = "Busy"
        self.movies[3] = movie(3)
        self.movies[4] = movie(4, tags=[5])

        self.tick(3539)
        self.assertEqual(len(self.rows()), 2)
        self.tick(1)
        self.assertEqual([(r["movie_id"], r["state"], r["pass_id"], r["position"]) for r in self.rows()],
                         [(1, "no_upgrade", 1, 0), (2, "deferred", 1, 1), (3, "pending", 1, 2)])
        self.assertIn("Radarr Library · <strong>4</strong> movies", (self.path / "progress.html").read_text())
        self.client.grab.assert_not_called()

        self.tick(3600)
        self.assertEqual(len(self.rows()), 3)
        self.sab.wait_reason.return_value = None
        self.client.releases.return_value = []
        self.tick(60)
        self.assertEqual([call.args[0] for call in self.client.releases.call_args_list], [1, 2, 2])

    def test_idle_busy_worker_updates_library_count_without_creating_a_pass(self):
        self.sab.wait_reason.return_value = "Busy"
        self.tick()
        self.assertEqual(self.rows(), [])
        self.assertIn("Radarr Library · <strong>2</strong> movies", (self.path / "progress.html").read_text())
        self.movies[3] = movie(3)
        self.tick(3600)
        self.assertEqual(self.rows(), [])
        self.assertIn("Radarr Library · <strong>3</strong> movies", (self.path / "progress.html").read_text())
        self.sab.wait_reason.return_value = None
        self.client.releases.return_value = []
        self.tick(60)
        self.assertEqual(len(self.rows()), 3)

    def test_preview_refreshes_library_size_without_a_database(self):
        self.sab.wait_reason.return_value = "Busy"
        self.movies[1]["hasFile"] = True
        self.tick(execution="preview")
        self.assertIn("Radarr Library · <strong>2</strong> movies · <strong>1</strong> with files",
                      app.DASHBOARD.page.decode())
        self.movies[3] = movie(3, tags=[5], hasFile=True)
        self.tick(3599, execution="preview")
        self.client.movies.assert_called_once()
        self.tick(1, execution="preview")
        self.assertIn("Radarr Library · <strong>3</strong> movies · <strong>2</strong> with files",
                      app.DASHBOARD.page.decode())
        self.client.releases.assert_not_called()
        self.assertEqual(list(self.path.iterdir()), [])

    def test_failed_pass_refresh_does_not_hold_existing_searches(self):
        self.client.releases.return_value = []
        self.tick()
        self.client.movies.side_effect = requests.Timeout()
        self.tick(3600)
        self.assertEqual([row["state"] for row in self.rows()], ["no_upgrade", "no_upgrade"])
        self.assertIn("Radarr Library · <strong>2</strong> movies", (self.path / "progress.html").read_text())

    def test_preview_never_searches_or_writes_progress(self):
        self.tick(execution="preview")
        self.client.releases.assert_not_called()
        self.client.grab.assert_not_called()
        self.assertEqual(list(self.path.iterdir()), [])
        self.client.releases.return_value = []
        self.tick()
        before = (self.config.state_dir / "rescanarr.sqlite3").read_bytes()
        self.tick(60, execution="preview")
        self.assertEqual((self.config.state_dir / "rescanarr.sqlite3").read_bytes(), before)
        self.assertIn("No Suitable Upgrade", app.DASHBOARD.page.decode())
        self.client.releases.assert_called_once_with(1)

    def test_recent_searches_keep_ten_distinct_movies_and_update_retry(self):
        self.sab.wait_reason.return_value = "Busy"
        self.tick()
        with closing(ScanState(self.config.state_dir, self.config.radarr_url, self.logger)) as scan:
            for movie_id in range(1, 12):
                self.clock.return_value += 60
                scan.record_recent_search(movie(movie_id), "No suitable upgrade")
            self.clock.return_value += 60
            scan.record_recent_search(movie(11), "Suitable release found")
            results = dashboard_searches(scan.db, "upgrade")
        self.assertEqual([row["movie_id"] for row in results], list(range(11, 1, -1)))
        self.assertEqual(results[0]["result"], "Suitable release found")

    def test_lost_acknowledgment_holds_then_accepts_matching_import(self):
        def lose_response(_release):
            row = self.rows()[0]
            self.assertEqual(row["state"], "submitting")
            with sqlite3.connect(self.config.state_dir / "rescanarr.sqlite3") as db:
                posting = db.execute("SELECT posting FROM download_attempts").fetchone()[0]
                self.assertNotEqual(posting, RELEASE["guid"])
            raise requests.Timeout("POST response lost")

        self.client.grab.side_effect = lose_response
        self.tick()
        self.tick(60)
        self.assertEqual(self.rows()[0]["state"], "submitting")
        self.client.grab.assert_called_once()
        self.sab.wait_reason.return_value = "busy"
        self.client.movie_history.return_value = [
            {"id": 2, "eventType": "grabbed", "downloadId": "SAB_1",
             "data": {"guid": "posting", "indexerId": "8"}},
        ]
        self.tick(60)
        self.assertEqual(self.rows()[0]["state"], "grab_confirmed")
        self.client.download_history.return_value = [
            {"id": 3, "eventType": "downloadFolderImported", "downloadId": "SAB_1", "movieId": 1},
        ]
        self.tick(60)
        self.assertEqual(self.rows()[0]["state"], "imported")
        self.client.grab.assert_called_once()
        report = (self.path / "progress.html").read_text()
        self.assertIn("&lt;Movie One&gt;", report)
        self.assertIn("Import Confirmed", report)

    def test_other_movie_import_is_a_failure_even_after_an_ambiguous_response(self):
        self.tick()
        self.sab.wait_reason.return_value = "busy"
        self.tick(app.RECEIPT_TIMEOUT)
        self.assertEqual(self.rows()[0]["state"], "submission_unknown")
        self.client.movie_history.return_value = [
            {"id": 2, "eventType": "grabbed", "downloadId": "SAB_1",
             "data": {"guid": "posting", "indexerId": 8}},
        ]
        self.client.download_history.return_value = [
            {"id": 3, "eventType": "downloadFolderImported", "downloadId": "SAB_1", "movieId": 2},
        ]
        self.tick(60)
        self.assertEqual(self.rows()[0]["state"], "imported_elsewhere")
        self.client.grab.assert_called_once()

    def test_unconfirmed_submission_cannot_be_repeated_in_a_later_pass(self):
        self.tick()
        self.client.releases.return_value = []
        self.tick(app.RECEIPT_TIMEOUT)
        self.assertEqual([row["state"] for row in self.rows()], ["submission_unknown", "no_upgrade"])
        self.movies[2]["lastSearchTime"] = datetime.now(timezone.utc).isoformat()
        self.movies[3] = movie(3)
        self.tick(3600)
        later = {row["movie_id"]: row for row in self.rows() if row["pass_id"] == 2}
        self.assertEqual(later[1]["state"], "skipped")
        self.assertIn("earlier submission", later[1]["detail"])
        self.assertEqual(later[3]["state"], "no_upgrade")
        self.client.grab.assert_called_once()

    def test_radarr_duplicate_or_file_change_prevents_submission(self):
        self.client.has_queue_item.side_effect = [False, True]
        self.tick()
        self.client.grab.assert_not_called()
        self.assertIn("entered the Radarr queue", self.rows()[0]["detail"])
        self.client.has_queue_item.side_effect = None
        self.client.movie.side_effect = [movie(), movie(movieFileId=11)]
        self.tick(60)
        self.client.grab.assert_not_called()
        self.assertIn("changed during the search", self.rows()[0]["detail"])

    def test_radarr_read_errors_are_visible_and_other_movies_can_proceed(self):
        self.client.releases.side_effect = [requests.Timeout()] * 3 + [[]]
        self.tick()
        for _ in range(3):
            self.tick(60)
        self.assertEqual([row["state"] for row in self.rows()], ["search_error", "no_upgrade"])
        self.client.grab.assert_not_called()


class RadarrContractTests(unittest.TestCase):
    def test_library_refresh_requires_valid_ids_and_only_movie_404_means_absent(self):
        client = app.RadarrClient("http://radarr.test", "fixture")
        for rows in ({"id": 1}, [{"title": "Missing ID"}], [{"id": True}], [{"id": 1}, {"id": 1}]):
            with self.subTest(rows=rows), patch.object(client, "get", return_value=rows):
                with self.assertRaisesRegex(ValueError, "Invalid Radarr library"):
                    client.movies()
        for status in (404, 503):
            response = requests.Response()
            response.status_code = status
            with self.subTest(status=status), patch.object(client, "get", side_effect=requests.HTTPError(response=response)):
                if status == 404:
                    self.assertIsNone(client.movie(1))
                else:
                    with self.assertRaises(requests.HTTPError):
                        client.movie(1)

    def test_only_grabs_an_approved_same_movie_result_without_an_override(self):
        client = app.RadarrClient("http://radarr.test", "fixture")
        choices = [
            {**RELEASE, "approved": False},
            {**RELEASE, "mappedMovieId": 2},
            {**RELEASE, "temporarilyRejected": True},
            {**RELEASE, "protocol": "torrent"},
            RELEASE,
        ]
        with patch.object(client, "request", side_effect=[choices, {"guid": "posting"}]) as request:
            ranked, _ = app.evaluate("upgrade", 1, {}, client.releases(1))
            client.grab(ranked[0][0])
        self.assertEqual(request.call_args_list[0].args, ("GET", "release"))
        self.assertEqual(request.call_args_list[0].kwargs, {"params": {"movieId": 1}})
        self.assertEqual(request.call_args_list[1].args, ("POST", "release"))
        self.assertEqual(request.call_args_list[1].kwargs, {"json": {"guid": "posting", "indexerId": 8}})


class ConfigAndScheduleTests(unittest.TestCase):
    def test_config_is_environment_only_and_validates_supported_values(self):
        from test_progress_report import ENV
        with tempfile.TemporaryDirectory() as folder, patch.dict("os.environ", ENV, clear=True):
            directory = Path(folder)
            config = app.load_config(directory)
            self.assertEqual(config.mode, "upgrade")
            self.assertEqual(config.execution, "preview")
            self.assertEqual(config.state_dir, directory / "database")
            for key, value in (("RESCANARR_MODE", "both"), ("RESCANARR_EXECUTION", "dry"),
                               ("RESCANARR_ALLOW_RADARR_RETRIES", "perhaps"), ("RESCANARR_DRY_RUN", "true")):
                with self.subTest(key=key), patch.dict("os.environ", {key: value}):
                    with self.assertRaisesRegex(ValueError, key):
                        app.load_config(directory)

    def test_operator_defaults_and_credential_sources(self):
        values = {
            "RADARR_URL": "http://radarr:7878",
            "RADARR_API_KEY": "fixture",
            "SABNZBD_URL": "http://sabnzbd:8080",
            "SABNZBD_API_KEY": "f" * 32,
        }
        with tempfile.TemporaryDirectory() as folder, patch.dict("os.environ", values, clear=True):
            directory = Path(folder)
            config = app.load_config(directory)
            self.assertEqual(config.minimum_age_days, 14)
            self.assertEqual(config.search_cooldown_days, 30)
            self.assertEqual(config.request_timeout, 60)
            self.assertEqual(config.web_port, 9898)
            self.assertEqual(config.radarr_web_url, config.radarr_url)
            self.assertEqual(config.sabnzbd_web_url, config.sabnzbd_url)

            with patch.dict("os.environ", {"RADARR_API_KEY": ""}):
                with self.assertRaisesRegex(ValueError, "RADARR_API_KEY"):
                    app.load_config(directory)
            with patch.dict("os.environ", {"SABNZBD_API_KEY": ""}):
                with self.assertRaisesRegex(ValueError, "SABNZBD_API_KEY"):
                    app.load_config(directory)
                with patch.dict("os.environ", {"SABNZBD_API_KEY_FILE": "sabnzbd.key"}):
                    self.assertEqual(app.load_config(directory).sabnzbd_api_key_file, directory / "sabnzbd.key")

    def test_scheduler_polls_and_reloads_while_retaining_the_cron_interface(self):
        from types import SimpleNamespace

        logger = Mock()
        first, changed = {"execution": "preview"}, {"execution": "active"}
        worker = SimpleNamespace(
            CONFIG_PATH=Path("fixture.yaml"), setup_logging=Mock(return_value=(logger, "log")),
            load_config=Mock(side_effect=[first, first, changed]), get_poll_interval=Mock(return_value=60),
            start_web_server=Mock(),
        )
        worker.run_once = Mock()
        clock = iter([0, 60, 60, 120])
        with (
            patch.object(scheduler, "shutdown_requested", False),
            patch.object(scheduler, "load_app", return_value=worker),
            patch.object(scheduler, "parse_args", return_value=SimpleNamespace(
                app_module="app", config_path=None)),
            patch.object(scheduler.signal, "signal"),
            patch.object(scheduler.time, "monotonic", side_effect=lambda: next(clock)),
        ):
            def tick(config, _logger):
                if config == changed:
                    scheduler.shutdown_requested = True

            worker.run_once.side_effect = tick
            self.assertEqual(scheduler.main(), 0)
        self.assertEqual([call.args[0] for call in worker.run_once.call_args_list], [first, changed])
        worker.start_web_server.assert_called_once_with(first, logger)
        self.assertEqual(scheduler.get_cron_schedule(SimpleNamespace(), {"cron": "0 * * * *"}),
                         "0 * * * *")
