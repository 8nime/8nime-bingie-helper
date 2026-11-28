# -*- coding: utf-8 -*-
"""Authoritative AniList/MAL -> TVDB-season lookup, sourced online from GitHub.

Why online (not bundled): the only file that carries both AniList/MAL ids *and*
the TVDB season in one place is Fribb/anime-lists `anime-list-full.json`. We do
NOT ship it in the addon. Instead the background service downloads it (gzip on
the wire -> ~1.2 MB, not 7 MB), distils a compact ~420 KB map, and caches that
under the addon's profile data dir. Re-downloads are gated two ways so we almost
never pay the transfer:

  * TTL  -- we only even *check* upstream every few days.
  * SHA  -- we ask the GitHub commits API for the file's latest commit SHA (a
            tiny request) and skip the bulk download unless it changed.

The plugin processes only ever READ the cache (no network on the lookup path, so
the UI never blocks). If the cache is missing/stale the franchise builder simply
falls back to its AniList relation walk.
"""
import json
import os
import threading
import time

ADDON_ID = "plugin.video.8nime.bingie.helper"
RAW_URL = "https://raw.githubusercontent.com/Fribb/anime-lists/master/anime-list-full.json"
COMMITS_API = (
    "https://api.github.com/repos/Fribb/anime-lists/commits"
    "?path=anime-list-full.json&per_page=1"
)
TV_TYPES = {"TV", "TV_SHORT"}
# Only check upstream this often (seconds). Seasons change slowly and brand-new
# cours are healed live by the relation-walk forward-extend, so weekly is plenty.
CHECK_INTERVAL = 7 * 24 * 3600
# Compact-cache schema version. Bump when the record layout changes so an old
# cache is rebuilt on next refresh even if the upstream SHA is unchanged.
# 3: appended anime-planet slug to by_anilist/by_mal records (WNT2 search title).
FORMAT = 3

_LOCK = threading.Lock()
_LOADED = False
_BY_ANILIST = {}
_BY_MAL = {}
_TVDB_MEMBERS = {}
_META = {}
# Lazy reverse index: tmdb_id -> [member-rec, ...]. Explicitly invalidated (set to
# None by _invalidate_reverse_indexes) whenever the source maps are (re)loaded, so a
# stale index is never served.
_BY_TMDB = None
# Lazy reverse of the FORWARD by_mal/by_anilist index: tmdb_id -> {anilist, mal}.
# Covers monoliths (One Piece) whose TV entry lives in by_mal, NOT tvdb_members, so
# members_for_tmdb misses them -- a real reverse-resolve gap (tmdb_lookup forward
# worked, reverse didn't), which left the skin's tmdb_id Play params unresolvable.
_BY_TMDB_FLAT = None


def _invalidate_reverse_indexes():
    """Drop the lazy reverse indexes so they rebuild from the current source maps.
    Must be called after (re)assigning _BY_ANILIST / _BY_MAL / _TVDB_MEMBERS."""
    global _BY_TMDB, _BY_TMDB_FLAT
    _BY_TMDB = None
    _BY_TMDB_FLAT = None


# --------------------------------------------------------------------------- #
# Pure data layer (no Kodi deps -- importable by the dev/validation script).
# --------------------------------------------------------------------------- #
def _season_of(entry):
    season = entry.get("season")
    if not isinstance(season, dict):
        return None
    for key in ("tvdb", "tmdb"):
        val = season.get(key)
        if isinstance(val, int):
            return val
    return None


def _tmdb_of(entry):
    """Return (tmdb_tv_id, tmdb_season) for an entry, or (None, None).

    Fribb stores themoviedb_id as {'tv': id} / {'movie': id} (and occasionally a
    bare int). We only want the TV id, since stills/taxonomy come from TMDB's TV
    endpoints. tmdb_season is the season number under TMDB's own numbering.
    """
    raw = entry.get("themoviedb_id")
    tmdb_id = None
    if isinstance(raw, dict):
        tv = raw.get("tv")
        if isinstance(tv, int):
            tmdb_id = tv
    elif isinstance(raw, int):
        tmdb_id = raw
    season = entry.get("season")
    tmdb_season = season.get("tmdb") if isinstance(season, dict) else None
    if not isinstance(tmdb_season, int):
        tmdb_season = None
    return tmdb_id, tmdb_season


def _anime_planet_of(entry):
    """Return Fribb's anime-planet slug for an entry, or None.

    Anime-Planet ids are clean hyphenated slugs (e.g.
    're-zero-starting-life-in-another-world'); de-hyphenated they make the most
    reliable wcostream search query -- far better than AniList romaji/english,
    which carry punctuation and season suffixes. wcostream has no cross-DB id of
    its own, so this slug is the closest thing to a canonical search key.
    """
    slug = entry.get("anime-planet_id")
    return slug if isinstance(slug, str) and slug else None


def build_compact(data):
    """Distil Fribb's anime-list-full into the compact lookup structure.

    Record layout (FORMAT 3):
      by_anilist/by_mal[id] = [tvdb_id, tvdb_season, tmdb_id, tmdb_season, ap_slug]
      tvdb_members[tvdb_id] = [[anilist, mal, tvdb_season, is_tv, tmdb_id, tmdb_season], ...]
    tmdb_id / tmdb_season / ap_slug may be null when Fribb has no such mapping.
    """
    by_anilist = {}
    by_mal = {}
    tvdb_members = {}
    for entry in data:
        tvdb_id = entry.get("tvdb_id")
        if not isinstance(tvdb_id, int):
            continue
        season = _season_of(entry)
        anilist_id = entry.get("anilist_id")
        mal_id = entry.get("mal_id")
        tmdb_id, tmdb_season = _tmdb_of(entry)
        ap_slug = _anime_planet_of(entry)
        if season is None:
            # Fribb omits the `season` block for an AniList entry that maps 1:1 to
            # the WHOLE TVDB series (e.g. One Piece, which TVDB never split). Such
            # entries used to be dropped entirely, so the skin got a surrogate
            # tmdb_id and the show could never resolve its real TMDB season list.
            # Record them for id lookups (season axis defaults to 1) so tmdb_lookup
            # returns the real id -> the TMDB season-split path (franchise.py) can
            # fan a monolithic long-runner out into its real seasons. We do NOT add
            # them to tvdb_members: that would inject a spurious season into any
            # franchise sharing the tvdb_id (48 of these 73 entries do). The
            # mal_id the skin always carries makes the tvdb reverse-index moot here.
            if isinstance(anilist_id, int):
                by_anilist[str(anilist_id)] = [tvdb_id, 1, tmdb_id, tmdb_season, ap_slug]
            if isinstance(mal_id, int):
                by_mal[str(mal_id)] = [tvdb_id, 1, tmdb_id, tmdb_season, ap_slug]
            continue
        is_tv = 1 if (entry.get("type") or "").upper() in TV_TYPES else 0
        if isinstance(anilist_id, int):
            by_anilist[str(anilist_id)] = [tvdb_id, season, tmdb_id, tmdb_season, ap_slug]
        if isinstance(mal_id, int):
            by_mal[str(mal_id)] = [tvdb_id, season, tmdb_id, tmdb_season, ap_slug]
        tvdb_members.setdefault(str(tvdb_id), []).append(
            [
                anilist_id if isinstance(anilist_id, int) else None,
                mal_id if isinstance(mal_id, int) else None,
                season,
                is_tv,
                tmdb_id,
                tmdb_season,
            ]
        )
    return {"by_anilist": by_anilist, "by_mal": by_mal, "tvdb_members": tvdb_members}


# --------------------------------------------------------------------------- #
# Runtime cache (Kodi profile dir).
# --------------------------------------------------------------------------- #
def _cache_path():
    try:
        import xbmcvfs

        base = xbmcvfs.translatePath("special://profile/addon_data/%s/" % ADDON_ID)
    except Exception:
        base = os.path.join(os.path.expanduser("~"), ".%s" % ADDON_ID)
    return os.path.join(base, "season_map.json")


def _log(msg, level=None):
    try:
        import xbmc

        xbmc.log("[AniListBingieHelper] season_map: %s" % msg, level or xbmc.LOGINFO)
    except Exception:
        pass


# --------------------------------------------------------------------------- #
# Sharded lookup index. A plugin call is a fresh Python process, and parsing the whole ~1 MB
# map cost ~100 ms of every details call on an NVIDIA Shield just to read ONE record. The same
# data is also written as small shards (by id modulo SHARDS); a lookup reads one ~15 KB file.
# The full file stays the source of truth (reverse / scan queries still use it).
# --------------------------------------------------------------------------- #
SHARDS = 64
_SHARD_CACHE = {}
_IDX_READY = {}


def _idx_dir():
    return os.path.join(os.path.dirname(_cache_path()), "season_map_idx")


def _idx_ready():
    base = _idx_dir()
    ready = _IDX_READY.get(base)
    if ready is None:
        try:
            with open(os.path.join(base, "ready.json"), "r", encoding="utf-8") as fh:
                ready = (json.load(fh) or {}).get("format") == FORMAT
        except Exception:
            ready = False
        _IDX_READY[base] = ready
    return ready


def _shard_dict(kind, key):
    """The shard dict holding `key` (kind: a=by_anilist, m=by_mal, t=tvdb_members), or None when
    the index is unavailable (caller falls back to the full load)."""
    if not _idx_ready():
        return None
    base = _idx_dir()
    name = "%s%d" % (kind, int(key) % SHARDS)
    ck = (base, name)
    if ck not in _SHARD_CACHE:
        try:
            with open(os.path.join(base, name + ".json"), "r", encoding="utf-8") as fh:
                _SHARD_CACHE[ck] = json.load(fh)
        except FileNotFoundError:
            _SHARD_CACHE[ck] = {}            # no record hashes to this shard
        except Exception:
            return None
    return _SHARD_CACHE[ck]


def _write_index(by_anilist, by_mal, tvdb_members):
    """(Re)write every shard, then the ready marker LAST. Atomic per file, safe to race."""
    base = _idx_dir()
    try:
        os.makedirs(base, exist_ok=True)
        try:
            os.remove(os.path.join(base, "ready.json"))
        except OSError:
            pass
        buckets = {}
        for kind, table in (("a", by_anilist), ("m", by_mal), ("t", tvdb_members)):
            for key, rec in (table or {}).items():
                try:
                    name = "%s%d" % (kind, int(key) % SHARDS)
                except (TypeError, ValueError):
                    continue
                buckets.setdefault(name, {})[key] = rec
        for name, data in buckets.items():
            tmp = os.path.join(base, "%s.json.tmp.%d" % (name, os.getpid()))
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(data, fh, separators=(",", ":"))
            os.replace(tmp, os.path.join(base, name + ".json"))
        tmp = os.path.join(base, "ready.tmp.%d" % os.getpid())
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"format": FORMAT}, fh)
        os.replace(tmp, os.path.join(base, "ready.json"))
    except Exception as exc:
        _log("season_map index not written: %s" % exc)
    _SHARD_CACHE.clear()
    _IDX_READY.pop(base, None)


def _forward_rec(anilist_id, mal_id):
    """by_anilist / by_mal record for an id (AniList first), via the shard when possible."""
    for value, kind in ((anilist_id, "a"), (mal_id, "m")):
        if value is None or not _intable(value):
            continue
        key = str(int(value))
        shard = None if _LOADED else _shard_dict(kind, key)
        if shard is None:
            _load()
            hit = (_BY_ANILIST if kind == "a" else _BY_MAL).get(key)
        else:
            hit = shard.get(key)
        if hit:
            return hit
    return None


def _load():
    global _LOADED, _BY_ANILIST, _BY_MAL, _TVDB_MEMBERS, _META
    if _LOADED:
        return
    _LOADED = True
    path = _cache_path()
    try:
        with open(path, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
        _BY_ANILIST = raw.get("by_anilist") or {}
        _BY_MAL = raw.get("by_mal") or {}
        _TVDB_MEMBERS = raw.get("tvdb_members") or {}
        _META = raw.get("_meta") or {}
        if _TVDB_MEMBERS and not _idx_ready():
            _write_index(_BY_ANILIST, _BY_MAL, _TVDB_MEMBERS)   # first run after an update
    except FileNotFoundError:
        _BY_ANILIST, _BY_MAL, _TVDB_MEMBERS, _META = {}, {}, {}, {}
    except Exception as exc:
        # All writers are atomic now (tmp + os.replace), so a parse failure means the
        # file is genuinely corrupt, not a torn read. Keep it aside for diagnosis (and
        # so the next refresh rebuilds) instead of silently blanking it forever (R3-5).
        try:
            os.replace(path, path + ".corrupt")
        except OSError:
            pass
        _log("corrupt season_map (%s) -> kept as .corrupt; will rebuild on next refresh" % exc)
        _BY_ANILIST, _BY_MAL, _TVDB_MEMBERS, _META = {}, {}, {}, {}
    _invalidate_reverse_indexes()


def _save(compact, sha):
    path = _cache_path()
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
    except Exception:
        pass
    payload = dict(compact)
    payload["_meta"] = {
        "source": "Fribb/anime-lists anime-list-full.json",
        "format": FORMAT,
        "sha": sha,
        "checked_at": int(time.time()),
        "anilist_keys": len(compact.get("by_anilist") or {}),
        "tvdb_series": len(compact.get("tvdb_members") or {}),
    }
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, separators=(",", ":"))
    os.replace(tmp, path)
    # Refresh in-memory view for this process.
    global _BY_ANILIST, _BY_MAL, _TVDB_MEMBERS, _META, _LOADED
    _BY_ANILIST = payload["by_anilist"]
    _BY_MAL = payload["by_mal"]
    _TVDB_MEMBERS = payload["tvdb_members"]
    _META = payload["_meta"]
    _LOADED = True
    _write_index(_BY_ANILIST, _BY_MAL, _TVDB_MEMBERS)
    _invalidate_reverse_indexes()


def _read_meta():
    try:
        with open(_cache_path(), "r", encoding="utf-8") as fh:
            return (json.load(fh) or {}).get("_meta") or {}
    except Exception:
        return {}


def _stamp_checked_at(now):
    """Update only the checked_at timestamp in the existing cache file (atomically --
    a plain truncate-in-place rewrite of the ~420 KB map could be read torn by a
    concurrent plugin process; tmp + os.replace avoids that, R3-5)."""
    try:
        path = _cache_path()
        with open(path, "r", encoding="utf-8") as fh:
            cur = json.load(fh)
        cur.setdefault("_meta", {})["checked_at"] = now
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(cur, fh, separators=(",", ":"))
        os.replace(tmp, path)
    except Exception:
        pass


# --------------------------------------------------------------------------- #
# Online refresh (service-only; never called from the lookup path).
# --------------------------------------------------------------------------- #
def _latest_sha(session):
    resp = session.get(COMMITS_API, timeout=20, headers={"Accept": "application/vnd.github+json"})
    resp.raise_for_status()
    commits = resp.json()
    if commits:
        return commits[0].get("sha")
    return None


def refresh(force=False):
    """Update the cached map if upstream changed. Returns True if rewritten."""
    with _LOCK:
        meta = _read_meta()
        now = int(time.time())
        # A schema (FORMAT) bump invalidates the cache regardless of TTL/SHA so the
        # richer records are rebuilt on the next service tick.
        stale_format = int(meta.get("format") or 1) != FORMAT
        if force or stale_format:
            force = True
        if not force and meta and (now - int(meta.get("checked_at") or 0)) < CHECK_INTERVAL:
            return False  # TTL not elapsed -> don't even hit the network
        try:
            import requests
        except Exception:
            return False
        session = requests.Session()
        try:
            sha = _latest_sha(session)
        except Exception as exc:
            _log("commit check failed: %s" % exc)
            sha = None
        if not stale_format and sha and meta.get("sha") == sha:
            # Unchanged upstream: stamp checked_at so we wait another full TTL.
            _stamp_checked_at(now)
            return False
        try:
            resp = session.get(RAW_URL, timeout=120)  # gzip on the wire (~1.2 MB)
            resp.raise_for_status()
            data = resp.json()
        except Exception as exc:
            _log("download failed: %s" % exc)
            return False
        compact = build_compact(data)
        if not compact.get("tvdb_members"):
            return False
        _save(compact, sha)
        _log("updated map: %d series, sha=%s" % (len(compact["tvdb_members"]), (sha or "?")[:8]))
        return True


def refresh_async():
    """Kick a non-blocking refresh (used by the background service)."""
    threading.Thread(target=refresh, name="anilist-season-map", daemon=True).start()


# --------------------------------------------------------------------------- #
# Lookups (read-only, offline).
# --------------------------------------------------------------------------- #
def available():
    _load()
    return bool(_TVDB_MEMBERS)


def lookup(anilist_id=None, mal_id=None):
    """Return (tvdb_id, tvdb_season) for an AniList/MAL id, or (None, None)."""
    hit = _forward_rec(anilist_id, mal_id)
    if hit:
        return hit[0], hit[1]
    return None, None


def tmdb_lookup(anilist_id=None, mal_id=None):
    """Return (tmdb_tv_id, tmdb_season) for an AniList/MAL id, or (None, None)."""
    hit = _forward_rec(anilist_id, mal_id)
    if hit and len(hit) >= 4:
        return hit[2], hit[3]
    return None, None


def anime_planet_title(anilist_id=None, mal_id=None):
    """Return a de-hyphenated anime-planet slug as a wcostream search title.

    e.g. 're-zero-starting-life-in-another-world' -> 're zero starting life in
    another world'. Returns None when Fribb has no anime-planet id for the show.
    """
    hit = _forward_rec(anilist_id, mal_id)
    if hit and len(hit) >= 5 and hit[4]:
        return hit[4].replace("-", " ").strip()
    return None


def _member_dict(rec):
    """Convert a raw tvdb_members record to the public member dict, or None.

    Member: {anilist, mal, season (tvdb), is_tv, tmdb_id, tmdb_season}.
    tmdb_id / tmdb_season may be None when Fribb carries no TMDB mapping.
    """
    try:
        return {
            "anilist": rec[0],
            "mal": rec[1],
            "season": int(rec[2]),
            "is_tv": bool(rec[3]),
            "tmdb_id": rec[4] if len(rec) > 4 else None,
            "tmdb_season": rec[5] if len(rec) > 5 else None,
        }
    except (IndexError, TypeError, ValueError):
        return None


def unlisted(tvdb_id):
    """AniList/MAL ids Fribb maps to this TVDB series WITHOUT a season block (so they are not in
    members()): e.g. Gintama's original 201-episode run, whose TVDB seasons 1-4 live inside one
    AniList entry. [(anilist_id, mal_id), ...]. A scan of the reverse map -- only call it for the
    rare franchise whose first listed season is not 1."""
    _load()
    if tvdb_id is None or not _intable(tvdb_id):
        return []
    tid = int(tvdb_id)
    listed = {rec[1] for rec in (_TVDB_MEMBERS.get(str(tid)) or [])}
    return [
        (None, int(mal))
        for mal, rec in (_BY_MAL or {}).items()
        if rec and rec[0] == tid and int(mal) not in listed
    ]


def members(tvdb_id):
    """Return franchise members for a TVDB series (see _member_dict for shape)."""
    if tvdb_id is None or not _intable(tvdb_id):
        return []
    key = str(int(tvdb_id))
    shard = None if _LOADED else _shard_dict("t", key)
    if shard is None:
        _load()
        recs = _TVDB_MEMBERS.get(key)
    else:
        recs = shard.get(key)
    out = []
    for rec in recs or []:
        member = _member_dict(rec)
        if member is not None:
            out.append(member)
    return out


def _ensure_by_tmdb():
    """Build/refresh the lazy tmdb_id -> [member-rec, ...] reverse index."""
    global _BY_TMDB
    if _BY_TMDB is not None:
        return _BY_TMDB
    index = {}
    for recs in _TVDB_MEMBERS.values():
        for rec in recs:
            tmdb_id = rec[4] if isinstance(rec, list) and len(rec) > 4 else None
            if not isinstance(tmdb_id, int):
                continue
            index.setdefault(str(tmdb_id), []).append(rec)
    _BY_TMDB = index
    return _BY_TMDB


def members_for_tmdb(tmdb_id):
    """Reverse of members(): franchise members Fribb maps to a TMDB tv id, or [].

    Turns an inbound (skin-facing) tmdb_id back into AniList/MAL entries. One TMDB
    id may map to many cours; callers disambiguate by season.
    """
    _load()
    if tmdb_id is None or not _intable(tmdb_id):
        return []
    out = []
    for rec in _ensure_by_tmdb().get(str(int(tmdb_id))) or []:
        member = _member_dict(rec)
        if member is not None:
            out.append(member)
    return out


def _ensure_by_tmdb_flat():
    """Build/refresh tmdb_id -> {'anilist', 'mal'} from the FORWARD by_* index."""
    global _BY_TMDB_FLAT
    if _BY_TMDB_FLAT is not None:
        return _BY_TMDB_FLAT
    index = {}
    for key, rec in (_BY_ANILIST or {}).items():
        if isinstance(rec, list) and len(rec) >= 3 and isinstance(rec[2], int):
            index.setdefault(str(rec[2]), {}).setdefault("anilist", _int_or_none(key))
    for key, rec in (_BY_MAL or {}).items():
        if isinstance(rec, list) and len(rec) >= 3 and isinstance(rec[2], int):
            index.setdefault(str(rec[2]), {}).setdefault("mal", _int_or_none(key))
    _BY_TMDB_FLAT = index
    return _BY_TMDB_FLAT


def ids_for_tmdb(tmdb_id):
    """tmdb_id -> {'anilist', 'mal'} from the forward index, or None.

    Monolith-safe fallback for members_for_tmdb: One Piece's TV entry is recorded in
    by_mal (not tvdb_members), so only this reverse finds mal 21 from tmdb 37854.
    """
    _load()
    if tmdb_id is None or not _intable(tmdb_id):
        return None
    return _ensure_by_tmdb_flat().get(str(int(tmdb_id)))


def _int_or_none(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _intable(value):
    try:
        int(value)
        return True
    except (TypeError, ValueError):
        return False
