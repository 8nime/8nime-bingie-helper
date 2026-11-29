# -*- coding: utf-8 -*-
"""Minimal xbmc stub for running addon code outside Kodi."""

LOGDEBUG = 0
LOGINFO = 1
LOGWARNING = 2
LOGERROR = 3
LOGFATAL = 4


def log(msg, level=LOGINFO):
    pass


def sleep(ms):
    # No-op in tests: real waiting only slows the suite (e.g. default.py's
    # post-refresh spinner-settle sleep). Tests assert behaviour, not timing.
    pass


def translatePath(path):
    return path


def getCondVisibility(condition):
    return False


def executebuiltin(cmd):
    pass


def getInfoLabel(label):
    return ""


# --- Player/Monitor: scriptable playback timeline for resume-babysitter tests ---
# Tests set `_playback` to {"frames": [(pos, dur), ...], "seek": []}. Each
# Monitor.waitForAbort() consumes one frame; when frames run out, isPlaying() is
# False (playback ended). seekTime() records the requested offsets.
_playback = None


def _set_playback(frames, seek=None):
    global _playback
    _playback = {"frames": list(frames), "seek": seek if seek is not None else []}
    return _playback


# --- PlayList: scriptable video playlist (auto-advance tests) ---
# A playback frame may carry a third element, the playlist index it is playing:
# (pos, dur, playlist_pos). Frames without one fall back to _playlist["pos"].
PLAYLIST_MUSIC = 0
PLAYLIST_VIDEO = 1
_playlist = {"pos": -1, "items": []}


def _set_playlist(items, pos=0):
    _playlist["items"] = list(items)
    _playlist["pos"] = pos
    return _playlist


class PlayListItem:
    def __init__(self, path):
        self._path = path

    def getfilename(self):
        return self._path

    def getPath(self):
        return self._path


class PlayList:
    def __init__(self, playlist_type=PLAYLIST_VIDEO):
        self.type = playlist_type

    def getposition(self):
        if _playback and _playback["frames"] and len(_playback["frames"][0]) > 2:
            return _playback["frames"][0][2]
        return _playlist["pos"]

    def size(self):
        return len(_playlist["items"])

    def __getitem__(self, index):
        return PlayListItem(_playlist["items"][index])


class Monitor:
    def waitForAbort(self, timeout=0):
        if _playback and _playback["frames"]:
            _playback["frames"].pop(0)
        return False

    def abortRequested(self):
        return False


class Player:
    def isPlaying(self):
        return bool(_playback and _playback["frames"])

    def getTime(self):
        if _playback and _playback["frames"]:
            return _playback["frames"][0][0]
        return 0.0

    def getTotalTime(self):
        if _playback and _playback["frames"]:
            return _playback["frames"][0][1]
        return 0.0

    def seekTime(self, seconds):
        if _playback is not None:
            _playback["seek"].append(seconds)
