"""Which bots a reviewed change of a team leaves running.

A bot reads its instructions, its keys and its settings only when it starts. So it keeps running through a change of a
team only if both hold: the change writes none of its files anew, and nothing that it reads only at its start changed
since it started, which is what ``host update apply`` asks before it says that there is nothing to do
(``nothing_to_do.behind``). Whatever can't be told counts against it: a bot that restarts for nothing loses a minute, one
that works on with old settings does so unseen.

Only a change of a team's settings asks this (``settings_edit``). Every other update restarts every running bot.
"""
from __future__ import annotations

from .config_install import bots_reached
from .directory import published_directory
from .nothing_to_do import behind


def that_restart(render, root) -> set[str]:
    """The bots ("team/bot") that can't stay up through the change that ``render`` publishes on the computer of ``root``.
    Whether one of them runs at all isn't said. ``render`` may still be in memory (``config_plan.ConfigPlanBuilder``)."""
    everybody = set(render.effects["bot_paths"])
    try:
        directory = published_directory(root)
        looked_at = {f"{context.fleet.name}/{bot}" for context in directory.contexts for bot in context.fleet.bots}
        return bots_reached(render) | {bot for bot, _why in behind(directory)} | (everybody - looked_at)
    except Exception:  # noqa: BLE001 - whatever hides the answer, a restart is right
        return everybody
