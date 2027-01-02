#!/usr/bin/env python3

import json
import logging
import os
import re
import time
from contextlib import closing
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlsplit

import requests

from logging_setup import setup_application_logger
from progress_report import DASHBOARD, PostProcessingSnapshot, QueueJob, QueueSnapshot
from scan_state import PASS_RECHECK_SECONDS, SEARCH_ORDER, ScanState, library_metrics
from library_state import api_error, blocked, clean, diagnostic, state_lock, tried
from release_policy import empty_outcome, evaluate, search_report
import downloads
import recovery_worker
from reporting import open_report, recovery_review_movies

CONFIG_PATH = Path("/config")
POLL_SECONDS = 60
DEFAULT_MINIMUM_AGE_DAYS = 14
RECEIPT_TIMEOUT = downloads.RECEIPT_TIMEOUT
API_ERRORS = (requests.RequestException, ValueError, KeyError, TypeError)
preview_cache = None


@dataclass
class AppConfig:
    radarr_url: str
    api_key: str
    sabnzbd_url: str
    sabnzbd_api_key_file: Path | None = None
    state_dir: Path = CONFIG_PATH / "database"
    report_dir: Path = CONFIG_PATH
    ignore_tag_name: str = "ignore"
    minimum_age_days: int = DEFAULT_MINIMUM_AGE_DAYS
    search_cooldown_days: int = 30
    mode: str = "upgrade"
    execution: str = "preview"
    allow_radarr_retries: bool = False
    request_timeout: int = 60
    sabnzbd_api_key: str = ""
    radarr_web_url: str = ""
    sabnzbd_web_url: str = ""
    web_port: int = 9898


def parse_bool(value: Any, field_name: str) -> bool:
    if isinstance(value, bool):
        return value

    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"true", "yes", "1", "on"}:
            return True
        if normalized in {"false", "no", "0", "off"}:
            return False

    raise ValueError(f"Invalid boolean value for '{field_name}'. Use true or false.")


def parse_iso_datetime(date_value: Optional[str]) -> Optional[datetime]:
    if not date_value:
        return None

    try:
        parsed = datetime.fromisoformat(date_value.replace("Z", "+00:00"))
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def get_movie_date_added(movie: dict[str, Any]) -> Optional[str]:
    return (movie.get("movieFile") or {}).get("dateAdded")


def get_movie_last_search_time(movie: dict[str, Any]) -> Optional[str]:
    value = movie.get("lastSearchTime")
    if value is None:
        return None
    return str(value)


def is_old_enough_for_search(movie: dict[str, Any], min_age_days: int) -> bool:
    if min_age_days <= 0:
        return True

    date_added = parse_iso_datetime(get_movie_date_added(movie))
    if date_added is None:
        return True

    min_allowed_date = datetime.now(timezone.utc) - timedelta(days=min_age_days)
    return date_added <= min_allowed_date


def service_url(value: object, name: str) -> str:
    try:
        url = urlsplit(str(value))
        if (url.scheme in {"http", "https"} and url.hostname and not url.username
                and not url.password and not url.query and not url.fragment):
            url.port  # Validate the port before this URL can reach a log or request.
            return str(value).rstrip("/")
    except ValueError:
        pass
    raise ValueError(f"{name} must be an HTTP or HTTPS base URL without credentials")


def load_config(path: Path) -> AppConfig:
    path = Path(path)
    settings = {
        "radarr_url": "RADARR_URL", "api_key": "RADARR_API_KEY", "sabnzbd_url": "SABNZBD_URL",
        "sabnzbd_api_key": "SABNZBD_API_KEY", "sabnzbd_api_key_file": "SABNZBD_API_KEY_FILE",
        "ignore_tag_name": "RESCANARR_IGNORE_TAG_NAME", "minimum_age_days": "RESCANARR_MINIMUM_AGE_DAYS",
        "search_cooldown_days": "RESCANARR_SEARCH_COOLDOWN_DAYS", "mode": "RESCANARR_MODE",
        "execution": "RESCANARR_EXECUTION", "allow_radarr_retries": "RESCANARR_ALLOW_RADARR_RETRIES",
        "request_timeout": "RESCANARR_REQUEST_TIMEOUT", "radarr_web_url": "RADARR_WEB_URL",
        "sabnzbd_web_url": "SABNZBD_WEB_URL", "web_port": "RESCANARR_WEB_PORT",
    }
    unknown = sorted(key for key in os.environ if key.startswith("RESCANARR_") and key not in settings.values())
    if unknown:
        raise ValueError(f"Unsupported configuration: {', '.join(unknown)}. "
                         "Use RESCANARR_MODE and RESCANARR_EXECUTION to select worker behavior.")
    raw = {field: os.environ[name] for field, name in settings.items() if name in os.environ}
    mode = raw.get("mode", "upgrade")
    execution = raw.get("execution", "preview")
    if mode not in ("upgrade", "recovery"):
        raise ValueError("RESCANARR_MODE must be upgrade or recovery")
    if execution not in ("preview", "search-only", "active"):
        raise ValueError("RESCANARR_EXECUTION must be preview, search-only, or active")

    required = ("radarr_url", "api_key", "sabnzbd_url")
    missing = [settings[key] for key in required if not isinstance(raw.get(key), str) or not raw[key].strip()]
    sab_key = str(raw.get("sabnzbd_api_key") or "").strip()
    key_file = raw.get("sabnzbd_api_key_file")
    if not sab_key and not key_file:
        missing.append("SABNZBD_API_KEY (or SABNZBD_API_KEY_FILE)")
    if missing:
        raise ValueError(f"Missing or invalid required config keys: {', '.join(missing)}")

    numeric = {}
    for key, default, minimum in (
        ("minimum_age_days", DEFAULT_MINIMUM_AGE_DAYS, 0),
        ("search_cooldown_days", 30, 0),
        ("request_timeout", 60, 1),
        ("web_port", 9898, 0),
    ):
        try:
            value = int(raw.get(key, default))
        except (ValueError, TypeError):
            raise ValueError(f"{key} must be an integer") from None
        if value < minimum:
            raise ValueError(f"{key} must be at least {minimum}")
        numeric[key] = value

    if numeric["web_port"] > 65535:
        raise ValueError("RESCANARR_WEB_PORT must be at most 65535")
    radarr_url = service_url(raw["radarr_url"], "RADARR_URL")
    sabnzbd_url = service_url(raw["sabnzbd_url"], "SABNZBD_URL")
    return AppConfig(
        radarr_url=radarr_url,
        api_key=raw["api_key"].strip(),
        sabnzbd_url=sabnzbd_url,
        sabnzbd_api_key_file=path / key_file if key_file else None,
        sabnzbd_api_key=sab_key,
        radarr_web_url=service_url(raw.get("radarr_web_url") or radarr_url, "RADARR_WEB_URL"),
        sabnzbd_web_url=service_url(raw.get("sabnzbd_web_url") or sabnzbd_url, "SABNZBD_WEB_URL"),
        state_dir=path / "database",
        report_dir=path,
        ignore_tag_name=str(raw.get("ignore_tag_name", "ignore")),
        mode=mode, execution=execution,
        allow_radarr_retries=parse_bool(raw.get("allow_radarr_retries", False),
                                        "RESCANARR_ALLOW_RADARR_RETRIES"),
        **numeric,
    )


def config_to_dict(config: AppConfig) -> dict[str, object]:
    values = asdict(config)
    values["api_key"] = "***"
    values["sabnzbd_api_key"] = "***"
    return values


def get_poll_interval(config: AppConfig) -> int:
    return POLL_SECONDS


def start_web_server(config: AppConfig, logger: logging.Logger) -> None:
    if config.web_port:
        DASHBOARD.serve(config.web_port, logger, config=config, movie_slug_lookup=lookup_radarr_movie_slug)


def setup_logging(config_path: Path) -> tuple[logging.Logger, Path]:
    config_path = Path(config_path)
    logger, log_file = setup_application_logger(
        app_name="rescanarr",
        log_filename="rescanarr.log",
        log_dir=config_path / "logs",
    )

    return logger, log_file


class RadarrClient:
    def __init__(self, base_url: str, api_key: str, timeout: int = 60):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.session = requests.Session()
        self.session.headers.update(
            {
                "X-Api-Key": api_key,
                "Content-Type": "application/json",
            }
        )

    def _url(self, path: str) -> str:
        return f"{self.base_url}{path}"

    def request(self, method, path, **kwargs):
        response = self.session.request(
            method, self._url(f"/api/v3/{path}"), timeout=self.timeout,
            allow_redirects=False, **kwargs,
        )
        response.raise_for_status()
        if not 200 <= response.status_code < 300:
            raise ValueError("Unexpected Radarr response")
        return response.json()

    def get(self, path, **query):
        return self.request("GET", path, params=query)

    def tag_recovery_review(self, movie_ids):
        label = "needs-review"
        tag = next((tag for tag in self.get("tag") if tag["label"] == label), None)
        if tag is None:
            tag = self.request("POST", "tag", json={"label": label})
        tag_id = tag["id"]
        movies = self.request("PUT", "movie/editor", json={
            "movieIds": sorted(movie_ids), "tags": [tag_id], "applyTags": "add",
        })
        return {movie["id"] for movie in movies if tag_id in movie["tags"]}

    def movies(self):
        rows = self.get("movie")
        if not isinstance(rows, list) or any(
            not isinstance(row, dict) or type(row.get("id")) is not int or row["id"] <= 0 for row in rows
        ) or len({row["id"] for row in rows}) != len(rows):
            raise ValueError("Invalid Radarr library response")
        return rows

    def movie(self, movie_id):
        try:
            movie = self.get(f"movie/{movie_id}")
        except requests.HTTPError as error:
            if error.response is not None and error.response.status_code == 404:
                return None
            raise
        if not isinstance(movie, dict) or movie.get("id") != movie_id:
            raise ValueError("Invalid Radarr movie response")
        return movie

    def has_queue_item(self, movie_id):
        result = self.get("queue", movieIds=movie_id, pageSize=1)
        total, records = result["totalRecords"], result["records"]
        if type(total) is not int or total < 0 or not isinstance(records, list):
            raise ValueError("Invalid Radarr queue response")
        return bool(total or records)

    def movie_history(self, movie_id):
        history = self.get("history/movie", movieId=movie_id)
        if not isinstance(history, list):
            raise ValueError("Invalid Radarr movie history")
        return history

    def download_history(self, download_id):
        page = 1
        while True:
            result = self.get("history", downloadId=download_id, page=page, pageSize=100)
            records, total = result["records"], result["totalRecords"]
            if not isinstance(records, list) or type(total) is not int or total < 0:
                raise ValueError("Invalid Radarr download history")
            yield from records
            if page * 100 >= total:
                break
            if not records:
                raise ValueError("Incomplete Radarr download history")
            page += 1

    def download_client(self):
        clients = [row for row in self.get("downloadclient")
                   if row.get("enable") is True and row.get("protocol") == "usenet"]
        if len(clients) != 1 or clients[0].get("implementation") != "Sabnzbd":
            raise ValueError("Expected exactly one enabled Usenet client in Radarr, using SABnzbd")
        config = self.get("config/downloadclient")
        if config.get("enableCompletedDownloadHandling") is not True:
            raise ValueError("Radarr Completed Download Handling is disabled")
        return clients[0], config

    def check_download_client(self):
        try:
            self.download_client()
        except ValueError as error:
            return str(error)
        return None

    def releases(self, movie_id):
        releases = self.get("release", movieId=movie_id)
        if not isinstance(releases, list) or any(not isinstance(row, dict) for row in releases):
            raise ValueError("Invalid Radarr release response")
        return releases

    def recovery_client(self, allow_retries):
        client, config = self.download_client()
        if (not allow_retries and config.get("autoRedownloadFailed") is not False
                and config.get("autoRedownloadFailedFromInteractiveSearch") is not False):
            raise ValueError("Radarr interactive retries are enabled. Set RESCANARR_ALLOW_RADARR_RETRIES "
                             "or disable Radarr interactive retries.")
        return client["id"]

    def active_searches(self):
        movies = set()
        for command in self.get("command"):
            if (command.get("name") in ("MoviesSearch", "MovieSearch")
                    and command.get("status") in ("queued", "started", "running")):
                body = command.get("body") or {}
                movies.update(body.get("movieIds") or [])
                if type(body.get("movieId")) is int:
                    movies.add(body["movieId"])
        return movies

    def queue_items(self):
        page = 1
        while True:
            result = self.get("queue", page=page, pageSize=100)
            rows, total = result["records"], result["totalRecords"]
            if not isinstance(rows, list) or type(total) is not int or total < 0:
                raise ValueError("Invalid Radarr queue response")
            yield from rows
            if page * 100 >= total:
                return
            if not rows:
                raise ValueError("Incomplete Radarr queue response")
            page += 1

    def override(self, movie_id, release, client_id):
        self.request("POST", "release", json={
            "guid": release["guid"], "indexerId": release["indexerId"], "movieId": movie_id,
            "quality": release["quality"], "languages": release["languages"],
            "shouldOverride": True, "downloadClientId": client_id,
        })

    def grab(self, release):
        response = self.request("POST", "release", json={
            "guid": release["guid"], "indexerId": release["indexerId"],
        })
        if not isinstance(response, dict) or response.get("guid") != release["guid"]:
            raise ValueError("Unrecognized Radarr grab response")


def lookup_radarr_movie_slug(config, movie_id):
    client = RadarrClient(config.radarr_url, config.api_key, config.request_timeout)
    try:
        with client.session:
            movie = client.movie(movie_id)
    except API_ERRORS:
        raise ConnectionError from None
    return movie.get("titleSlug") if movie else None


class Sabnzbd:
    def __init__(self, url, key_file, key=""):
        self.url = url + "/api"
        self.key_file = key_file
        self.key = key
        self.snapshot = None
        self.post_processing = None

    def read_key(self):
        return self.key or (self.key_file.read_text(encoding="utf-8").strip() if self.key_file else "")

    def api_request(self, mode, key, timeout):
        return requests.get(
            self.url, params={"mode": mode, "output": "json", "limit": 3, "apikey": key},
            timeout=timeout, allow_redirects=False,
        )

    def poll(self):
        reason = self.wait_reason()
        self.post_processing = self.read_post_processing()
        return reason

    def wait_reason(self):
        self.snapshot = self.read_queue()
        return self.snapshot.reason

    def read_queue(self):
        checked_at = int(time.time())
        try:
            key = self.read_key()
        except (OSError, UnicodeError):
            return QueueSnapshot(checked_at, "SABnzbd API key file is unreadable")
        if not re.fullmatch(r"[A-Za-z0-9]{32}", key):
            return QueueSnapshot(checked_at, "SABnzbd requires the full API key")
        try:
            response = self.api_request("queue", key, timeout=10)
            if response.status_code != 200:
                return QueueSnapshot(checked_at, f"SABnzbd queue returned HTTP {response.status_code}")
            payload = response.json()
            if "error" in payload or payload.get("status") is False:
                return QueueSnapshot(checked_at, "SABnzbd queue returned an API error")
            queue = payload["queue"]
            paused, slots, total = queue["paused"], queue["slots"], queue["noofslots_total"]
            paused_all = queue.get("paused_all", False)
            if (type(paused) is not bool or type(paused_all) is not bool
                    or not isinstance(slots, list) or any(not isinstance(slot, dict) for slot in slots)
                    or type(total) is not int or total < len(slots)):
                return QueueSnapshot(checked_at, "SABnzbd queue response is malformed")
            reason = None
            if paused or paused_all:
                reason = "SABnzbd downloads are paused"
            elif slots or total:
                reason = "SABnzbd download queue has jobs"
            jobs = tuple(QueueJob(
                clean(str(slot.get("filename") or "Unnamed job"), (key,)), clean(str(slot.get("cat") or "Default"), (key,)),
                clean(str(slot.get("status") or "Unknown"), (key,)), clean(slot.get("percentage"), (key,)),
                clean(str(slot.get("timeleft") or ""), (key,)),
            ) for slot in slots[:3])
            return QueueSnapshot(checked_at, reason, total, paused or paused_all,
                                 clean(str(queue.get("timeleft") or ""), (key,)), jobs)
        except API_ERRORS + (AttributeError,):
            # Request exceptions can contain the authenticated URL.
            return QueueSnapshot(checked_at, "Could not verify the SABnzbd queue")

    def failure_detail(self, download_id):
        try:
            key = self.read_key()
            if not re.fullmatch(r"[A-Za-z0-9]{32}", key):
                return None
            response = requests.get(self.url, params={
                "mode": "history", "output": "json", "limit": 100, "apikey": key,
            }, timeout=10, allow_redirects=False)
            if response.status_code != 200:
                return None
            row = next((item for item in response.json()["history"]["slots"]
                        if downloads.same_id(item.get("nzo_id"), download_id)), None)
            return row.get("fail_message") if row else None
        except (OSError, UnicodeError, AttributeError, *API_ERRORS):
            return None

    def read_post_processing(self):
        checked_at = int(time.time())
        unavailable = PostProcessingSnapshot(checked_at, None)
        try:
            key = self.read_key()
            if not re.fullmatch(r"[A-Za-z0-9]{32}", key):
                return unavailable
            response = self.api_request("history", key, timeout=3)
            if response.status_code != 200:
                return unavailable
            payload = response.json()
            if "error" in payload or payload.get("status") is False:
                return unavailable
            history = payload["history"]
            total, slots = history["ppslots"], history["slots"]
            if type(total) is not int or total < 0 or not isinstance(slots, list):
                return unavailable
            # SABnzbd prepends active and queued post-processing to ordinary history.
            rows = slots[:min(total, 3)]
            if any(not isinstance(row, dict) for row in rows):
                return unavailable
            jobs = tuple(QueueJob(
                clean(str(row.get("name") or row.get("nzb_name") or "Unnamed job"), (key,)),
                clean(str(row.get("category") or "Default"), (key,)),
                clean(str(row.get("status") or "Unknown"), (key,)), None, "",
            ) for row in rows if str(row.get("status", "")).casefold() not in {"completed", "failed"})
            return PostProcessingSnapshot(checked_at, total, jobs)
        except API_ERRORS + (OSError, AttributeError):
            # The history request URL contains the key and must stay out of the report and logs.
            return unavailable


def get_tag_id_by_name(tag_name: str, tags: list[dict[str, Any]]) -> Optional[int]:
    for tag in tags:
        if tag.get("label") == tag_name:
            return int(tag["id"])
    return None


def ineligible_reason(movie, ignore_tag_id, min_age_days):
    if movie is None:
        return "Movie removed from Radarr"
    if movie.get("monitored") is not True:
        return "Movie is unmonitored"
    if movie.get("status") != "released":
        return "Movie is unreleased"
    if ignore_tag_id is not None and ignore_tag_id in (movie.get("tags") or []):
        return "Movie has the ignore tag"
    if not is_old_enough_for_search(movie, min_age_days):
        return "Movie file is too recent"
    return None


def was_searched_recently(movie: dict[str, Any], search_cooldown_days: int) -> bool:
    if search_cooldown_days <= 0:
        return False

    last_search_time = parse_iso_datetime(get_movie_last_search_time(movie))
    if last_search_time is None:
        return False

    min_allowed_search_time = datetime.now(timezone.utc) - timedelta(days=search_cooldown_days)
    return last_search_time > min_allowed_search_time


def ordered_library(config, client, library=None):
    ignore_tag = get_tag_id_by_name(config.ignore_tag_name, client.get("tag"))
    earliest = datetime.min.replace(tzinfo=timezone.utc)
    movies = []
    for movie in client.movies() if library is None else library:
        last = parse_iso_datetime(get_movie_last_search_time(movie))
        added = parse_iso_datetime(get_movie_date_added(movie))
        reason = ineligible_reason(movie, ignore_tag, config.minimum_age_days)
        if reason is None and was_searched_recently(movie, config.search_cooldown_days):
            reason = "Radarr search cooldown"
        title = clean(str(movie.get("title", "Unknown")), (config.api_key, config.sabnzbd_api_key))
        sort_key = (last is not None, last or earliest, added or earliest, title.casefold())
        movies.append((sort_key, (movie["id"], title, reason, clean(movie.get("titleSlug"), (config.api_key, config.sabnzbd_api_key)))))
    return [entry for _, entry in sorted(movies, key=lambda item: item[0])]


def process_movie(config, client, sab, scan, item):
    movie_id = item["movie_id"]
    ignore_tag = get_tag_id_by_name(config.ignore_tag_name, client.get("tag"))
    movie = client.movie(movie_id)
    scan.remember_title_slug(movie)
    reason = ineligible_reason(movie, ignore_tag, config.minimum_age_days)
    if (reason is None and not item["searched"] and not own_diagnostic_lookup(scan, item, movie)
            and was_searched_recently(movie, config.search_cooldown_days)):
        reason = "Radarr search cooldown"
    if reason:
        scan.mark(item, "skipped", reason)
        return

    if blocked(scan.db, movie_id):
        scan.mark(item, "skipped", "An earlier submission or Radarr retry still needs review")
        return
    if client.has_queue_item(movie_id) or movie_id in client.active_searches():
        scan.defer(item, "Radarr already has this movie in its queue or command list")
        return
    scan.begin_search(item, POLL_SECONDS)
    scan.status("Searching Radarr")
    publish_progress(config, sab, **scan.report_data())
    release, _ = upgrade_search(config, client, scan, item, movie)
    scan.record_recent_search(movie, "Suitable release found" if release is not None else "No suitable upgrade")
    if release is None:
        scan.mark(item, "no_upgrade", "Radarr returned no suitable release")
        return

    fresh = client.movie(movie_id)
    scan.remember_title_slug(fresh)
    reason = ineligible_reason(fresh, ignore_tag, config.minimum_age_days)
    if reason:
        scan.mark(item, "skipped", reason)
        return
    watched_fields = ("movieFileId", "hasFile", "qualityProfileId", "tags")
    file_fields = ("quality", "customFormatScore", "languages", "edition")
    original_file = movie.get("movieFile") or {}
    current_file = fresh.get("movieFile") or {}
    if any(movie.get(key) != fresh.get(key) for key in watched_fields):
        scan.defer(item, "Movie or profile changed during the search")
        return
    if any(original_file.get(key) != current_file.get(key) for key in file_fields):
        scan.defer(item, "Installed movie quality changed during the search")
        return
    if client.has_queue_item(movie_id) or movie_id in client.active_searches() or blocked(scan.db, movie_id):
        scan.defer(item, "This movie entered the Radarr queue during the search or is already being handled")
        return

    history = client.movie_history(movie_id)
    if downloads.unfinished_grab(scan.db, movie_id, history):
        scan.defer(item, "Radarr has a recent grab awaiting a download or import outcome")
        return
    history_id = max((event["id"] for event in history), default=0)
    reason = sab.wait_reason()
    if reason:
        scan.defer(item, reason)
        scan.status(reason)
        return
    attempt = scan.record_submission(item, release, history_id, POLL_SECONDS)
    try:
        client.grab(release)
    except API_ERRORS as error:
        evidence = api_error(error)
        detail = evidence.get("api_message") or evidence.get("http_status") or evidence["api_error"]
        downloads.observe(scan, attempt, "radarr_submission", str(detail))
        downloads.update(scan, attempt, "awaiting_confirmation", f"Radarr reply uncertain ({detail})")
    else:
        downloads.observe(scan, attempt, "radarr_submission", "Radarr accepted the request")
        downloads.update(scan, attempt, "awaiting_confirmation", "Radarr accepted the request")
    scan.status("Waiting for Radarr to confirm the previous submission")


def own_diagnostic_lookup(scan, item, movie):
    last_search = parse_iso_datetime(get_movie_last_search_time(movie))
    if last_search is None:
        return False
    row = scan.db.execute("""
        SELECT max(searched_at) FROM diagnostics WHERE mode='upgrade' AND pass_id=? AND movie_id=?
          AND execution='search-only' AND outcome!='search_api_failure'
    """, (item["pass_id"], item["movie_id"])).fetchone()
    # A later independent Radarr search still owns the configured cooldown.
    return row[0] is not None and int(last_search.timestamp()) <= row[0]


def upgrade_search(config, client, scan, item, movie):
    movie_id, pass_id = item["movie_id"], item["pass_id"]
    current = movie.get("movieFile") or {}
    if not current and movie.get("hasFile") and movie.get("movieFileId"):
        try:
            details = client.get(f"moviefile/{movie['movieFileId']}")
            if isinstance(details, dict):
                current = details
        except API_ERRORS:
            pass
    try:
        ranked, rows = evaluate("upgrade", movie_id, current, client.releases(movie_id),
                                attempted=tried(scan.db, "upgrade", pass_id, movie_id))
    except API_ERRORS as error:
        diagnostic(scan.db, config, pass_id, movie_id, "search_api_failure", api_error(error))
        scan.record_recent_search(movie, f"Search failed ({type(error).__name__})")
        raise
    report = search_report("upgrade", current, ranked, rows)
    report.update(year=movie.get("year"), original_filename=recovery_worker.file_name(current))
    if ranked:
        report["selected"] = ranked[0][1]
        report["selection_reason"] = "first_approved_in_radarr_order"
    diagnostic(scan.db, config, pass_id, movie_id,
               "candidate_selected" if ranked else empty_outcome(report), report)
    return ranked[0][0] if ranked else None, report


def upgrade_diagnostics(config, scan, client, library=None):
    if not scan.search_due():
        return
    if scan.library_check_due():
        library = ordered_library(config, client, library)
        active = scan.active_pass_id()
        if active:
            scan.append_new_movies(active, library)
        else:
            scan.snapshot(library)
    item = scan.db.execute("""
        SELECT m.* FROM movies m WHERE m.pass_id=(SELECT max(id) FROM passes)
          AND m.state IN ('pending','deferred')
          AND NOT EXISTS (SELECT 1 FROM library_removals r
            WHERE r.mode='upgrade' AND r.pass_id=m.pass_id AND r.movie_id=m.movie_id)
          AND NOT EXISTS (SELECT 1 FROM diagnostics d WHERE d.mode='upgrade'
            AND d.pass_id=m.pass_id AND d.movie_id=m.movie_id AND d.execution='search-only')
        ORDER BY m.position LIMIT 1
    """).fetchone()
    if not item:
        scan.status("No upgrade diagnostics remaining for this pass")
        return
    movie = client.movie(item["movie_id"])
    with scan.db:
        scan.set_cooldown(POLL_SECONDS)
    if movie:
        release, _ = upgrade_search(config, client, scan, item, movie)
        scan.record_recent_search(movie, "Suitable release found" if release else "No suitable upgrade")
    else:
        diagnostic(scan.db, config, item["pass_id"], item["movie_id"], "ineligible", {"reason": "Movie removed"})
    scan.status("Upgrade diagnostic recorded")


def publish_progress(config, sab, **report):
    DASHBOARD.publish(config, sab.snapshot, post_processing=sab.post_processing, **report)


def preview_library(config, client, logger):
    global preview_cache
    now = time.time()
    scope = (config.mode, config.radarr_url, config.ignore_tag_name, config.minimum_age_days, config.search_cooldown_days)
    previous = preview_cache if preview_cache and preview_cache[0] == scope else None
    if previous and previous[1] + PASS_RECHECK_SECONDS > now:
        return previous[1:]
    try:
        movies = client.movies()
        ordered = ordered_library(config, client, movies) if config.mode == "upgrade" else None
    except API_ERRORS as error:
        logger.warning("[PREVIEW] Library refresh will retry (%s)", type(error).__name__)
        return previous[1:] if previous else (None, None, None)
    preview_cache = (scope, int(now), movies, ordered)
    return preview_cache[1:]


def refresh_library(scan, client):
    if scan.library_size_check_due():
        try:
            movies = client.movies()
            scan.reconcile_library(movies, client.movie)
        except API_ERRORS as error:
            scan.logger.warning("Library refresh will retry (%s)", type(error).__name__)
        else:
            return movies


def sync_recovery_review_tag(scan, client, pass_id):
    db = scan.db
    current = recovery_review_movies(db, pass_id)
    previous = db.execute("SELECT review_ids,pending_ids FROM recovery_review_tags WHERE pass_id=?",
                          (pass_id,)).fetchone()
    if previous is None:
        with db:
            db.execute("INSERT INTO recovery_review_tags VALUES (?,?,'[]')",
                       (pass_id, json.dumps(sorted(current))))
        return
    review_ids, pending_ids = (set(json.loads(value)) for value in previous)
    pending = (pending_ids | (current - review_ids)) & current
    if current != review_ids or pending != pending_ids:
        with db:
            db.execute("UPDATE recovery_review_tags SET review_ids=?,pending_ids=? WHERE pass_id=?",
                       (json.dumps(sorted(current)), json.dumps(sorted(pending)), pass_id))
    if pending:
        try:
            applied = client.tag_recovery_review(pending)
        except API_ERRORS as error:
            scan.logger.warning("Recovery review tagging will retry (%s)", type(error).__name__)
            return
        with db:
            db.execute("UPDATE recovery_review_tags SET pending_ids=? WHERE pass_id=?",
                       (json.dumps(sorted(pending - applied)), pass_id))


def run_once(config: AppConfig, logger: logging.Logger) -> None:
    client = RadarrClient(config.radarr_url, config.api_key, config.request_timeout)
    sab = Sabnzbd(config.sabnzbd_url, config.sabnzbd_api_key_file, config.sabnzbd_api_key)
    if config.execution == "preview":
        reason = sab.poll()
        checked_at, movies, ordered = preview_library(config, client, logger)
        with open_report(config.state_dir, config.radarr_url) as db:
            library = library_metrics(db, movies, checked_at) if movies is not None else None
            if config.mode == "recovery":
                snapshot = recovery_worker.latest_pass(db) if db else None
                item = (recovery_worker.next_movie(db, snapshot["id"])
                        if snapshot and snapshot["completed_at"] is None else None)
            else:
                item = db.execute("SELECT movie_id,title,title_slug FROM movies " + SEARCH_ORDER).fetchone() if db else None
        if config.mode == "recovery":
            publish_progress(config, sab, status=reason or (
                "Would search the next recovery movie" if item else
                "Recovery snapshot has no ready work" if snapshot else "Initialize or migrate a recovery snapshot"),
                library=library, next_movie=dict(title=item["title"], title_slug=None) if item else None)
            return
        if item is None and ordered is not None and not reason:
            item = next(((movie_id, title, slug) for movie_id, title, reason, slug in ordered
                         if reason is None), None)
        publish_progress(config, sab, status=reason or ("Would search the next movie" if item else
                         "Radarr library unavailable" if movies is None else "No eligible movie"),
                         next_movie=dict(title=item[1], title_slug=item[2]) if item else None,
                         library=library)
        return

    try:
        with state_lock(config.state_dir), closing(ScanState(config.state_dir, config.radarr_url, logger)) as scan:
            scan.secrets = (config.api_key, config.sabnzbd_api_key)
            try:
                scan.secrets += (sab.read_key(),)
            except (OSError, UnicodeError):
                pass
            # HTTP failures are represented by status/type in diagnostics, even for malformed responses.
            scan.secrets = tuple(secret for secret in scan.secrets if isinstance(secret, str))
            tag_pass = None
            if config.mode == "recovery" and config.execution == "active":
                snapshot = recovery_worker.latest_pass(scan.db)
                if snapshot:
                    tag_pass = snapshot["id"]
                    if not scan.db.execute("SELECT 1 FROM recovery_review_tags WHERE pass_id=?",
                                           (tag_pass,)).fetchone():
                        sync_recovery_review_tag(scan, client, tag_pass)
            try:
                reason = sab.poll()
                library = refresh_library(scan, client)
                downloads.reconcile(scan, client, sab, config.allow_radarr_retries)
                recovery_worker.settle_native(scan, client)
                try:
                    recovery_worker.reconcile_late(scan, client)
                except API_ERRORS as error:
                    logger.warning("Late import history check will retry (%s)", type(error).__name__)
                snapshot = recovery_worker.latest_pass(scan.db)
                if snapshot:
                    recovery_worker.finish_pass(scan.db, snapshot)
                if config.mode == "recovery":
                    if config.execution == "active" and scan.awaiting_receipt():
                        scan.status("Waiting for Radarr to confirm the previous submission")
                    else:
                        recovery_worker.tick(config, scan, client, sab, reason if config.execution == "active" else None)
                elif config.execution == "search-only":
                    upgrade_diagnostics(config, scan, client, library)
                else:
                    run_scan(config, client, sab, scan, reason, library)
            except API_ERRORS as error:
                scan.status(f"Waiting for Radarr ({type(error).__name__})")
                raise
            finally:
                if tag_pass is not None:
                    sync_recovery_review_tag(scan, client, tag_pass)
                report = scan.report_data()
                if config.mode == "recovery":
                    snapshot = recovery_worker.latest_pass(scan.db)
                    item = (recovery_worker.next_movie(scan.db, snapshot["id"],
                                                       search_only=config.execution == "search-only")
                            if snapshot and snapshot["completed_at"] is None else None)
                    report["next_movie"] = dict(title=item["title"], title_slug=None) if item else None
                publish_progress(config, sab, **report)
    except BlockingIOError:
        logger.info("Another Rescanarr process is using this scan state")


def run_scan(config, client, sab, scan, reason, library=None):
    active_pass_id = scan.active_pass_id()
    library_check_due = scan.library_check_due()
    search_due = scan.search_due()
    can_start_pass = active_pass_id is None and not reason and search_due and library_check_due
    if active_pass_id is not None and library_check_due:
        try:
            movies = ordered_library(config, client, library)
        except API_ERRORS as error:
            scan.logger.warning("Library refresh will retry (%s)", type(error).__name__)
        else:
            scan.append_new_movies(active_pass_id, movies)
    if scan.awaiting_receipt():
        scan.status("Waiting for Radarr to confirm the previous submission")
        return

    if reason:
        scan.status(reason)
        return
    if not search_due:
        return

    item = scan.next_movie()
    if item is None and can_start_pass:
        scan.snapshot(ordered_library(config, client, library))
        item = scan.next_movie()
    if item is None:
        scan.status("No movie ready for search")
        return

    reason = client.check_download_client()
    if reason:
        scan.status(reason)
        return
    scan.status("Scanning the library")
    try:
        process_movie(config, client, sab, scan, item)
    except API_ERRORS as error:
        scan.record_search_error(item, type(error).__name__)
    finally:
        scan.finish_search(item, POLL_SECONDS)
        if scan.current_status() in {"Scanning the library", "Searching Radarr"}:
            scan.status("Waiting for the next search slot")


if __name__ == "__main__":
    from scheduler import main

    raise SystemExit(main())
