# -*- coding: utf-8 -*-
import sys

import xbmcplugin

from resources.lib import lifecycle, perf, window_state
from resources.lib.parser import parse_params
from resources.lib.routes import RouteHandler


class Router:
    def __init__(self, handle, paramstring):
        self.handle = handle
        self.params = parse_params(paramstring)

    def run(self):
        try:
            lifecycle.begin_call()
            # No background monitor anymore: keep the auth-state property current
            # and (cheaply) re-arm the Fribb map refresh on each plugin call.
            window_state.sync_auth_property()
            window_state.ensure_fribb_fresh()
            RouteHandler(self.handle, self.params).run()
            perf.log_summary(self.params)
        except Exception as exc:
            import xbmc

            xbmc.log(f"[AniListBingieHelper] Router error: {exc}", xbmc.LOGERROR)
            perf.log_summary(self.params, status="error")
            xbmcplugin.endOfDirectory(self.handle, succeeded=False)
