# -*- coding: utf-8 -*-
import time
from urllib.parse import urlencode

import xbmc
import xbmcaddon

from resources.lib.constants import ADDON_ID, PLUGIN_URL
from resources.lib.titles import title_for_media

ADDON = xbmcaddon.Addon()

TMDB_HELPER_ID = "plugin.video.tmdb.bingie.helper"

PLAYBACK_OTAKU = "otaku"
PLAYBACK_OTAKU_TESTING = "otaku_testing"
# Otaku and its "Testing" fork share the same plugin:// routes (play/, play_movie/,
# animes/), so every Otaku code path applies to both.
OTAKU_FAMILY = (PLAYBACK_OTAKU, PLAYBACK_OTAKU_TESTING)
PLAYBACK_WATCHNIXTOONS2 = "watchnixtoons2"
PLAYBACK_FANIME_F = "fanime_f"

PLUGIN_IDS = {
    PLAYBACK_OTAKU: "plugin.video.otaku",
    PLAYBACK_OTAKU_TESTING: "plugin.video.otaku.testing",
    PLAYBACK_WATCHNIXTOONS2: "plugin.video.watchnixtoons2",
    # Real addon id is plugin.video.fanimef (FANime F, OldManJax/animaniac repo) —
    # NOT plugin.video.fanime_f, which never existed and dead-ended every click.
    PLAYBACK_FANIME_F: "plugin.video.fanimef",
}


# Default to Otaku. This matches the settings.xml <default>. The setting still
# wins when the user picks a provider via Change provider.
_DEFAULT_PLAYBACK = PLAYBACK_OTAKU

# Display names for the "Try another source" picker (English, like the other
# dialog strings in default.py). Order = the order the picker lists them.
PROVIDER_LABELS = {
    PLAYBACK_OTAKU: "Otaku",
    PLAYBACK_OTAKU_TESTING: "Otaku Testing",
    PLAYBACK_WATCHNIXTOONS2: "WatchNixToons2",
    PLAYBACK_FANIME_F: "FANime F",
}
PROVIDER_ORDER = (PLAYBACK_OTAKU, PLAYBACK_WATCHNIXTOONS2, PLAYBACK_FANIME_F, PLAYBACK_OTAKU_TESTING)
# Short names accepted in a `provider=` URL param besides the canonical ids.
PROVIDER_ALIASES = {"wnt2": PLAYBACK_WATCHNIXTOONS2, "fanimef": PLAYBACK_FANIME_F}


def _valid_provider(value):
    """Canonical provider id for an override value, or None when unknown/empty."""
    key = (value or "").strip().lower()
    key = PROVIDER_ALIASES.get(key, key)
    return key if key in PLUGIN_IDS else None


def get_playback_plugin(provider=None):
    return PLUGIN_IDS[get_playback_key(provider)]


def get_playback_key(provider=None):
    """Provider for this call: a valid `provider` override wins for this call only;
    an unknown/empty override falls back to the add-on setting (then the default)."""
    override = _valid_provider(provider)
    if override:
        return override
    value = ADDON.getSetting("playback_plugin") or _DEFAULT_PLAYBACK
    if value in PLUGIN_IDS:
        return value
    return _DEFAULT_PLAYBACK


def available_providers():
    """[(id, label)] for the providers whose add-on is installed and enabled, in PROVIDER_ORDER."""
    return [
        (key, PROVIDER_LABELS[key])
        for key in PROVIDER_ORDER
        if xbmc.getCondVisibility("System.AddonIsEnabled({0})".format(PLUGIN_IDS[key]))
    ]


def is_addon_installed(addon_id):
    # Use HasAddon rather than xbmcaddon.Addon(): instantiating Addon() for an
    # absent id makes Kodi log "Unknown addon id ..." at the C++ level even when
    # the Python exception is caught, spamming the log on every check.
    return bool(xbmc.getCondVisibility("System.HasAddon({0})".format(addon_id)))


_FLATTEN_SEASONS = None   # per-process memo (see flatten_seasons_enabled)


def flatten_seasons_enabled():
    """Match TMDb Bingie Helper Player → Flatten seasons when installed.

    Read ONCE per process: browse_show_path() runs for every list item, and each read
    asks Kodi whether the add-on is installed and constructs an xbmcaddon.Addon (which loads
    its settings) -- ~9ms per item on an NVIDIA Shield, i.e. ~180ms for one 20-item row.
    The setting cannot change within a single plugin call."""
    global _FLATTEN_SEASONS
    if _FLATTEN_SEASONS is None:
        _FLATTEN_SEASONS = _read_flatten_seasons()
    return _FLATTEN_SEASONS


def reset_flatten_seasons_cache():
    global _FLATTEN_SEASONS
    _FLATTEN_SEASONS = None


def _read_flatten_seasons():
    if not is_addon_installed(TMDB_HELPER_ID):
        return False
    try:
        return xbmcaddon.Addon(TMDB_HELPER_ID).getSettingBool("flatten_seasons")
    except Exception:
        value = (xbmcaddon.Addon(TMDB_HELPER_ID).getSetting("flatten_seasons") or "false").lower()
        return value == "true"


def helper_url(**params):
    """Build a plugin:// URL into this addon's own routes from query params."""
    return f"{PLUGIN_URL}/?{urlencode(params)}"


def browse_show_path(mal_id):
    """Bingie More Episodes browse root — seasons or flat list per TMDb helper setting."""
    if not mal_id:
        return None
    info = "flatseasons" if flatten_seasons_enabled() else "seasons"
    return helper_url(info=info, mal_id=str(mal_id), tmdb_type="tv")


def helper_play_url(mal_id, episode=None, is_movie=False, title=None, provider=None):
    """Deferred play route — resolves to the configured plugin at click time (or to
    `provider` when given, for this one play only)."""
    params = {"info": "play", "mal_id": str(mal_id)}
    if episode:
        params["episode"] = str(episode)
    if is_movie:
        params["tmdb_type"] = "movie"
    if title:
        params["title"] = title
    if provider:
        params["provider"] = str(provider)
    return helper_url(**params)


def _watchnixtoons_search(title, search_type, episode=None):
    plugin = PLUGIN_IDS[PLAYBACK_WATCHNIXTOONS2]
    query = title
    if episode and search_type == "episodes":
        query = f"{title} Episode {episode}"
    # WatchNixtoons2 routes the search via actionSearchMenu -> actionCatalogSection
    # -> getCatalogProperty, which needs params['path'] to equal its
    # URL_PATHS['search'] == '/search' (WITH the leading slash) so CATALOG_FUNCS
    # dispatches to makeSearchCatalog. A bare 'search' falls through to
    # makeGenericCatalog, which does BASEURL + path -> 'wcostream.tvsearch' (bad
    # host); omitting path entirely raises KeyError: 'path'.
    params = {
        "action": "actionSearchMenu",
        "path": "/search",
        "searchType": search_type,
        "query": query,
    }
    return f"plugin://{plugin}/?{urlencode(params)}"


def _fanime_search(title, episode=None, is_movie=False):
    # FANime F (plugin.video.fanimef) takes NO query parameter: its router does
    # int(params['mode']) (so the old mode=search crashed it) and its search
    # (mode=8) always opens a Kodi keyboard for the user to type — there is no way
    # to pre-fill or defer the term. mode=8 also needs a non-empty `url`, or the
    # router falls through to the main menu. So all we can do is launch its
    # search; the title/episode can't be passed through. Best treated as a
    # bundled standalone addon rather than a click-to-play backend.
    plugin = PLUGIN_IDS[PLAYBACK_FANIME_F]
    return f"plugin://{plugin}/?mode=8&url=search"


def play_movie_path(media, title=None, provider=None):
    mal_id = media.get("idMal") if media else None
    title = title or _title_from_media(media)
    plugin = get_playback_plugin(provider)
    key = get_playback_key(provider)

    if key in OTAKU_FAMILY:
        if mal_id:
            return f"plugin://{plugin}/play_movie/{mal_id}/"
        return None

    if not title:
        return None

    if key == PLAYBACK_WATCHNIXTOONS2:
        return _watchnixtoons_search(title, "movies")

    if key == PLAYBACK_FANIME_F:
        return _fanime_search(title, is_movie=True)

    return None


def play_episode_path(mal_id, episode, title=None, is_movie=False, provider=None):
    plugin = get_playback_plugin(provider)
    key = get_playback_key(provider)

    if key in OTAKU_FAMILY:
        if is_movie and mal_id:
            return f"plugin://{plugin}/play_movie/{mal_id}/"
        if mal_id and episode:
            # No trailing slash: Otaku's PLAY route does payload.rsplit("/")
            # expecting exactly [mal_id, episode]. A trailing slash yields a 3rd
            # empty element -> "too many values to unpack". (play_movie/ keeps its
            # trailing slash because PLAY_MOVIE expects [mal_id, eps_watched].)
            return f"plugin://{plugin}/play/{mal_id}/{episode}"
        if mal_id:
            return f"plugin://{plugin}/animes/{mal_id}/"
        return None

    if not title:
        return None

    if key == PLAYBACK_WATCHNIXTOONS2:
        if is_movie:
            return _watchnixtoons_search(title, "movies")
        # Episode search ('{title} Episode N') rarely matches WNT2's episode-page
        # titles. A SERIES search reliably lands on the show (the path that works
        # navigating WNT2 by hand); WNT2's own Cloudflare-capable resolver then
        # plays the episode the user picks. We deliberately don't scrape wcostream
        # in the helper (plain requests would hit Cloudflare 403s).
        return _watchnixtoons_search(title, "series")

    if key == PLAYBACK_FANIME_F:
        return _fanime_search(title, episode=episode, is_movie=is_movie)

    return None


def episode_unaired(media, episode=None, now=None):
    """True when there is nothing to play yet for this title/episode.

    A NOT_YET_RELEASED title has no aired episodes at all. For a releasing title,
    AniList's nextAiringEpisode marks the first unaired episode: episode N with
    N >= that number and an airingAt still in the future has not aired, and Otaku
    dead-ends on it. Reads only the media dict -- no request.
    """
    if not media:
        return False
    if (media.get("status") or "").upper() == "NOT_YET_RELEASED":
        return True
    try:
        episode = int(episode or 0)
    except (TypeError, ValueError):
        episode = 0
    nxt = media.get("nextAiringEpisode") or {}
    next_ep = int(nxt.get("episode") or 0)
    airing_at = int(nxt.get("airingAt") or 0)
    if not episode or not next_ep or not airing_at or episode < next_ep:
        return False
    return airing_at > (time.time() if now is None else now)


def next_airing_at(media):
    """Unix airing time of the next unaired episode, or None."""
    nxt = (media or {}).get("nextAiringEpisode") or {}
    return int(nxt.get("airingAt") or 0) or None


def resolve_play_path(media=None, mal_id=None, episode=None, title=None, is_movie=False, provider=None):
    key = get_playback_key(provider)
    mal_id = mal_id or (media.get("idMal") if media else None)
    title = title or _title_from_media(media)
    if episode:
        try:
            episode = int(episode)
        except (TypeError, ValueError):
            episode = None

    # Unaired (not-yet-premiered title, or the next episode is still in the future):
    # there is no stream to resolve, so don't hand Otaku a dead URL.
    if media and episode_unaired(media, episode):
        return None

    if is_movie or (media and _is_movie(media)):
        return play_movie_path(media or {"idMal": mal_id}, title=title, provider=provider)

    if episode:
        return play_episode_path(mal_id, episode, title=title, is_movie=False, provider=provider)

    if mal_id and key in OTAKU_FAMILY:
        return f"plugin://{get_playback_plugin(provider)}/animes/{mal_id}/"

    if title and key == PLAYBACK_WATCHNIXTOONS2:
        return _watchnixtoons_search(title, "series")

    if title and key == PLAYBACK_FANIME_F:
        return _fanime_search(title)

    return None


def _title_from_media(media):
    if not media:
        return ""
    title = title_for_media(media)
    return title if title != "Unknown" else ""


def _is_movie(media):
    fmt = (media.get("format") or "").upper()
    return fmt in ("MOVIE", "ONE_SHOT")


def log_missing_plugin(provider=None):
    plugin = get_playback_plugin(provider)
    if not is_addon_installed(plugin):
        xbmc.log(
            f"[{ADDON_ID}] Playback addon not installed: {plugin}",
            xbmc.LOGWARNING,
        )
