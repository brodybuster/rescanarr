#!/usr/bin/env python3

import fcntl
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
import yaml

from logging_setup import setup_application_logger
from progress_report import DASHBOARD, PostProcessingSnapshot, QueueJob, QueueSnapshot
from scan_state import PASS_RECHECK_SECONDS, ScanState, posting_key

CONFIG_PATH = Path("/config/config.yaml")
POLL_SECONDS = 60
RECEIPT_TIMEOUT = 15 * 60
IMPORT_TIMEOUT = 24 * 60 * 60
API_ERRORS = (requests.RequestException, ValueError, KeyError, TypeError)
dry_run_library = None


@dataclass
class AppConfig:
    radarr_url: str
    api_key: str
    sabnzbd_url: str
    sabnzbd_api_key_file: Path | None = None
    state_dir: Path = CONFIG_PATH.parent / "database"
    report_dir: Path = CONFIG_PATH.parent
    ignore_tag_name: str = "ignore"
    minimum_age_days: int = 0
    search_cooldown_days: int = 30
    dry_run: bool = False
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
        "search_cooldown_days": "RESCANARR_SEARCH_COOLDOWN_DAYS", "dry_run": "RESCANARR_DRY_RUN",
        "request_timeout": "RESCANARR_REQUEST_TIMEOUT", "radarr_web_url": "RADARR_WEB_URL",
        "sabnzbd_web_url": "SABNZBD_WEB_URL", "web_port": "RESCANARR_WEB_PORT",
    }
    raw = {}
    core = ("RADARR_URL", "RADARR_API_KEY", "SABNZBD_URL")
    supplied = all(os.environ.get(key) for key in core) and (
        os.environ.get("SABNZBD_API_KEY") or os.environ.get("SABNZBD_API_KEY_FILE")
    )
    if not supplied and path.exists():
        try:
            raw = yaml.safe_load(path.read_text(encoding="utf-8"))
        except yaml.YAMLError:
            raise ValueError("config.yaml is not valid YAML") from None
        if not isinstance(raw, dict):
            raise ValueError("config.yaml must contain a mapping")
    for field, name in settings.items():
        if value := os.environ.get(name):
            raw[field] = value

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
        ("minimum_age_days", 0, 0),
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
        sabnzbd_api_key_file=path.parent / key_file if key_file else None,
        sabnzbd_api_key=sab_key,
        radarr_web_url=service_url(raw.get("radarr_web_url") or radarr_url, "RADARR_WEB_URL"),
        sabnzbd_web_url=service_url(raw.get("sabnzbd_web_url") or sabnzbd_url, "SABNZBD_WEB_URL"),
        state_dir=path.parent / "database",
        report_dir=path.parent,
        ignore_tag_name=str(raw.get("ignore_tag_name", "ignore")),
        dry_run=parse_bool(raw.get("dry_run", False), "dry_run"),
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
        DASHBOARD.serve(config.report_dir, config.web_port, logger)


def setup_logging(config_path: Path) -> tuple[logging.Logger, Path]:
    config_path = Path(config_path)
    logger, log_file = setup_application_logger(
        app_name="rescanarr",
        log_filename="rescanarr.log",
        log_dir=config_path.parent / "logs",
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

    def movies(self):
        rows = self.get("movie")
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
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

    def check_download_client(self):
        clients = [row for row in self.get("downloadclient")
                   if row.get("enable") is True and row.get("protocol") == "usenet"]
        if len(clients) != 1 or clients[0].get("implementation") != "Sabnzbd":
            return "Expected exactly one enabled Usenet client in Radarr, using SABnzbd"
        if self.get("config/downloadclient").get("enableCompletedDownloadHandling") is not True:
            return "Radarr Completed Download Handling is disabled"
        return None

    def find_release(self, movie_id):
        releases = self.get("release", movieId=movie_id)
        if not isinstance(releases, list) or any(not isinstance(row, dict) for row in releases):
            raise ValueError("Invalid Radarr release response")
        return next((row for row in releases if (
            row.get("approved") is True and row.get("downloadAllowed") is True
            and row.get("rejected") is False and row.get("temporarilyRejected") is False
            and row.get("mappedMovieId") == movie_id and row.get("protocol") == "usenet"
            and isinstance(row.get("guid"), str) and row["guid"]
            and type(row.get("indexerId")) is int and row["indexerId"] > 0
        )), None)

    def grab(self, release):
        response = self.request("POST", "release", json={
            "guid": release["guid"], "indexerId": release["indexerId"],
        })
        if not isinstance(response, dict) or response.get("guid") != release["guid"]:
            raise ValueError("Unrecognized Radarr grab response")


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
                str(slot.get("filename") or "Unnamed job"), str(slot.get("cat") or "Default"),
                str(slot.get("status") or "Unknown"), slot.get("percentage"), str(slot.get("timeleft") or ""),
            ) for slot in slots[:3])
            return QueueSnapshot(checked_at, reason, total, paused or paused_all,
                                 str(queue.get("timeleft") or ""), jobs)
        except API_ERRORS + (AttributeError,):
            # Request exceptions can contain the authenticated URL.
            return QueueSnapshot(checked_at, "Could not verify the SABnzbd queue")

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
                str(row.get("name") or row.get("nzb_name") or "Unnamed job"),
                str(row.get("category") or "Default"), str(row.get("status") or "Unknown"), None, "",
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


def ordered_library(config, client):
    ignore_tag = get_tag_id_by_name(config.ignore_tag_name, client.get("tag"))
    earliest = datetime.min.replace(tzinfo=timezone.utc)
    movies = []
    for movie in client.movies():
        last = parse_iso_datetime(get_movie_last_search_time(movie))
        added = parse_iso_datetime(get_movie_date_added(movie))
        reason = ineligible_reason(movie, ignore_tag, config.minimum_age_days)
        if reason is None and was_searched_recently(movie, config.search_cooldown_days):
            reason = "Radarr search cooldown"
        title = str(movie.get("title", "Unknown"))
        sort_key = (last is not None, last or earliest, added or earliest, title.casefold())
        movies.append((sort_key, (movie["id"], title, reason, movie.get("titleSlug"))))
    return [entry for _, entry in sorted(movies, key=lambda item: item[0])]


def reconcile(scan, client):
    for item in scan.outstanding():
        download_id = item["download_id"]
        if not download_id:
            receipts = client.movie_history(item["movie_id"])
            receipt = next((event for event in receipts if (
                event["id"] > item["history_id"] and event["eventType"] == "grabbed"
                and event.get("downloadId")
                and isinstance((event.get("data") or {}).get("guid"), str)
                and posting_key(event["data"]["guid"]) == item["posting"]
                and str((event.get("data") or {}).get("indexerId")) == str(item["indexer_id"])
            )), None)
            if receipt is None:
                if time.time() - item["submitted_at"] >= RECEIPT_TIMEOUT:
                    scan.mark(item, "submission_unknown", "No matching Radarr grab receipt. Review required.")
                continue
            download_id = receipt["downloadId"]
            scan.mark(item, "grab_confirmed", "Radarr confirmed the grab", download_id)

        events = [event for event in client.download_history(download_id)
                  if event.get("downloadId") == download_id and event["id"] > item["history_id"]]
        imports = [event for event in events if event["eventType"] == "downloadFolderImported"]
        if any(event.get("movieId") == item["movie_id"] for event in imports):
            scan.mark(item, "imported", "Radarr confirmed the import for this movie")
        elif any(type(event.get("movieId")) is int and event["movieId"] > 0 for event in imports):
            scan.mark(item, "imported_elsewhere", "Radarr imported this download into a different movie")
        elif failures := [event for event in events if event["eventType"] == "downloadFailed"]:
            event = max(failures, key=lambda row: row["id"])
            message = str((event.get("data") or {}).get("message", ""))
            if re.search(r"missing articles|repair blocks|aborted, cannot be completed", message, re.I):
                detail = "SABnzbd could not obtain enough Usenet articles or repair blocks"
            elif re.search(r"unpack|post.processing", message, re.I):
                detail = "SABnzbd post-processing failed"
            else:
                detail = "Radarr recorded a download failure. See the movie's Radarr history."
            scan.mark(item, "failed", detail)
        elif time.time() - item["submitted_at"] >= IMPORT_TIMEOUT:
            scan.mark(item, "import_unconfirmed", "No matching Radarr import. Review required.")


def process_movie(config, client, sab, scan, item):
    movie_id = item["movie_id"]
    ignore_tag = get_tag_id_by_name(config.ignore_tag_name, client.get("tag"))
    movie = client.movie(movie_id)
    scan.remember_title_slug(movie)
    reason = ineligible_reason(movie, ignore_tag, config.minimum_age_days)
    if reason is None and not item["searched"] and was_searched_recently(movie, config.search_cooldown_days):
        reason = "Radarr search cooldown"
    if reason:
        scan.mark(item, "skipped", reason)
        return

    if client.has_queue_item(movie_id):
        scan.defer(item, "Radarr already has this movie in its queue")
        return
    scan.begin_search(item, POLL_SECONDS)
    scan.status("Searching Radarr")
    publish_progress(config, sab, **scan.report_data())
    try:
        release = client.find_release(movie_id)
    except API_ERRORS as error:
        scan.record_recent_search(movie, f"Search failed ({type(error).__name__})")
        raise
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
    if client.has_queue_item(movie_id):
        scan.defer(item, "This movie entered the Radarr queue during the search")
        return

    history_id = max((event["id"] for event in client.movie_history(movie_id)), default=0)
    reason = sab.wait_reason()
    if reason:
        scan.defer(item, reason)
        scan.status(reason)
        return
    scan.record_submission(item, release, history_id, POLL_SECONDS)
    try:
        client.grab(release)
    except API_ERRORS:
        # The client may already have accepted the download. Reconcile before retrying anything.
        scan.mark(item, "submitting", "Radarr reply uncertain. Waiting for a matching grab receipt.")
    else:
        scan.mark(item, "submitting", "Radarr accepted the request. Waiting for a matching grab receipt.")
    scan.status("Waiting for Radarr to confirm the previous submission")


def publish_progress(config, sab, **report):
    DASHBOARD.publish(config, sab.snapshot, post_processing=sab.post_processing, **report)


def preview_library(config, client, logger):
    global dry_run_library
    now = time.time()
    scope = (config.radarr_url, config.ignore_tag_name, config.minimum_age_days, config.search_cooldown_days)
    previous = dry_run_library if dry_run_library and dry_run_library[0] == scope else None
    if previous and previous[1] > now:
        return previous[2]
    try:
        movies = ordered_library(config, client)
    except API_ERRORS as error:
        logger.warning("[DRY RUN] Library refresh will retry (%s)", type(error).__name__)
        return previous[2] if previous else None
    dry_run_library = (scope, now + PASS_RECHECK_SECONDS, movies)
    return movies


def run_once(config: AppConfig, logger: logging.Logger) -> None:
    client = RadarrClient(config.radarr_url, config.api_key, config.request_timeout)
    sab = Sabnzbd(config.sabnzbd_url, config.sabnzbd_api_key_file, config.sabnzbd_api_key)
    if config.dry_run:
        reason = sab.poll()
        movies = preview_library(config, client, logger)
        library_size = len(movies) if movies is not None else None
        item, searches = ScanState.preview(config.state_dir, config.radarr_url)
        if reason:
            logger.info("[DRY RUN] Waiting | %s", reason)
            publish_progress(config, sab, status=reason, library_size=library_size, searches=searches)
            return
        if item is None and movies is not None:
            item = next(((movie_id, title, slug) for movie_id, title, reason, slug in movies
                         if reason is None), None)
        if item:
            logger.info("[DRY RUN] Would search movie %s | %s", *item[:2])
            publish_progress(config, sab, status="Would search the next movie",
                             next_movie={"title": item[1], "title_slug": item[2]}, library_size=library_size,
                             searches=searches)
        else:
            status = "Radarr library unavailable" if movies is None else "No eligible movie"
            logger.info("[DRY RUN] %s", status)
            publish_progress(config, sab, status=status, library_size=library_size, searches=searches)
        return

    config.state_dir.mkdir(parents=True, exist_ok=True)
    with (config.state_dir / "rescanarr.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            logger.info("Another Rescanarr process is using this scan state")
            return
        with closing(ScanState(config.state_dir, config.radarr_url, logger)) as scan:
            try:
                run_scan(config, client, sab, scan)
            except API_ERRORS as error:
                scan.status(f"Waiting for Radarr ({type(error).__name__})")
                raise
            finally:
                publish_progress(config, sab, **scan.report_data())


def run_scan(config, client, sab, scan):
    reason = sab.poll()
    reconcile(scan, client)
    active_pass_id = scan.active_pass_id()
    library_check_due = scan.library_check_due()
    search_due = scan.search_due()
    can_start_pass = active_pass_id is None and not reason and search_due and library_check_due
    if active_pass_id is not None and library_check_due:
        try:
            movies = ordered_library(config, client)
        except API_ERRORS as error:
            scan.logger.warning("Library refresh will retry (%s)", type(error).__name__)
        else:
            scan.append_new_movies(active_pass_id, movies)
    elif not can_start_pass and scan.library_size_check_due():
        try:
            library_size = len(client.movies())
        except API_ERRORS as error:
            scan.logger.warning("Library count will retry (%s)", type(error).__name__)
        else:
            with scan.db:
                scan.remember_library_size(library_size, int(time.time()))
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
        scan.snapshot(ordered_library(config, client))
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
