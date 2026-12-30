"""Mode-specific release eligibility and ranking."""
from datetime import datetime
import re
import sys
from urllib.parse import urlsplit
from library_state import posting_key

SCORE_TIE_REASON = re.compile(r"Existing file on disk has a[n]? equal or higher Custom Format score: -?\d+",
                              re.IGNORECASE)
def original_grab(history, current):
    """Identify the successful NZB that accounts for the installed release."""
    imported = max((event for event in history if event["eventType"] == "downloadFolderImported"),
                   key=lambda event: event["id"], default=None)
    if not imported or not imported.get("downloadId"):
        return None
    grabbed = max((
        event for event in history if event["eventType"] == "grabbed"
        and event.get("downloadId") == imported["downloadId"] and event["id"] < imported["id"]
    ), key=lambda event: event["id"], default=None)
    if not grabbed:
        return None
    if current.get("id") and str(imported["data"].get("fileId")) == str(current["id"]):
        return grabbed
    # A library move or reimport can assign a new file ID. Require the old
    # import to agree with the current release group before using its posting.
    current_group = (current.get("releaseGroup") or "").strip().casefold()
    old_group = (imported["data"].get("releaseGroup") or grabbed["data"].get("releaseGroup") or "").strip().casefold()
    return grabbed if current_group and current_group == old_group else None


def same_posting(release, grab):
    identity = (grab or {}).get("data", {})
    old_guid, guid = identity.get("guid"), release.get("guid")
    if not old_guid or not guid:
        return False
    if guid == old_guid and identity.get("indexerId") is not None:
        if str(release.get("indexerId")) == str(identity["indexerId"]):
            return True
    size = release.get("size")
    if (not identity.get("indexer") or release.get("indexer") != identity["indexer"]
            or not isinstance(size, int) or size <= 0 or str(size) != str(identity.get("size"))):
        return False
    try:
        old_date, date = identity.get("publishedDate"), release.get("publishDate")
        same_date = bool(old_date and date
                         and datetime.fromisoformat(old_date) == datetime.fromisoformat(date))
    except ValueError:
        same_date = False
    if guid == old_guid:
        info_url = identity.get("nzbInfoUrl")
        return same_date or bool(info_url and info_url in (release.get("infoUrl"), release.get("commentUrl")))

    # A proxy host can change while the provider's item path and metadata stay fixed.
    if not same_date or not grab.get("sourceTitle"):
        return False
    if release["title"].strip().casefold() != grab["sourceTitle"].strip().casefold():
        return False
    try:
        old_url, url = urlsplit(old_guid), urlsplit(guid)
        return bool(old_url.hostname and url.hostname
                    and old_url.scheme in ("http", "https") and url.scheme in ("http", "https")
                    and old_url.path not in ("", "/", "/api")
                    and (old_url.path, old_url.query, old_url.fragment) == (url.path, url.query, url.fragment))
    except ValueError:
        return False




def quality(row):
    return (row.get("quality") or {}).get("quality") or {}


def language_ids(row):
    return sorted({item["id"] for item in row.get("languages") or []})


def metadata(row):
    return {
        "quality": {key: quality(row).get(key) for key in ("id", "name")},
        "languages": language_ids(row) if row.get("languages") is not None else None,
        "edition": row.get("edition"),
        "custom_format_score": row.get("customFormatScore"),
    }


def evaluate(mode, movie_id, current, releases, history=(), attempted=()):
    """Return ranked releases and a sanitized-at-write explanation for every row."""
    ranked, details = [], []
    original = original_grab(history, current) if mode == "recovery" else None
    latest = max((event for event in history if event["eventType"] == "grabbed"),
                 key=lambda event: event["date"], default=None) if mode == "recovery" else None
    floor = current.get("customFormatScore")
    for position, release in enumerate(releases):
        score = release.get("customFormatScore")
        guid, indexer_id = release.get("guid"), release.get("indexerId")
        posting = posting_key(indexer_id, guid) if isinstance(guid, str) and guid and (
            type(indexer_id) is int and indexer_id > 0) else None
        exact_original = same_posting(release, original) if original else False
        exact_latest = same_posting(release, latest) if latest else False
        radarr = release.get("rejections") or []
        reasons = []
        if not posting:
            reasons.append("invalid_posting_identity")
        if release.get("mappedMovieId") != movie_id:
            reasons.append("different_movie")
        if release.get("protocol") != "usenet":
            reasons.append("unsupported_protocol")
        if release.get("downloadAllowed") is not True:
            reasons.append("download_disallowed")
        if release.get("temporarilyRejected") is not False and (
                mode == "upgrade" or release.get("temporarilyRejected")):
            reasons.append("temporarily_rejected")
        rejected = release.get("approved") is not True or bool(radarr) or release.get("rejected") is True
        if mode == "upgrade":
            if rejected or release.get("rejected") is not False:
                reasons.append("radarr_rejected")
            rank = (position,)
        else:
            if quality(release).get("id") != quality(current).get("id"):
                reasons.append("quality_mismatch")
            if language_ids(release) != language_ids(current):
                reasons.append("language_mismatch")
            if (release.get("edition") or "").strip().casefold() != (current.get("edition") or "").strip().casefold():
                reasons.append("edition_mismatch")
            if type(score) is not int or (score < floor and not exact_original):
                reasons.append("custom_format_score_mismatch")
            if rejected and not (type(score) is int and score <= floor and len(radarr) == 1
                                 and SCORE_TIE_REASON.fullmatch(radarr[0])):
                reasons.append("radarr_rejected")
            priority = 0 if type(score) is int and score > floor else 1 if exact_original else 2
            rank = (priority, -score if type(score) is int else 0, not exact_latest,
                    release.get("releaseWeight", sys.maxsize), release.get("title", ""), indexer_id)
        prior = posting is not None and posting in attempted
        info = dict(metadata(release), title=release.get("title"), indexer=release.get("indexer"),
                    approved=release.get("approved"), download_allowed=release.get("downloadAllowed"),
                    temporarily_rejected=release.get("temporarilyRejected"), posting=posting,
                    radarr_rejections=radarr, reasons=reasons, previously_attempted=prior,
                    verified_original=exact_original if mode == "recovery" else None,
                    latest_grab_match=exact_latest if mode == "recovery" else None,
                    eligible_before_attempt_history=not reasons, rank=None)
        if prior:
            reasons.append("previously_attempted")
        if not reasons:
            ranked.append((rank, release, info))
        details.append(info)
    ranked.sort(key=lambda entry: entry[0])
    for number, (_, _, info) in enumerate(ranked, 1):
        info["rank"] = number
    return [(release, info) for _, release, info in ranked], details


def search_report(mode, current, candidates, rows):
    eligible = sum(row["eligible_before_attempt_history"] for row in rows)
    return {
        "installed": metadata(current),
        "release_count": len(rows),
        "eligible_candidate_count": eligible,
        "remaining_eligible_candidates": len(candidates),
        "ranking_policy": ("radarr_order" if mode == "upgrade"
                           else "higher_score_then_verified_original_then_other_ties"),
        "candidates": rows,
        "selected": None,
    }


def empty_outcome(report):
    if not report["release_count"]:
        return "no_search_results"
    if not report["eligible_candidate_count"]:
        return "no_eligible_candidates"
    return "exhausted_eligible_candidates"
