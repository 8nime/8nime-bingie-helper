# -*- coding: utf-8 -*-
import os
from urllib.parse import quote, urlencode

import xbmcaddon
import xbmcgui
import xbmcplugin

from resources.lib import perf, row_grouping, store
from resources.lib.api import (
    AniListClient,
    current_season_year,
    media_type_from_tmdb,
    next_season_year,
    previous_season_year,
)
from resources.lib.constants import ADDON_ID, PLUGIN_URL
from resources.lib.info_routes import InfoHandler
from resources.lib.listitems import build_item, build_items, build_spotlight_item
from resources.lib.titles import title_for_media, title_sort

ADDON = xbmcaddon.Addon()


USERLIST_SLUGS = {
    "imdb-top-rated-movies": {"sort": ["SCORE_DESC"], "format": ["MOVIE"]},
    "imdb-top-rated-tv-shows": {"sort": ["SCORE_DESC"], "format": ["TV", "TV_SHORT"]},
    # Airing now: current-season cohort, sorted by what's hot (mirrors AniList
    # "Popular This Season").
    "latest-releases": {
        "seasonal": "this",
        "format": ["MOVIE"],
        "sort": ["POPULARITY_DESC", "SCORE_DESC"],
    },
    "latest-tv-shows": {
        "seasonal": "this",
        "format": ["TV", "TV_SHORT"],
        "sort": ["POPULARITY_DESC", "SCORE_DESC"],
    },
    # Previous-season cohort: a distinct pool from "airing now" (mirrors AniList
    # showing this season vs. last season as separate rows).
    "last-season-tv": {
        "seasonal": "prev",
        "format": ["TV", "TV_SHORT"],
        "sort": ["POPULARITY_DESC", "SCORE_DESC"],
    },
    # All-time popular: no season filter at all, so it never collapses into the
    # current-season rows the way the old season-locked trakt_popular did.
    "all-time-popular-tv": {
        "format": ["TV", "TV_SHORT"],
        "sort": ["POPULARITY_DESC", "SCORE_DESC"],
    },
    "all-time-popular-movies": {
        "format": ["MOVIE"],
        "sort": ["POPULARITY_DESC", "SCORE_DESC"],
    },
    # New movies: this calendar year's films (anime movies don't cohere into
    # seasonal cohorts the way TV does, so year-scope keeps the row populated).
    "new-movies": {
        "year": "this",
        "format": ["MOVIE"],
        "sort": ["POPULARITY_DESC", "SCORE_DESC"],
    },
}

TMDB_GENRE_MAP = {
    "28": "Action",
    "12": "Adventure",
    "16": "Adventure",
    "35": "Comedy",
    "80": "Psychological",
    "99": "Music",
    "18": "Drama",
    "10751": "Slice of Life",
    "14": "Fantasy",
    "36": "Music",
    "27": "Horror",
    "10402": "Music",
    "9648": "Mystery",
    "10749": "Romance",
    "878": "Sci-Fi",
    "10770": "Drama",
    "53": "Thriller",
    "10752": "Mecha",
    "37": "Sports",
    "10759": "Action",
    "10762": "Slice of Life",
    "10763": "Music",
    "10764": "Sports",
    "10765": "Sci-Fi",
    "10766": "Romance",
    "10767": "Slice of Life",
    "10768": "Mecha",
}

# AniList caps perPage at 50. _browse can still assemble a larger view by
# merging consecutive AniList pages (view_size > 50), but every current browse
# uses a single 50-item page so next-page stays a single fast round trip.
_ANILIST_PER_PAGE = 50
# Default row size for widget=true requests (see RouteHandler._limit).
_WIDGET_LIMIT = 20

# Home rows hide titles already shown by a higher-priority row. Order = priority (first wins).
# Continue Watching and My List sit above all of these; their ids are published to a small
# registry (rows.json) by their own routes because they are user state, not cached queries.
_ROW_PRIORITY = {
    "tv": [
        ("list", "latest-tv-shows"),       # Airing this season
        ("list", "last-season-tv"),        # Last season
        ("trending", ""),                  # Trending
        ("list", "all-time-popular-tv"),   # Popular
        ("list", "imdb-top-rated-tv-shows"),  # Top rated
        ("upcoming", ""),                  # Upcoming
    ],
    "movie": [
        ("list", "new-movies"),
        ("list", "all-time-popular-movies"),
        ("list", "imdb-top-rated-movies"),
    ],
}
_ROWS_FILE = "rows.json"
# rows.json holds {row name: [anilist ids]} plus this entry: {row name: [franchise keys]}.
# Old files without it still load (their rows simply carry no franchise keys).
_FRANCHISE_KEYS_ENTRY = "_franchise_keys"

INFO_ROUTES = {
    "details": "details",
    "cast": "cast",
    "crew": "crew",
    "videos": "videos",
    "recommendations": "recommendations",
    "reviews": "reviews",
    "posters": "posters",
    "flatseasons": "flatseasons",
    "seasons": "seasons",
    "episodes": "episodes",
    "collection": "collection",
    "relations": "relations",
    "trakt_upnext": "trakt_upnext",
    # Bingie's info dialog still calls the legacy Trakt reviews/comments path; map
    # it onto the AniList reviews handler so the row populates instead of erroring.
    "trakt_comments": "reviews",
    "play": "play",
    "stars_in_movies": "stars_in_movies",
    "stars_in_tvshows": "stars_in_tvshows",
    "crew_in_movies": "crew_in_movies",
    "crew_in_tvshows": "crew_in_tvshows",
    "crew_in_both": "crew_in_both",
}


class _RowExclusion(object):
    """What a ranked Home row must not repeat: AniList ids and franchise keys.

    `group` is True when the row also collapses one tile per franchise (TV rows only)."""

    def __init__(self, ids=None, keys=None, group=False):
        self.ids = set(ids or ())
        self.keys = set(keys or ())
        self.group = group


class RouteHandler:
    def __init__(self, handle, params):
        self.handle = handle
        self.params = params
        self.client = AniListClient()
        self.is_widget = self.params.get("widget", "").lower() == "true"

    def run(self):
        info = self.params.get("info", "")
        if info in INFO_ROUTES:
            handler = getattr(InfoHandler(self.handle, self.params), INFO_ROUTES[info])
            return handler()

        dispatch = {
            "trakt_trending": self.trakt_trending,
            "trakt_popular": self.trakt_popular,
            "trakt_favorites": self.trakt_favorites,
            "trakt_userlist": self.trakt_userlist,
            "trending_day": self.trakt_trending,
            "random_trending": self.random_trending,
            "random_popular": self.random_popular,
            "discover": self.discover,
            "anilist_nextup": self.anilist_nextup,
            "anilist_upcoming": self.anilist_upcoming,
            "search": self.search,
            "autocomplete": self.autocomplete,
            "dir_movie": self.dir_all,
            "dir_tv": self.dir_all,
            "dir_ova": self.dir_ova,
        }
        handler = dispatch.get(info)
        if handler:
            return handler()
        if info.startswith("dir_"):
            return self.dir_stub(info)
        # Unknown/empty route (e.g. a bare `plugin://.../` probe from a widget):
        # close cleanly as an empty directory. Returning a failed setResolvedUrl
        # here makes Kodi log "Error getting plugin://..." on every such call.
        if self.handle and self.handle != -1:
            xbmcplugin.endOfDirectory(self.handle, succeeded=True, cacheToDisc=False)
            return True
        xbmcplugin.setResolvedUrl(self.handle, False, xbmcgui.ListItem())
        return False

    def _page(self):
        try:
            return max(1, int(self.params.get("page", 1)))
        except (TypeError, ValueError):
            return 1

    def _should_paginate(self):
        """Whether to emit a 'Next Page' folder item.

        Suppress it for widgets (home/info rows that never browse) and for any
        path the skin explicitly marked nextpage=false (e.g. the genre/credits
        preview panels in the info dialog, which are <content>-bound lists that
        cannot navigate into a folder item -> the old Next Page produced an empty
        view). Full-window browses (dir_tv/dir_movie) leave nextpage absent and
        still paginate normally.
        """
        if self.is_widget:
            return False
        return self.params.get("nextpage", "").lower() != "false"

    def _limit(self):
        # Home/info widget rows show ~a screen of posters; fetching, building and
        # handing Kodi 50 ListItems per row was most of Home's load time. An explicit
        # &limit= from the skin still wins; full-window browses keep 50.
        default = _WIDGET_LIMIT if self.is_widget else 50
        try:
            return int(self.params.get("limit", default))
        except (TypeError, ValueError):
            return default

    def _season_vars(self, which="this"):
        if which == "next":
            season, year = next_season_year()
        elif which in ("prev", "last", "previous"):
            season, year = previous_season_year()
        else:
            season, year = current_season_year()
        return season, f"{year}%"

    def _directory_entries(self, items):
        """Build (path, listitem, isFolder) tuples for addDirectoryItems.

        Widgets keep the legacy form (isFolder=False, path = the bare base url):
        the skin's home/spotlight onclicks drive navigation and playback by
        reading each item's folderpath/filenameandpath PROPERTIES, not Kodi's
        folder flag, so the path itself is never followed.

        In a real browsable window (the All Series / Specials / All Movies
        category browses, search, My List) there is no custom onclick, so Kodi's
        default click behaviour has to work on its own: movies are playable
        leaves (path = the info=play url) and shows are folders that navigate
        into their seasons (path = the info=seasons url kept in folderpath).
        Without this a clicked show tried to *play* the bare base url and did
        nothing.
        """
        if self.is_widget:
            return [(li.getPath(), li, False) for li in items]
        entries = []
        for li in items:
            if li.getProperty("IsPlayable") == "true":
                entries.append((li.getPath(), li, False))
                continue
            nav = li.getProperty("folderpath") or li.getPath()
            entries.append((nav, li, nav != PLUGIN_URL))
        return entries

    def _browse(self, variables, trending=False, content="videos", view_size=None):
        # AniList hard-caps perPage at 50, so a larger displayed page (e.g. 100 for
        # category browses) is assembled by merging consecutive AniList pages. With
        # the default view_size (<=50) this is one fetch, identical to before.
        view_size = max(1, int(view_size or self._limit()))
        view_page = self._page()
        exclude = self._row_exclusions(variables, trending) if self.is_widget else None
        with perf.phase("fetch"):              # cache read (or network) + JSON parse
            media, has_next = self._fetch_media(variables, trending, view_size, view_page, exclude)

        self.client.prewarm_details(media)
        with perf.phase("build"):              # Python + per-item xbmcgui ListItem calls
            items = build_items(media)
        # &pager=true: the skin grid has no Next-Page folder (a folder click would open a
        # new window), so emit Previous / Next as plain tiles carrying the target page in
        # a property; the category window's onclick turns that into a page change. Both
        # sit at the END (Previous, then Next) so item #1 of every page is a real result:
        # focus returns to the top of the results after each page change.
        pager = self.params.get("pager", "").lower() == "true"
        entries = []
        if items:
            entries.extend(self._directory_entries(items))
        if pager and view_page > 1:
            entries.append(self._pager_entry("prev", view_page - 1))
        if pager and has_next and items:
            entries.append(self._pager_entry("next", view_page + 1))
        if entries:
            with perf.phase("hand_off"):       # xbmcplugin.addDirectoryItems -> Kodi
                xbmcplugin.addDirectoryItems(self.handle, entries)

        if has_next and self._should_paginate():
            self._add_next_page()

        xbmcplugin.setContent(self.handle, content)
        # cacheToDisc=False: Kodi otherwise disc-caches each page, which made
        # paging forward (and re-entering a browse) occasionally serve a stale or
        # empty listing -- the "next page gets stuck" symptom.
        xbmcplugin.endOfDirectory(self.handle, cacheToDisc=False)
        return True

    def _fetch_media(self, variables, trending, view_size, view_page, exclude=None):
        """One displayed page of AniList media, `view_size` long. A page larger than AniList's cap
        is assembled from consecutive pages. `exclude` (a _RowExclusion) drops the ids it lists
        and, when `exclude.group`, collapses the row to one tile per franchise. The fetch is
        over-sized so the row still fills (single-fetch views only)."""
        fetches = max(1, -(-view_size // _ANILIST_PER_PAGE))  # ceil(view_size / 50)
        grouped = exclude is not None and exclude.group
        base = dict(variables)
        base.setdefault("isAdult", False)
        # One fetch only needs view_size items: ask AniList for exactly that (the page index
        # stays consistent because view_size is fixed for a given view). A grouped row asks for
        # a full AniList page instead: franchise collapsing can drop several of the entries.
        if fetches == 1:
            if grouped:
                base["perpage"] = _ANILIST_PER_PAGE
            else:
                base["perpage"] = min(
                    _ANILIST_PER_PAGE, view_size + (len(exclude.ids) if exclude else 0)
                )
        else:
            base["perpage"] = _ANILIST_PER_PAGE
        media, has_next = [], False
        for i in range(fetches):
            vars_i = dict(base)
            vars_i["page"] = (view_page - 1) * fetches + i + 1
            page_media, has_next = self.client.browse(vars_i, trending=trending)
            media.extend(page_media)
            if not has_next:
                break
        if exclude is not None:
            media = [m for m in media if int(m.get("id") or 0) not in exclude.ids]
            if grouped:
                with perf.phase("group"):      # one tile per franchise, first (best-ranked) wins
                    media, _ = row_grouping.group(media, exclude.keys, view_size)
            media = media[:view_size]
        return media, has_next

    # -- Home row de-duplication ------------------------------------------------------------

    def _row_key(self):
        info = self.params.get("info", "")
        if info in ("trakt_trending", "trending_day"):
            return ("trending", "")
        if info == "anilist_upcoming":
            return ("upcoming", "")
        if info == "trakt_userlist":
            return ("list", self.params.get("list_slug", ""))
        return None

    def _row_query(self, key, tmdb_type):
        """(variables, trending) of a Home row -- the single definition shared by the row
        itself and by the lower rows that must know what it shows."""
        kind, slug = key
        variables = self._media_vars(tmdb_type)
        if kind == "trending":
            return variables, True
        if kind == "upcoming":
            season, year = self._season_vars("next")
            variables.update(season=season, year=year, sort=["POPULARITY_DESC", "SCORE_DESC"])
            return variables, False
        preset = USERLIST_SLUGS.get(slug, {})
        if preset.get("format"):
            variables["format"] = preset["format"]
        variables["sort"] = preset.get("sort", ["SCORE_DESC", "POPULARITY_DESC"])
        if preset.get("seasonal"):
            season, year = self._season_vars(preset["seasonal"])
            variables["season"] = season
            variables["year"] = year
        elif preset.get("year"):
            _, year = self._season_vars(preset["year"])
            variables["year"] = year
        return variables, False

    def _row_exclusions(self, variables, trending):
        """AniList ids and franchise keys this widget row must not repeat: Continue Watching +
        My List, then what every higher-priority row displays (as shown, i.e. after its own
        franchise grouping). Those rows are recomputed from the same cached queries the rows
        themselves use (same variables + over-fetch => same cache keys), so this costs cache
        reads, not requests, and is identical whatever order Kodi loads the rows in. None =
        no de-duplication (opt-out, paged, or not a ranked row)."""
        if self.params.get("dedup", "").lower() == "false" or self._page() != 1:
            return None
        key = self._row_key()
        group = "movie" if self.params.get("tmdb_type", "tv") == "movie" else "tv"
        ranked = _ROW_PRIORITY[group]
        if key not in ranked:
            return None
        limit = self._limit()
        ids, keys = self._registry()
        excl = _RowExclusion(ids, keys, group=(group == "tv"))
        # One franchise-key cache flush for the whole walk (see row_grouping.batch).
        with row_grouping.batch():
            for higher in ranked[: ranked.index(key)]:
                v, t = self._row_query(higher, group)
                with perf.phase("dedup"):
                    media, _ = self._fetch_media(v, t, limit, 1, excl)
                    excl.ids |= {int(m.get("id") or 0) for m in media}
                    if excl.group:
                        excl.keys |= row_grouping.keys_for(media)
        return excl

    @staticmethod
    def _registry():
        """(anilist ids, franchise keys) published by the user-state rows. Tolerates the old
        rows.json layout (ids only): a missing or non-dict franchise entry means no keys."""
        data = store.read_json(store.store_path(_ROWS_FILE), {}) or {}
        ids, keys = set(), set()
        for name, value in data.items():
            if name == _FRANCHISE_KEYS_ENTRY or not isinstance(value, list):
                continue
            ids.update(int(i) for i in value)
        franchise = data.get(_FRANCHISE_KEYS_ENTRY)
        if isinstance(franchise, dict):
            for value in franchise.values():
                if isinstance(value, list):
                    keys.update(str(k) for k in value)
        return ids, keys

    @staticmethod
    def _publish_row(name, media):
        """Remember which titles (ids and franchise keys) a user-state row (nextup / mylist)
        shows, for the ranked rows."""
        try:
            path = store.store_path(_ROWS_FILE)
            data = store.read_json(path, {}) or {}
            data[name] = [int(m.get("id") or 0) for m in media]
            franchise = data.get(_FRANCHISE_KEYS_ENTRY)
            if not isinstance(franchise, dict):
                franchise = {}
            franchise[name] = sorted(row_grouping.keys_for(media))
            data[_FRANCHISE_KEYS_ENTRY] = franchise
            store.atomic_write_json(path, data)
        except Exception:
            pass

    @staticmethod
    def _pager_entry(kind, page):
        label = ("Next page  \u203a  %d" if kind == "next" else "\u2039  Previous page  %d") % page
        li = xbmcgui.ListItem(label=label)
        # Poster-shaped arrow tiles shipped with the addon (rendered by
        # skin8nime-tools/render_pager_icons.py) instead of Kodi's stock folder icon.
        art = os.path.join(ADDON.getAddonInfo("path"), "resources", "media", "pager_%s.png" % kind)
        li.setArt({"poster": art, "thumb": art, "icon": art, "landscape": art, "fanart": ""})
        li.setProperty("pager", kind)
        li.setProperty("pager_page", str(page))
        # Unique path per tile: after a page change Kodi re-selects the item whose path
        # matches the previously focused one. A shared path made focus jump to a pager
        # tile at the end of the new page instead of returning to the top.
        return (f"{PLUGIN_URL}/?info=pager&kind={kind}&to={page}", li, False)

    def _add_next_page(self):
        nxt = dict(self.params)
        nxt["page"] = str(self._page() + 1)
        label = ADDON.getLocalizedString(32001) or "Next Page"
        li = xbmcgui.ListItem(label=label)
        li.setArt({"icon": "DefaultAddonVideo.png"})
        url = f"{PLUGIN_URL}/?{urlencode(nxt)}"
        xbmcplugin.addDirectoryItem(self.handle, url, li, True)

    def _media_vars(self, tmdb_type=None):
        tmdb_type = tmdb_type or self.params.get("tmdb_type", "tv")
        media_type, formats = media_type_from_tmdb(tmdb_type)
        variables = {"type": media_type}
        if formats:
            variables["format"] = formats
        return variables

    def trakt_trending(self):
        # Global trending (TRENDING_DESC across all anime), NOT season-locked.
        # Season-locking previously made this row collapse into the same titles as
        # the season-scoped "Popular" row; a global trending pool is both the
        # Crunchyroll/AniList convention and clearly distinct from all-time popular.
        variables, trending = self._row_query(("trending", ""), self.params.get("tmdb_type", "tv"))
        return self._browse(variables, trending=trending)

    def trakt_popular(self):
        variables = self._media_vars()
        season, year = self._season_vars("this")
        variables["season"] = season
        variables["year"] = year
        variables["sort"] = ["POPULARITY_DESC", "SCORE_DESC"]
        return self._browse(variables, trending=False)

    def trakt_favorites(self):
        # My List reflects the AniList PLANNING list, which a favourite toggle
        # mutates moments earlier. cacheToDisc=False stops Kodi serving a stale
        # (e.g. empty, pre-login) listing after the list changes -- the widget's
        # reload= param already busts it, this covers a full-window browse too.
        media, has_next = self.client.watchlist(page=self._page(), per_page=self._limit())
        if self._page() == 1:
            self._publish_row("mylist", media)
        items = build_items(media)
        if items:
            xbmcplugin.addDirectoryItems(self.handle, self._directory_entries(items))
        if has_next and self._should_paginate():
            self._add_next_page()
        xbmcplugin.setContent(self.handle, "videos")
        xbmcplugin.endOfDirectory(self.handle, cacheToDisc=False)
        return True

    def trakt_userlist(self):
        variables, trending = self._row_query(("list", self.params.get("list_slug", "")), self.params.get("tmdb_type", "tv"))
        return self._browse(variables, trending=trending)

    def anilist_nextup(self):
        media = self.client.next_up()
        self._publish_row("nextup", media)
        items = build_items(media)
        if items:
            xbmcplugin.addDirectoryItems(self.handle, self._directory_entries(items))
        xbmcplugin.setContent(self.handle, "videos")
        xbmcplugin.endOfDirectory(self.handle)
        return True

    def anilist_upcoming(self):
        variables, trending = self._row_query(("upcoming", ""), self.params.get("tmdb_type", "tv"))
        return self._browse(variables, trending=trending)

    def discover(self):
        info = InfoHandler(self.handle, self.params)
        extended = info.discover_extended()
        if extended is not None:
            return extended

        variables = self._media_vars()
        with_genres = self.params.get("with_genres", "")
        with_id = self.params.get("with_id", "False").lower() == "true"
        if with_genres:
            key = with_genres.split(",")[0].strip()
            if with_id:
                # with_id=True historically meant a numeric TMDB genre id. 8nime
                # emits anime genre NAMES in the Genre.N.TMDb_ID slot, so map a
                # known TMDB id, else accept a name as-is. Only a genuinely
                # unknown numeric id is dropped -- never silently default to
                # "Action", which made the genre panel show the wrong genre (G7).
                genre = TMDB_GENRE_MAP.get(key)
                if not genre and not key.isdigit():
                    genre = key
            else:
                genre = key
            if genre:
                variables["includedGenres"] = [genre]
        sort_by = self.params.get("sort_by", "popularity.desc")
        if "release_date" in sort_by or "air_date" in sort_by:
            # "Latest": newest start date first (TMDb-style sort_by key). Unreleased
            # titles are already excluded by browse(); popularity breaks date ties.
            variables["sort"] = (["START_DATE"] if sort_by.endswith(".asc")
                                 else ["START_DATE_DESC"]) + ["POPULARITY_DESC"]
        elif "score" in sort_by or "vote" in sort_by:
            variables["sort"] = ["SCORE_DESC", "POPULARITY_DESC"]
        else:
            variables["sort"] = ["POPULARITY_DESC", "SCORE_DESC"]
        return self._browse(variables, trending=False)

    def random_trending(self):
        return self._random_single(trending=True)

    def random_popular(self):
        return self._random_single(trending=False)

    def _random_single(self, trending=False):
        variables = self._media_vars()
        season, year = self._season_vars("this")
        variables["season"] = season
        variables["year"] = year
        pick = self.client.random_pick(variables, trending=trending)
        if pick:
            li = build_spotlight_item(pick)
            if li:
                xbmcplugin.addDirectoryItem(self.handle, li.getPath(), li, False)
        xbmcplugin.setContent(self.handle, "videos")
        xbmcplugin.endOfDirectory(self.handle)
        return True

    def search(self):
        query = self.params.get("query", "")
        if not query:
            xbmcplugin.endOfDirectory(self.handle, succeeded=True)
            return True
        tmdb_type = self.params.get("tmdb_type", "both")
        if tmdb_type == "both":
            media_type, formats = "ANIME", None
        else:
            media_type, formats = media_type_from_tmdb(tmdb_type)
        media, has_next = self.client.search(
            query, media_type, formats=formats, page=self._page(), per_page=self._limit()
        )
        items = build_items(media)
        if items:
            xbmcplugin.addDirectoryItems(self.handle, self._directory_entries(items))
        if has_next and self._should_paginate():
            self._add_next_page()
        xbmcplugin.setContent(self.handle, "videos")
        xbmcplugin.endOfDirectory(self.handle)
        return True

    def autocomplete(self):
        """AniList-backed search suggestions for the Bingie search box.

        The suggestion container uses each item's Label as the typed term and
        Property(path) to preview results on focus, so every item carries both.
        """
        query = (self.params.get("query") or self.params.get("id") or "").strip()
        if not query:
            xbmcplugin.endOfDirectory(self.handle, succeeded=True)
            return True
        try:
            media, _ = self.client.search(
                query, "ANIME", formats=None, page=1, per_page=10
            )
        except Exception:
            media = []
        base = f"{PLUGIN_URL}/?info=search&widget=true&tmdb_type=both&query="
        seen = set()
        for entry in media or []:
            title = title_for_media(entry)
            if not title or title in seen:
                continue
            seen.add(title)
            preview = base + quote(title)
            li = xbmcgui.ListItem(label=title)
            li.setProperty("path", preview)
            cover = entry.get("coverImage") or {}
            art_url = cover.get("large") or cover.get("extraLarge")
            if art_url:
                li.setArt({"thumb": art_url, "poster": art_url, "icon": art_url})
            xbmcplugin.addDirectoryItem(self.handle, preview, li, True)
        xbmcplugin.setContent(self.handle, "videos")
        xbmcplugin.endOfDirectory(self.handle, succeeded=True)
        return True

    # Sort keys the side-blade Sort selector passes (&sort=); mapped to AniList
    # MediaSort. "title" -> the display-language title sort (see title_sort).
    _SORT_ENUMS = {
        "popularity": "POPULARITY_DESC",
        "score": "SCORE_DESC",
        "newest": "START_DATE_DESC",
        "trending": "TRENDING_DESC",
    }

    def _apply_genre(self, variables):
        """Honour the side-rail Genre selector (&genre=Name) on a category browse."""
        genre = (self.params.get("genre") or "").strip()
        if genre:
            variables["includedGenres"] = [genre]
        return variables

    def _browse_sort(self, has_search=False):
        """AniList sort for a category browse, honouring an explicit &sort=.

        Default is alphabetical (A->Z catalogue). A free-text search with no
        explicit sort ranks by relevance (SEARCH_MATCH) instead of A->Z.
        """
        key = self.params.get("sort", "")
        if key == "title":
            return [title_sort()]
        enum = self._SORT_ENUMS.get(key)
        if enum:
            return [enum]
        if has_search:
            return ["SEARCH_MATCH", "POPULARITY_DESC"]
        return [title_sort()]

    def dir_all(self):
        info = self.params.get("info", "dir_tv")
        tmdb_type = "movie" if info == "dir_movie" else "tv"
        variables = self._media_vars(tmdb_type)
        # A->Z catalogue by default; the side-blade Search/Sort drawer can pass
        # &search= (server-side AniList title search, scoped to this type/format)
        # and &sort= (POPULARITY/SCORE/newest/trending/title). One AniList page
        # per view (50) keeps next-page fast.
        search = self.params.get("search", "").strip()
        variables["sort"] = self._browse_sort(has_search=bool(search))
        if search:
            variables["search"] = search
        self._apply_genre(variables)
        return self._browse(variables, trending=False)

    def dir_ova(self):
        """AniList OVA / ONA / Special browse (replaces the old Otaku OVA link)."""
        search = self.params.get("search", "").strip()
        variables = {
            "type": "ANIME",
            "format": ["OVA", "ONA", "SPECIAL"],
            "sort": self._browse_sort(has_search=bool(search)),
        }
        if search:
            variables["search"] = search
        self._apply_genre(variables)
        return self._browse(variables, trending=False)

    def dir_stub(self, info):
        label = info.replace("dir_", "").replace("_", " ").title()
        li = xbmcgui.ListItem(label=label)
        li.setArt({"icon": "DefaultAddonVideo.png"})
        params = dict(self.params)
        if info in ("dir_movie", "dir_tv"):
            params["info"] = info
        else:
            params["info"] = "trakt_popular"
        url = f"{PLUGIN_URL}/?{urlencode(params)}"
        xbmcplugin.addDirectoryItem(self.handle, url, li, True)
        xbmcplugin.endOfDirectory(self.handle)
        return True
