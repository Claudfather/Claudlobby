"""A new team's bots are found by the live poll within seconds, not at the next minute's discovery.

The parts read says a started team Running only once the live poll sees its bots up. The poll used
to look for new bot directories once a minute, so a team that had just started read "sampling"
(shown as Starting) for up to a minute while its bots already ran.
"""

from __future__ import annotations

import asyncio
import time
from pathlib import Path

from claudlobby.plane import sampler as sampler_module
from claudlobby.plane.sampler import PaneSampler, look_once, team_live
from tests.test_plane_grid import _bot, _fake_tmux


class _Poll:
    available = True

    def __init__(self, panes):
        self.panes, self.asked = panes, 0

    def snapshot(self):
        return {"panes": self.panes, "sampler_running": True}

    def rediscover(self):
        self.asked += 1


def test_team_live_asks_for_a_new_look_when_the_team_has_no_pane_yet():
    poll = _Poll([{"fleet": "other", "bot": "lead", "status": "up"}])
    assert team_live(poll, "web-app")["live"] == "sampling"
    assert poll.asked == 1, "a team nobody has found yet is looked for again"
    known = _Poll([{"fleet": "web-app", "bot": "lead", "status": "sampling"}])
    assert team_live(known, "web-app")["live"] == "sampling"
    assert known.asked == 0, "a team already found is only sampled, never rediscovered"


def test_team_live_works_with_a_poll_that_cannot_rediscover():
    class Old:
        available = True

        def snapshot(self):
            return {"panes": [], "sampler_running": True}

    assert team_live(Old(), "web-app")["live"] == "sampling"


def test_rediscover_is_rate_limited_and_does_nothing_without_a_loop(tmp_path):
    poll = PaneSampler(tmp_path, tmux="/nonexistent/tmux")
    just_now = poll._discovered_at = time.monotonic()
    poll.rediscover()
    assert poll._discovered_at == just_now and not poll._rediscover, "a look just made is not asked for again"
    poll._discovered_at = time.monotonic() - sampler_module.REDISCOVER_MIN - 1
    poll.rediscover()
    assert poll._rediscover


def test_a_team_started_after_discovery_is_up_within_seconds(tmp_path, monkeypatch):
    monkeypatch.setattr(sampler_module, "FOCUS_INTERVAL", 0.05)
    monkeypatch.setattr(sampler_module, "REDISCOVER_MIN", 0.0)
    monkeypatch.setattr(sampler_module, "THUMB_INTERVAL", 30.0)  # a thumbnail sweep far away: a new pane must not wait for it
    _bot(tmp_path, "flat", "old-team", "lead")
    tmux = _fake_tmux(tmp_path, 'printf "ready\\n"')

    async def run():
        poll = PaneSampler(tmp_path, tmux=str(tmux))
        poll.start()
        try:
            for _ in range(100):
                if team_live(poll, "old-team")["live"] == "up":
                    break
                await asyncio.sleep(0.05)
            assert team_live(poll, "old-team")["live"] == "up"
            _bot(tmp_path, "flat", "new-team", "lead")  # the team start just created its bots
            assert team_live(poll, "new-team")["live"] == "sampling"
            for _ in range(100):
                if team_live(poll, "new-team")["live"] == "up":
                    return "up"
                await asyncio.sleep(0.05)
            return team_live(poll, "new-team")["live"]
        finally:
            await poll.stop()

    assert asyncio.run(run()) == "up"


def test_one_look_reads_the_named_panes_once_and_says_which_are_down(tmp_path, monkeypatch):
    tmux = _fake_tmux(tmp_path, 'echo x >> "$0.looks"; [ "$2" = com.test.lead ] && echo "a screen" || exit 1')
    panes = [{"fleet": "web-app", "bot": bot, "socket": f"com.test.{bot}"} for bot in ("lead", "ivo")]
    monkeypatch.setattr(sampler_module.shutil, "which", lambda name: str(tmux))
    seen = {row["bot"]: row for row in look_once(tmp_path, panes)}
    assert {bot: row["status"] for bot, row in seen.items()} == {"lead": "up", "ivo": "down"}
    assert len((tmp_path / "fake-tmux.looks").read_text().split()) == 2
    monkeypatch.setattr(PaneSampler, "available", False)
    assert look_once(tmp_path, panes) == []
