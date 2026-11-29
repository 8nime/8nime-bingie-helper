# -*- coding: utf-8 -*-
"""Local-first favourites + ratings, reconciled with AniList by a background queue.

A favourite / like / dislike / reset is applied to this local store INSTANTLY (the UI and the My
List row read it), and a job is queued; the boot service sends the jobs to AniList one per tick
with retry + backoff, so nothing the user does ever waits on the network. Local state wins until
its jobs are acknowledged; if AniList keeps failing the local state simply stays.

  items : {"<anilist_id>": {"mal_id": int, "fav": bool|None, "rating": "like"|"dislike"|""|None}}
  queue : [{"id", "mal_id", "op": "fav"|"score"|"reset", "value", "ts", "attempts", "next"}]
A None means "no local opinion" (defer to AniList); rating "" means "explicitly unrated".
"""
import time

from resources.lib import store

_FILE = "favorites.json"
_BACKOFF = (30, 120, 600, 3600)  # seconds between retries of a failing job (last value repeats)


def _path():
    return store.store_path(_FILE)


def _load():
    data = store.read_json(_path(), {}) or {}
    data.setdefault("items", {})
    data.setdefault("queue", [])
    data.setdefault("pinned", {})     # My List members AniList cannot hold (non-PLANNING entry / no account)
    data.setdefault("ratings", {})    # likes/dislikes AniList has no entry to hold
    return data


def _save(data):
    store.atomic_write_json(_path(), data)


def local_favorite(anilist_id):
    """True / False when the user decided locally, None to defer to AniList."""
    item = _load()["items"].get(str(anilist_id))
    return None if not item else item.get("fav")


def local_rating(anilist_id):
    data = _load()
    item = data["items"].get(str(anilist_id))
    if item and item.get("rating") is not None:
        return item.get("rating")
    return data["ratings"].get(str(anilist_id))


def pinned():
    """{anilist_id: mal_id} of titles on My List that live only here (see process_job)."""
    return {int(k): v for k, v in _load()["pinned"].items()}


def is_pinned(anilist_id):
    return str(int(anilist_id)) in _load()["pinned"]


def pin(anilist_id, mal_id):
    data = _load()
    data["pinned"][str(int(anilist_id))] = mal_id
    _save(data)


def unpin(anilist_id):
    data = _load()
    if data["pinned"].pop(str(int(anilist_id)), None) is not None:
        _save(data)


def keep_rating(anilist_id, label):
    """Remember a like/dislike locally when AniList has no list entry to hold it."""
    data = _load()
    data["ratings"][str(int(anilist_id))] = label
    _save(data)


def forget_rating(anilist_id):
    data = _load()
    if data["ratings"].pop(str(int(anilist_id)), None) is not None:
        _save(data)


def favorite_overrides():
    """{anilist_id: bool} for every title with a local favourite decision (My List merge)."""
    out = {}
    for key, item in _load()["items"].items():
        if item.get("fav") is not None:
            out[int(key)] = bool(item["fav"])
    return out


def _enqueue(data, anilist_id, mal_id, op, value):
    key = int(anilist_id)
    keep = []
    for job in data["queue"]:
        same = int(job["id"]) == key
        # last write wins per kind; a reset supersedes everything queued before it
        if same and (job["op"] == op or op == "reset"):
            continue
        keep.append(job)
    keep.append({"id": key, "mal_id": mal_id, "op": op, "value": value,
                 "ts": time.time(), "attempts": 0, "next": 0})
    data["queue"] = keep


def set_favorite(anilist_id, mal_id, want, queue=True):
    """queue=False is the no-account mode: only the local pinned list changes, nothing is synced."""
    data = _load()
    key = str(int(anilist_id))
    if not queue:
        if want:
            data["pinned"][key] = mal_id
        else:
            data["pinned"].pop(key, None)
        _save(data)
        return
    item = data["items"].setdefault(key, {})
    item["mal_id"], item["fav"] = mal_id, bool(want)
    _enqueue(data, anilist_id, mal_id, "fav", bool(want))
    _save(data)


def set_rating(anilist_id, mal_id, label, score, queue=True):
    data = _load()
    key = str(int(anilist_id))
    if not queue:
        data["ratings"][key] = label
        _save(data)
        return
    item = data["items"].setdefault(key, {})
    item["mal_id"], item["rating"] = mal_id, label
    _enqueue(data, anilist_id, mal_id, "score", float(score))
    _save(data)


def reset(anilist_id, mal_id, queue=True):
    data = _load()
    key = str(int(anilist_id))
    data["pinned"].pop(key, None)
    data["ratings"].pop(key, None)
    if not queue:
        data["items"].pop(key, None)
        _save(data)
        return
    data["items"][key] = {"mal_id": mal_id, "fav": False, "rating": ""}
    _enqueue(data, anilist_id, mal_id, "reset", None)
    _save(data)


_MIGRATE_SCORES = {"like": 85.0, "dislike": 25.0}  # same scores the like / dislike buttons send


def enqueue_migration():
    """Queue the no-account favourites and ratings for AniList (called right after login).

    Only ENQUEUES: pinned / ratings are left untouched, process_job decides what AniList gets.
    Idempotent: a title that already has a pending job of that kind is skipped (its retry
    backoff is kept). Returns the number of jobs queued."""
    data = _load()
    pending_keys = {(int(j["id"]), j["op"]) for j in data["queue"]}
    queued = 0
    for key, mal_id in list(data["pinned"].items()):
        mid = int(key)
        if (mid, "fav") in pending_keys:
            continue
        _enqueue(data, mid, mal_id, "fav", True)
        pending_keys.add((mid, "fav"))
        queued += 1
    for key, label in list(data["ratings"].items()):
        score = _MIGRATE_SCORES.get(label)
        mid = int(key)
        if score is None or (mid, "score") in pending_keys:
            continue
        mal_id = (data["items"].get(key) or {}).get("mal_id")
        _enqueue(data, mid, mal_id, "score", score)
        pending_keys.add((mid, "score"))
        queued += 1
    if queued:
        _save(data)
    return queued


def next_due(now=None):
    """The first queued job whose retry time has come (oldest first), or None."""
    now = time.time() if now is None else now
    for job in _load()["queue"]:
        if (job.get("next") or 0) <= now:
            return job
    return None


def pending():
    return len(_load()["queue"])


def done(job, now=None):
    """AniList accepted it: drop the job; when nothing else is queued for that title the local
    override is no longer needed (the server now agrees), so it is removed too."""
    data = _load()
    key = int(job["id"])
    data["queue"] = [j for j in data["queue"] if not (int(j["id"]) == key and j["op"] == job["op"]
                                                     and j.get("ts") == job.get("ts"))]
    if not any(int(j["id"]) == key for j in data["queue"]):
        data["items"].pop(str(key), None)
    _save(data)


def failed(job, now=None):
    """AniList / network failed: keep the local state, retry later with backoff."""
    now = time.time() if now is None else now
    data = _load()
    for j in data["queue"]:
        if int(j["id"]) == int(job["id"]) and j["op"] == job["op"] and j.get("ts") == job.get("ts"):
            j["attempts"] = int(j.get("attempts") or 0) + 1
            j["next"] = now + _BACKOFF[min(j["attempts"] - 1, len(_BACKOFF) - 1)]
    _save(data)
