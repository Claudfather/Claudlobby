"""The one module that contacts a provider to test a key (#3400).

Everything that decides whether a key works is here: the table of checks in
``key_checks.yaml`` and its three kinds of request (``http``, ``graphql`` and
``github``), each bot's Telegram token, the provider status pages, and the
choice of the bot that sends the fleet's alerts. ``key_problems`` records what this module
answers and decides who hears about it; ``credential_check`` runs both.
``plan_fleet`` plans every request without sending one, which is how
``host doctor --live`` names the addresses before it asks.

**Six results, one meaning each.**

- ``works``: the provider accepted the key for the operation the bot needs.
- ``rejected``: the provider said the key is not valid.
- ``lacks_permission``: the key is valid but cannot do what is needed.
- ``missing``: no level supplies a value, or the value is empty.
- ``no_answer``: a timeout, a 429, a 5xx, a 403 that is not the provider's own
  answer, or an open incident at the provider.
- ``unknown``: any other answer, or a key with no check.

A result can also name *another* value at fault, such as a project number the
provider does not know: "The key works. PROJECT was not found." That opens a
problem as a refusal does (``KeyResult.failing``).

**The same levels as a bot.** Each bot's values come from ``env_tiers``, the
cascade its session starts with, so a key is named with the level that
supplies it. Bots share one request, and one answer, only when every value the
check reads is the same.

**Keys travel in headers, from Python.** No key is ever put on a command line
or in an error text, and a provider message kept as detail has every key the
run holds replaced by ``[key]``. Telegram's API is the exception the provider
forces, with the token in the URL path, and that URL never leaves this
process: a failed request is described by its exception type alone. Redirects
are refused, since following one would send the key's header to another host.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass, field, replace
from functools import lru_cache
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import threading
import time
from typing import Any, Callable
import urllib.parse

import yaml

from . import dotenv, env_tiers
from .credentials import declared_and_resolved, unset
from .config import (CHANNEL_TOKEN_FILE, TELEGRAM_PLUGIN_TOKEN_VAR, McpEntry, _own_chat,
                     alert_sender_candidates, telegram_channel_rel, telegram_handle)

#: A refusal or an absence: the answers that open a problem.
FAILING = frozenset({"rejected", "lacks_permission", "missing"})
#: The answers that settle anything: they open, or end, a problem.
DEFINITE = FAILING | {"works"}

#: The computer's own ``gh`` sign-in, checked like a key wherever it is used.
SIGN_IN = "github-sign-in"
SIGN_IN_LABEL = "This computer's GitHub sign-in"
#: The fleet's Telegram alert chat and its sender, checked like a key.
ALERT_CHAT = "alert-chat"
ALERT_CHAT_LABEL = "The fleet's Telegram alert chat"

TABLE = Path(__file__).with_name("key_checks.yaml")
#: One request's ordinary network timeout. A request that outlasts it is
#: ``no_answer``; there is no limit on the run as a whole.
TIMEOUT_S = 10
#: The client name every request carries. Railway's edge refuses Python's
#: default one before its API reads the key.
CLIENT_NAME = "key-check"
#: Requests in flight at once.
_WORKERS = 4
_BODY_LIMIT = 1_000_000
_DEGRADED = frozenset({"degraded_performance", "partial_outage", "major_outage",
                       "under_maintenance"})
_SEARCH_PATH = "/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin:/usr/local/bin"
#: ``check_fleet``'s default for ``gh``: look for it on the search path.
_FIND = object()
#: What in a shell makes ``gh`` answer for another login than the computer's
#: sign-in, which is what the check tests: none of these reaches it, and a token
#: that is only in the caller's shell is never sent (#1377).
_GH_SHELL_VARS = frozenset({"GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN",
                            "GITHUB_ENTERPRISE_TOKEN", "GH_CONFIG_DIR"})


@dataclass(frozen=True)
class Endpoints:
    """The fixed providers the code names. Tests point these at a local fake;
    nothing at run time can change them."""

    github: str = "https://api.github.com"
    github_status: str = "https://www.githubstatus.com/api/v2/summary.json"
    telegram: str = "https://api.telegram.org"


@dataclass(frozen=True)
class Answer:
    """What one request learned."""

    result: str
    detail: str
    at_fault: str | None = None


def key_label(key: str) -> str:
    """A key's name as a reader sees it: the variable, or what the key is."""
    return {SIGN_IN: SIGN_IN_LABEL, ALERT_CHAT: ALERT_CHAT_LABEL}.get(key, key)


@dataclass(frozen=True)
class KeyResult:
    """One key as one bot uses it: one ``env.key_state`` row."""

    bot: str
    key: str
    service: str
    #: host, root, fleet or bot (the ``.env`` level that supplies the value),
    #: channel (a Telegram channel's own ``.env``), computer (the ``gh``
    #: sign-in, the alert chat), or "" when no level sets it.
    level: str
    result: str
    detail: str
    at_fault: str | None = None
    #: False for a key with no check: it reads "Not checked".
    checked: bool = True
    #: The key whose check also tests this one (the GitHub App's ID and
    #: installation, under its private key). Such a key opens no problem of
    #: its own.
    part_of: str | None = None

    @property
    def label(self) -> str:
        return key_label(self.key)

    @property
    def where(self) -> str:
        """The level, in words: "fleet", "bot worker-1", "not set"."""
        if self.level == "bot":
            return f"bot {self.bot}"
        return self.level or "not set"

    @property
    def problem(self) -> str:
        """The identity of the problem this row belongs to: one key at one
        level, since a bot-level value is that bot's alone."""
        return f"{self.key}@{self.level}:{self.bot}" if self.level == "bot" else f"{self.key}@{self.level}"

    @property
    def failing(self) -> bool:
        return self.result in FAILING or self.at_fault is not None


@dataclass(frozen=True)
class AlertRoute:
    """Where the fleet's alerts go and who sends them, and whether the sender
    can reach the chat (``getChat``)."""

    chat: str
    sender: str | None
    #: What the alert sender is handed (``recording_alerts`` trusted tiers):
    #: the chosen pair with its token, else the manager's own tier values, as
    #: every fleet notification hands them.
    tiers: dict = field(repr=False, default_factory=dict)
    answer: Answer | None = None
    #: "escalation", "tiers" or "chosen": where the pair came from.
    source: str = "chosen"
    #: The declared chat names no sender, so nothing can deliver to it.
    refused: bool = False


@dataclass(frozen=True)
class FleetCheck:
    results: tuple[KeyResult, ...]
    route: AlertRoute | None
    requests: int
    seconds: float


@dataclass(frozen=True)
class Row:
    service: str
    short: str
    per_instance: bool
    check: dict


def load_table() -> dict[str, dict[str, Row]]:
    """The table, by service and by each key's own short name."""
    raw = yaml.safe_load(TABLE.read_text()) or {}
    table: dict[str, dict[str, Row]] = {}
    for service, keys in raw.items():
        for short, spec in (keys or {}).items():
            check = dict(spec.get("check") or {})
            if check.get("kind") not in {"http", "graphql", "github"}:
                raise ValueError(f"{TABLE}: {service}.{short} has no known check kind")
            table.setdefault(service, {})[short] = Row(service, short, bool(spec.get("per_instance")),
                                                       check)
    return table


# ----------------------------------------------------------------------
# Requests
# ----------------------------------------------------------------------


@lru_cache(maxsize=None)
def _opener():
    """Built at the first request, so importing this module (the brief reads
    ``key_problems``) loads no network stack."""
    import urllib.request

    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args, **kwargs):  # noqa: D102 - refuse every redirect
            return None

    return urllib.request.build_opener(_NoRedirect)


@dataclass(frozen=True)
class _Reply:
    status: int | None
    headers: dict
    body: bytes
    failure: str = ""

    def json(self) -> Any:
        try:
            return json.loads(self.body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return None


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


class _Session:
    """One run: its request count, its status pages read once each, and every
    key it holds, so none can reach a detail."""

    def __init__(self, endpoints: Endpoints, gh: str | None):
        self.endpoints = endpoints
        self.gh = gh
        self.requests = 0
        self._lock = threading.Lock()
        self._secrets: set[str] = set()
        #: Each status page's document, read once a run whatever component
        #: asks; each page's own lock keeps two checks from reading it at once.
        self._pages: dict[str, dict | None] = {}
        self._page_locks: dict[str, threading.Lock] = {}

    @property
    def github_page(self) -> dict:
        return {"url": self.endpoints.github_status, "component": "API Requests"}

    def hold(self, *values: str | None) -> None:
        with self._lock:
            self._secrets.update(v for v in values if v and len(v) >= 4)

    def scrub(self, text: str, limit: int = 120) -> str:
        text = " ".join(str(text).split())
        with self._lock:
            secrets = sorted(self._secrets, key=len, reverse=True)
        for secret in secrets:
            text = text.replace(secret, "[key]")
        return text[:limit]

    def fetch(self, method: str, url: str, headers: dict | None = None,
              body: bytes | None = None) -> _Reply:
        import http.client
        import urllib.error
        import urllib.request

        with self._lock:
            self.requests += 1
        request = urllib.request.Request(url, data=body, method=method,
                                         headers={"User-Agent": CLIENT_NAME, **(headers or {})})
        try:
            with _opener().open(request, timeout=TIMEOUT_S) as reply:
                return _Reply(reply.status, {k.lower(): v for k, v in reply.headers.items()},
                              reply.read(_BODY_LIMIT))
        except urllib.error.HTTPError as exc:
            try:
                data = exc.read(_BODY_LIMIT)
            except (OSError, http.client.HTTPException):
                data = b""
            headers = {k.lower(): v for k, v in (exc.headers or {}).items()}
            return _Reply(exc.code, headers, data)
        except (urllib.error.URLError, OSError, ValueError, http.client.HTTPException) as exc:
            # The type alone: a message can carry the URL, and Telegram's holds the token.
            return _Reply(None, {}, b"", type(exc).__name__)

    def incident(self, page: dict | None) -> str | None:
        """The title of an open incident on the component ``page`` names, or
        None: when there is none, and whenever the page cannot be read. A page
        is evidence for ``no_answer`` only, never for ``works``, so a page
        that cannot be read never hides a refusal."""
        if not page:
            return None
        url = str(page["url"])
        with self._lock:
            lock = self._page_locks.setdefault(url, threading.Lock())
        with lock:
            if url not in self._pages:
                reply = self.fetch("GET", url)
                doc = reply.json() if reply.status == 200 else None
                self._pages[url] = doc if isinstance(doc, dict) else None
            doc = self._pages[url]
        return _open_incident(doc, str(page["component"])) if doc is not None else None

    def refusal(self, result: str, detail: str, page: dict | None) -> Answer:
        incident = self.incident(page)
        if incident:
            return Answer("no_answer", f"{detail}, during an open incident at the provider: "
                                       f"{self.scrub(incident)}")
        return Answer(result, detail)

    def verdict(self, reply: _Reply, *, page: dict | None, rejected=(401,),
                lacks_permission=(403,), wrong_value: dict | None = None) -> Answer | None:
        """The answer to a reply that did not succeed, or None for a 2xx."""
        status = reply.status
        if status is None:
            return Answer("no_answer", f"no answer ({reply.failure or 'no reply'})")
        if status == 429 or 500 <= status < 600:
            return Answer("no_answer", f"HTTP {status}")
        if 200 <= status < 300:
            return None
        if status in rejected:
            return self.refusal("rejected", f"HTTP {status}: the provider refused the key", page)
        if status in lacks_permission:
            if reply.headers.get("x-ratelimit-remaining") == "0" or "retry-after" in reply.headers:
                return Answer("no_answer", f"HTTP {status}, rate limited")
            if reply.json() is None and reply.body.strip() != b"null":
                # Not JSON (``json`` gives None for a JSON null too). The providers
                # refuse in JSON: plain text or a web page comes from the network in
                # front of one, which never read the key.
                return Answer("no_answer", f"HTTP {status}, not the provider's own answer")
            return self.refusal("lacks_permission",
                                f"HTTP {status}: the key is valid but may not do this", page)
        for code, name in (wrong_value or {}).items():
            if int(code) == status:
                return Answer("works", f"The key works. {name} was not found (HTTP {status}).",
                              at_fault=str(name))
        return Answer("unknown", f"HTTP {status}")


def _open_incident(doc: dict, component: str) -> str | None:
    """Read the two status page shapes the providers publish."""
    def named(item) -> bool:
        return isinstance(item, dict) and str(item.get("name") or "").startswith(component)

    if isinstance(doc.get("activeIncidents"), list):  # Railway's own page
        for incident in doc["activeIncidents"]:
            if not isinstance(incident, dict) or incident.get("resolvedAt") is not None:
                continue
            if any(named(c) and c.get("impact") != "OPERATIONAL"
                   for c in incident.get("components") or []):
                return str(incident.get("title") or "an open incident")
        return None
    if isinstance(doc.get("components"), list):  # a standard Statuspage page (GitHub)
        if not any(named(c) and c.get("status") in _DEGRADED for c in doc["components"]):
            return None
        for incident in doc.get("incidents") or []:
            if isinstance(incident, dict) and any(named(c) for c in incident.get("components") or []):
                return str(incident.get("name") or f"{component} degraded")
        return f"{component} degraded"
    return None


# ----------------------------------------------------------------------
# The four kinds
# ----------------------------------------------------------------------


def _expand(text: str, values: dict[str, str]) -> str:
    for name, value in values.items():
        text = text.replace("${" + name + "}", value)
    return text


def _placeholders(row: Row) -> list[str]:
    text = " ".join([str(row.check.get("request") or ""),
                     *map(str, (row.check.get("send") or {}).values())])
    names = [*re.findall(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}", text), *row.check.get("reads", [])]
    return list(dict.fromkeys(n for n in names if n != row.short))


def _request_url(check: dict, values: dict[str, str]) -> tuple[str, str]:
    """A check row's method and its URL with ``values`` filled in."""
    method, _, url = str(check["request"]).partition(" ")
    return method.upper() or "GET", _expand(url.strip(), values)


def _row_hosts(check: dict, values: dict[str, str]) -> tuple[str, ...]:
    """The addresses a check row contacts, its status page included. A row that
    cannot be read names none here, and its own test then says what is wrong."""
    try:
        page = (check.get("status_page") or {}).get("url")
        return (_host(_request_url(check, values)[1]), *([_host(str(page))] if page else []))
    except (AttributeError, KeyError, TypeError, ValueError):
        return ()


def _http_check(session: _Session, row: Row, values: dict[str, str]) -> Answer:
    check = row.check
    method, url = _request_url(check, values)
    headers = {k: _expand(str(v), values) for k, v in (check.get("send") or {}).items()}
    body = None
    if check["kind"] == "graphql":
        headers.setdefault("Content-Type", "application/json")
        body = json.dumps({"query": check["query"]}).encode()
    reply = session.fetch(method, url, headers, body)
    host = _host(url) or "the provider"
    page = check.get("status_page")
    answer = session.verdict(reply, page=page, rejected=tuple(check.get("rejected", (401,))),
                             lacks_permission=tuple(check.get("lacks_permission", (403,))),
                             wrong_value=check.get("wrong_value"))
    if answer is not None:
        return replace(answer, detail=f"{host}: {answer.detail}")
    if check["kind"] == "graphql":
        doc = reply.json()
        if isinstance(doc, dict) and doc.get("errors"):
            # A refusal can arrive as HTTP 200, the error in the body.
            first = doc["errors"][0] if isinstance(doc["errors"], list) else doc["errors"]
            message = first.get("message") if isinstance(first, dict) else first
            return session.refusal("rejected", f"{host} answered: {session.scrub(message or 'an error')}",
                                   page)
        if not isinstance(doc, dict) or doc.get("data") is None:
            return Answer("no_answer", f"HTTP {reply.status} from {host} with no data")
    return Answer("works", f"HTTP {reply.status} from {host}")


def _github_headers(token: str) -> dict:
    return {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28"}


def _github_token(session: _Session, token: str) -> Answer:
    """A personal token, or the ``gh`` sign-in's: read what it can reach."""
    session.hold(token)
    reply = session.fetch("GET", f"{session.endpoints.github}/user/repos?per_page=1",
                          _github_headers(token))
    answer = session.verdict(reply, page=session.github_page)
    if answer is not None:
        return replace(answer, detail=f"GitHub: {answer.detail}")
    repos = reply.json()
    if not isinstance(repos, list):
        return Answer("unknown", "GitHub answered something other than a repository list")
    if not repos:
        return Answer("lacks_permission", "GitHub accepts the token, but it reaches no repository")
    return Answer("works", "GitHub accepts the token and it reaches repositories")


def _sign_jwt(app_id: str, key_path: Path) -> tuple[str | None, Answer | None]:
    """A JWT for the App, signed with ``openssl`` (the standard library has no
    RSA), or the answer when it cannot be. The key file's path is an argument;
    the key never is. An ``openssl`` that cannot run says nothing of the key."""
    now = int(time.time())
    header = _b64url(json.dumps({"alg": "RS256", "typ": "JWT"}, separators=(",", ":")).encode())
    claims = {"iat": now - 60, "exp": now + 540, "iss": int(app_id)}
    payload = _b64url(json.dumps(claims, separators=(",", ":")).encode())
    signing_input = f"{header}.{payload}".encode()
    openssl = shutil.which("openssl", path=_SEARCH_PATH)
    if openssl is None:
        return None, Answer("unknown", "openssl is not on this computer, so the App's key cannot be tested")
    try:
        proc = subprocess.run([openssl, "dgst", "-sha256", "-sign", str(key_path), "-binary"],
                              input=signing_input, capture_output=True, timeout=TIMEOUT_S, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        return None, Answer("unknown", f"openssl could not be run ({type(exc).__name__}), so the "
                                       "App's key cannot be tested")
    if proc.returncode or not proc.stdout:
        return None, Answer("rejected", "openssl cannot sign with the file GITHUB_APP_PRIVATE_KEY_PATH "
                                        "names: it is not an RSA private key")
    return f"{header}.{payload}.{_b64url(proc.stdout)}", None


def _github_app(session: _Session, app_id: str, installation: str, key_path: str) -> Answer:
    """Sign with the key under test, ask GitHub for a new installation token,
    and read the App's repositories with it: a wrong or revoked key can never
    read ``works``, whatever token was minted before."""
    for name, value in (("GITHUB_APP_ID", app_id), ("GITHUB_APP_INSTALLATION_ID", installation)):
        if not value.isdigit():
            return Answer("unknown", f"{name} is not a number, so the App's key cannot be tested",
                          at_fault=name)
    path = Path(key_path).expanduser()
    try:
        readable = path.is_file() and os.access(path, os.R_OK)
    except OSError:
        readable = False
    if not readable:
        return Answer("missing", "the file GITHUB_APP_PRIVATE_KEY_PATH names cannot be read")
    jwt, failed = _sign_jwt(app_id, path)
    if failed is not None:
        return failed
    session.hold(jwt)
    page = session.github_page
    reply = session.fetch("POST", f"{session.endpoints.github}/app/installations/{installation}"
                                  "/access_tokens", _github_headers(jwt))
    if reply.status == 404:
        return Answer("works", "The key works. GitHub has no installation "
                               "GITHUB_APP_INSTALLATION_ID names for this App.",
                      at_fault="GITHUB_APP_INSTALLATION_ID")
    answer = session.verdict(reply, page=page)
    if answer is not None:
        if answer.result == "rejected":
            return Answer("rejected", "GitHub refused a token signed with this key for "
                                      "GITHUB_APP_ID: the key is wrong or revoked, or the ID is another App's")
        return replace(answer, detail=f"GitHub, asking for an installation token: {answer.detail}")
    doc = reply.json()
    token = doc.get("token") if isinstance(doc, dict) else None
    if not isinstance(token, str) or not token:
        return Answer("unknown", "GitHub's answer to the token request holds no token")
    session.hold(token)
    reply = session.fetch("GET", f"{session.endpoints.github}/installation/repositories?per_page=1",
                          _github_headers(token))
    answer = session.verdict(reply, page=page)
    if answer is not None:
        return replace(answer, detail=f"GitHub, reading the installation's repositories: {answer.detail}")
    doc = reply.json()
    total = doc.get("total_count") if isinstance(doc, dict) else None
    if not isinstance(total, int):
        return Answer("unknown", "GitHub answered the repository list in a shape it does not use")
    if total == 0:
        return Answer("lacks_permission", "the key works, but the installation reaches no repository")
    return Answer("works", f"the key works and the installation reaches {total} "
                           f"{'repository' if total == 1 else 'repositories'}")


def _telegram_call(session: _Session, token: str, method: str, data: dict | None = None) -> _Reply:
    session.hold(token)
    body = urllib.parse.urlencode(data).encode() if data else None
    return session.fetch("POST" if body else "GET",
                         f"{session.endpoints.telegram}/bot{token}/{method}", None, body)


def _telegram_failure(session: _Session, reply: _Reply, what: str) -> Answer:
    doc = reply.json()
    if reply.status is None:
        return Answer("no_answer", f"{what}: no answer ({reply.failure or 'no reply'})")
    if not isinstance(doc, dict):
        return Answer("no_answer", f"{what}: HTTP {reply.status}, not Telegram's own answer")
    code = doc.get("error_code")
    code = code if isinstance(code, int) else reply.status
    if code == 429 or code >= 500:
        return Answer("no_answer", f"{what}: error_code {code}")
    description = session.scrub(doc.get("description") or "")
    # Telegram publishes no status page, so its refusal is a verdict.
    return Answer("rejected", f"{what}: error_code {code}" + (f" ({description})" if description else ""))


def _telegram_token(session: _Session, token: str, expected: str | None) -> Answer:
    reply = _telegram_call(session, token, "getMe")
    doc = reply.json()
    if not (isinstance(doc, dict) and doc.get("ok") is True):
        return _telegram_failure(session, reply, "getMe")
    username = str((doc.get("result") or {}).get("username") or "")
    # Compared with the declared @username, never the handle, which is a
    # state-dir slug that defaults to the bot id (#1097, #1107).
    if expected and username and username.lower() != expected.lower():
        return Answer("rejected", f"the token belongs to @{username}, not this bot's "
                                  f"@{expected}: it is another bot's token")
    return Answer("works", f"getMe answers @{username}" if username else "getMe answers")


def _telegram_chat(session: _Session, token: str, chat: str) -> Answer:
    reply = _telegram_call(session, token, "getChat", {"chat_id": chat})
    doc = reply.json()
    if isinstance(doc, dict) and doc.get("ok") is True:
        return Answer("works", "the sender can see the alert chat")
    return _telegram_failure(session, reply, "getChat")


def _gh_executable(root: Path) -> str | None:
    """The ``gh`` installed on this computer, on the caller's PATH or in a usual
    folder. One inside ``root`` is passed over: a bot's shell puts the bot's own
    tools/gh first, and that one answers with the bot's login."""
    root = root.resolve()
    folders = [*os.environ.get("PATH", "").split(os.pathsep), *_SEARCH_PATH.split(os.pathsep)]
    return shutil.which("gh", path=os.pathsep.join(
        f for f in folders if f and not Path(f).resolve().is_relative_to(root)))


def _gh_sign_in(session: _Session) -> Answer:
    """``gh auth token``, tested as a personal token. A signed-out ``gh``
    is ``missing``; a sign-in a scheduled job cannot read, such as one in a
    locked Mac keychain, is ``unknown`` and says so."""
    try:
        proc = subprocess.run([session.gh, "auth", "token", "--hostname", "github.com"],
                              capture_output=True, text=True, timeout=TIMEOUT_S, check=False,
                              env={k: v for k, v in os.environ.items() if k not in _GH_SHELL_VARS})
    except (OSError, subprocess.SubprocessError) as exc:
        return Answer("unknown", f"gh could not be run ({type(exc).__name__})")
    token = proc.stdout.strip()
    if proc.returncode == 0 and token:
        return _github_token(session, token)
    said = proc.stderr.lower()
    if "not logged" in said or "no oauth token" in said or "gh auth login" in said:
        return Answer("missing", "gh is signed out on this computer; `gh auth login` signs it in")
    return Answer("unknown", f"this job could not read the sign-in (gh auth token exited "
                             f"{proc.returncode}: {session.scrub(proc.stderr, 80) or 'no reason given'})")


# ----------------------------------------------------------------------
# Which keys each bot needs, and the values it reads
# ----------------------------------------------------------------------


@dataclass
class _Target:
    bot: str
    key: str
    service: str
    level: str
    #: The request, keyed by everything it reads: bots whose signatures are
    #: equal share one request and its answer. Never stored.
    signature: tuple = ()
    run: Callable[[], Answer] | None = field(default=None, repr=False)
    answer: Answer | None = None
    checked: bool = True
    part_of: str | None = None
    #: The addresses its request may contact, the provider's status page included.
    hosts: tuple[str, ...] = ()

    @property
    def pending(self) -> bool:
        """It has a request to send and no answer yet."""
        return self.run is not None and self.answer is None


def _host(url: str) -> str:
    """The address part of a URL: host, and port when it names one."""
    return urllib.parse.urlsplit(url).netloc.rpartition("@")[2]


def _github_hosts(session: _Session) -> tuple[str, ...]:
    return (_host(session.endpoints.github), _host(session.endpoints.github_status))


def _level(res) -> str:
    return res.tier if res is not None else ""


def _missing(res, name: str) -> Answer:
    """The answer for a value ``credentials.unset`` finds missing or empty:
    either way the bot has no key, so both read ``missing``."""
    if unset(res) == "missing":
        return Answer("missing", f"no level sets {name}")
    return Answer("missing", f"the {res.tier} level sets {name} empty")


def _canonical(service: str, instance: str | None, short: str, per_instance: bool) -> str:
    if not per_instance:
        return short
    return McpEntry(name=service).instance_prefix(instance or "default") + short


def _row_for(table: dict[str, dict[str, Row]], service: str, name: str,
             instance: str | None) -> Row | None:
    for row in table.get(service, {}).values():
        if _canonical(service, instance, row.short, row.per_instance) == name:
            return row
    return None


def _stray_github(values: dict) -> str:
    """Where a GitHub token went when GITHUB_PAT has none: the server reads
    only GITHUB_PAT, so a value in the other two names is not read."""
    stray = [n for n in ("GITHUB_PERSONAL_ACCESS_TOKEN", "GITHUB_TOKEN")
             if values.get(n) is not None and values[n].value]
    if not stray:
        return ""
    return f" ({' and '.join(stray)} {'have values' if len(stray) > 1 else 'has a value'}, " \
           "which GitHub's server does not read in its place)"


def _read_names(row: Row, decl, declared: set[str]) -> list[tuple[str, str]]:
    """The other values a row's check reads, as (name, short): the instance's
    own name where the bot declares one (LINEAR_WORK_PROJECT), else the short
    name itself."""
    names = []
    for short in _placeholders(row):
        name = _canonical(row.service, decl.instance, short, True)
        names.append((name if name in declared else short, short))
    return names


def _service_target(session: _Session, bot_id: str, decl, row: Row,
                    reads: list[tuple[str, str]], values: dict) -> _Target:
    """The target for one declared key with a row."""
    res = values.get(decl.name)
    target = _Target(bot_id, decl.name, row.service, _level(res))
    if unset(res):
        detail = _missing(res, decl.name).detail
        if row.check.get("kind") == "github" and decl.name == "GITHUB_PAT":
            detail += _stray_github(values)
        target.answer = Answer("missing", detail)
        return target
    inputs = {row.short: res.value}
    for name, short in reads:
        other = values.get(name)
        if unset(other):
            target.answer = Answer("unknown", f"{_missing(other, name).detail}, so {decl.name} "
                                              "cannot be tested", at_fault=name)
            return target
        inputs[short] = other.value
    session.hold(res.value)
    check = row.check
    if check["kind"] == "github" and check.get("login") == "app":
        target.signature = ("github-app", inputs["GITHUB_APP_PRIVATE_KEY_PATH"],
                            inputs["GITHUB_APP_ID"], inputs["GITHUB_APP_INSTALLATION_ID"])
        target.run = lambda: _github_app(session, inputs["GITHUB_APP_ID"],
                                         inputs["GITHUB_APP_INSTALLATION_ID"],
                                         inputs["GITHUB_APP_PRIVATE_KEY_PATH"])
        target.hosts = _github_hosts(session)
    elif check["kind"] == "github":
        target.signature = ("github-token", res.value)
        target.run = lambda: _github_token(session, res.value)
        target.hosts = _github_hosts(session)
    else:
        target.signature = (row.service, row.short, tuple(sorted(inputs.items())))
        target.run = lambda: _http_check(session, row, inputs)
        # The address from the other values only: the key never names a host.
        target.hosts = _row_hosts(check, {k: v for k, v in inputs.items() if k != row.short})
    return target


def channel_token(bot) -> str | None:
    """The token a channel bot's own channel ``.env`` holds, which the channel
    reads when no ``token_env`` value is exported: "" when it holds none or
    the bot is not a channel bot, None when it cannot be read. ``host
    doctor``'s ``env-vars`` rung asks it too, so both doors agree about a
    token that lives only there."""
    handle = telegram_handle(bot)
    if handle is None:
        return ""
    return _channel_token(str(Path.home() / telegram_channel_rel(handle)))


def _telegram_target(session: _Session, bot_id: str, bot, values: dict) -> tuple[str, _Target] | None:
    """The token the bot's channel runs with, and its target: the variable
    ``token_env`` names, as ``start-bot.sh`` exports it, else the token the
    channel's own ``.env`` holds, which the channel reads when none is
    exported."""
    handle = telegram_handle(bot)
    if handle is None or str(bot.env.get("EXPECT_NO_TOKEN", "")) == "1":
        return None  # not a channel bot, or one that runs without a token by design
    name = bot.telegram.token_env or TELEGRAM_PLUGIN_TOKEN_VAR
    res = values.get(name)
    token, level = ("", _level(res)) if unset(res) else (res.value, res.tier)
    if not token:
        token = channel_token(bot)
        level = "channel" if token else level
    target = _Target(bot_id, name, "telegram", level)
    if token is None:
        # Unreadable is never empty: what it holds is not known (#2968).
        target.level = "channel"
        target.answer = Answer("unknown", f"{_missing(res, name).detail}, and the channel's own "
                                          ".env cannot be read")
        return "", target
    if not token:
        target.answer = Answer("missing", f"{_missing(res, name).detail}, and the channel's own "
                                          ".env holds no token")
        return "", target
    session.hold(token)
    expected = bot.telegram.handle
    target.signature = ("telegram", token, expected)
    target.run = lambda: _telegram_token(session, token, expected)
    target.hosts = (_host(session.endpoints.telegram),)
    return token, target


def _uses_sign_in(bot, gh: str | None) -> bool:
    """A bot's GitHub projects clone and push through ``gh``'s credential
    helper, which the composer writes unless the bot's App serves all of
    github.com (``composer._compose_project_gitconfig`` and
    ``compose_bot_gitconfig``)."""
    app = getattr(bot, "github_app", None)
    return bool(gh) and not (app and app.host_generic) and any(
        getattr(project, "github", None) for project in getattr(bot, "projects", ()) or ())


def _channel_token(state_dir: str) -> str | None:
    """The token a channel state dir holds, as tg-post reads it: "" when the
    file is absent or holds none, None when it cannot be read."""
    try:
        return dotenv.read(Path(state_dir).expanduser() / CHANNEL_TOKEN_FILE).get(TELEGRAM_PLUGIN_TOKEN_VAR, "")
    except (OSError, UnicodeDecodeError, ValueError):
        return None


def _alert_chat(fleet, manager_values: dict) -> tuple[str, str | None, str | None] | None:
    """The chat the fleet's alerts go to, the channel state dir of the sender
    a pair declares, and which pair: the ``fleet_pulse`` escalation pair, then
    the manager's tier pair (#542, #1771). Else the manager's own chat, with
    no sender declared (``fleet_alert_sender`` picks one). None when no chat
    is named anywhere. Reads no file and sends nothing."""
    pulse = fleet.fleet_pulse
    if pulse is not None and pulse.escalation_chat_id:
        return str(pulse.escalation_chat_id), pulse.escalation_state_dir, "escalation"
    chat, state = (getattr(manager_values.get(key), "value", None)
                   for key in ("TELEGRAM_GROUP_CHAT_ID", "TELEGRAM_STATE_DIR"))
    if chat and state:
        return chat, state, "tiers"
    manager = fleet.bots.get(fleet.manager)
    own = _own_chat(fleet, manager) if manager is not None else ""
    return (own, None, None) if own else None


def _alert_route(session: _Session, fleet, telegram: dict[str, tuple[str, Answer | None]],
                 manager_values: dict) -> AlertRoute | None:
    """The chat the fleet's alerts go to, the bot that sends them, and whether
    it can see the chat. A declared pair, the ``fleet_pulse`` escalation pair
    and then the manager's tier pair, is tested as declared (#542, #1771).
    Otherwise the sender is the first bot ``fleet_alert_sender`` could pick
    whose token works (#3127), so a broken token cannot silence the message
    about itself; the key check's own messages go out as that bot."""
    from .recording_alerts import _TIER_KEYS

    tiers = {key: manager_values[key].value for key in _TIER_KEYS
             if manager_values.get(key) is not None}
    found = _alert_chat(fleet, manager_values)
    if found is None:
        return None  # no chat anywhere: there is nothing to send to
    chat, state_dir, source = found
    token: str | None = tiers.get(TELEGRAM_PLUGIN_TOKEN_VAR, "") if source == "tiers" else ""
    if source is None:
        fit, _why = alert_sender_candidates(fleet, chat)
        for bot_id, state_dir in fit:
            token, answer = telegram.get(bot_id, ("", None))
            if token and answer is not None and answer.result == "works":
                chosen = {"TELEGRAM_GROUP_CHAT_ID": chat, "TELEGRAM_STATE_DIR": state_dir,
                          TELEGRAM_PLUGIN_TOKEN_VAR: token}
                return AlertRoute(chat, bot_id, chosen, _telegram_chat(session, token, chat))
        for bot_id, _state_dir in fit:
            answer = telegram.get(bot_id, ("", None))[1]
            if answer is not None and answer.result not in DEFINITE:
                # Nothing was learned about this bot's token: it may work, and the chat be right.
                return AlertRoute(chat, None, tiers, Answer(
                    answer.result, "no bot in the alert chat has a Telegram token that could be "
                                   f"confirmed; {bot_id}: {answer.detail}"))
        return AlertRoute(chat, None, tiers, Answer(
            "rejected", "no bot in the alert chat has a working Telegram token"
            if fit else "no channel bot of this fleet is in the alert chat"))
    if not state_dir:
        return AlertRoute(chat, None, tiers, Answer(
            "rejected", "the escalation chat is declared without its sender "
                        "(fleet_pulse.escalation_state_dir)"), source, refused=True)
    sender = Path(state_dir).name.removeprefix("telegram-")
    token = token or _channel_token(state_dir)
    if token is None:
        return AlertRoute(chat, sender, tiers, Answer(
            "unknown", f"the alert sender {sender}'s channel .env cannot be read"), source)
    if not token:
        return AlertRoute(chat, sender, tiers, Answer(
            "missing", f"the alert sender {sender} has no token in its channel's .env"), source)
    session.hold(token)
    return AlertRoute(chat, sender, tiers, _telegram_chat(session, token, chat), source)


@dataclass
class FleetPlan:
    """Every request one key check will make, planned and not yet sent.

    Planning reads the bots' declarations and ``.env`` levels, their channel
    ``.env`` files and where ``gh`` is; it contacts no provider. ``run`` sends
    the requests. ``host doctor`` reads a plan to name the addresses before
    ``--live`` sends anything, and to tell a fleet with no key from one whose
    check never recorded (#3400, part 2c).
    """

    session: _Session = field(repr=False)
    fleet: Any = field(repr=False)
    targets: list[_Target]
    telegram: dict[str, tuple[str, _Target]] = field(repr=False)
    manager_values: dict = field(repr=False)
    started: float

    @property
    def hosts(self) -> tuple[str, ...]:
        """The addresses the run may contact, status pages included (#1377).
        Any alert chat may be asked through Telegram (``_alert_chat``)."""
        hosts = {h for t in self.targets if t.pending for h in t.hosts}
        if _alert_chat(self.fleet, self.manager_values) is not None:
            hosts.add(_host(self.session.endpoints.telegram))
        return tuple(sorted(hosts))

    @property
    def pairs(self) -> set[tuple[str, str]]:
        """The (bot, key) pairs the run answers, as the job groups them: a key
        another key's check tests (``part_of``) is that key's, and the alert
        chat's row is the manager's (``FleetPlan.run``)."""
        pairs = {(t.bot, t.key) for t in self.targets if t.part_of is None}
        if _alert_chat(self.fleet, self.manager_values) is not None:
            pairs.add((self.fleet.manager, ALERT_CHAT))
        return pairs

    @property
    def answers_nothing(self) -> bool:
        """No bot needs a key the check answers, and the fleet names no alert chat."""
        return not self.pairs

    def run(self) -> FleetCheck:
        """Send each distinct request once, then test the alert chat, whose row
        is the manager's."""
        from concurrent.futures import ThreadPoolExecutor

        session, fleet, targets = self.session, self.fleet, self.targets
        answers: dict[tuple, Answer] = {}
        jobs = {t.signature: t.run for t in targets if t.pending}

        def run(item):
            signature, job = item
            try:
                return signature, job()
            except Exception as exc:  # noqa: BLE001 - one broken check never stops the rest
                return signature, Answer("unknown", f"the check failed ({type(exc).__name__})")
        with ThreadPoolExecutor(max_workers=_WORKERS) as pool:
            answers.update(pool.map(run, jobs.items()))

        by_key = {(t.bot, t.key): t for t in targets}
        results = []
        for target in targets:
            answer = target.answer or answers.get(target.signature)
            if target.part_of is not None and target.answer is None:
                main = by_key[(target.bot, target.part_of)]
                answer = main.answer or answers.get(main.signature)
                if answer is not None and answer.at_fault not in (None, target.key):
                    answer = Answer(answer.result, answer.detail)  # the fault is another value's
            answer = answer or Answer("unknown", "the check gave no answer")
            results.append(KeyResult(target.bot, target.key, target.service, target.level,
                                     answer.result, answer.detail, answer.at_fault,
                                     target.checked, target.part_of))
        telegram = {bot: (token, t.answer or answers.get(t.signature))
                    for bot, (token, t) in self.telegram.items()}
        route = _alert_route(session, fleet, telegram, self.manager_values)
        if route is not None and route.answer is not None:
            answer = route.answer
            detail = f"sent as {route.sender}: {answer.detail}" if route.sender else answer.detail
            results.append(KeyResult(fleet.manager, ALERT_CHAT, "telegram", "computer", answer.result,
                                     detail, answer.at_fault))
        return FleetCheck(tuple(results), route, session.requests, time.monotonic() - self.started)


def plan_fleet(paths, fleet, *, endpoints: Endpoints = Endpoints(),
               table: dict[str, dict[str, Row]] | None = None,
               resolve: Callable = env_tiers.resolve, gh: str | None | object = _FIND,
               declared: dict | None = None) -> FleetPlan:
    """Plan a test of every key the fleet's bots need, each distinct request
    once, and of the alert chat. Nothing is sent until ``FleetPlan.run``.
    ``declared`` is ``credentials.declared_and_resolved`` already read, as
    ``host doctor`` reads it once for its rungs.

    Raises ``credentials.DeclarationsUnreadable`` when a bot's declarations
    cannot be read and ``env_tiers.ResolverUnavailable`` when its levels
    cannot: either way its keys would read as needing nothing (#2968).
    """
    started = time.monotonic()
    session = _Session(endpoints, _gh_executable(paths.root) if gh is _FIND else gh)
    table = load_table() if table is None else table

    targets: list[_Target] = []
    telegram_targets: dict[str, tuple[str, _Target]] = {}
    read = declared if declared is not None else declared_and_resolved(fleet, paths, resolve=resolve)
    for bot_id in sorted(fleet.bots):
        bot = fleet.bots[bot_id]
        declarations, values = read[bot_id]
        names = {d.name for d in declarations}
        seen: set[str] = set()
        bot_targets: list[_Target] = []
        telegram = _telegram_target(session, bot_id, bot, values)
        if telegram is not None:
            seen.add(telegram[1].key)
            telegram_targets[bot_id] = telegram
            bot_targets.append(telegram[1])
        planned = []
        covered: dict[str, str] = {}
        for decl in declarations:
            if not decl.secret or decl.name in seen or decl.origin.startswith("telegram/"):
                continue
            seen.add(decl.name)
            kind, _, service = decl.origin.partition("/")
            if kind == "git_credentials":
                row = Row(decl.origin, decl.name, False, {"kind": "github", "login": "token"})
            else:
                row = _row_for(table, service, decl.name, decl.instance)
            reads = _read_names(row, decl, names) if row else []
            planned.append((decl, service, row, reads))
            for name, _short in reads:
                covered.setdefault(name, decl.name)
        for decl, service, row, reads in planned:
            res = values.get(decl.name)
            if decl.name in covered:
                # Tested by the key whose check reads it (the App's ID under
                # its private key): it takes that answer and opens no problem.
                bot_targets.append(_Target(bot_id, decl.name, service, _level(res),
                                           part_of=covered[decl.name],
                                           answer=_missing(res, decl.name) if unset(res) else None))
            elif row is None:
                answer = _missing(res, decl.name) if unset(res) else \
                    Answer("unknown", "Not checked: no check is written for this key")
                bot_targets.append(_Target(bot_id, decl.name, service, _level(res),
                                           answer=answer, checked=False))
            else:
                bot_targets.append(_service_target(session, bot_id, decl, row, reads, values))
        if _uses_sign_in(bot, session.gh):
            bot_targets.append(_Target(bot_id, SIGN_IN, "github", "computer", ("gh-sign-in",),
                                       run=lambda: _gh_sign_in(session),
                                       hosts=_github_hosts(session)))
        targets.extend(bot_targets)
    manager_values = read[fleet.manager][1] if fleet.manager in read else {}
    return FleetPlan(session, fleet, targets, telegram_targets, manager_values, started)


def check_fleet(paths, fleet, **kwargs) -> FleetCheck:
    """Test every key the fleet's bots need, each distinct request once, and
    the alert chat, whose row is the manager's: ``plan_fleet`` (whose keyword
    arguments it takes), then its run. Raises as ``plan_fleet`` does, before
    any request is sent."""
    return plan_fleet(paths, fleet, **kwargs).run()
