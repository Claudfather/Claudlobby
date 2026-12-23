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
import shlex
import sys
import time
from types import SimpleNamespace
from uuid import uuid4

from claudlobby import bot_operations, key_checks, stop_request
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
            (self.paths.bot_runtime(name) / "bot.conf").write_text(f"TMUX_SOCKET=t-{name}\n")
        self.sessions = {name: "ready" for name in self.needs}
        self.restarts: list[str] = []
        self.slow_restart = folder / "slow-restart"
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
        """The files start-bot.sh leaves for a session that began then, with the level files there are now."""
        if not seconds_ago:
            time.sleep(0.02)  # a real start takes longer; here a file's time could be the same tick as the change's
        folder, at = self.paths.bot_runtime(name), time.time() - seconds_ago
        levels = [path for path in (self.home / ".env", self.root / ".env", self.level, folder / ".env") if path.is_file()]
        told = "".join(f". {shlex.quote(str(path))}\n" for path in (*levels, folder / "bot.conf"))
        for path, text, when in ((folder / ".tmux-env", told, at),
                                 (folder / "data/.spawn", "", at + 0.01 if seconds_ago else None)):
            path.write_text(text)
            if when is not None:
                os.utime(path, (when, when))

    def stop(self, name: str) -> None:
        """`bot stop`, which waits for the bot's step to end."""
        stop_request.ask(self.root, f"t-{name}", request_id=str(uuid4()), fleet=FLEET, bot=name, mode="after_step",
                         by="operator")

    def take_back(self, name: str) -> None:
        assert stop_request.cancel(self.root, f"t-{name}", by="operator")[0] == "cancelled"

    def has_stopped(self, name: str) -> None:
        self.sessions[name] = "absent"
        stop_request.withdraw(self.root, f"t-{name}")

    def _restart(self, *, root, fleet, bot, running, restart):
        assert (root, fleet, running, restart) == (self.root, FLEET, True, True)
        bot_operations._give_way(root, f"t-{bot}", bot)
        self.restarts.append(bot)
        if self.slow_restart.exists():
            time.sleep(1)  # as a real one takes: something can happen meanwhile
        if bot in self.refuses:
            raise self.refuses[bot]
        self.started(bot)


@contextmanager
def scripted(answers, seen: list[str]):
    """A terminal that types ``answers`` and keeps what it was shown. The value typed hidden is one of them.
    An answer to call is what happens while the question stands open, and gives back what is typed."""
    from claudlobby.commands.connector_keys import Terminal

    class Script(Terminal):
        def __init__(self):
            self.answers = list(answers)

        def say(self, *lines):
            seen.extend(lines)

        def show(self):
            """Everything typed here is shown."""

        def ask(self, prompt):
            seen.append(prompt)
            answer = self.answers.pop(0)
            answer = answer() if callable(answer) else answer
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
    Path(folder, "crew.pid").write_text(str(os.getpid()))
    status = claudlobby(["--root", str(crew.root), "--fleet", FLEET, *command])
    Path(folder, "crew.json").write_text(json.dumps({"restarts": crew.restarts, "told": crew.told}))
    return status


if __name__ == "__main__":
    sys.exit(main())
