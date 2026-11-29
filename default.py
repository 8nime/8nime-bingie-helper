# -*- coding: utf-8 -*-
import sys
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import xbmc
import xbmcaddon
import xbmcgui

from resources.lib import art_overrides, hidden, identity, perf, playback
from resources.lib.api import (
    AniListClient,
    clear_all_caches,
    clear_title_caches,
    clear_user_state_caches,
    continue_progress,
)
from resources.lib.cache import format_cache_size, get_api_cache
from resources.lib.listitems import _clean_description, _title
from resources.lib.window_state import bump_widget_reload

ADDON = xbmcaddon.Addon()


def show_description(mal_id=None, query=None):
    client = AniListClient()
    media = None
    if mal_id and str(mal_id).isdigit():
        media = client.get_media(mal_id=int(mal_id))
    elif query:
        resolved = client.resolve_mal_id({"query": query})
        if resolved:
            media = client.get_media(mal_id=resolved)
    if not media:
        xbmcgui.Dialog().ok(ADDON.getAddonInfo("name"), "No AniList description found.")
        return
    title = _title(media)
    body = _clean_description(media.get("description") or "")
    if not body:
        xbmcgui.Dialog().ok(title, "No description available on AniList.")
        return
    xbmcgui.Dialog().textviewer(title, body)


def close_dialog(dialog_id=None):
    if dialog_id:
        xbmc.executebuiltin(f"Dialog.Close({dialog_id})")


def clear_cache(expired_only=False):
    cache = get_api_cache()
    count, size = cache.stats()
    if count == 0:
        xbmcgui.Dialog().notification(
            ADDON.getAddonInfo("name"),
            ADDON.getLocalizedString(32066),
            xbmcgui.NOTIFICATION_INFO,
            3000,
        )
        return

    if expired_only:
        removed = clear_all_caches(expired_only=True)
        msg = ADDON.getLocalizedString(32067) % removed
        xbmcgui.Dialog().notification(ADDON.getAddonInfo("name"), msg, xbmcgui.NOTIFICATION_INFO, 3500)
        return

    prompt = ADDON.getLocalizedString(32065) % (count, format_cache_size(size))
    if not xbmcgui.Dialog().yesno(ADDON.getAddonInfo("name"), prompt):
        return
    removed = clear_all_caches(expired_only=False)
    msg = ADDON.getLocalizedString(32068) % removed
    xbmcgui.Dialog().notification(ADDON.getAddonInfo("name"), msg, xbmcgui.NOTIFICATION_INFO, 3500)
    xbmc.executebuiltin("Container.Refresh")


# How long to hold the busy spinner after Container.Refresh so it doesn't vanish
# before the (async) detail/widget re-query lands and the view visibly updates.
_REFRESH_SETTLE_MS = 900


def _busy_open():
    xbmc.executebuiltin("ActivateWindow(busydialognocancel)")


def _busy_close():
    xbmc.executebuiltin("Dialog.Close(busydialognocancel)")


def _title_ids(args):
    """(mal_id, anilist_id) named by the skin args, resolved OFFLINE (no network). Either may be
    None: a surrogate or Fribb tmdb_id resolves through the local index, a mal_id is taken as is."""
    mal = args.get("mal_id")
    mal = int(mal) if mal and str(mal).isdigit() else None
    anilist = args.get("anilist_id")
    anilist = int(anilist) if anilist and str(anilist).isdigit() else None
    tmdb = args.get("tmdb_id")
    if (mal is None or anilist is None) and str(tmdb or "").isdigit():
        ids = identity.reverse_ids(int(tmdb), args.get("season")) or {}
        mal = mal if mal is not None else ids.get("mal")
        anilist = anilist if anilist is not None else ids.get("anilist")
    return (int(mal) if mal is not None else None,
            int(anilist) if anilist is not None else None)


def _refresh_views(args=None):
    """Bust caches + force a re-fetch, holding the spinner across the async refresh.

    A title's own refresh (args name the title) drops only that title's cache entries, so the
    rows keep their cached data. Without a title, everything is cleared as before."""
    mal_id, anilist_id = _title_ids(args or {})
    if mal_id is not None or anilist_id is not None:
        clear_title_caches(mal_id=mal_id, anilist_id=anilist_id)
    else:
        clear_all_caches(expired_only=False)
    bump_widget_reload()
    xbmc.executebuiltin("Container.Refresh")
    xbmc.sleep(_REFRESH_SETTLE_MS)


def _publish_local_state(client, mal_id):
    """Put the title's local-first favourite / rating state on the Home window so the info dialog's
    buttons update INSTANTLY (see IncludesDialogVideoInfo.xml), keyed by tmdb_id."""
    try:
        media = client.get_media_lean(mal_id=mal_id) or {}
        tmdb = identity.to_tmdb_id(anilist_id=media.get("id"), mal_id=mal_id)
        state = client.list_state(media["id"])
        win = xbmcgui.Window(10000)
        win.setProperty("8nime.LocalState.id", str(tmdb if tmdb is not None else mal_id))
        win.setProperty("8nime.LocalState.OnMyList", "true" if state.get("planning") else "")
        win.setProperty("8nime.LocalState.MyRating", state.get("rating") or "")
    except Exception as exc:
        xbmc.log("[8nime] publish local state failed: %s" % exc, xbmc.LOGWARNING)


def sync_trakt_rating(args):
    sync_type = args.get("sync_type")

    # Cache refresh (button 562) busts the cached metadata for the item and forces
    # a widget/detail re-fetch. No AniList auth required. Spinner so it never looks
    # like nothing happened.
    if sync_type == "cache_refresh":
        _busy_open()
        try:
            _refresh_views(args)
        finally:
            _busy_close()
        return

    client = AniListClient()
    # No AniList account needed: favourites / ratings are kept locally and only synced when connected.
    # The skin sends the item's tmdb_id (real Fribb id or our surrogate), NOT a
    # mal_id, so reverse-map it to the AniList entry before scoring (gap G2).
    mal_id = identity.resolve_mal_id(args, client)
    if not mal_id or not sync_type:
        return

    # A busy spinner stands in for the removed success toast: it shows the AniList
    # request is in flight (the save + membership/score reads are a network round
    # trip) and, being modal, also blocks the double-clicks that previously toggled
    # an entry on then straight back off. Held across the refresh so it doesn't
    # vanish before the label/icon flip. Closed in finally so an error never leaves
    # the spinner stuck.
    # Local-first: save_media_score only writes the local store + queues the AniList sync (done in
    # the background by the boot service), so there is nothing to wait for -- no spinner. Refresh
    # the views so the new state (My List row, favourite / like buttons) shows at once.
    ok, action = client.save_media_score(int(mal_id), sync_type)
    if ok:
        _publish_local_state(client, int(mal_id))
        # The buttons now read the state published above, so nothing has to wait for the details
        # loader. The global widget reload (My List row etc.) re-runs every widget and the loader
        # (1-3s each on a Shield), so it is DEFERRED until the dialog has had time to settle.
        xbmc.executebuiltin('AlarmClock(8nime_reload,"RunScript(plugin.video.8nime.bingie.helper,action=bump_reload)",00:12,silent)')
    perf.log_summary({"action": "rate:%s" % sync_type}, status="ok" if ok else "failed")
    if not ok:
        xbmcgui.Dialog().notification(
            ADDON.getAddonInfo("name"),
            "Could not save your rating.",
            xbmcgui.NOTIFICATION_ERROR,
            3500,
        )


def select_artwork(args):
    """More-Info 'Change artwork' (G6): pick AniList cover/banner as poster/fanart."""
    client = AniListClient()
    mal_id = identity.resolve_mal_id(args, client)
    if not mal_id:
        return
    media = client.get_media(mal_id=int(mal_id))
    if not media:
        return
    cover = media.get("coverImage") or {}
    poster = cover.get("extraLarge") or cover.get("large")
    banner = media.get("bannerImage")
    options, choices = [], []
    if poster:
        options.append("Use cover as poster")
        choices.append(("poster", poster))
    if banner:
        options.append("Use banner as fanart")
        choices.append(("fanart", banner))
    if not options:
        return
    idx = xbmcgui.Dialog().select(ADDON.getAddonInfo("name"), options)
    if idx is None or idx < 0:
        return
    kind, url = choices[idx]
    if art_overrides.set_art(mal_id, **{kind: url}):
        bump_widget_reload()
        xbmc.executebuiltin("Container.Refresh")


def refresh_details(args):
    """More-Info 'Refresh' (G6): bust cached metadata and force a re-fetch.

    Wrapped in the busy spinner so the button gives visible feedback -- the
    re-fetch was otherwise silent and looked like nothing happened.
    """
    _busy_open()
    try:
        _refresh_views(args)
    finally:
        _busy_close()


def _alt_play_episode(mal_id, media):
    """Episode the More-Info Play button would start for this cour: the info route's own
    resume-aware pick (InfoHandler._resume_episode, pure local lookup, no network).
    Only this cour is considered; franchise-split titles can differ from the Play row."""
    from resources.lib.info_routes import InfoHandler
    episode, _done, _prog = InfoHandler(-1, {})._resume_episode(int(mal_id), media)
    return max(1, int(episode or 1))


def play_alt(args):
    """More-Info 'Try another source': play this title once through a source the user picks.
    The configured provider is not changed; the choice only applies to this play."""
    client = AniListClient()
    mal_id = identity.resolve_mal_id(args, client)
    if not mal_id:
        return
    media = client.get_media_lean(mal_id=int(mal_id))
    if not media:
        return
    is_movie = ((args.get("tmdb_type") or "").lower() == "movie"
                or (media.get("format") or "").upper() in ("MOVIE", "ONE_SHOT"))
    episode = None if is_movie else _alt_play_episode(mal_id, media)
    if playback.episode_unaired(media, episode):
        xbmcgui.Dialog().notification(
            "8nime", "This episode has not aired yet.", xbmcgui.NOTIFICATION_INFO, 4000)
        return
    providers = playback.available_providers()
    if not providers:
        xbmcgui.Dialog().notification(
            "8nime", "No playback source is installed.", xbmcgui.NOTIFICATION_WARNING, 4000)
        return
    if len(providers) == 1:
        xbmcgui.Dialog().notification(
            "8nime", "Only %s is installed, so there is no other source to try." % providers[0][1],
            xbmcgui.NOTIFICATION_INFO, 4000)
        return
    current = playback.get_playback_key()
    options = [label + (" (current)" if key == current else "") for key, label in providers]
    idx = xbmcgui.Dialog().select(ADDON.getAddonInfo("name"), options)
    if idx is None or idx < 0:
        return
    key = providers[idx][0]
    url = playback.helper_play_url(mal_id, episode=episode, is_movie=is_movie, provider=key)
    # Quoted: the URL carries commas-free params, but executebuiltin splits on commas.
    xbmc.executebuiltin('PlayMedia("%s")' % url)


def hide_continue(args):
    """Continue Watching 'Remove': hide the title until the user watches past its current progress."""
    client = AniListClient()
    mal_id = identity.resolve_mal_id(args, client)
    if not mal_id:
        return
    media = client.get_media_lean(mal_id=int(mal_id)) or {}
    anilist_id = media.get("id")
    if not anilist_id:
        return
    hidden.hide(anilist_id, continue_progress(anilist_id))
    # Deferred reload (same pattern as sync_trakt_rating): the widget row drops the title once the
    # dialog/menu has closed, and the reload runs through the bump_reload action below.
    xbmc.executebuiltin('AlarmClock(8nime_reload,"RunScript(plugin.video.8nime.bingie.helper,action=bump_reload)",00:12,silent)')


def _merge_query(url, updates):
    """Return url with its query params updated. A None value removes a param.

    Always resets `page` so a new search/sort starts at page 1.
    """
    parts = urlsplit(url)
    params = dict(parse_qsl(parts.query, keep_blank_values=False))
    params.pop("page", None)
    for key, value in updates.items():
        if value:
            params[key] = value
        else:
            params.pop(key, None)
    return urlunsplit(parts._replace(query=urlencode(params)))


def category_filter(args):
    """Side-blade Search: prompt for text, re-query AniList scoped to this view."""
    path = (args.get("path") or "").replace('"', "")
    if not path:
        return
    current = dict(parse_qsl(urlsplit(path).query)).get("search", "")
    query = xbmcgui.Dialog().input(
        "Search this category", defaultt=current, type=xbmcgui.INPUT_ALPHANUM
    )
    if query is None:
        return
    target = _merge_query(path, {"search": query.strip()})
    xbmc.executebuiltin(f'Container.Update({target})')


def category_sort(args):
    """Side-blade Sort: pick an AniList sort, re-query this view."""
    path = (args.get("path") or "").replace('"', "")
    if not path:
        return
    labels = ["Title (A-Z)", "Most popular", "Highest score", "Newest", "Trending"]
    keys = ["title", "popularity", "score", "newest", "trending"]
    idx = xbmcgui.Dialog().select("Sort by", labels)
    if idx < 0:
        return
    target = _merge_query(path, {"sort": keys[idx]})
    xbmc.executebuiltin(f'Container.Update({target})')


# AniList's own genre taxonomy (adult-only "Hentai" deliberately omitted).
CATEGORY_GENRES = [
    "Action", "Adventure", "Comedy", "Drama", "Ecchi", "Fantasy", "Horror",
    "Mahou Shoujo", "Mecha", "Music", "Mystery", "Psychological", "Romance",
    "Sci-Fi", "Slice of Life", "Sports", "Supernatural", "Thriller",
]


def category_genre(args):
    """Side-blade Genre: pick an AniList genre to filter this view (or clear it)."""
    path = (args.get("path") or "").replace('"', "")
    if not path:
        return
    current = dict(parse_qsl(urlsplit(path).query)).get("genre", "")
    options = ["All genres"] + CATEGORY_GENRES
    preselect = options.index(current) if current in options else 0
    idx = xbmcgui.Dialog().select("Genre", options, preselect=preselect)
    if idx is None or idx < 0:
        return
    target = _merge_query(path, {"genre": CATEGORY_GENRES[idx - 1] if idx else None})
    xbmc.executebuiltin(f'Container.Update({target})')


def main():
    from resources.lib import lifecycle

    lifecycle.begin_call()  # interpreter is reused between calls (see lifecycle.py)
    raw = sys.argv[1:]
    args = dict(arg.split("=", 1) for arg in raw if "=" in arg)
    # Some skin actions are passed as a bare positional token (e.g. sync_trakt,
    # cache_refresh) which the old k=v-only parser silently dropped -- so every
    # rating button fell through to the description popup (gaps G1/G3). Capture them.
    flags = {arg for arg in raw if "=" not in arg}

    if args.get("close_dialog"):
        close_dialog(args.get("close_dialog"))
        return
    if args.get("add_path"):
        path = args["add_path"].replace('"', "")
        xbmc.executebuiltin(f'PlayMedia("{path}",isdir)')
        return
    if args.get("call_path"):
        path = args["call_path"].replace('"', "")
        xbmc.executebuiltin(f'ActivateWindow(Videos,"{path}",return)')
        return
    if "cache_refresh" in flags:
        args.setdefault("sync_type", "cache_refresh")
    if "sync_trakt" in flags or args.get("sync_trakt"):
        sync_trakt_rating(args)
        return
    if "select_artwork" in flags or args.get("select_artwork"):
        select_artwork(args)
        return
    if "refresh_details" in flags or args.get("refresh_details"):
        refresh_details(args)
        return
    if args.get("clear_cache") == "true":
        clear_cache(expired_only=False)
        return
    if args.get("clear_expired_cache") == "true":
        clear_cache(expired_only=True)
        return
    if args.get("action") == "resumewatch":
        from resources.lib import resume
        resume.babysit(args.get("aid"), args.get("episode"), args.get("mal_id"))
        return
    if args.get("action") == "bump_reload":
        bump_widget_reload()
        return
    if args.get("action") == "hide_continue":
        hide_continue(args)
        return
    if args.get("action") == "play_alt":
        play_alt(args)
        return
    if args.get("action") == "catfilter":
        category_filter(args)
        return
    if args.get("action") == "catsort":
        category_sort(args)
        return
    if args.get("action") == "catgenre":
        category_genre(args)
        return
    if args.get("anilist_login") == "true":
        from resources.lib import anilist_login
        if anilist_login.prompt_login():
            bump_widget_reload()
        return
    if args.get("anilist_logout") == "true":
        from resources.lib import anilist_login
        if anilist_login.logout():
            bump_widget_reload()
        return
    action = args.get("description") or args.get("wikipedia")
    if action:
        show_description(mal_id=args.get("mal_id"), query=action)
        return
    mal_id = args.get("mal_id")
    if mal_id:
        show_description(mal_id=mal_id)


if __name__ == "__main__":
    main()
