# -*- coding: utf-8 -*-
"""Per-plugin-call timing: one INFO line summarising where a route's time went.

    [8nime-perf] ok route=discover total=842ms net=410ms reqs=1 hits=0 stale=0

`total` is measured from the moment this module is first imported (i.e. the start of
plugin.py, so interpreter-side import cost of the helper is included). `net` is time
spent inside AniList HTTP calls. Cheap enough to leave on: one log line per call.
"""
import time

import xbmc

_T0 = time.perf_counter()
_stats = {"reqs": 0, "hits": 0, "stale": 0, "net": 0.0}


def begin():
    """Start a new call window (the interpreter may be reused across calls)."""
    global _T0
    _T0 = time.perf_counter()
    for key in _stats:
        _stats[key] = 0 if key != "net" else 0.0


def hit():
    _stats["hits"] += 1


def stale():
    _stats["stale"] += 1


def net(seconds):
    _stats["reqs"] += 1
    _stats["net"] += seconds


def log_summary(params, status="ok"):
    total = (time.perf_counter() - _T0) * 1000
    route = params.get("info") or params.get("action") or params.get("mode") or "?"
    xbmc.log(
        "[8nime-perf] %s route=%s total=%dms net=%dms reqs=%d hits=%d stale=%d"
        % (status, route, total, _stats["net"] * 1000, _stats["reqs"], _stats["hits"], _stats["stale"]),
        xbmc.LOGINFO,
    )
