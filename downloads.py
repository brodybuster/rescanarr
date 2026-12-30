"""Reconcile Radarr receipts, queue evidence and imports for both modes."""
import re
import time
from datetime import datetime

import requests

from library_state import ACTIVE, MAX_GRABS, NATIVE_GRACE, UNRESOLVED, clean, posting_key

RECEIPT_TIMEOUT = 900
IMPORT_TIMEOUT = 86400
MISSING = re.compile(r"missing articles?|not on your server|articles? (?:are )?(?:not found|unavailable)"
                     r"|aborted, cannot be completed|not enough repair blocks", re.I)
PROCESSING = re.compile(r"unpack(?:ing)? failed|post.processing (?:was aborted|failed)", re.I)
MISSING_NZB = re.compile(r"\bNZB\b.{0,40}\b(?:not found|removed|no longer available)\b", re.I)


def classify(message):
    if MISSING.search(message):
        return "articles_unavailable"
    if PROCESSING.search(message):
        return "post_processing_failed"
    return "download_failed"


def attempt_identity(item):
    return item["mode"], item["pass_id"], item["id"]


def observe(scan, item, source, detail):
    if not detail:
        return
    with scan.db:
        scan.db.execute("""
            INSERT OR IGNORE INTO attempt_evidence
                (mode,pass_id,attempt_id,observed_at,source,detail)
            VALUES (?,?,?,?,?,?)
        """, (*attempt_identity(item), int(time.time()), source, clean(detail, scan.secrets)))


def update(scan, item, state, detail, *, download_id=None, imported_movie_id=None):
    now = int(time.time())
    detail = clean(detail, scan.secrets)
    identity = attempt_identity(item)
    with scan.db:
        removed = scan.db.execute("""
            SELECT 1 FROM library_removals WHERE mode=? AND pass_id=? AND movie_id=?
        """, (item["mode"], item["pass_id"], item["movie_id"])).fetchone()
        if removed and item["detail"] and (state != item["state"] or detail != item["detail"]):
            scan.db.execute("""
                INSERT OR IGNORE INTO attempt_evidence
                    (mode,pass_id,attempt_id,observed_at,source,detail)
                VALUES (?,?,?,?,'previous_attempt_status',?)
            """, (*identity, item["updated_at"], clean(f'{item["state"]}: {item["detail"]}', scan.secrets)))
        scan.db.execute("""
            UPDATE download_attempts SET state=?, detail=?, updated_at=?,
                download_id=coalesce(?,download_id), imported_movie_id=coalesce(?,imported_movie_id)
            WHERE mode=? AND pass_id=? AND id=? AND
                (state!=? OR detail!=? OR (? IS NOT NULL AND download_id IS NOT ?)
                 OR (? IS NOT NULL AND imported_movie_id IS NOT ?))
        """, (state, detail, now, download_id, imported_movie_id, *identity,
              state, detail, download_id, download_id, imported_movie_id, imported_movie_id))
        if removed:
            return
        if item["mode"] == "upgrade":
            display_state = {
                "awaiting_confirmation": "submitting", "queued": "grab_confirmed",
                "awaiting_import": "grab_confirmed", "download_succeeded": "imported",
                "articles_unavailable": "failed", "post_processing_failed": "failed",
                "download_failed": "failed",
            }.get(state, state)
            scan.db.execute("""
                UPDATE movies SET state=?, detail=?, changed_at=?
                WHERE pass_id=? AND movie_id=? AND (state!=? OR detail!=?)
            """, (display_state, detail, now, item["pass_id"], item["movie_id"],
                  display_state, detail))
            return
        if state in ("submitting", "awaiting_confirmation", "fetch_failed_pending", "queued", "failure_pending"):
            return
        attempts, latest = scan.db.execute("""
            SELECT count(*), max(id) FROM download_attempts WHERE mode='recovery' AND pass_id=? AND movie_id=?
        """, (item["pass_id"], item["movie_id"])).fetchone()
        if latest != item["id"]:
            return
        closed = scan.db.execute("SELECT completed_at FROM recovery_passes WHERE id=?",
                                 (item["pass_id"],)).fetchone()[0]
        next_state, outcome = "searched", state
        if not closed and state == "articles_unavailable" and item["native_retries"]:
            next_state, outcome = "waiting_radarr", "Waiting for Radarr's automatic retry"
        elif not closed and attempts < MAX_GRABS and state in (
                "articles_unavailable", "nzb_unavailable", "indexer_fetch_failed"):
            next_state, outcome = "pending", "Release failed; fallback pending"
        scan.db.execute("""
            UPDATE recovery_movies SET state=?,outcome=?,
              attempts=CASE WHEN ? IN ('pending','waiting_radarr') THEN 0 ELSE attempts END
            WHERE pass_id=? AND id=? AND outcome IS NOT 'radarr_download_succeeded'
        """, (next_state, outcome, next_state, item["pass_id"], item["movie_id"]))
        if next_state != "searched":
            scan.db.execute("""
                INSERT INTO retry_events (pass_id,movie_id,recorded_at,state,detail,download_id)
                VALUES (?,?,?,?,?,?)
            """, (item["pass_id"], item["movie_id"], now, next_state, outcome, download_id or item["download_id"]))


def submit_recovery(scan, client, item, release, client_id):
    try:
        client.override(item["movie_id"], release, client_id)
    except requests.HTTPError as error:
        response = error.response
        code = response.status_code if response is not None else None
        detail = response.text[:8192] if response is not None else ""
        observe(scan, item, "radarr_submission", f"HTTP {code}")
        if code in (404, 409, 410) and MISSING_NZB.search(detail):
            update(scan, item, "nzb_unavailable", "Indexer explicitly reported missing NZB")
        elif code == 409 and "Getting release from indexer failed" in detail:
            update(scan, item, "fetch_failed_pending", "Radarr could not fetch the NZB from the indexer")
        else:
            update(scan, item, "awaiting_confirmation", f"Radarr HTTP {code}")
    except (requests.RequestException, ValueError, TypeError, KeyError) as error:
        observe(scan, item, "radarr_submission", type(error).__name__)
        update(scan, item, "awaiting_confirmation", type(error).__name__)
    else:
        observe(scan, item, "radarr_submission", "Radarr accepted the override")
        update(scan, item, "awaiting_confirmation", "Radarr accepted the override")


def receipt_matches(event, item):
    data = event.get("data") or {}
    guid, indexer = data.get("guid"), data.get("indexerId")
    return (event.get("eventType") == "grabbed" and event["id"] > item["previous_event_id"]
            and event.get("downloadId") and isinstance(guid, str) and indexer is not None
            and posting_key(indexer, guid) == item["posting"])


def import_events(events, item):
    valid = [event for event in events if event.get("movieId") and
             event.get("eventType") == "downloadFolderImported" and event["id"] > item["previous_event_id"]]
    return max(valid, key=lambda event: (event["movieId"] == item["movie_id"], event["id"]), default=None)


def record_import(scan, item, event):
    destination = event["movieId"]
    observe(scan, item, "radarr_import_history", f"Import event {event['id']} identifies movie {destination}")
    if destination == item["movie_id"]:
        update(scan, item, "download_succeeded", "Radarr confirmed the import for this movie",
               imported_movie_id=destination)
    else:
        update(scan, item, "imported_elsewhere",
               f"Radarr imported into movie {destination}; expected {item['movie_id']}",
               imported_movie_id=destination)


def same_id(value, expected):
    return isinstance(value, str) and isinstance(expected, str) and value.casefold() == expected.casefold()


def unfinished_grab(db, movie_id, history):
    """Detect recent grabs that can precede the appearance of a Radarr queue row."""
    latest = {}
    for event in history:
        download_id, kind = event.get("downloadId"), event.get("eventType")
        if isinstance(download_id, str) and kind in ("grabbed", "downloadFailed", "downloadFolderImported"):
            key = download_id.casefold()
            if key not in latest or event["id"] > latest[key]["id"]:
                latest[key] = event
    open_states = (*ACTIVE, *UNRESOLVED)
    marks = ",".join("?" for _ in open_states)
    resolved = {row[0].casefold() for row in db.execute(f"""
        SELECT download_id FROM download_attempts WHERE movie_id=? AND download_id IS NOT NULL
        AND state NOT IN ({marks})
    """, (movie_id, *open_states))}
    for download_id, event in latest.items():
        if event["eventType"] == "grabbed" and download_id not in resolved:
            # Missing dates are ambiguous. Radarr timestamps present on historic grabs limit stale holds.
            date = event.get("date")
            if not date or time.time() - datetime.fromisoformat(date).timestamp() < IMPORT_TIMEOUT:
                return True
    return False


def reconcile(scan, client, sab, allow_radarr_retries=False):
    states = (*ACTIVE, *UNRESOLVED)
    marks = ",".join("?" for _ in states)
    with scan.db:
        scan.db.execute(f"""
            UPDATE download_attempts SET native_retries=? WHERE mode='recovery'
                AND native_retries IS NULL AND state IN ({marks})
        """, (allow_radarr_retries, *states))
    items = scan.db.execute(f"SELECT * FROM download_attempts WHERE state IN ({marks}) ORDER BY requested_at",
                            states).fetchall()
    queue = {}
    if any(item["mode"] == "recovery" for item in items):
        queue = {row["downloadId"].casefold(): row for row in client.queue_items() if row.get("downloadId")}
    now = int(time.time())
    for item in items:
        download_id = item["download_id"]
        if not download_id:
            history = client.movie_history(item["movie_id"])
            receipt = max((event for event in history if receipt_matches(event, item)),
                          key=lambda event: event["id"], default=None)
            if not receipt:
                if now - item["requested_at"] >= RECEIPT_TIMEOUT and item["state"] not in UNRESOLVED:
                    state = "indexer_fetch_failed" if item["state"] == "fetch_failed_pending" else "submission_unknown"
                    update(scan, item, state, "No matching Radarr grab receipt. " + item["detail"])
                continue
            download_id = receipt["downloadId"]
            observe(scan, item, "radarr_grab_history", f"Grab event {receipt['id']} matched the posting")
            update(scan, item, "queued", "Radarr confirmed the grab", download_id=download_id)
            item = scan.db.execute("""
                SELECT * FROM download_attempts WHERE mode=? AND pass_id=? AND id=?
            """, attempt_identity(item)).fetchone()

        events = [event for event in client.download_history(download_id)
                  if same_id(event.get("downloadId"), download_id) and event["id"] > item["previous_event_id"]]
        imported = import_events(events, item)
        if imported:
            record_import(scan, item, imported)
            continue
        failures = [event for event in events if event.get("eventType") == "downloadFailed"]
        row = queue.get(download_id.casefold(), {})
        messages = " | ".join(str(message) for entry in row.get("statusMessages", [])
                              for message in (entry.get("title"), *(entry.get("messages") or [])) if message)
        processing_warning = (row.get("trackedDownloadStatus") in ("warning", "error")
                              and PROCESSING.search(messages))
        if failures or row.get("status") == "failed" or processing_warning:
            history_message = ((max(failures, key=lambda event: event["id"]).get("data") or {}).get("message")
                               if failures else None)
            if failures:
                observe(scan, item, "radarr_failure_history",
                        history_message or "Radarr downloadFailed event had no message")
            if row.get("status") == "failed":
                messages = messages or "Queue status failed"
            observe(scan, item, "radarr_queue", messages)
            message = " | ".join(part for part in (history_message, messages) if part)
            classification = classify(message)
            if classification == "download_failed":
                sab_message = sab.failure_detail(download_id)
                if isinstance(sab_message, str) and sab_message:
                    observe(scan, item, "sabnzbd_history", sab_message)
                    message = " | ".join(part for part in (message, sab_message) if part)
                    classification = classify(message)
            if failures or classification != "download_failed" or item["mode"] == "upgrade":
                update(scan, item, classification, message or "Radarr recorded a download failure")
            elif item["state"] == "failure_pending":
                if now - item["updated_at"] >= RECEIPT_TIMEOUT:
                    update(scan, item, "needs_review", item["detail"])
            elif item["state"] not in UNRESOLVED:
                update(scan, item, "failure_pending", message or "Waiting for failure evidence")
            continue
        if row.get("status") == "completed" and item["state"] == "queued":
            observe(scan, item, "radarr_queue", "SABnzbd completion reported by Radarr")
            update(scan, item, "awaiting_import", "SABnzbd completion reported by Radarr")
            continue
        if item["state"] == "failure_pending" and now - item["updated_at"] >= RECEIPT_TIMEOUT:
            update(scan, item, "needs_review", item["detail"])
        elif item["state"] == "awaiting_import" and now - item["updated_at"] >= IMPORT_TIMEOUT:
            update(scan, item, "import_unconfirmed", "No matching Radarr import")
        elif (item["state"] == "queued" and not row and now - item["requested_at"] >= IMPORT_TIMEOUT):
            update(scan, item, "import_unconfirmed", "Download absent from queue with no verified import")
