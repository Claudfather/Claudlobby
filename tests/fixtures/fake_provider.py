"""A local fake provider for the key check (#3400): one server on 127.0.0.1
that plays GitHub, Telegram, a GraphQL provider and an HTTP provider, with
the captured status pages in ``tests/fixtures/provider-status``, and an
``Estate`` that names each bot's declarations and ``.env`` levels directly.
``tests/test_key_checks.py`` and ``tests/test_doctor.py`` use it. No real
key, provider or network is touched.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import re
import threading
from types import SimpleNamespace

import pytest

from claudlobby import env_tiers, key_checks as kc
from claudlobby.config import BotConfig, FleetConfig, TelegramConfig
from tests.fixtures.provider_status import PAGES

#: The repo's own library, whose services say how their keys are tested.
LIBRARY = Path(__file__).resolve().parents[2] / "library"


# ----------------------------------------------------------------------
# The fake provider
# ----------------------------------------------------------------------


@dataclass
class Seen:
    method: str
    path: str
    headers: dict
    body: bytes


@dataclass
class Fake:
    base: str = ""
    routes: list = field(default_factory=list)
    seen: list = field(default_factory=list)

    def on(self, method: str, pattern: str, status: int = 200, body=None, headers=None, fn=None):
        """Answer requests whose path (query included) fully matches ``pattern``;
        the newest route wins."""
        self.routes.insert(0, (method, re.compile(pattern),
                               fn or (lambda req: (status, headers or {}, body))))

    def page(self, path: str, name: str):
        self.on("GET", re.escape(path), body=json.loads((PAGES / f"{name}.json").read_text()))

    def answer(self, req: Seen):
        self.seen.append(req)
        for method, rx, fn in self.routes:
            if method == req.method and rx.fullmatch(req.path):
                return fn(req)
        return 418, {}, {"unrouted": req.path}

    def count(self, pattern: str) -> int:
        return sum(1 for s in self.seen if re.fullmatch(pattern, s.path))


@pytest.fixture
def fake():
    state = Fake()

    class Handler(BaseHTTPRequestHandler):
        def _serve(self):
            length = int(self.headers.get("Content-Length") or 0)
            req = Seen(self.command, self.path, {k.lower(): v for k, v in self.headers.items()},
                       self.rfile.read(length) if length else b"")
            status, headers, body = state.answer(req)
            data = body if isinstance(body, bytes) else (
                body.encode() if isinstance(body, str) else json.dumps(body).encode())
            self.send_response(status)
            for k, v in headers.items():
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        do_GET = do_POST = _serve

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)  # how soon it sees that it is to stop
    thread.start()
    state.base = f"http://127.0.0.1:{server.server_address[1]}"
    # GitHub's status page reads operational unless a case says otherwise.
    state.page("/ghstatus", "github-operational")
    yield state
    server.shutdown()
    server.server_close()


def endpoints(fake: Fake) -> kc.Endpoints:
    return kc.Endpoints(github=f"{fake.base}/gh", github_status=f"{fake.base}/ghstatus",
                        telegram=f"{fake.base}/tg")


def table(fake: Fake) -> dict:
    """The shipped GitHub rows, and two rows of the kinds every other service
    uses, pointed at the fake."""
    rows = kc.load_table(LIBRARY)
    rows["railway"] = {"RAILWAY_TOKEN": kc.Row("railway", "RAILWAY_TOKEN", False, {
        "kind": "graphql", "request": f"POST {fake.base}/railway/graphql",
        "send": {"Authorization": "Bearer ${RAILWAY_TOKEN}"}, "query": "query{me{email}}",
        "status_page": {"url": f"{fake.base}/railwaystatus", "component": "API"}})}
    rows["example"] = {"TOKEN": kc.Row("example", "TOKEN", False, {
        "kind": "http", "request": f"GET {fake.base}/example/projects/${{PROJECT}}",
        "send": {"Authorization": "Bearer ${TOKEN}"}, "rejected": [401], "lacks_permission": [403],
        "wrong_value": {404: "PROJECT"}})}
    rows["linear"] = {"API_KEY": kc.Row("linear", "API_KEY", True, {
        "kind": "http", "request": f"GET {fake.base}/linear/viewer",
        "send": {"Authorization": "${API_KEY}"}})}
    rows["regional"] = {"REGIONAL_KEY": kc.Row("regional", "REGIONAL_KEY", False, {
        "kind": "http", "request": f"GET {fake.base}/linear/viewer",
        "send": {"Authorization": "${REGIONAL_KEY}", "Region": "${REGIONAL_PLACE:-eu}"}})}
    rows["paired"] = {name: kc.Row("paired", name, False, {
        "kind": "http", "request": f"GET {fake.base}/linear/viewer", "send": {"Authorization": f"${{{name}}}"}}, either=other)
        for name, other in (("PAIRED_KEY", "PAIRED_FILE"), ("PAIRED_FILE", "PAIRED_KEY"))}
    for name, row in rows["posthog"].items():  # as it is shipped, but for the address
        rows["posthog"][name] = replace(row, check={**row.check, "request": {
            region: request.replace("https://", f"{fake.base}/") for region, request in row.check["request"].items()}})
    row = rows["gitguardian"]["GITGUARDIAN_API_KEY"]
    rows["gitguardian"]["GITGUARDIAN_API_KEY"] = replace(row, check={
        **row.check, "request": row.check["request"].replace(":-https://", f":-{fake.base}/")})
    return rows


# ----------------------------------------------------------------------
# A fleet, its declarations and its levels
# ----------------------------------------------------------------------


def decl(name, origin, *, secret=True, instance=None):
    return SimpleNamespace(name=name, canonical_name=name, origin=origin, secret=secret,
                           instance=instance, default_tier="fleet", description="", source=None)


def bot(bot_id, *, telegram=False, handle=None, token_env=None, chat=None, env=None,
        secret_files=None, projects=(), github_app=None):
    return BotConfig(bot_id=bot_id, name=bot_id, expertise=["x"],
                     channels=["telegram"] if telegram else [],
                     telegram=TelegramConfig(handle=handle, token_env=token_env, chat_id=chat),
                     env=dict(env or {}), secret_files=dict(secret_files or {}), github_app=github_app,
                     **({"projects": list(projects)} if projects else {}))


class Estate:
    def __init__(self, fake: Fake, tmp_path: Path, monkeypatch):
        self.fake = fake
        self.home = tmp_path / "home"
        self.home.mkdir()
        monkeypatch.setenv("HOME", str(self.home))
        self.bots: dict[str, BotConfig] = {}
        self.needs: dict[str, list] = {}
        self.levels: dict[str, dict[str, tuple[str, str]]] = {}
        #: Levels read from a real .env file, as ``sourced`` writes it.
        self.files: dict[str, dict] = {}
        self.chat = None
        self.pulse = None
        self.table = None
        monkeypatch.setattr("claudlobby.credentials.declared_by_bot",
                            lambda name, b, paths, **_: list(self.needs.get(name, [])))

    def add(self, bot_id, *needs, levels=None, **kwargs):
        self.bots[bot_id] = bot(bot_id, **kwargs)
        self.needs[bot_id] = list(needs)
        self.levels[bot_id] = dict(levels or {})
        return self

    def channel(self, handle, token):
        directory = self.home / ".claude/channels" / f"telegram-{handle}"
        directory.mkdir(parents=True, exist_ok=True)
        (directory / ".env").write_text(f"TELEGRAM_BOT_TOKEN={token}\n")

    def sourced(self, bot_id: str, text: str) -> Path:
        """Give ``bot_id`` one .env level holding ``text``, read as
        ``env_tiers`` reads it: each value with the file it came from."""
        env = self.home / f"{bot_id}.env"
        env.write_text(text)
        self.sourced_file(bot_id, env)
        return env

    def sourced_file(self, bot_id: str, env: Path) -> None:
        self.files[bot_id] = env_tiers.cascade([env_tiers.EnvTier("fleet", env, "present")])

    def resolve(self, paths, *, bot_name, fleet_name):
        if bot_name in self.files:
            return self.files[bot_name]
        return {name: SimpleNamespace(name=name, value=value, tier=tier)
                for name, (value, tier) in self.levels[bot_name].items()}

    def check(self, gh=None, **kwargs) -> kc.FleetCheck:
        manager = "manager" if "manager" in self.bots else sorted(self.bots)[0]
        fleet = FleetConfig(name="f", manager=manager, service_prefix="t", bots=self.bots,
                            telegram_group_chat_id=self.chat, fleet_pulse=self.pulse)
        return kc.check_fleet(SimpleNamespace(fleet_config_dir=self.home), fleet, endpoints=endpoints(self.fake),
                              table=self.table or table(self.fake), resolve=self.resolve, gh=gh,
                              **kwargs)
