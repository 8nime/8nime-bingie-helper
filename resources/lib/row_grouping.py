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
"""
from resources.lib import season_map


def _int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def index_ready():
    """True when a lookup is cheap: the sharded index exists or the map is already in memory."""
    return bool(season_map._LOADED or season_map._idx_ready())


def franchise_key(media):
    """Franchise key string for an AniList media dict, or None when it cannot be keyed.

    "tvdb:<id>" for a TV season of a Fribb TVDB series, "anilist:<id>" otherwise (orphans,
    movies, specials and anything unmapped are never grouped). Callers must check
    index_ready() first: without the index this would trigger the full map load.
    """
    aid = _int(media.get("id"))
    if aid is None:
        return None
    mid = _int(media.get("idMal"))
    tvdb_id, _season = season_map.lookup(anilist_id=aid, mal_id=mid)
    if tvdb_id is None:
        return "anilist:%d" % aid
    for member in season_map.members(tvdb_id):
        if not (member["is_tv"] and member["season"] >= 1):
            continue
        if member["anilist"] == aid or (mid is not None and member["mal"] == mid):
            return "tvdb:%d" % tvdb_id
    return "anilist:%d" % aid


def keys_for(media):
    """Franchise keys of a list of media (None entries dropped), for cross-row exclusion."""
    if not index_ready():
        return set()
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
