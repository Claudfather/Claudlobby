"""A fleet whose keys `connector keys` can change (#3401): real level files, the real level resolver
and a real Plane under one temporary folder, with the fake provider of ``fake_provider`` in place of
the real ones. Replaced: the applied configuration's scope and its admission, the native sessions with what
each one's Claude has, the restart, and the carriers of messages. And no test opens a browser. Every key is made up.

Run as a program, it runs one command line in this process, so a test can hold its terminal.
"""

from __future__ import annotations

from contextlib import contextmanager, nullcontext
from copy import copy
from functools import partial
from importlib import import_module
from inspect import signature
from itertools import count
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from types import SimpleNamespace
from uuid import uuid4

from claudlobby import bot_operations, key_checks, stop_request
from claudlobby.config import FleetConfig
from claudlobby.dotenv import key_line, read
from claudlobby.paths import Paths
from tests.fixtures.fake_provider import bot, decl, endpoints, table
from tests.package_fixtures import source_package

FLEET = "crew"
KEY = "LINEAR_API_KEY"
OLD_KEY = "lin-made-up-old-key-0001"
NEW_KEY = "lin-made-up-new-key-7q9z"
BEFORE = f"# keys\nOTHER=kept  # a comment\n{key_line(KEY, OLD_KEY)}\nLAST=1\n"


def like(target: str, fake):
    """``fake`` for the function at ``target``, which refuses each call that the real one does not take."""
    module, _, name = target.rpartition(".")
    takes = signature(getattr(import_module(module), name))

    def stands_in(*given, **named):
        takes.bind(*given, **named)
        return fake(*given, **named)

    stands_in.__signature__ = takes  # for another one that is made like this
    return stands_in


def tells_length(text: str, value: str) -> bool:
    """Whether ``text`` has the length of ``value``, other than by chance in a path or an address."""
    return str(len(value)) in re.sub(r"/\S+|\d+(?:\.\d+){3}(?::\d+)?", "", text)


class Crew:
    """``lead``, ``writer`` and ``tester``; the last two use a Linear key. All three run, with what their files say:
    a session gets its fleet's whole file, so ``lead`` has that key too."""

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
        self.contexts = [SimpleNamespace(paths=self.paths, fleet=self.fleet)]
        self.sessions: dict[tuple[str, str], str] = {}     # as `bot list` has them
        self.process: dict[tuple[str, str], int] = {}      # the one in each session's pane
        self.variables: dict[int, dict[str, str]] = {}     # what each of those has; none for one that cannot be read
        self._next, self.shell = count(100), None          # a shell to read the files, or None for what they plainly say
        self.restarts: list[str] = []
        self.slow_restart = folder / "slow-restart"
        self.refuses: dict[str, Exception] = {}
        self.unrecorded: set[str] = set()                  # the bots whose restart the plane does not take
        self.told: list[tuple[str, str]] = []
        self.gh = None                                     # this computer's gh, which signs in to GitHub

        provider, real_plan = SimpleNamespace(base=base), key_checks.plan_fleet

        def stand_in(target: str, fake) -> None:
            patch(target, like(target, fake))

        def plan(paths, fleet, **more):
            return real_plan(paths, fleet, endpoints=endpoints(provider), table=table(provider), gh=self.gh, **more)

        stand_in("claudlobby.credentials.declared_by_bot", lambda name, *_a, **_k: copy(self.needs[name]))
        for module in ("connector_changes", "key_listing", "credential_check"):
            stand_in(f"claudlobby.{module}.resolve_operation_scope", lambda **_k: (self.contexts[0], None))
        for module in ("connector_changes", "key_listing", "key_removal", "key_checks"):
            stand_in(f"claudlobby.{module}.plan_fleet", plan)
        stand_in("claudlobby.credential_check.mutation_admission", lambda *_a, **_k: nullcontext(SimpleNamespace(
            snapshot={"fleets": {}}, release_id="r-made-up")))
        for done in ("bound_runtime_release", "native_environment", "_source_changed"):
            stand_in(f"claudlobby.credential_check.{done}", lambda *_a, **_k: None)
        stand_in("claudlobby.credential_check.runtime_release_id", lambda _release: "r-made-up")
        stand_in("claudlobby.credential_check.runtime_provenance", lambda _release: {})
        stand_in("claudlobby.connector_changes._sessions", lambda *_a: (tuple(self.contexts), {
            who: (session, partial(self.process.get, who)) for who, session in self.sessions.items()}))
        stand_in("claudlobby.connector_changes.managed_settings_path", lambda: self.home / "managed-settings.json")
        stand_in("claudlobby.session_environment.read", lambda process: self.variables.get(process))
        stand_in("claudlobby.bot_operations.set_bot_running", self._restart)
        stand_in("claudlobby.key_problems._deliver", lambda _c, name, text: self.told.append((name, text)) or name)
        stand_in("claudlobby.key_problems._notify", lambda _c, _f, event, text: self.told.append((event, text)) or event)
        stand_in("claudlobby.commands.operator_context.require_operator_context", lambda *_a, **_k: None)
        stand_in("claudlobby.github_computer.session", lambda: key_checks._Session(endpoints(provider), None))
        stand_in("claudlobby.context.get_resources", lambda: self.paths.package)
        for one in ("MAC_OPENS", "LINUX_OPENS"):  # no browser opens on the screen of whoever runs the tests
            patch(f"claudlobby.commands.connector_keys_window.{one}", "/nowhere/open")
        if not self.level.exists():
            self.level.write_text(BEFORE)
        for name in self.needs:
            self.started(name, **read(folder / "began-with"))

    def started(self, name: str, team: str = FLEET, **has: str) -> None:
        """The bot's session began, with what its files gave it. ``has`` is what it has besides, or instead."""
        context = next(one for one in self.contexts if one.fleet.name == team)
        folder, bot = context.paths.bot_runtime(name), context.fleet.bots[name]
        files = [path for path in (self.home / ".env", self.root / ".env", context.paths.fleet_config_dir / ".env",
                                   folder / ".env", folder / "bot.conf") if path.is_file()]
        gave = {one: text for path in files for one, text in read(path).items()}
        if self.shell:  # which gets that from start-bot.sh, and then reads the files itself
            script = "".join(f". '{path}'\n" for path in files)
            out = subprocess.run([self.shell, "-c", f"set -a\n{script}env -0"], capture_output=True, text=True, check=True,
                                 stdin=subprocess.DEVNULL,
                                 env={**gave, "PATH": os.environ["PATH"], "HOME": str(self.home)}).stdout
            gave = dict(one.split("=", 1) for one in out.split("\0") if one)
        if bot.telegram.token_env and gave.get(bot.telegram.token_env):
            gave["TELEGRAM_BOT_TOKEN"] = gave[bot.telegram.token_env]
        self.sessions[team, name], self.process[team, name] = "ready", next(self._next)
        self.variables[self.process[team, name]] = {**gave, **has}

    def down(self, name: str, team: str = FLEET) -> None:
        self.sessions[team, name] = "absent"
        self.process.pop((team, name), None)

    def unseen(self, name: str, team: str = FLEET) -> None:
        """Its session runs, and what it has cannot be read, as before its shell has become Claude."""
        self.variables.pop(self.process[team, name])

    def another_team(self, name: str, **settings) -> None:
        """A second team of this installation, with one bot that uses no key by the name that is changed."""
        paths = Paths(root=self.root, fleet_dir=self.root / "local/others", package=self.paths.package)
        fleet = FleetConfig(name="others", manager=name, service_prefix="o", bots={name: bot(name, **settings)})
        paths.bot_runtime(name).mkdir(parents=True)
        self.contexts.append(SimpleNamespace(paths=paths, fleet=fleet))

    def stop(self, name: str) -> None:
        """`bot stop`, which waits for the bot's step to end."""
        stop_request.ask(self.root, f"t-{name}", request_id=str(uuid4()), fleet=FLEET, bot=name, mode="after_step",
                         by="operator")

    def take_back(self, name: str) -> None:
        assert stop_request.cancel(self.root, f"t-{name}", by="operator")[0] == "cancelled"

    def has_stopped(self, name: str) -> None:
        self.down(name)
        stop_request.withdraw(self.root, f"t-{name}")

    def _restart(self, *, root, fleet, bot, running, restart):
        assert (root, fleet, running, restart) == (self.root, FLEET, True, True)
        bot_operations._give_way(root, f"t-{bot}", bot)
        self.restarts.append(bot)
        if self.slow_restart.exists() and len(self.restarts) == 1:
            time.sleep(1)  # as a real one takes: something can happen meanwhile
        if bot in self.refuses:
            raise self.refuses[bot]
        self.started(bot)
        return SimpleNamespace(recording="degraded" if bot in self.unrecorded else "committed")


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

        def silence(self):
            seen.append("(what is typed from here on is not shown)")

        def hidden(self, prompt):
            seen.append(prompt)
            answer = self.answers.pop(0)
            answer = answer() if callable(answer) else answer
            if isinstance(answer, BaseException):
                raise answer
            return answer

        def ask(self, prompt, *, ends=False):
            try:
                return self.hidden(prompt)
            except KeyboardInterrupt:  # as the real one
                if ends:
                    raise
                return ""

    terminal = Script()
    yield terminal
    assert not terminal.answers, f"never asked for: {len(terminal.answers)} answer(s)"


def _set(target: str, value) -> None:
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
