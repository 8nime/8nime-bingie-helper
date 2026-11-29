# -*- coding: utf-8 -*-
import json
import random
import time

import xbmc
import xbmcaddon

from resources.lib.auth import get_anilist_token, has_anilist_token
from resources.lib import resume, progress as progress_store
from resources.lib import favorites, hidden, perf, store
from resources.lib.cache import ApiCache, get_api_cache
from resources.lib.constants import ANILIST_API

ADDON = xbmcaddon.Addon()
_CACHE = get_api_cache()
_MEDIA_CACHE = {}
_FRANCHISE_CACHE = {}
_SESSION = None
# Continue Watching: how many recent progress/resume entries are resolved (see next_up).
_NEXT_UP_MAX_CANDIDATES = 24
# AniList list statuses that belong in Continue Watching. Records with NO recorded status
# (local-only resume points / progress, or titles never synced) are kept as before.
_CONTINUE_WATCHING_STATUSES = frozenset({"CURRENT", "REPEATING"})
# Max AniList progress writes per sync_progress call (boot / login); the rest retry next sync.
_SYNC_PUSH_CAP = 10


def _requests():
    """Import `requests` lazily (see AniListClient._session)."""
    import requests
    return requests

_MIN_REQUEST_INTERVAL = 0.35
_LAST_REQUEST_AT = 0.0
# Seconds before an AniList HTTP request is abandoned.
_HTTP_TIMEOUT = 20

# AniList caps pagination at page * perPage <= 5000 entries; deeper requests
# return HTTP 400 "Page depth exceeds maximum allowed". We never advertise a
# Next Page beyond this and refuse to issue the doomed request ourselves.
ANILIST_MAX_DEPTH = 5000


def _depth_ok(page, per_page):
    try:
        return int(page) * int(per_page) <= ANILIST_MAX_DEPTH
    except (TypeError, ValueError):
        return True


def _capped_has_next(page, per_page, api_has_next):
    """True only if AniList reports more AND the next page stays within depth."""
    return bool(api_has_next) and _depth_ok(int(page) + 1, per_page)


# Playable anime video formats. Staff/character connections return everything a
# person is credited on -- including MANGA/NOVEL/ONE_SHOT -- which are not
# playable here, so credit lists are restricted to these.
ANIME_VIDEO_FORMATS = {"TV", "TV_SHORT", "MOVIE", "OVA", "ONA", "SPECIAL"}


def _clean_credits(nodes):
    """Filter a staff credit list to aired, playable anime, de-duplicated.

    Drops NOT_YET_RELEASED (honouring the global no-NYR rule -- the staff
    connections take no status arg, so it must be done here), drops non-video
    formats (manga/novels), and removes duplicate entries that per-role edges
    produce.
    """
    out = []
    seen = set()
    for node in nodes or []:
        if (node.get("status") or "").upper() == "NOT_YET_RELEASED":
            continue
        if (node.get("format") or "").upper() not in ANIME_VIDEO_FORMATS:
            continue
        key = node.get("id") or node.get("idMal")
        if key in seen:
            continue
        seen.add(key)
        out.append(node)
    return out

MEDIA_FIELDS = """
    id
    idMal
    type
    title { romaji english userPreferred }
    coverImage { extraLarge large color }
    bannerImage
    startDate { year month day }
    endDate { year month day }
    description
    synonyms
    format
    episodes
    status
    nextAiringEpisode { airingAt episode }
    source
    genres
    duration
    countryOfOrigin
    isAdult
    averageScore
    trailer { id site }
"""

RELATION_NODE_FIELDS = """
    id
    idMal
    type
    format
    episodes
    status
    startDate { year month day }
    title { romaji english userPreferred }
    coverImage { extraLarge large }
    bannerImage
    staff(perPage: 8, sort: RELEVANCE) {
        edges {
            role
            node {
                id
                name { userPreferred full }
                image { large }
            }
        }
    }
"""

FRANCHISE_MEDIA_QUERY = """
query ($idMal: Int, $id: Int, $type: MediaType) {
    Media(idMal: $idMal, id: $id, type: $type) {
        %s
        relations {
            edges {
                relationType
                node {
                    %s
                }
            }
        }
    }
}
""" % (RELATION_NODE_FIELDS.strip(), RELATION_NODE_FIELDS.strip())

# Many medias by AniList id in ONE request -- used to assemble a franchise's cours
# without a throttled per-cour round trip. Carries the list/episode fields the cours
# need (incl. streamingEpisodes for thumbnails) but not the cast/crew the detail view
# loads, so these must NOT be written to the single-media cache.
MEDIA_BATCH_QUERY = """
query ($ids: [Int], $perpage: Int = 50) {
    Page(page: 1, perPage: $perpage) {
        media(id_in: $ids, type: ANIME) {
            %s
            streamingEpisodes { title thumbnail site }
        }
    }
}
""" % MEDIA_FIELDS.strip()

BASE_QUERY = """
query (
    $page: Int = 1,
    $perpage: Int = 50,
    $type: MediaType,
    $isAdult: Boolean = false,
    $format: [MediaFormat],
    $season: MediaSeason,
    $includedGenres: [String],
    $year: String,
    $search: String,
    $status: MediaStatus,
    $statusNotIn: [MediaStatus],
    $sort: [MediaSort] = [POPULARITY_DESC, SCORE_DESC]
) {
    Page(page: $page, perPage: $perpage) {
        pageInfo { hasNextPage }
        media(
            type: $type,
            format_in: $format,
            genre_in: $includedGenres,
            season: $season,
            startDate_like: $year,
            search: $search,
            sort: $sort,
            status: $status,
            status_not_in: $statusNotIn,
            isAdult: $isAdult
        ) {
            %s
        }
    }
}
""" % MEDIA_FIELDS.strip()

TRENDING_QUERY = """
query ($page: Int = 1, $perpage: Int = 50, $type: MediaType, $format: [MediaFormat], $season: MediaSeason, $year: String) {
    Page(page: $page, perPage: $perpage) {
        pageInfo { hasNextPage }
        media(
            type: $type,
            format_in: $format,
            season: $season,
            startDate_like: $year,
            status_not_in: [NOT_YET_RELEASED],
            sort: [TRENDING_DESC, POPULARITY_DESC]
        ) {
            %s
        }
    }
}
""" % MEDIA_FIELDS.strip()

SEARCH_QUERY = """
query ($page: Int = 1, $perpage: Int = 50, $search: String, $type: MediaType, $format: [MediaFormat]) {
    Page(page: $page, perPage: $perpage) {
        pageInfo { hasNextPage }
        media(search: $search, type: $type, format_in: $format, status_not_in: [NOT_YET_RELEASED], sort: [SEARCH_MATCH, POPULARITY_DESC]) {
            %s
        }
    }
}
""" % MEDIA_FIELDS.strip()

STUDIO_QUERY = """
query ($search: String, $page: Int = 1, $perpage: Int = 50) {
    Studio(search: $search) {
        id
        name
        media(page: $page, perPage: $perpage, sort: [POPULARITY_DESC, START_DATE_DESC]) {
            pageInfo { hasNextPage }
            nodes {
                %s
            }
        }
    }
}
""" % MEDIA_FIELDS.strip()

LIST_COLLECTION_QUERY = """
query ($userId: Int, $status: MediaListStatus, $sort: [MediaListSort]) {
    MediaListCollection(userId: $userId, status: $status, type: ANIME, sort: $sort) {
        lists {
            entries {
                id
                progress
                media {
                    %s
                }
            }
        }
    }
}
""" % MEDIA_FIELDS.strip()

VIEWER_QUERY = """
query { Viewer { id name } }
"""

# Lean, status-less list pull for the boot/login progress sync: every tracked anime
# with just its progress + the ids/episode-count the local store needs. Far smaller
# than LIST_COLLECTION_QUERY (no titles/art/etc.), so the whole list comes back in one
# fast request and is cheap to parse.
PROGRESS_SYNC_QUERY = """
query ($userId: Int) {
    MediaListCollection(userId: $userId, type: ANIME) {
        lists {
            entries {
                progress
                status
                updatedAt
                media { id idMal episodes }
            }
        }
    }
}
"""


def validate_token(token):
    """Verify a freshly-pasted AniList token and return its Viewer, or None.

    A one-off request with the supplied bearer (not the AniListClient session,
    whose Authorization header is fixed at construction) so a token can be
    checked before it is saved. Returns {"id": int, "name": str} or None."""
    token = (token or "").strip()
    if not token:
        return None
    try:
        resp = _requests().post(
            ANILIST_API,
            json={"query": VIEWER_QUERY},
            headers={
                "Authorization": "Bearer %s" % token,
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
            timeout=_HTTP_TIMEOUT,
        )
        if resp.status_code != 200:
            return None
        viewer = (resp.json().get("data") or {}).get("Viewer")
    except Exception:
        return None
    if not viewer or not viewer.get("id"):
        return None
    return {"id": viewer.get("id"), "name": viewer.get("name") or ""}

MEDIA_DETAIL_QUERY = """
query ($idMal: Int, $id: Int, $type: MediaType) {
    Media(idMal: $idMal, id: $id, type: $type) {
        id
        idMal
        type
        title { romaji english userPreferred }
        coverImage { extraLarge large color }
        bannerImage
        startDate { year month day }
        endDate { year month day }
        description
        synonyms
        format
        episodes
        status
        nextAiringEpisode { airingAt episode }
        genres
        duration
        countryOfOrigin
        isAdult
        averageScore
        source
        hashtag
        trailer { id site }
        streamingEpisodes { title thumbnail site }
        stats {
            scoreDistribution { score amount }
            statusDistribution { status amount }
        }
        characters(page: 1, perPage: 25, sort: ROLE) {
            edges {
                role
                node {
                    id
                    name { userPreferred full }
                    image { large }
                }
                voiceActors(language: JAPANESE) {
                    id
                    name { userPreferred full }
                    image { large }
                }
            }
        }
        staff(page: 1, perPage: 25, sort: RELEVANCE) {
            edges {
                role
                node {
                    id
                    name { userPreferred full }
                    image { large }
                }
            }
        }
        studios(isMain: true) {
            edges {
                node { id name }
            }
        }
        relations {
            edges {
                relationType
                node {
                    %s
                }
            }
        }
    }
}
""" % RELATION_NODE_FIELDS.strip()

RECOMMENDATIONS_QUERY = """
query ($idMal: Int, $page: Int, $perpage: Int) {
    Media(idMal: $idMal, type: ANIME) {
        recommendations(page: $page, perPage: $perpage, sort: [RATING_DESC, ID]) {
            pageInfo { hasNextPage }
            edges {
                node {
                    mediaRecommendation {
                        %s
                    }
                }
            }
        }
    }
}
""" % MEDIA_FIELDS.strip()

REVIEWS_QUERY = """
query ($idMal: Int, $page: Int, $perPage: Int) {
    Media(idMal: $idMal, type: ANIME) {
        reviews(page: $page, perPage: $perPage, sort: [ID_DESC]) {
            pageInfo { hasNextPage }
            edges {
                node {
                    summary
                    body
                    score
                    rating
                    createdAt
                    user { name avatar { large } }
                }
            }
        }
    }
}
"""

STAFF_CHARACTER_MEDIA_QUERY = """
query ($id: Int, $page: Int, $perpage: Int) {
    Staff(id: $id) {
        id
        name { userPreferred full }
        image { large }
        characterMedia(page: $page, perPage: $perpage, sort: [POPULARITY_DESC]) {
            pageInfo { hasNextPage }
            nodes { %s }
        }
    }
}
""" % MEDIA_FIELDS.strip()

STAFF_PRODUCTION_MEDIA_QUERY = """
query ($id: Int, $page: Int, $perpage: Int) {
    Staff(id: $id) {
        id
        name { userPreferred full }
        image { large }
        staffMedia(page: $page, perPage: $perpage, sort: [POPULARITY_DESC]) {
            pageInfo { hasNextPage }
            nodes { %s }
        }
    }
}
""" % MEDIA_FIELDS.strip()

# Resolve a creator/staff member by NAME (the skin's Cast & More dialog only
# carries the name when the detail item is live-enriched, with no staff id), then
# return their production credits. Without this the name fallback would search
# media TITLES for a person's name and find nothing.
STAFF_SEARCH_MEDIA_QUERY = """
query ($search: String, $page: Int, $perpage: Int) {
    Staff(search: $search) {
        id
        name { userPreferred full }
        staffMedia(page: $page, perPage: $perpage, sort: [POPULARITY_DESC]) {
            pageInfo { hasNextPage }
            nodes { %s }
        }
    }
}
""" % MEDIA_FIELDS.strip()

PROGRESS_QUERY = """
query ($userId: Int, $mediaId: Int) {
    MediaList(userId: $userId, mediaId: $mediaId, type: ANIME) {
        id
        progress
        status
        score(format: POINT_100)
    }
}
"""


# The detail query plus the viewer's own list entry in the SAME round trip. Opening a
# title used to issue Media, then (needing media.id from it) MediaList: two sequential
# requests + the throttle gap. The entry is seeded into the MediaList cache slot (see
# AniListClient.get_media) so everything downstream behaves as before.
_DETAIL_ANCHOR = "        hashtag\n"
assert _DETAIL_ANCHOR in MEDIA_DETAIL_QUERY
MEDIA_DETAIL_QUERY_WITH_ENTRY = MEDIA_DETAIL_QUERY.replace(
    _DETAIL_ANCHOR,
    _DETAIL_ANCHOR + "        mediaListEntry { id progress status score(format: POINT_100) }\n",
    1,
)


# Light single-media read: the list/episode fields only (no cast, crew, stats, relations,
# streaming episodes). The Play button needs just id / titles / episode count / status /
# next-airing; the detail query for the same title is 15-60x bigger (One Piece: 156 KB vs
# 2.9 KB) and 2-5x slower server-side, which is most of a cold "Play next episode".
LEAN_MEDIA_QUERY = """
query ($idMal: Int, $id: Int, $type: MediaType) {
    Media(idMal: $idMal, id: $id, type: $type) {
        %s
    }
}
""" % MEDIA_FIELDS.strip()


def _swr_eligible(query):
    """Content queries only. NEVER the viewer's own state (a stale list/viewer would show the
    wrong account's data after a login, rating or logout), and never a mutation."""
    q = query.lstrip()
    return not q.startswith("mutation") and "MediaList" not in q and "Viewer" not in q


def _annotate_tmdb_ids(result):
    """Resolve each browse item's skin-facing tmdb_id ONCE, when the page is fetched, and store
    it in the item (so it lands in the disk cache). Warm calls then never load the ~1 MB Fribb
    season map just to read ids: that load was ~155ms of every plugin call on an NVIDIA Shield.
    Ids in already-cached pages (no "_tmdb") are still resolved on demand by listitems."""
    try:
        from resources.lib import identity

        for media in ((result.get("Page") or {}).get("media") or []):
            mal = media.get("idMal")
            if not mal or media.get("_tmdb"):
                continue
            tmdb = identity.to_tmdb_id(anilist_id=media.get("id"), mal_id=mal)
            media["_tmdb"] = str(tmdb) if tmdb is not None else str(mal)
            _seed_lean_media(media, mal)
    except Exception:
        pass  # purely an optimisation: build_item falls back to the lookup


def _seed_lean_media(media, mal):
    """A browse page's items carry exactly the fields of LEAN_MEDIA_QUERY (both use
    MEDIA_FIELDS), so store each one under the lean-media cache key. Opening a title from a
    row then needs NO request for the Play button (trakt_upnext reads get_media_lean): on a
    Shield that lookup was 2 AniList requests / ~2.7s cold, for data we already held."""
    lean = {k: v for k, v in media.items() if not k.startswith("_")}
    _CACHE.set(LEAN_MEDIA_QUERY, {"type": "ANIME", "idMal": int(mal)}, {"Media": lean})


_annotate_tmdb_ids._swr_hook = "tmdb"


def _seed_media_entry(result):
    """Detail-query hook for background fetches: move the viewer's list entry out of the media
    and into the MediaList cache slot, exactly as get_media does for a foreground fetch."""
    try:
        viewer = _CACHE.get(VIEWER_QUERY) or {}
        uid = (viewer.get("Viewer") or {}).get("id")
        m = (result or {}).get("Media") or {}
        entry = m.pop("mediaListEntry", None)
        if uid and m.get("id"):
            _CACHE.set(PROGRESS_QUERY, {"userId": uid, "mediaId": int(m["id"])}, {"MediaList": entry})
    except Exception:
        pass


_REFRESH_HOOKS = {"tmdb": _annotate_tmdb_ids, "media_entry": _seed_media_entry}


def take_refresh_jobs(limit=1):
    return _CACHE.take_refresh_jobs(limit)


def _list_status_path():
    return store.store_path("list_status.json")


def _list_statuses():
    """{anilist_id: AniList list status} from the last boot/login sync (and played episodes)."""
    raw = store.read_json(_list_status_path(), {}) or {}
    out = {}
    for key, val in raw.items():
        if str(key).isdigit() and val:
            out[int(key)] = str(val).upper()
    return out


def _save_list_statuses(statuses):
    store.atomic_write_json(_list_status_path(), {str(k): v for k, v in statuses.items()})


def _record_list_status(anilist_id, status):
    """Keep the status file in step with a played episode (CURRENT/COMPLETED) until the next sync."""
    try:
        statuses = _list_statuses()
        statuses[int(anilist_id)] = str(status).upper()
        _save_list_statuses(statuses)
    except (TypeError, ValueError):
        pass


def _aired_episode_count(media):
    """Episodes aired so far, or 0 when unknown. An airing show has nextAiringEpisode: the
    episode before that one is the newest aired. Otherwise the full episode count applies."""
    next_ep = (media.get("nextAiringEpisode") or {}).get("episode")
    if next_ep:
        return max(int(next_ep) - 1, 0)
    return int(media.get("episodes") or 0)


def continue_progress(anilist_id):
    """Episodes finished for Continue Watching: the progress store's value, or, for a title with
    only a mid-episode resume point, the episode before it. Shared by next_up and the hide action
    so a hidden title's mark is measured the same way it is later compared."""
    prog = progress_store.progress_of(anilist_id)
    if prog > 0:
        return prog
    point = resume.get(anilist_id)
    if point:
        return max(0, int(point.get("ep") or 1) - 1)
    return 0


def clear_user_state_caches():
    """Invalidate only the viewer's list state (MediaList entries + list collections).

    What a rating / favourite / reset changes. Everything else cached (browse rows,
    media details, franchises) is unaffected, so the UI re-fetches nothing else."""
    return _CACHE.clear_user_state()


def clear_all_caches(expired_only=False):
    """Clear GraphQL disk/memory cache and in-process media/franchise caches."""
    if expired_only:
        return _CACHE.clear_expired()
    removed = _CACHE.clear_all()
    _MEDIA_CACHE.clear()
    _FRANCHISE_CACHE.clear()
    return removed


def _as_int(value):
    try:
        return int(value) if value not in (None, "") else None
    except (TypeError, ValueError):
        return None


def _title_matcher(mal_id, anilist_id):
    """Predicate over a cache entry's saved query variables: True when they name this title
    (by MAL id, or by AniList id as `id`, `mediaId` or inside an `ids` batch)."""
    def _same(value, wanted):
        return wanted is not None and value is not None and str(value) == str(wanted)

    def match(variables):
        if not isinstance(variables, dict):
            return False
        if _same(variables.get("idMal"), mal_id):
            return True
        if anilist_id is None:
            return False
        if _same(variables.get("id"), anilist_id) or _same(variables.get("mediaId"), anilist_id):
            return True
        ids = variables.get("ids")
        return isinstance(ids, list) and any(_same(i, anilist_id) for i in ids)

    return match


def clear_title_caches(mal_id=None, anilist_id=None):
    """Drop ONLY one title's cached data: its media detail / lean entries, its franchise, and the
    viewer's list-entry state for it. Browse rows and every other title stay cached, so the next
    Home visit does not reload from scratch. No network: the missing id is looked up locally.
    Returns the number of disk cache files removed."""
    mal = _as_int(mal_id)
    aid = _as_int(anilist_id)
    if mal is None and aid is None:
        return 0
    if aid is None:
        aid = _as_int((_MEDIA_CACHE.get(mal) or {}).get("id")) if mal is not None else None
        if aid is None:
            for cand in progress_store.recent_anilist_ids(limit=100000):
                if _as_int((progress_store.get(cand) or {}).get("mal_id")) == mal:
                    aid = cand
                    break
    if mal is None:
        for media in _MEDIA_CACHE.values():
            if _as_int((media or {}).get("id")) == aid:
                mal = _as_int(media.get("idMal"))
                break
        if mal is None:
            mal = _as_int((progress_store.get(aid) or {}).get("mal_id"))
    if mal is not None:
        _MEDIA_CACHE.pop(mal, None)
        _FRANCHISE_CACHE.pop(mal, None)
    if aid is not None:
        for key, media in list(_MEDIA_CACHE.items()):
            if _as_int((media or {}).get("id")) == aid:
                _MEDIA_CACHE.pop(key, None)
    return _CACHE.clear_matching(_title_matcher(mal, aid))


# Fields that change on every fetch without any visible edit (countdowns, popularity counters).
# They must not count as "the row changed" or every background refresh reloads the whole Home screen.
_VOLATILE_KEYS = frozenset({"timeUntilAiring", "popularity", "trending", "favourites", "updatedAt"})


def _stable(obj):
    """`obj` without volatile counters, for change detection only."""
    if isinstance(obj, dict):
        return {k: _stable(v) for k, v in obj.items() if k not in _VOLATILE_KEYS}
    if isinstance(obj, list):
        return [_stable(v) for v in obj]
    return obj


class AniListClient:
    # The HTTP session is created on FIRST USE, not in __init__: importing `requests` /
    # urllib3 is ~75% of the helper's import time and a warm (cache-hit) call never
    # touches the network. One Session per interpreter; auth is re-applied on every
    # access so a login / logout is picked up immediately.
    @property
    def _session(self):
        override = self.__dict__.get("_session_override")  # tests inject a fake here
        if override is not None:
            return override
        global _SESSION
        if _SESSION is None:
            _SESSION = _requests().Session()
            _SESSION.headers.update({"Content-Type": "application/json", "Accept": "application/json"})
        token = get_anilist_token()
        if token:
            _SESSION.headers["Authorization"] = f"Bearer {token}"
        else:
            _SESSION.headers.pop("Authorization", None)
        return _SESSION

    @_session.setter
    def _session(self, value):
        self.__dict__["_session_override"] = value

    def get_franchise_cache(self, mal_id):
        return _FRANCHISE_CACHE.get(int(mal_id))

    def set_franchise_cache(self, mal_id, franchise):
        _FRANCHISE_CACHE[int(mal_id)] = franchise

    def get_franchise_media(self, mal_id=None, anilist_id=None):
        variables = {"type": "ANIME"}
        if mal_id:
            variables["idMal"] = int(mal_id)
        elif anilist_id:
            variables["id"] = int(anilist_id)
        else:
            return None
        data = self._post(FRANCHISE_MEDIA_QUERY, variables)
        return (data or {}).get("Media")

    def get_media_many(self, anilist_ids):
        """Fetch many ANIME medias by AniList id in ONE request (chunked at 50).

        Lets a franchise assemble its cours in a single round trip instead of N
        throttled get_media calls (0.35s apart). Returns {anilist_id: media}. These
        carry the list/episode fields the cours need (incl. streamingEpisodes) but
        NOT cast/crew, so they are deliberately NOT written to the single-media cache
        the detail view reads."""
        ids = []
        for raw in anilist_ids or []:
            try:
                ids.append(int(raw))
            except (TypeError, ValueError):
                continue
        out = {}
        for start in range(0, len(ids), 50):
            chunk = ids[start:start + 50]
            data = self._post(MEDIA_BATCH_QUERY, {"ids": chunk, "perpage": len(chunk)})
            for media in (((data or {}).get("Page") or {}).get("media") or []):
                mid = media.get("id")
                if mid:
                    out[int(mid)] = media
        return out

    def _throttle(self):
        global _LAST_REQUEST_AT
        now = time.time()
        wait = _MIN_REQUEST_INTERVAL - (now - _LAST_REQUEST_AT)
        if wait > 0:
            time.sleep(wait)
        _LAST_REQUEST_AT = time.time()

    def _post(self, query, variables=None, use_cache=True, on_fresh=None, force_refresh=False):
        cached = _CACHE.get(query, variables) if (use_cache and not force_refresh) else None
        if cached is not None:
            perf.hit()
            return cached
        if use_cache and not force_refresh and _swr_eligible(query):
            entry = _CACHE.get_stale_entry(query, variables)
            if isinstance(entry, tuple) and entry[0] is not None and entry[1] <= _CACHE.STALE_MAX_AGE:
                # Stale-while-revalidate: show the last copy now, refresh in the background.
                _CACHE.queue_refresh(query, variables, hook=getattr(on_fresh, "_swr_hook", None))
                perf.stale()
                return entry[0]

        payload = {"query": query}
        if variables:
            payload["variables"] = variables

        for attempt in range(4):
            self._throttle()
            try:
                _t_net = time.perf_counter()
                resp = self._session.post(ANILIST_API, json=payload, timeout=_HTTP_TIMEOUT)
                perf.net(time.perf_counter() - _t_net)
                if resp.status_code == 429:
                    retry_after = int(resp.headers.get("Retry-After", 2 + attempt * 2))
                    xbmc.log(
                        f"[AniListBingieHelper] Rate limited (429), retry in {retry_after}s",
                        xbmc.LOGWARNING,
                    )
                    time.sleep(retry_after)
                    continue
                if resp.status_code == 404:
                    # AniList answers a not-found MediaList (an unwatched title's
                    # entry, e.g. get_progress / list_state) with HTTP 404 *and* a
                    # valid GraphQL body {"data":{"MediaList":null}}. That is a
                    # normal "no entry" result, not a transport error -- return its
                    # data so callers degrade gracefully instead of raising and
                    # log-spamming. Cached like a 200: the detail dialog re-issues
                    # this query dozens of times per open, and the only way the
                    # entry changes is a helper mutation, which busts the cache.
                    try:
                        parsed = resp.json()
                    except Exception:
                        parsed = None
                    if isinstance(parsed, dict) and "data" in parsed:
                        result = parsed.get("data")
                        # Only negative-cache the queries that LEGITIMATELY 404 (the
                        # per-user MediaList/MediaListCollection "no entry" case). A
                        # transient 404 on a Media detail/batch query must NOT be cached
                        # -- that would dead-click the title for the full TTL with no
                        # self-heal -- so return its data but skip the cache.
                        if use_cache and result is not None and "MediaList" in query:
                            _CACHE.set(query, variables, result)
                        return result
                if resp.status_code >= 400:
                    body = (resp.text or "")[:500]
                    xbmc.log(
                        f"[AniListBingieHelper] API error: HTTP {resp.status_code} "
                        f"vars={variables} body={body}",
                        xbmc.LOGERROR,
                    )
                    resp.raise_for_status()
                data = resp.json()
            except Exception as exc:
                xbmc.log(f"[AniListBingieHelper] API error: {exc}", xbmc.LOGERROR)
                stale = _CACHE.get_stale(query, variables) if use_cache else None
                if stale is not None:
                    xbmc.log("[AniListBingieHelper] Serving stale cache after API failure", xbmc.LOGINFO)
                    return stale
                return None

            if data.get("errors"):
                xbmc.log(f"[AniListBingieHelper] GraphQL errors: {data['errors']}", xbmc.LOGERROR)
                stale = _CACHE.get_stale(query, variables) if use_cache else None
                return stale if stale is not None else None

            result = data.get("data")
            if on_fresh is not None and result is not None:
                on_fresh(result)  # network-fresh data only (never for cache hits)
            if use_cache and result is not None:
                _CACHE.set(query, variables, result)
            return result

        stale = _CACHE.get_stale(query, variables) if use_cache else None
        if stale is not None:
            xbmc.log("[AniListBingieHelper] Serving stale cache after 429 exhaustion", xbmc.LOGINFO)
        return stale

    def browse(self, variables, trending=False):
        cur_page = variables.get("page", 1)
        per_page = variables.get("perpage", 50)
        if not _depth_ok(cur_page, per_page):
            return [], False
        query = TRENDING_QUERY if trending else BASE_QUERY
        if not trending:
            # A season-scoped browse (this/next-season rows: trakt_popular,
            # anilist_upcoming, seasonal userlists) MUST include NOT_YET_RELEASED:
            # early in a season the lineup hasn't aired, and "upcoming" is unreleased
            # by definition -- excluding it returned 0 items (empty "Airing this
            # season" / "Upcoming Anime" / "Popular Movies" rows). Only suppress
            # unreleased for GLOBAL (season-less) browses.
            # Empty list (NOT null) = "exclude nothing": AniList 500s on
            # status_not_in: null, but accepts [] and returns the full lineup.
            variables = dict(variables)
            variables["statusNotIn"] = [] if variables.get("season") else ["NOT_YET_RELEASED"]
        data = self._post(query, variables, on_fresh=_annotate_tmdb_ids)
        if not data:
            return [], False
        page = data.get("Page") or {}
        has_next = (page.get("pageInfo") or {}).get("hasNextPage")
        return page.get("media") or [], _capped_has_next(cur_page, per_page, has_next)

    def browse_studio(self, studio_name, media_type, formats=None, page=1, per_page=50):
        # AniList's media() has no `studio` argument; studios are reached via the
        # Studio(search:) node. The media connection there carries no status/format
        # filter args, so NOT_YET_RELEASED and format are filtered client-side to
        # match the rest of the addon (aired-only).
        if not _depth_ok(page, per_page):
            return [], False
        data = self._post(
            STUDIO_QUERY,
            {"search": studio_name, "page": page, "perpage": per_page},
        )
        if not data:
            return [], False
        conn = (data.get("Studio") or {}).get("media") or {}
        fmt = {f.upper() for f in (formats or [])}
        items = []
        for node in conn.get("nodes") or []:
            if (node.get("status") or "").upper() == "NOT_YET_RELEASED":
                continue
            if fmt and (node.get("format") or "").upper() not in fmt:
                continue
            items.append(node)
        has_next = (conn.get("pageInfo") or {}).get("hasNextPage")
        return items, _capped_has_next(page, per_page, has_next)

    def search(self, search, media_type, formats=None, page=1, per_page=50):
        variables = {"page": page, "perpage": per_page, "search": search, "type": media_type}
        if formats:
            variables["format"] = formats
        if not _depth_ok(page, per_page):
            return [], False
        data = self._post(SEARCH_QUERY, variables)
        if not data:
            return [], False
        page_data = data.get("Page") or {}
        has_next = (page_data.get("pageInfo") or {}).get("hasNextPage")
        return page_data.get("media") or [], _capped_has_next(page, per_page, has_next)

    def get_media(self, mal_id=None, anilist_id=None):
        cache_key = None
        if mal_id:
            cache_key = int(mal_id)
            if cache_key in _MEDIA_CACHE:
                return _MEDIA_CACHE[cache_key]
        variables = {"type": "ANIME"}
        if mal_id:
            variables["idMal"] = int(mal_id)
        elif anilist_id:
            variables["id"] = int(anilist_id)
        else:
            return None
        if self.has_token():
            viewer = self._post(VIEWER_QUERY)  # cached; also what _entry() needs
            uid = ((viewer or {}).get("Viewer") or {}).get("id")
        else:
            uid = None
        if uid:
            def _seed_entry(result):
                m = result.get("Media") or {}
                entry = m.pop("mediaListEntry", None)  # keep it out of the cached media
                if m.get("id"):
                    _CACHE.set(PROGRESS_QUERY, {"userId": uid, "mediaId": int(m["id"])},
                               {"MediaList": entry})

            data = self._post(MEDIA_DETAIL_QUERY_WITH_ENTRY, variables, on_fresh=_seed_entry)
        else:
            data = self._post(MEDIA_DETAIL_QUERY, variables)
        media = (data or {}).get("Media")
        if media and mal_id:
            _MEDIA_CACHE[int(mal_id)] = media
        return media

    def get_media_lean(self, mal_id=None, anilist_id=None):
        """Media with only the list/episode fields -- for callers that never read cast,
        crew, relations or stats (the Play button). Prefers an already-cached full detail
        (strictly richer, free), otherwise one small request. Never touches the in-process
        full-media cache, so the detail view still gets its complete record."""
        variables = {"type": "ANIME"}
        if mal_id:
            variables["idMal"] = int(mal_id)
            if int(mal_id) in _MEDIA_CACHE:
                return _MEDIA_CACHE[int(mal_id)]
        elif anilist_id:
            variables["id"] = int(anilist_id)
        else:
            return None
        for full_query in (MEDIA_DETAIL_QUERY_WITH_ENTRY, MEDIA_DETAIL_QUERY):
            cached = _CACHE.get(full_query, variables)
            if cached and cached.get("Media"):
                return cached["Media"]
        data = self._post(LEAN_MEDIA_QUERY, variables)
        return (data or {}).get("Media")

    def get_recommendations(self, mal_id, page=1, per_page=20):
        data = self._post(
            RECOMMENDATIONS_QUERY,
            {"idMal": int(mal_id), "page": page, "perpage": per_page},
        )
        if not data:
            return [], False
        rec = ((data.get("Media") or {}).get("recommendations") or {})
        edges = rec.get("edges") or []
        items = []
        for edge in edges:
            media = (edge.get("node") or {}).get("mediaRecommendation")
            if media:
                items.append(media)
        has_next = bool((rec.get("pageInfo") or {}).get("hasNextPage"))
        return items, has_next

    def get_reviews(self, mal_id, page=1, per_page=20):
        data = self._post(
            REVIEWS_QUERY,
            {"idMal": int(mal_id), "page": page, "perPage": per_page},
        )
        if not data:
            return [], False
        rev = ((data.get("Media") or {}).get("reviews") or {})
        edges = rev.get("edges") or []
        items = [(edge.get("node") or {}) for edge in edges if edge.get("node")]
        has_next = bool((rev.get("pageInfo") or {}).get("hasNextPage"))
        return items, has_next

    def get_staff_media(self, staff_id, character=True, page=1, per_page=25):
        query = STAFF_CHARACTER_MEDIA_QUERY if character else STAFF_PRODUCTION_MEDIA_QUERY
        data = self._post(
            query,
            {"id": int(staff_id), "page": page, "perpage": per_page},
        )
        if not data:
            return [], False
        staff = data.get("Staff") or {}
        key = "characterMedia" if character else "staffMedia"
        conn = staff.get(key) or {}
        items = _clean_credits(conn.get("nodes"))
        has_next = bool((conn.get("pageInfo") or {}).get("hasNextPage"))
        return items, has_next

    def get_staff_media_by_name(self, name, page=1, per_page=25):
        """Production credits for the staff member matching `name` (creator path)."""
        if not name:
            return [], False
        data = self._post(
            STAFF_SEARCH_MEDIA_QUERY,
            {"search": name, "page": page, "perpage": per_page},
        )
        if not data:
            return [], False
        conn = (data.get("Staff") or {}).get("staffMedia") or {}
        items = _clean_credits(conn.get("nodes"))
        has_next = bool((conn.get("pageInfo") or {}).get("hasNextPage"))
        return items, has_next

    def resolve_mal_id(self, params):
        # Only `mal_id` is a genuine MAL id here. A `tmdb_id` must NOT be cast to a
        # MAL id -- it is a different id space, and the offline Fribb reverse map
        # (identity.resolve_mal_id, the sole caller that passes tmdb_id) has already
        # tried it before falling back here. Blindly treating an unmapped tmdb_id as
        # a MAL id scored/favourited the wrong title (e.g. tmdb 82684 -> "mal 82684"
        # which is not the shown anime), so it is dropped.
        val = params.get("mal_id")
        if val and str(val).isdigit():
            return int(val)
        anilist_id = params.get("anilist_id")
        if anilist_id and str(anilist_id).isdigit():
            media = self.get_media(anilist_id=int(anilist_id))
            if media and media.get("idMal"):
                return int(media["idMal"])
        query = params.get("query", "").strip()
        if query:
            items, _ = self.search(query, "ANIME", page=1, per_page=5)
            year = params.get("year")
            for item in items:
                if not item.get("idMal"):
                    continue
                if year:
                    start = item.get("startDate") or {}
                    if str(start.get("year") or "") != str(year):
                        continue
                return int(item["idMal"])
            for item in items:
                if item.get("idMal"):
                    return int(item["idMal"])
        return None

    def sync_progress(self):
        """Pull the user's ENTIRE AniList anime list into the local progress store.

        One Viewer call + one lean status-less MediaListCollection request -> the
        resume/Play path then reads progress as a pure O(1) local lookup (no network).
        Runs at Kodi boot (service.py) and after login. No-op without a token. Returns
        the number of entries synced (for logging)."""
        if not has_anilist_token():
            return 0
        viewer = self._post(VIEWER_QUERY)
        if not viewer or not viewer.get("Viewer"):
            return 0
        user_id = viewer["Viewer"]["id"]
        # use_cache=False: this must reflect progress the user made elsewhere since the
        # last boot, not a stale 1-hour cache entry.
        data = self._post(PROGRESS_SYNC_QUERY, {"userId": user_id}, use_cache=False)
        if not data:
            return 0
        docs = {}
        statuses = {}
        collection = data.get("MediaListCollection") or {}
        for mlist in collection.get("lists") or []:
            for entry in mlist.get("entries") or []:
                media = entry.get("media") or {}
                anilist_id = media.get("id")
                if not anilist_id:
                    continue
                if entry.get("status"):
                    statuses[int(anilist_id)] = str(entry["status"]).upper()
                docs[int(anilist_id)] = {
                    "mal_id": media.get("idMal"),
                    "total": int(media.get("episodes") or 0),
                    "progress": int(entry.get("progress") or 0),
                    "watched": {},
                    "ts": float(entry.get("updatedAt") or 0),
                }
        # Decide the pushes BEFORE the merge: afterwards the local store holds max(local, AniList)
        # and the "local is ahead" information is gone.
        ahead = self._local_ahead_of(docs)
        if docs:
            progress_store.replace_all(docs)
            _save_list_statuses(statuses)  # the whole list, so a full replace is correct
            # Reconcile local resume points against the sync: if the synced progress now
            # covers a resumed episode AND that completion is more recent than the local
            # resume point, the user finished it elsewhere -> clear the stale point so Play
            # offers the next episode. The ts guard preserves a fresh local re-watch (its
            # resume point is newer than the old completion), which must still resume.
            resume.reset()  # read fresh resume state, not the long-lived service cache
            for anilist_id in resume.recent_anilist_ids():
                point = resume.get(anilist_id)
                doc = progress_store.get(anilist_id)
                if not point or not doc:
                    continue
                if (int(point.get("ep") or 0) <= int(doc.get("progress") or 0)
                        and float(doc.get("ts") or 0) > float(point.get("ts") or 0)):
                    resume.clear(anilist_id)
        self._push_local_progress(ahead)
        return len(docs)

    @staticmethod
    def _local_ahead_of(anilist_docs):
        """[(anilist_id, local_progress)] for titles the local store is ahead on, most recent first.

        Ahead = local progress above AniList's (or AniList has no entry for it). A missing entry
        only counts when the local doc has explicit local watch marks: those are written solely by
        local playback (progress_store.mark_watched), so a doc without them was mirrored from
        AniList and a title the user removed there must not be re-created."""
        ahead = []
        for anilist_id in progress_store.recent_anilist_ids(limit=10 ** 9):
            doc = progress_store.get(anilist_id) or {}
            local = int(doc.get("progress") or 0)
            remote_doc = anilist_docs.get(int(anilist_id))
            if remote_doc is None:
                if not doc.get("watched"):
                    continue
                remote = 0
            else:
                remote = int(remote_doc.get("progress") or 0)
            if local > remote:
                ahead.append((int(anilist_id), local))
        return ahead

    def _push_local_progress(self, ahead):
        """Advance AniList to the local progress for up to _SYNC_PUSH_CAP titles. Anything beyond
        the cap stays local (still ahead) and is retried by the next sync."""
        if not ahead:
            return 0
        # Judge against AniList's current entries, not a cached MediaList read. update_progress
        # never lowers AniList, so a stale read can only cause a skipped push, never a regression.
        clear_user_state_caches()
        pushed = 0
        for anilist_id, progress in ahead[:_SYNC_PUSH_CAP]:
            try:
                ok, _status = self.update_progress(anilist_id, progress)
            except Exception:
                continue  # best effort: one failing title must not abort the sync
            if ok:
                pushed += 1
        return pushed

    def migrate_local_to_account(self):
        """After an AniList login: queue the favourites / ratings made while logged out. Only enqueues
        (no network); the background queue sends them one per tick. Returns the number queued."""
        if not self.has_token():
            return 0
        queued = favorites.enqueue_migration()
        clear_user_state_caches()  # the next list read reflects the account, not the logged-out state
        return queued

    def _list_entries(self, status, sort, use_cache=True):
        if not has_anilist_token():
            return []
        viewer = self._post(VIEWER_QUERY)  # viewer id is stable -> fine to cache
        if not viewer or not viewer.get("Viewer"):
            return []
        user_id = viewer["Viewer"]["id"]
        data = self._post(
            LIST_COLLECTION_QUERY,
            {"userId": user_id, "status": status, "sort": sort},
            use_cache=use_cache,
        )
        if not data:
            return []
        entries = []
        collection = data.get("MediaListCollection") or {}
        for mlist in collection.get("lists") or []:
            for entry in mlist.get("entries") or []:
                if entry not in entries:
                    entries.append(entry)
        return entries

    def next_up(self):
        """Continue Watching, all local (no network beyond cached media resolves):
          1) in-progress entries from the unified progress store (AniList progress
             synced at boot + local completions, keyed by AniList id),
          2) mid-episode resume points (started, no episode finished yet).
        Dropped: titles whose AniList list status is not CURRENT/REPEATING (PAUSED, DROPPED,
        COMPLETED, PLANNING), titles the user hid (hidden.py) until they watch further, and
        titles with nothing new to watch (progress already covers every episode aired so
        far). Deduped by mal_id, recency-ordered."""
        items, seen = [], set()

        def _add(media, prog):
            mal = media.get("idMal") if media else None
            if not mal or int(mal) in seen:
                return
            aired = _aired_episode_count(media)
            if aired and prog >= aired:
                return
            media["_progress"] = prog
            items.append(media)
            seen.add(int(mal))

        statuses = _list_statuses()

        def _eligible(anilist_id):
            status = statuses.get(int(anilist_id))
            if status is not None and status not in _CONTINUE_WATCHING_STATUSES:
                return False
            return not hidden.is_hidden(anilist_id, continue_progress(anilist_id))

        # Collect candidates first, then resolve every uncached media in ONE batched
        # request. Per-item get_media() paid a heavy detail query + the 0.35s throttle
        # per title (N * ~0.5-1s cold), which dominated Home load time.
        candidates = []  # (anilist_id, mal_id|None, progress)
        for anilist_id in progress_store.recent_anilist_ids():
            doc = progress_store.get(anilist_id) or {}
            prog = int(doc.get("progress") or 0)
            if prog <= 0 or not _eligible(anilist_id):
                continue
            candidates.append((anilist_id, doc.get("mal_id"), prog))
        for anilist_id in resume.recent_anilist_ids():
            point = resume.get(anilist_id)
            if point and _eligible(anilist_id):
                # in-progress episode N -> completed up to N-1 (the seek resumes in N)
                candidates.append((anilist_id, None, max(0, int(point.get("ep") or 1) - 1)))

        # The row shows the most recent titles only. Batching ALL progress entries (~40) made one
        # ~150KB request that took 6.9s on a Shield during a cold start; recency order is kept.
        candidates = candidates[:_NEXT_UP_MAX_CANDIDATES]
        missing = [
            a for a, mal, _ in candidates
            if not (mal and int(mal) in _MEDIA_CACHE)
        ]
        fetched = self.get_media_many(missing) if missing else {}
        for anilist_id, mal, prog in candidates:
            media = _MEDIA_CACHE.get(int(mal)) if mal else None
            if media is None:
                try:
                    media = fetched.get(int(anilist_id))
                except (TypeError, ValueError):
                    media = None
            if media is None:
                continue
            _add(media, prog)
        return items

    def watchlist(self, page=1, per_page=50):
        # Served from the (1h, user-state) cache: our own adds/removals are applied locally just
        # below, and the background sync drops this cache once AniList has caught up, so a live
        # fetch (2-4 s on a Shield, every time) is no longer needed to see them.
        entries = self._list_entries("PLANNING", ["UPDATED_TIME_DESC"], use_cache=True)
        # Local-first: titles favourited locally but not yet synced appear first; titles
        # un-favourited locally disappear, until the background queue has caught AniList up.
        overrides = favorites.favorite_overrides()
        server = [e["media"] for e in entries if e.get("media")]
        server_ids = {int(m.get("id") or 0) for m in server}
        kept = [m for m in server if overrides.get(int(m.get("id") or 0)) is not False]
        wanted = [i for i, want in overrides.items() if want] + [i for i in favorites.pinned() if overrides.get(i) is not False]
        add_ids = [i for i in dict.fromkeys(wanted) if i not in server_ids]
        extra = []
        if add_ids:
            got = self.get_media_many(add_ids)
            extra = [got[i] for i in add_ids if i in got]
        all_media = extra + kept
        if not all_media:
            return [], False
        start = (page - 1) * per_page
        return all_media[start : start + per_page], start + per_page < len(all_media)

    def has_token(self):
        return has_anilist_token()

    def _planning_entry_id(self, media_id, fresh=False):
        """The user's PLANNING list-entry id for an AniList media id, or None.

        AniList's DeleteMediaListEntry keys off the *list-entry* id, not the media
        id, so the favourites toggle captures it from the collection it scans for
        membership instead of issuing a second lookup.
        """
        if not self.has_token() or not media_id:
            return None
        target = int(media_id)
        for e in self._list_entries("PLANNING", ["UPDATED_TIME_DESC"], use_cache=not fresh):
            if int((e.get("media") or {}).get("id") or 0) == target:
                return e.get("id")
        return None

    def _entry(self, media_id):
        """The user's MediaList entry for a media id ({id,status,score,progress}) or None.

        One MediaList(userId, mediaId) read (cached) backs both reset (needs the
        entry id) and the detail buttons' on-list / rating state.
        """
        if not self.has_token() or not media_id:
            return None
        viewer = self._post(VIEWER_QUERY)
        if not viewer or not viewer.get("Viewer"):
            return None
        data = self._post(
            PROGRESS_QUERY,
            {"userId": viewer["Viewer"]["id"], "mediaId": int(media_id)},
        )
        return (data or {}).get("MediaList")

    def _entry_id(self, media_id):
        """The list-entry id for a media id in ANY status (for reset/delete), or None."""
        entry = self._entry(media_id)
        return entry.get("id") if entry else None

    def list_state(self, media_id):
        """Detail-button state with the user's LOCAL decisions applied over AniList's (local-first:
        a favourite / like / dislike shows instantly, before the background queue has synced it)."""
        state = self._server_list_state(media_id)
        local_fav = favorites.local_favorite(media_id)
        local_rating = favorites.local_rating(media_id)
        if local_fav is not None:
            state["planning"] = local_fav
        elif favorites.is_pinned(media_id):
            state["planning"] = True
        if local_rating is not None:
            state["rating"] = local_rating
        return state

    def _server_list_state(self, media_id):
        """Detail-button state for a media id: {'planning': bool, 'rating': str}.

        rating is 'like' / 'dislike' / '' derived from the user's 0-100 score (the
        like/dislike buttons set 85/25). PLANNING membership drives the favourite
        button. Both come from one cached MediaList read."""
        state = {"planning": False, "rating": ""}
        entry = self._entry(media_id)
        if not entry:
            return state
        state["planning"] = (entry.get("status") or "").upper() == "PLANNING"
        score = entry.get("score") or 0
        if score >= 55:
            state["rating"] = "like"
        elif 0 < score <= 45:
            state["rating"] = "dislike"
        return state

    def refresh_job(self, job):
        """Re-fetch one queued query and store it. Returns True when the data changed."""
        query, variables = job.get("q"), job.get("v") or {}
        if not query:
            return False
        old = _CACHE.get_stale_entry(query, variables)
        data = self._post(query, variables, force_refresh=True,
                          on_fresh=_REFRESH_HOOKS.get(job.get("hook")))
        if job.get("prewarm"):
            # First fill of a never-seen entry: nothing on screen changed. Also build the title's
            # season list now (members fetched + cached), so opening its dialog is not a cold ~3 s.
            media = (data or {}).get("Media") or {}
            if (media.get("format") or "").upper() in ("TV", "TV_SHORT") and media.get("idMal"):
                try:
                    from resources.lib import franchise
                    franchise.collect_tv_franchise(self, media)
                except Exception:
                    pass
            return False
        return data is not None and (old is None or _stable(data) != _stable(old[0]))

    def prewarm_details(self, media_list, limit=8):
        """Queue the heavy detail record of the first `limit` titles of a row for the boot service
        (one warm connection, one per tick), so opening / hovering them is a cache hit instead of
        a 2-4 s cold request on a slow device. Costs a stat per title; never touches the network."""
        try:
            viewer = _CACHE.get(VIEWER_QUERY) if self.has_token() else None
            uid = ((viewer or {}).get("Viewer") or {}).get("id")
            query = MEDIA_DETAIL_QUERY_WITH_ENTRY if uid else MEDIA_DETAIL_QUERY
            for media in (media_list or [])[:limit]:
                mal = media.get("idMal")
                if not mal or int(mal) in _MEDIA_CACHE:
                    continue
                variables = {"type": "ANIME", "idMal": int(mal)}
                if not _CACHE.has_entry(query, variables):
                    _CACHE.queue_refresh(query, variables, hook="media_entry" if uid else None, prewarm=True)
        except Exception:
            pass                  # purely an optimisation

    def _seed_entry(self, media_id, entry):
        """Write the viewer's list entry for a media straight into the MediaList cache
        slot (entry=None records "not on any list"), so the follow-up list_state() read
        is an instant hit instead of another round trip. Call AFTER the invalidation."""
        viewer = self._post(VIEWER_QUERY)
        uid = ((viewer or {}).get("Viewer") or {}).get("id")
        if uid and media_id:
            _CACHE.set(PROGRESS_QUERY, {"userId": uid, "mediaId": int(media_id)}, {"MediaList": entry})

    def save_media_score(self, mal_id, sync_type):
        """Favourite / like / dislike / reset, LOCAL-FIRST and instant: the decision is stored
        locally (see favorites.py) and queued; the boot service reconciles it with AniList in
        the background. Like adds to favourites, dislike removes from them. No network here."""
        media = self.get_media_lean(mal_id=int(mal_id))
        if not media or not media.get("id"):
            return False, "no_media"
        mid, mal = int(media["id"]), int(mal_id)
        queue = self.has_token()          # no account: everything stays on this device (no sync queue)
        if sync_type in ("favorites", "watchlist"):
            current = favorites.local_favorite(mid)
            if current is None:
                entry = self._entry(mid) or {}
                current = (entry.get("status") or "").upper() == "PLANNING" or favorites.is_pinned(mid)
            favorites.set_favorite(mid, mal, not current, queue=queue)
            return True, ("removed" if current else "added")
        if not queue:
            if sync_type not in ("like", "dislike", "reset"):
                return False, "unknown"
            if sync_type == "reset":
                favorites.reset(mid, mal, queue=False)
            else:
                favorites.set_favorite(mid, mal, sync_type == "like", queue=False)
                favorites.set_rating(mid, mal, sync_type, 0, queue=False)
            return True, sync_type
        if sync_type == "like":
            favorites.set_favorite(mid, mal, True)
            favorites.set_rating(mid, mal, "like", 85.0)
            return True, "like"
        if sync_type == "dislike":
            favorites.set_favorite(mid, mal, False)
            favorites.set_rating(mid, mal, "dislike", 25.0)
            return True, "dislike"
        if sync_type == "reset":
            favorites.reset(mid, mal)
            return True, "reset"
        return False, "unknown"

    def process_job(self, job):
        """Send ONE queued favourites job to AniList (boot service). True = done / nothing to do."""
        mid, op = int(job["id"]), job["op"]
        clear_user_state_caches()                 # decide from AniList's current state, not a cached one
        entry = self._entry(mid) or {}            # fresh: the caches were just cleared
        status = (entry.get("status") or "").upper()
        # AniList is only ever written to ADD a brand-new entry, or to clear what we ourselves put
        # there. A title the user is watching / has finished / dropped keeps its status, progress
        # and score untouched: its My List membership or rating is held locally (favorites.py).
        if op == "fav":
            if job.get("value"):
                if status == "PLANNING":
                    favorites.unpin(mid)          # AniList holds it now; no local copy to shadow it
                    return True
                if entry:
                    favorites.pin(mid, job.get("mal_id"))
                    return True
                data = self._post("""
                    mutation ($mediaId: Int, $status: MediaListStatus) {
                        SaveMediaListEntry(mediaId: $mediaId, status: $status) { id status }
                    }""", {"mediaId": mid, "status": "PLANNING"})
                saved = bool((data or {}).get("SaveMediaListEntry"))
                if saved:
                    favorites.unpin(mid)
                return saved
            favorites.unpin(mid)
            if status == "PLANNING" and not (entry.get("progress") or 0) and not (entry.get("score") or 0):
                data = self._post("""
                    mutation ($id: Int) { DeleteMediaListEntry(id: $id) { deleted } }""", {"id": int(entry["id"])})
                return bool(((data or {}).get("DeleteMediaListEntry") or {}).get("deleted"))
            return True
        if op == "score":
            if not entry:
                # not on the user's list: don't create an entry just to hold a rating
                favorites.keep_rating(mid, "like" if float(job["value"]) >= 60 else "dislike")
                return True
            data = self._post("""
                mutation ($mediaId: Int, $score: Float) {
                    SaveMediaListEntry(mediaId: $mediaId, score: $score) {
                        id status progress score(format: POINT_100)
                    }
                }""", {"mediaId": mid, "score": float(job["value"])})
            saved = bool((data or {}).get("SaveMediaListEntry"))
            if saved:
                favorites.forget_rating(mid)      # AniList holds the score now; later edits there must show
            return saved
        if op == "reset":
            favorites.unpin(mid)
            favorites.forget_rating(mid)
            if not entry:
                return True
            if status == "PLANNING" and not (entry.get("progress") or 0):
                data = self._post("""
                    mutation ($id: Int) { DeleteMediaListEntry(id: $id) { deleted } }""", {"id": int(entry["id"])})
                return bool(((data or {}).get("DeleteMediaListEntry") or {}).get("deleted"))
            if entry.get("score"):                # keep status + progress, clear only the rating
                data = self._post("""
                    mutation ($mediaId: Int) {
                        SaveMediaListEntry(mediaId: $mediaId, score: 0) { id score }
                    }""", {"mediaId": mid})
                return bool((data or {}).get("SaveMediaListEntry"))
            return True
        return True                                # unknown op: drop it rather than retry forever

    def sync_media_score(self, mal_id, sync_type):
        """Direct (blocking) AniList write; the original implementation behind the local-first facade."""
        if not self.has_token():
            return False, "not_logged_in"
        media = self.get_media(mal_id=int(mal_id))
        if not media or not media.get("id"):
            return False, "no_media"
        media_id = int(media["id"])
        if sync_type == "reset":
            # DeleteMediaListEntry keys off the list-entry id, NOT the media id
            # (passing mediaId is a GraphQL error). Resolve the entry first; a
            # missing entry is already "reset" -> idempotent success, no error toast.
            entry_id = self._entry_id(media_id)
            if not entry_id:
                return True, "reset"
            data = self._post(
                """
                mutation ($id: Int) {
                    DeleteMediaListEntry(id: $id) { deleted }
                }
                """,
                {"id": int(entry_id)},
            )
            deleted = (data or {}).get("DeleteMediaListEntry") or {}
            if deleted.get("deleted"):
                clear_user_state_caches()
                self._seed_entry(media_id, None)
            return bool(deleted.get("deleted")), "reset"
        if sync_type in ("favorites", "watchlist"):
            # "Add to Favourites" (561) and the search-panel watchlist toggle both
            # populate the My List row, which reads the AniList PLANNING list
            # (watchlist()/_list_entries("PLANNING")). Toggle membership: if the
            # title is already on the Planning list, remove it by its entry id;
            # otherwise add it. Only a genuine PLANNING entry is ever deleted here,
            # so a CURRENT/COMPLETED title is added rather than demoted.
            entry_id = self._planning_entry_id(media_id)
            if entry_id:
                data = self._post(
                    """
                    mutation ($id: Int) {
                        DeleteMediaListEntry(id: $id) { deleted }
                    }
                    """,
                    {"id": int(entry_id)},
                )
                deleted = (data or {}).get("DeleteMediaListEntry") or {}
                if deleted.get("deleted"):
                    clear_user_state_caches()
                    self._seed_entry(media_id, None)
                return bool(deleted.get("deleted")), "removed"
            data = self._post(
                """
                mutation ($mediaId: Int, $status: MediaListStatus) {
                    SaveMediaListEntry(mediaId: $mediaId, status: $status) {
                        id status progress score(format: POINT_100)
                    }
                }
                """,
                {"mediaId": media_id, "status": "PLANNING"},
            )
            saved = (data or {}).get("SaveMediaListEntry")
            if saved:
                clear_user_state_caches()
                self._seed_entry(media_id, saved)
            return bool(saved), "added"
        score_map = {"like": 85.0, "dislike": 25.0}
        score = score_map.get(sync_type)
        if score is None:
            return False, "unknown"
        # Rating must not move the title off My List. The favourite button owns
        # PLANNING membership; like/dislike own only the score. So preserve any
        # existing list status (e.g. PLANNING from a favourite) instead of forcing
        # CURRENT -- which previously demoted a favourited title out of PLANNING,
        # making the two buttons mutually exclusive. Only a brand-new entry gets a
        # default status.
        existing = self._entry(media_id) or {}
        status = existing.get("status")
        if not status:
            fmt = (media.get("format") or "").upper()
            status = "COMPLETED" if fmt in ("MOVIE", "ONE_SHOT") else "CURRENT"
        data = self._post(
            """
            mutation ($mediaId: Int, $score: Float, $status: MediaListStatus) {
                SaveMediaListEntry(mediaId: $mediaId, score: $score, status: $status) {
                    id
                    status
                    progress
                    score(format: POINT_100)
                }
            }
            """,
            {"mediaId": media_id, "score": score, "status": status},
        )
        saved = (data or {}).get("SaveMediaListEntry")
        if saved:
            clear_user_state_caches()
            self._seed_entry(media_id, saved)
        return bool(saved), sync_type

    def update_progress(self, media_id, progress):
        """Advance AniList watched progress to `progress` (never regresses).

        Called when an episode is played (alongside the always-on local progress
        store). Marks the entry CURRENT, or COMPLETED once the final episode is
        reached; an existing COMPLETED is preserved. Guarded so re-watching an older
        episode never rolls progress back. Returns (ok, status)."""
        if not self.has_token() or not media_id:
            return False, "not_logged_in"
        try:
            media_id = int(media_id)
            progress = int(progress)
        except (TypeError, ValueError):
            return False, "bad_args"
        if progress < 1:
            return False, "bad_args"
        existing = self._entry(media_id) or {}
        if progress <= int(existing.get("progress") or 0):
            return False, "no_advance"
        status = (existing.get("status") or "").upper()
        if status != "COMPLETED":
            media = self.get_media(anilist_id=media_id)
            total = int((media or {}).get("episodes") or 0)
            status = "COMPLETED" if total and progress >= total else "CURRENT"
        data = self._post(
            """
            mutation ($mediaId: Int, $progress: Int, $status: MediaListStatus) {
                SaveMediaListEntry(mediaId: $mediaId, progress: $progress, status: $status) {
                    id
                    progress
                    status
                }
            }
            """,
            {"mediaId": media_id, "progress": progress, "status": status},
        )
        # Deliberately NOT busting the 1-hour API cache here: progress updates fire on
        # every episode play, and nuking the cache each time made the whole UI re-fetch
        # constantly. The local progress store (progress.py) gives immediate watched/
        # continue-watching feedback; AniList-side reads catch up within the TTL.
        saved = bool((data or {}).get("SaveMediaListEntry"))
        if saved:
            _record_list_status(media_id, status)
        return saved, "progress"

    def random_pick(self, variables, trending=False, pool_size=25):
        variables = dict(variables)
        variables["page"] = random.randint(1, 3)
        variables["perpage"] = pool_size
        items, _ = self.browse(variables, trending=trending)
        playable = [m for m in items if m.get("idMal")]
        return random.choice(playable) if playable else None


def media_type_from_tmdb(tmdb_type):
    if tmdb_type == "movie":
        return "ANIME", ["MOVIE"]
    if tmdb_type == "tv":
        return "ANIME", ["TV", "TV_SHORT"]
    return "ANIME", None


def current_season_year():
    import datetime

    month = datetime.datetime.now().month
    year = datetime.datetime.now().year
    if month in (12, 1, 2):
        return "WINTER", str(year if month != 12 else year + 1)
    if month in (3, 4, 5):
        return "SPRING", str(year)
    if month in (6, 7, 8):
        return "SUMMER", str(year)
    return "FALL", str(year)


def next_season_year():
    order = ["WINTER", "SPRING", "SUMMER", "FALL"]
    season, year = current_season_year()
    idx = order.index(season)
    next_season = order[(idx + 1) % 4]
    next_year = str(int(year) + (1 if season == "FALL" and next_season == "WINTER" else 0))
    return next_season, next_year


def previous_season_year():
    order = ["WINTER", "SPRING", "SUMMER", "FALL"]
    season, year = current_season_year()
    idx = order.index(season)
    prev_season = order[(idx - 1) % 4]
    # WINTER's predecessor is FALL of the prior calendar year.
    prev_year = str(int(year) - (1 if season == "WINTER" and prev_season == "FALL" else 0))
    return prev_season, prev_year
