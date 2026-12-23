"""A fleet whose keys `connector keys` can change (#3401): real level files, the real level resolver
and a real Plane under one temporary folder, with the fake provider of ``fake_provider`` in place of
the real ones. Replaced: the applied configuration's scope, what is seen of the native sessions, the
restart, and the carriers of messages. Every key is made up.

Run as a program, it runs one command line in this process, so a test can hold its terminal.
"""

from __future__ import annotations

from contextlib import contextmanager
from functools import partial
import json
import os
from pathlib import Path
import sys
import time
from types import SimpleNamespace

from claudlobby import key_checks
from claudlobby.config import FleetConfig
from claudlobby.paths import Paths
from tests.fixtures.fake_provider import bot, decl, endpoints, table
from tests.package_fixtures import source_package

FLEET = "crew"
KEY = "LINEAR_API_KEY"
OLD_KEY = "lin-made-up-old-key-0001"
NEW_KEY = "lin-made-up-new-key-7q9z"


class Crew:
    """``lead``, ``writer`` and ``tester``; the last two use a Linear key."""

    def __init__(self, folder: Path, base: str, patch, env):
        self.root, self.home = folder / "root", folder / "home"
        self.home.mkdir(exist_ok=True)
        env("HOME", str(self.home))
        self.paths = Paths(root=self.root, fleet_dir=self.root / "local" / FLEET, package=source_package())
        self.level = self.paths.fleet_config_dir / ".env"
        self.needs = {"lead": [], "writer": [decl(KEY, "mcp/linear")], "tester": [decl(KEY, "mcp/linear")]}
        self.fleet = FleetConfig(name=FLEET, manager="lead", service_prefix="t", bots={b: bot(b) for b in self.needs})
        for name in self.needs:
            (self.paths.bot_runtime(name) / "data").mkdir(parents=True, exist_ok=True)
        self.sessions = {name: "ready" for name in self.needs}
        self.restarts: list[str] = []
        self.refuses: dict[str, Exception] = {}
        self.told: list[tuple[str, str]] = []

        provider = SimpleNamespace(base=base)
        patch("claudlobby.credentials.declared_by_bot", lambda name, *_a, **_k: list(self.needs[name]))
        patch("claudlobby.connector_changes.resolve_operation_scope",
              lambda **_k: (SimpleNamespace(paths=self.paths, fleet=self.fleet), None))
        patch("claudlobby.connector_changes.plan_fleet", partial(
            key_checks.plan_fleet, endpoints=endpoints(provider), table=table(provider), gh=None))
        patch("claudlobby.connector_changes._sessions", lambda *_a: dict(self.sessions))
        patch("claudlobby.bot_operations.set_bot_running", self._restart)
        patch("claudlobby.key_problems._deliver", lambda _c, name, text: self.told.append((name, text)) or name)
        patch("claudlobby.key_problems._notify", lambda _c, _f, event, text: self.told.append((event, text)) or event)
        patch("claudlobby.commands.operator_context.require_operator_context", lambda *_a, **_k: None)
        patch("claudlobby.context.get_resources", lambda: self.paths.package)

    def started(self, name: str, seconds_ago: float = 0) -> None:
        """The files start-bot.sh leaves for a session that began then."""
        folder, at = self.paths.bot_runtime(name), time.time() - seconds_ago
        for path, when in ((folder / ".tmux-env", at), (folder / "data/.spawn", at + 0.01 if seconds_ago else None)):
            path.write_text("")
            if when is not None:
                os.utime(path, (when, when))

    def _restart(self, *, root, fleet, bot, running, restart):
        assert (root, fleet, running, restart) == (self.root, FLEET, True, True)
        self.restarts.append(bot)
        if bot in self.refuses:
            raise self.refuses[bot]
        self.started(bot)


@contextmanager
def scripted(answers, seen: list[str]):
    """A terminal that types ``answers`` and keeps what it was shown. The value typed hidden is one of them."""
    from claudlobby.commands.connector_keys import Terminal

    class Script(Terminal):
        def __init__(self):
            self.answers = list(answers)

        def say(self, *lines):
            seen.extend(lines)

        def ask(self, prompt):
            seen.append(prompt)
            answer = self.answers.pop(0)
            if isinstance(answer, BaseException):
                raise answer
            return answer

        hidden = ask

    terminal = Script()
    yield terminal
    assert not terminal.answers, f"never asked for: {len(terminal.answers)} answer(s)"


def _set(target: str, value) -> None:
    from importlib import import_module

    module, _, name = target.rpartition(".")
    setattr(import_module(module), name, value)


def main() -> int:
    from claudlobby.__main__ import main as claudlobby

    folder, base, *command = sys.argv[1:]
    crew = Crew(Path(folder), base, _set, os.environ.__setitem__)
    status = claudlobby(["--root", str(crew.root), "--fleet", FLEET, *command])
    Path(folder, "crew.json").write_text(json.dumps({"restarts": crew.restarts, "told": crew.told}))
    return status


if __name__ == "__main__":
    sys.exit(main())
