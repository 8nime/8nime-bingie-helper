# -*- coding: utf-8 -*-
"""Franchise grouping for the ranked Home rows.

A ranked row lists one tile per AniList entry, so a franchise with several seasons
(Gintama S1..S4, Vinland Saga + Season 2) used to fill a row on its own. Here every
entry gets a franchise key and a row keeps only the first (best-ranked) tile per key.

Franchise identity is the Fribb TVDB map (season_map.py):
  * a TV season (is_tv, season >= 1) listed in tvdb_members[tvdb_id]  -> ("tvdb:<tvdb_id>")
  * anything else -- an entry with no TVDB mapping, a movie/ONA/OVA/special, or an
    "orphan" whose Fribb record has no season block (so it is not in tvdb_members)
    -> its own key ("anilist:<id>"), so it is never grouped with another entry.

Only offline, indexed single-key lookups are used (season_map.lookup + members read one
~15 KB shard each). The full season map is never loaded here: when the sharded index is
not ready the module degrades to "no grouping" instead of paying the full-file parse.

Keys are persisted in franchise_keys.json (AniList id -> key) so a plugin call, which is a
fresh process, does not repeat the shard reads for titles it has already keyed. The file is
tied to the season map's on-disk identity (_stamp): when the map is rewritten the stamp
changes and the stored keys are ignored. Nothing is cached while the index is not ready.
"""
import os
from contextlib import contextmanager

from resources.lib import season_map, store

_KEYS_FILE = "franchise_keys.json"

# In-memory key cache, loaded at most once per process: {"stamp": str, "keys": {id: key}}.
_mem = None
_mem_loaded = False
_dirty = False
_depth = 0


def _int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def index_ready():
    """True when a lookup is cheap: the sharded index exists or the map is already in memory."""
    return bool(season_map._LOADED or season_map._idx_ready())


def _stamp():
    """Identity of the season map on disk, or None when there is no ready index to key against.

    Two os.stat calls, no parsing: the index ready marker is rewritten on every index build
    (after the shards), and the full map file is rewritten by every refresh. Either changing
    means the cached keys may be stale."""
    try:
        ready = os.stat(os.path.join(season_map._idx_dir(), "ready.json"))
    except OSError:
        return None
    try:
        full = os.stat(season_map._cache_path())
        full_part = "%d-%d" % (full.st_mtime_ns, full.st_size)
    except OSError:
        full_part = "-"
    return "%d-%d:%s" % (ready.st_mtime_ns, ready.st_size, full_part)


def _keys_path():
    return store.store_path(_KEYS_FILE)


def _cache():
    """The {id: key} dict for the current season-map identity, or None when caching is off."""
    global _mem, _mem_loaded, _dirty
    stamp = _stamp()
    if stamp is None:
        return None
    if not _mem_loaded:
        _mem_loaded = True
        keys = {}
        data = store.read_json(_keys_path(), None)
        if isinstance(data, dict) and data.get("stamp") == stamp and isinstance(data.get("keys"), dict):
            keys = data["keys"]
        _mem = {"stamp": stamp, "keys": keys}
    elif _mem["stamp"] != stamp:
        # The season map changed while this process was running: start over.
        _mem = {"stamp": stamp, "keys": {}}
        _dirty = True
    return _mem["keys"]


def _flush():
    global _dirty
    if _dirty and _mem is not None:
        store.atomic_write_json(_keys_path(), {"stamp": _mem["stamp"], "keys": _mem["keys"]})
    _dirty = False


@contextmanager
def batch():
    """Group several grouping calls under one key-cache flush (one write, at the outermost exit)."""
    global _depth
    _depth += 1
    try:
        yield
    finally:
        _depth -= 1
        if _depth == 0:
            _flush()


def _lookup_key(aid, mid):
    tvdb_id, _season = season_map.lookup(anilist_id=aid, mal_id=mid)
    if tvdb_id is None:
        return "anilist:%d" % aid
    for member in season_map.members(tvdb_id):
        if not (member["is_tv"] and member["season"] >= 1):
            continue
        if member["anilist"] == aid or (mid is not None and member["mal"] == mid):
            return "tvdb:%d" % tvdb_id
    return "anilist:%d" % aid


def franchise_key(media):
    """Franchise key string for an AniList media dict, or None when it cannot be keyed.

    "tvdb:<id>" for a TV season of a Fribb TVDB series, "anilist:<id>" otherwise (orphans,
    movies, specials and anything unmapped are never grouped). A key already in the persistent
    cache is returned without touching the season map. Callers must check index_ready() first:
    without the index this would trigger the full map load.
    """
    global _dirty
    aid = _int(media.get("id"))
    if aid is None:
        return None
    cache = _cache()
    sid = str(aid)
    if cache is not None:
        hit = cache.get(sid)
        if hit is not None:
            return hit
    key = _lookup_key(aid, _int(media.get("idMal")))
    if cache is not None:
        cache[sid] = key
        _dirty = True
    return key


def keys_for(media):
    """Franchise keys of a list of media (None entries dropped), for cross-row exclusion."""
    if not index_ready():
        return set()
    with batch():
        return {k for k in (franchise_key(m) for m in media) if k}


def group(media, exclude_keys=(), limit=None):
    """Collapse `media` to one entry per franchise, keeping the first occurrence (row order).

    `exclude_keys` are franchise keys already shown by a higher-priority row; entries of
    those franchises are dropped. Returns (kept_media, kept_keys) with kept_keys aligned to
    kept_media (None for unkeyable entries). Without a ready index nothing is grouped.
    """
    if not index_ready():
        kept = list(media if limit is None else media[:limit])
        return kept, [None] * len(kept)
    seen = set(exclude_keys or ())
    kept, kept_keys = [], []
    with batch():
        for m in media:
            key = franchise_key(m)
            if key is not None:
                if key in seen:
                    continue
                seen.add(key)
            kept.append(m)
            kept_keys.append(key)
            if limit is not None and len(kept) >= limit:
                break
    return kept, kept_keys


def _reset_for_process():
    """Forget the in-memory key cache (tests: simulate a fresh plugin process)."""
    global _mem, _mem_loaded, _dirty, _depth
    _mem, _mem_loaded, _dirty, _depth = None, False, False, 0
