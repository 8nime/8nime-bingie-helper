# -*- coding: utf-8 -*-
"""Per-call state reset for a REUSED Python interpreter (reuselanguageinvoker).

With <reuselanguageinvoker>true</reuselanguageinvoker> Kodi keeps one interpreter alive
across plugin/script calls, so module-level state survives between them. That is where
the speed comes from (no interpreter start, no re-import of requests/urllib3 -- ~400ms
per call, multiplied by every Home widget) but it also means anything that used to be
"fresh each call" must be reset by hand or the UI shows stale data.

begin_call() is invoked first thing in every entry point (plugin.py via Router, and
default.py) and restores exactly the fresh-process semantics for:

  * xbmcaddon.Addon() handles: settings changed in the UI (e.g. playback provider)
    are visible to the very next call, not frozen at first import;
  * the in-process media / franchise / API-memory / TMDb / WNT2 / art caches, and the
    progress + resume stores (they are re-read from disk, so writes made by another
    process -- the boot service, a playback monitor -- are never masked);
  * the Fribb "kicked" guard and the per-call perf counters.

What deliberately survives: imported modules, the parsed season map (re-read if its
file changed), and the shared HTTP session (TCP/TLS keep-alive to AniList).
"""
import os
import sys

import xbmcaddon

from resources.lib import perf

_HANDLE_NAMES = ("ADDON", "_ADDON")
_season_mtime = None


def _refresh_addon_handles():
    fresh = xbmcaddon.Addon()
    for name, mod in list(sys.modules.items()):
        if not name.startswith("resources.lib.") or mod is None:
            continue
        for attr in _HANDLE_NAMES:
            if hasattr(mod, attr):
                setattr(mod, attr, fresh)
    # default.py (script entry point) is imported as __main__.
    main = sys.modules.get("__main__")
    if main is not None and hasattr(main, "ADDON"):
        main.ADDON = fresh


def _clear(mod_name, *names):
    mod = sys.modules.get(mod_name)
    if mod is None:
        return
    for name in names:
        obj = getattr(mod, name, None)
        if isinstance(obj, dict):
            obj.clear()


def _reset_modules():
    api = sys.modules.get("resources.lib.api")
    if api is not None:
        _clear("resources.lib.api", "_MEDIA_CACHE", "_FRANCHISE_CACHE")
        cache = getattr(api, "_CACHE", None)
        mem = getattr(cache, "_memory", None)
        if isinstance(mem, dict):
            mem.clear()  # disk copy (shared with other processes) stays authoritative
    _clear("resources.lib.tmdb", "_MEM")
    for mod_name, fn in (
        ("resources.lib.progress", "reset"),
        ("resources.lib.resume", "reset"),
        ("resources.lib.art_overrides", "reset"),
        ("resources.lib.wnt2", "reset_episode_list_cache"),
        ("resources.lib.wnt2", "reset_series_cache"),
    ):
        mod = sys.modules.get(mod_name)
        func = getattr(mod, fn, None) if mod else None
        if callable(func):
            try:
                func()
            except Exception:
                pass
    pb = sys.modules.get("resources.lib.playback")
    if pb is not None and hasattr(pb, "reset_flatten_seasons_cache"):
        pb.reset_flatten_seasons_cache()
    ws = sys.modules.get("resources.lib.window_state")
    if ws is not None:
        ws._fribb_kicked = False


def _reload_season_map_if_changed():
    """The Fribb map is parsed once per interpreter; re-read it only when the file moved."""
    global _season_mtime
    sm = sys.modules.get("resources.lib.season_map")
    if sm is None:
        return
    try:
        mtime = os.path.getmtime(sm._cache_path())
    except Exception:
        mtime = None
    if _season_mtime is not None and mtime != _season_mtime:
        sm._LOADED = False
        if hasattr(sm, "_invalidate_reverse_indexes"):
            sm._invalidate_reverse_indexes()
    _season_mtime = mtime


def begin_call():
    perf.begin()
    _refresh_addon_handles()
    _reset_modules()
    _reload_season_map_if_changed()
