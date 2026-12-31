"""Isolated container smoke test. Run this file with a local Docker Engine."""
import argparse
import json
import shutil
import subprocess
import time
import uuid
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import urlsplit


def fixture(port=8123, host="0.0.0.0"):
    movie = {"id": 1, "title": "Fixture movie", "year": 2000, "monitored": True, "status": "released",
             "hasFile": True, "movieFileId": 10, "tags": []}
    calls = {"searches": 0, "posts": 0}
    recovery = False
    quality = {"quality": {"id": 30, "name": "Fixture quality"}}
    languages = [{"id": 1}]
    installed = {"id": 10, "quality": quality, "languages": languages, "customFormatScore": 100,
                 "relativePath": "Fixture movie [original].mkv"}
    release = {"guid": "fixture-posting", "indexerId": 2, "indexer": "Fixture indexer",
               "title": "Fixture replacement", "quality": quality, "languages": languages,
               "customFormatScore": 110, "mappedMovieId": 1, "protocol": "usenet",
               "approved": True, "rejected": False, "temporarilyRejected": False, "downloadAllowed": True}
    events = []

    class Handler(BaseHTTPRequestHandler):
        def send_json(self, payload):
            body = json.dumps(payload).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            nonlocal recovery
            url = urlsplit(self.path)
            if url.path == "/api":
                self.send_json({"queue": {"paused": False, "slots": [], "noofslots_total": 0}} if "mode=queue" in url.query
                               else {"history": {"ppslots": 0, "slots": []}})
                return
            if url.path == "/api/v3/release":
                calls["searches"] += 1
            if url.path == "/fixture/recovery":
                recovery = True
            self.send_json({
                "/calls": calls, "/api/v3/movie": [movie], "/api/v3/movie/1": movie,
                "/api/v3/tag": [], "/api/v3/release": [release] if recovery else [],
                "/api/v3/moviefile/10": installed, "/api/v3/parse": {"movie": movie},
                "/api/v3/downloadclient": [{"id": 7, "enable": True, "protocol": "usenet",
                                            "implementation": "Sabnzbd"}],
                "/api/v3/config/downloadclient": {"enableCompletedDownloadHandling": True,
                                                   "autoRedownloadFailed": False},
                "/api/v3/queue": {"totalRecords": 0, "records": []},
                "/api/v3/history/movie": events,
                "/api/v3/history": {"totalRecords": len(events), "records": events},
                "/api/v3/history/since": events[1:],
            }.get(url.path, []))

        def do_POST(self):
            calls["posts"] += 1
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            expected = {"guid": release["guid"], "indexerId": 2, "movieId": 1, "quality": quality,
                        "languages": languages, "shouldOverride": True, "downloadClientId": 7}
            if self.path != "/api/v3/release" or not recovery or payload != expected or events:
                self.send_error(400)
                return
            date = datetime.now(timezone.utc).isoformat()
            events.extend((
                {"id": 1, "movieId": 1, "downloadId": "SAB_fixture", "eventType": "grabbed", "date": date,
                 "data": {"guid": release["guid"], "indexerId": 2, "downloadClient": "SABnzbd"}},
                {"id": 2, "movieId": 1, "downloadId": "SAB_fixture", "eventType": "downloadFolderImported",
                 "date": date, "data": {"fileId": 10}},
            ))
            self.send_json({"guid": release["guid"]})

    with HTTPServer((host, port), Handler) as server:
        print(server.server_port, flush=True)
        server.serve_forever()


def docker(*args, capture=False):
    return subprocess.run(["docker", *args], check=True, text=True,
                          stdout=subprocess.PIPE if capture else None).stdout


def smoke():
    if not shutil.which("docker"):
        raise SystemExit("Docker CLI is unavailable. Run this smoke test on a local Docker Engine host.")
    root = Path(__file__).resolve().parents[1]
    suffix = uuid.uuid4().hex[:10]
    network, worker, mock, volume = (f"rescanarr-smoke-{key}-{suffix}"
                                    for key in ("net", "app", "fixture", "db"))
    image = f"rescanarr-smoke:{suffix}"
    resources = []

    def lookup(url):
        return docker("exec", worker, "python", "-c",
                      "import sys, urllib.request; print(urllib.request.urlopen(sys.argv[1], timeout=2).read().decode())",
                      url, capture=True)

    def settings(execution, mode, state):
        return ("--network", network, "--security-opt", "no-new-privileges:true", "-v", f"{state}:/config",
                "-e", f"RADARR_URL=http://{mock}:8123", "-e", "RADARR_API_KEY=smoke-radarr-api-key",
                "-e", f"SABNZBD_URL=http://{mock}:8123", "-e", f"SABNZBD_API_KEY={'f' * 32}",
                "-e", f"RESCANARR_EXECUTION={execution}", "-e", f"RESCANARR_MODE={mode}")

    def start(execution, mode="upgrade", state=volume):
        docker("run", "--detach", "--name", worker, *settings(execution, mode, state), image)

    def wait_until(action, predicate, timeout=30):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                result = action()
                if predicate(result):
                    return result
            except subprocess.CalledProcessError:
                pass
            time.sleep(0.5)
        docker("logs", worker)
        raise SystemExit("Timed out waiting for the isolated Rescanarr worker")

    try:
        docker("build", "--tag", image, str(root))
        resources.append(("image", "rm", image))
        docker("network", "create", "--internal", network)
        resources.append(("network", "rm", network))
        docker("volume", "create", volume)
        resources.append(("volume", "rm", volume))
        docker("run", "--detach", "--name", mock, "--network", network, "--entrypoint", "python",
               "-v", f"{Path(__file__).resolve()}:/fixture.py:ro", image, "/fixture.py", "--fixture")
        resources.append(("rm", "-f", mock))
        start("preview")
        resources.append(("rm", "-f", worker))
        preview = wait_until(lambda: lookup("http://127.0.0.1:9898/"),
                             lambda page: "Would Search the Next Movie" in page)
        assert "setInterval(refresh, 60000)" in preview
        assert json.loads(lookup(f"http://{mock}:8123/calls")) == {"searches": 0, "posts": 0}
        docker("exec", worker, "sh", "-c", "test ! -e /config/database/rescanarr.sqlite3")
        docker("rm", "-f", worker)
        start("search-only")
        result = wait_until(lambda: lookup("http://127.0.0.1:9898/api/v1/diagnostics?mode=upgrade"),
                            lambda report: "no_search_results" in report)
        assert json.loads(result)["schema_version"] == 1
        assert json.loads(lookup(f"http://{mock}:8123/calls")) == {"searches": 1, "posts": 0}
        lookup(f"http://{mock}:8123/fixture/recovery")
        docker("rm", "-f", worker)
        recovery_volume = f"{volume}-recovery"
        docker("volume", "create", recovery_volume)
        resources.insert(-1, ("volume", "rm", recovery_volume))
        docker("run", "--rm", *settings("preview", "recovery", recovery_volume), image,
               "python", "/app/cli.py", "recovery", "init")
        start("active", "recovery", recovery_volume)
        endpoint = "http://127.0.0.1:9898/api/v1/movies/1/attempts?mode=recovery&pass_id=1"
        active = wait_until(lambda: lookup(endpoint), lambda report: "intended_movie" in report, 90)
        movie = json.loads(active)["passes"][0]["movies"][0]
        assert [(item["download_id"], item["imported_movie_id"]) for item in movie["attempts"]] == [
            ("SAB_fixture", 1)
        ]
        docker("exec", worker, "sh", "-c", "test ! -e /config/outcomes")
        docker("restart", worker)
        page = wait_until(lambda: lookup("http://127.0.0.1:9898/"), lambda page: "Recovery Pass Complete" in page)
        assert all(label in page for label in ("Full History", "Failed History", "Summary"))
        assert "Radarr Library · <strong>1</strong> movies · <strong>1</strong> with files" in page
        assert "Recovery Snapshot Started on" in page and "0 Movies Added Since Snapshot" in page
        assert "Filter by title" not in page
        compact = json.loads(lookup("http://127.0.0.1:9898/api/v1/dashboard/outcomes?mode=recovery&pass_id=1"))
        assert [(item["movie_id"], item["category"]) for item in compact["movies"]] == [(1, "verified_import")]
        assert "searches" not in compact["movies"][0]
        docker("exec", worker, "sh", "-c", "test ! -e /config/outcomes")
        assert json.loads(lookup(f"http://{mock}:8123/calls")) == {"searches": 2, "posts": 1}
        print("Container smoke passed for preview, search-only, active recovery, verified import and restart.")
    finally:
        for command in reversed(resources):
            subprocess.run(["docker", *command], check=False, stdout=subprocess.DEVNULL)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fixture", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--port", type=int, default=8123, help=argparse.SUPPRESS)
    parser.add_argument("--host", default="0.0.0.0", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.fixture:
        fixture(args.port, args.host)
    else:
        smoke()
