### Fixed — the pulse and the browser reaper know Playwright's newer headless browser

Newer Playwright builds name their headless browser `chrome-headless-shell`. The list of browser names in `lib-common.sh` had only the older `headless_shell`. So the fleet pulse did not report the newer one after 15 minutes outside a render scope (`browser_outside_render`), and `orphan-browser-reaper.sh` did not end one that had been left behind for six hours. Both now know it. The pulse still does not report a browser in a render scope.
