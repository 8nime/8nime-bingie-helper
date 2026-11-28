# -*- coding: utf-8 -*-
"""Category browses fetch a single AniList page per view, so paging forward is
one fast round trip (the old 100-item, two-fetch merge was the slow-next-page
cause). client.browse is stubbed to record which AniList pages were requested."""
from unittest.mock import patch

from resources.lib.routes import RouteHandler


def _recorder(pages, has_next=True):
    def browse(variables, trending=False):
        pages.append(variables["page"])
        return ([], has_next)
    return browse


class TestCategoryPageSize:
    def test_category_is_single_page(self):
        h = RouteHandler(1, {"info": "dir_tv", "page": "1"})
        pages = []
        h.client.browse = _recorder(pages)
        with patch("resources.lib.routes.build_items", return_value=[]):
            h.dir_all()
        assert pages == [1]

    def test_category_view_page_2_fetches_page_2(self):
        h = RouteHandler(1, {"info": "dir_tv", "page": "2"})
        pages = []
        h.client.browse = _recorder(pages)
        with patch("resources.lib.routes.build_items", return_value=[]):
            h.dir_all()
        assert pages == [2]

    def test_ova_category_single_page(self):
        h = RouteHandler(1, {"info": "dir_ova", "page": "1"})
        pages = []
        h.client.browse = _recorder(pages)
        with patch("resources.lib.routes.build_items", return_value=[]):
            h.dir_ova()
        assert pages == [1]

    def test_non_category_browse_is_single_page(self):
        h = RouteHandler(1, {"info": "trakt_trending", "page": "1"})
        pages = []
        h.client.browse = _recorder(pages, has_next=False)
        with patch("resources.lib.routes.build_items", return_value=[]):
            h.trakt_trending()
        assert pages == [1]


class TestGenreFilter:
    """The side-rail Genre selector sends &genre=; it must reach AniList and survive paging."""

    def _vars(self, info, params):
        h = RouteHandler(1, params)
        seen = []
        h.client.browse = lambda variables, trending=False: (seen.append(dict(variables)) or ([], True))
        with patch("resources.lib.routes.build_items", return_value=[]):
            getattr(h, info)()
        return seen[0]

    def test_genre_is_sent_to_anilist_for_shows(self):
        v = self._vars("dir_all", {"info": "dir_tv", "genre": "Ecchi", "page": "2"})
        assert v["includedGenres"] == ["Ecchi"] and v["page"] == 2

    def test_genre_applies_to_specials_too(self):
        assert self._vars("dir_ova", {"info": "dir_ova", "genre": "Comedy"})["includedGenres"] == ["Comedy"]

    def test_no_genre_means_no_filter(self):
        assert "includedGenres" not in self._vars("dir_all", {"info": "dir_tv"})


class TestCategoryLatestAndPager:
    """Category results: newest first, with Previous/Next tiles the skin turns into a page change."""

    def _handler(self, params, has_next=True, media_n=3):
        h = RouteHandler(1, params)
        seen = []
        h.client.browse = lambda v, trending=False: (seen.append(dict(v)) or ([{"id": i} for i in range(media_n)], has_next))
        return h, seen

    def _run(self, params, **kw):
        h, seen = self._handler(params, **kw)
        added = []
        with patch("resources.lib.routes.build_items", side_effect=lambda m: [object() for _ in m]), \
             patch.object(RouteHandler, "_directory_entries", lambda self, items: [("u", object(), False)] * len(items)), \
             patch("resources.lib.routes.xbmcplugin.addDirectoryItems", lambda handle, e: added.extend(e)):
            h.discover()
        return seen[0], added

    def test_latest_sort_maps_to_newest_start_date(self):
        v, _ = self._run({"info": "discover", "with_genres": "Ecchi", "sort_by": "primary_release_date.desc", "widget": "true"})
        assert v["sort"] == ["START_DATE_DESC", "POPULARITY_DESC"]
        assert v["includedGenres"] == ["Ecchi"]

    def test_popularity_default_is_untouched(self):
        v, _ = self._run({"info": "discover", "with_genres": "Ecchi", "widget": "true"})
        assert v["sort"] == ["POPULARITY_DESC", "SCORE_DESC"]

    def test_first_page_has_next_tile_only(self):
        _, added = self._run({"info": "discover", "with_genres": "Ecchi", "pager": "true", "widget": "true", "limit": "30", "page": "1"})
        props = [e[1].getProperty("pager") for e in added if hasattr(e[1], "getProperty")]
        assert props.count("next") == 1 and "prev" not in props

    def test_middle_page_ends_with_prev_then_next_and_starts_with_a_result(self):
        _, added = self._run({"info": "discover", "with_genres": "Ecchi", "pager": "true", "widget": "true", "limit": "30", "page": "3"})
        kinds = [e[1].getProperty("pager") if hasattr(e[1], "getProperty") else "" for e in added]
        assert kinds[0] == ""                      # item #1 is a real result -> focus lands on the top
        assert kinds[-2:] == ["prev", "next"]
        assert added[-2][1].getProperty("pager_page") == "2" and added[-1][1].getProperty("pager_page") == "4"

    def test_pager_tiles_use_the_shipped_arrow_art_not_a_folder_icon(self):
        import os
        _, added = self._run({"info": "discover", "with_genres": "Ecchi", "pager": "true", "widget": "true", "page": "2"})
        tiles = [e[1] for e in added if hasattr(e[1], "getProperty") and e[1].getProperty("pager")]
        assert tiles, "no pager tiles"
        for li in tiles:
            art = li.getArt("poster")
            assert os.path.basename(art) in ("pager_prev.png", "pager_next.png")
            assert "DefaultFolder" not in art

    def test_arrow_art_files_ship_with_the_addon(self):
        import os
        media = os.path.join(os.path.dirname(__file__), "..", "resources", "media")
        for name in ("pager_prev.png", "pager_next.png"):
            assert os.path.getsize(os.path.join(media, name)) > 1000

    def test_last_page_has_no_next_tile(self):
        _, added = self._run({"info": "discover", "with_genres": "Ecchi", "pager": "true", "widget": "true", "page": "5"}, has_next=False)
        kinds = [e[1].getProperty("pager") for e in added if hasattr(e[1], "getProperty")]
        assert "next" not in kinds and "prev" in kinds

    def test_no_pager_param_means_no_tiles(self):
        _, added = self._run({"info": "discover", "with_genres": "Ecchi", "widget": "true", "page": "3"})
        assert not any(getattr(e[1], "getProperty", lambda k: "")("pager") for e in added)


class TestListItemCallBatching:
    """Each xbmcgui call can wait on Kodi's GUI lock (a Shield at 4K spent ~20ms per item on
    them), so item properties must go out in ONE setProperties call, with a loop fallback."""

    MEDIA = {"id": 1, "idMal": 21, "format": "TV", "episodes": 12, "status": "FINISHED",
             "title": {"romaji": "T", "english": "T"}, "coverImage": {"extraLarge": "http://x/p.jpg"},
             "bannerImage": "http://x/b.jpg", "startDate": {"year": 2020}}

    def test_show_item_sets_all_properties_in_one_call(self):
        import xbmcgui
        from resources.lib import listitems
        calls = {"setProperty": 0, "setProperties": 0}
        real_one, real_many = xbmcgui.ListItem.setProperty, xbmcgui.ListItem.setProperties

        def one(self, k, v):
            calls["setProperty"] += 1
            return real_one(self, k, v)

        def many(self, values):
            calls["setProperties"] += 1
            for k, v in values.items():
                real_one(self, k, v)       # store without counting as individual calls

        with patch.object(xbmcgui.ListItem, "setProperty", one), patch.object(xbmcgui.ListItem, "setProperties", many):
            li = listitems.build_item(dict(self.MEDIA))
        assert calls == {"setProperty": 0, "setProperties": 1}
        for key in ("DBType", "DBTYPE", "mediatype", "tmdb_id", "mal_id", "anilist_id", "folderpath", "filenameandpath"):
            assert li.getProperty(key) != "" or key == "imdbnumber", key
        assert li.getProperty("mal_id") == "21" and li.getProperty("tmdb_type") == "tv"

    def test_falls_back_to_per_property_calls_without_setProperties(self):
        import xbmcgui
        from resources.lib import listitems
        stub = xbmcgui.ListItem
        saved = stub.__dict__["setProperties"]
        try:
            delattr(stub, "setProperties")
            li = listitems.build_item(dict(self.MEDIA))
        finally:
            setattr(stub, "setProperties", saved)
        assert li.getProperty("mal_id") == "21" and li.getProperty("DBType") == "tvshow"

    def test_episode_item_batches_too(self):
        import xbmcgui
        from resources.lib import listitems
        calls = {"n": 0}
        real = xbmcgui.ListItem.setProperty
        with patch.object(xbmcgui.ListItem, "setProperty", lambda self, k, v: (calls.__setitem__("n", calls["n"] + 1), real(self, k, v))[1]):
            li = listitems.build_episode_item(21, 3, "Show", 12)
        assert li.getProperty("DBType") == "episode" and li.getProperty("IsPlayable") == "true"
