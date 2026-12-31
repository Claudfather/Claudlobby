"""The one module that contacts a provider to test a key (#3400).

Everything that decides whether a key works is here: the table of checks in
each service's ``connector.yaml`` and its kinds of request (``http``, ``graphql``,
``google``, ``snowflake`` and ``github``), each bot's Telegram token, the
provider status pages, and the choice of the bot that sends the fleet's alerts.
``key_problems`` records what this module answers and decides who hears about
it; ``credential_check`` runs both.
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
cascade its session starts with and what fleet.yaml gives the bot itself over
that, so a key is named with the level, or the part of fleet.yaml, that
supplies it. Bots share one request, and one answer, only when every value the
check reads is the same.

**Keys travel in headers, from Python.** No key is ever put on a command line
or in an error text, and a provider message kept as detail has every key the
run holds replaced by ``[key]``. A private key never travels: ``openssl`` signs
with it here, and the signature is sent. Two providers force an exception.
Google takes an OAuth client's secret only in a request's body. Telegram's API
takes the token in the URL path, and that URL never leaves this process: a
failed request is described by its exception type alone. Redirects are
refused, since following one would send the key's header to another host.

**A provider's own words come first.** Slack refuses a key with HTTP 200, and
Meta answers a dead key, a missing permission and a rate limit all with HTTP
400. A row says where the answer holds the provider's error code and what each
code means; a code the row does not name is never a refusal by itself.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from fnmatch import fnmatchcase
from functools import lru_cache, partial
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import threading
import time
from typing import Any, Callable
import urllib.parse

from . import connectors, dotenv, env_tiers, github_login, tool_resolve
from .credentials import declared_and_resolved, unset
from .config import (CHANNEL_TOKEN_FILE, TELEGRAM_PLUGIN_TOKEN_VAR, ConnectorEntry, _own_chat,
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
#: The level of the row for a tool whose file cannot be read: which keys its bot needs for it is not known.
TOOL_FILE = "tool.yaml"

#: One request's ordinary network timeout. A request that outlasts it is
#: ``no_answer``; there is no limit on the run as a whole.
TIMEOUT_S = 10
#: The client name every request carries. Railway's edge refuses Python's
#: default one before its API reads the key.
CLIENT_NAME = "key-check"
#: Requests in flight at once.
_WORKERS = 4
_BODY_LIMIT = 1_000_000
#: What a check's request can be.
KINDS = frozenset({"http", "graphql", "google", "snowflake", "github"})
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
    #: What the key reaches, where the row asks for it (``_choice``), so nobody
    #: is asked for a value the provider can list. Passed on, never stored.
    choices: tuple[dict, ...] = ()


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
    #: env or secret_files (what fleet.yaml gives the bot itself),
    #: channel (a Telegram channel's own ``.env``), computer (the ``gh``
    #: sign-in, the alert chat), tool.yaml (a tool whose keys are not known,
    #: since that cannot be read), or "" when none of them sets it.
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
    #: ``Answer.choices``: passed on to the caller, never stored.
    choices: tuple[dict, ...] = ()

    @property
    def label(self) -> str:
        return key_label(self.key)

    @property
    def where(self) -> str:
        """The level, in words: "fleet", "bot worker-1", "not set"."""
        return env_tiers.place(self.level, self.bot) or "not set"

    @property
    def problem(self) -> str:
        """The identity of the problem this row belongs to: one key at one
        level, since a bot-level value is that bot's alone, and so is what
        fleet.yaml gives a bot itself."""
        alone = self.level in ("bot", *env_tiers.IN_FLEET_YAML)
        return f"{self.key}@{self.level}:{self.bot}" if alone else f"{self.key}@{self.level}"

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
    #: False for a run cut to one key (``FleetPlan.only``): a key or a bot it
    #: has no answer for was not asked about, and nothing follows for it.
    whole: bool = True
    #: The keys it asked nothing about, because a bot has another one in their place, or neither: ``FleetPlan``'s own.
    instead: dict[tuple[str, str], str] = field(default_factory=dict)
    neither: dict[tuple[str, str], str] = field(default_factory=dict)


@dataclass(frozen=True)
class Row:
    service: str
    short: str
    per_instance: bool
    check: dict
    #: Why the key has no check, for a row that has none.
    not_checked: str = ""
    #: The other key a bot can have in this one's place.
    either: str = ""


def load_table(library: Path) -> dict[str, dict[str, Row]]:
    """How each key is tested, by service and by the key's own short name, from the folders of the
    install's ``library``."""
    table: dict[str, dict[str, Row]] = {}
    for service, keys in connectors.key_tests(library).items():
        for short, spec in keys.items():
            check, why = spec.get("check") or {}, " ".join(spec.get("not_checked", "").split())
            if bool(check) == bool(why) or (check and check.get("kind") not in KINDS):
                raise ValueError(f"{service}/connector.yaml: {short} needs a check of a known kind, "
                                 "or the reason it has none")
            table.setdefault(service, {})[short] = Row(service, short, spec.get("scope") == "instance",
                                                       check, why, spec.get("either", ""))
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
        #: Each level file's lines, by name and in order, read once a run.
        self._levels: dict[str, tuple[dict[str, str], list[str]]] = {}

    @property
    def github_page(self) -> dict:
        return {"url": self.endpoints.github_status, "component": "API Requests"}

    def level(self, path) -> tuple[dict[str, str], list[str] | None]:
        """A level file's lines by name (``dotenv.written``) and in order,
        None when it cannot be read."""
        with self._lock:
            found = self._levels.get(str(path))
        if found is None:
            try:
                found = dotenv.written(Path(path)), Path(path).read_bytes().decode().split("\n")
            except (OSError, UnicodeDecodeError):
                found = {}, None
            with self._lock:
                self._levels[str(path)] = found
        return found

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
                lacks_permission=(403,), wrong_value: dict | None = None,
                said: str = "") -> Answer | None:
        """The answer to a reply that did not succeed, or None for a 2xx.
        ``said`` is the provider's own error code, in brackets."""
        status = reply.status
        if status is None:
            return Answer("no_answer", f"no answer ({reply.failure or 'no reply'})")
        if status == 429 or 500 <= status < 600:
            return Answer("no_answer", f"HTTP {status}")
        if 200 <= status < 300:
            return None
        if status in rejected:
            return self.refusal("rejected", f"HTTP {status}{said}: the provider refused the key", page)
        if status in lacks_permission:
            if reply.headers.get("x-ratelimit-remaining") == "0" or "retry-after" in reply.headers:
                return Answer("no_answer", f"HTTP {status}, rate limited")
            if reply.json() is None and reply.body.strip() != b"null":
                # Not JSON (``json`` gives None for a JSON null too). The providers
                # refuse in JSON: plain text or a web page comes from the network in
                # front of one, which never read the key.
                return Answer("no_answer", f"HTTP {status}, not the provider's own answer")
            return self.refusal("lacks_permission",
                                f"HTTP {status}{said}: the key is valid but may not do this", page)
        for code, name in (wrong_value or {}).items():
            if int(code) == status and reply.json() is not None:
                return Answer("works", f"The key works. {name} was not found (HTTP {status}).",
                              at_fault=str(name))
        return Answer("unknown", f"HTTP {status}{said}")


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
# The kinds of check
# ----------------------------------------------------------------------


#: ``${NAME}``, or ``${NAME:-default}`` for a value a bot can do without.
_VALUE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")


def _expand(text: str, values: dict[str, str]) -> str:
    def value(match):
        found = values.get(match[1], match[2])
        if found is None:
            return match[0]
        # An address set with a trailing slash is the same address.
        return found.rstrip("/") if found.startswith(("http://", "https://")) else found
    return _VALUE.sub(value, text)


def _optional(row: Row) -> list[str]:
    """The values the check reads where a level sets them: ``${NAME:-default}``,
    and the names under ``instead`` and ``only``."""
    check = row.check
    return [*(m[1] for m in _VALUE.finditer(str(check)) if m[2] is not None),
            *(check.get("instead") or {}), *(check.get("only") or {})]


def _placeholders(row: Row) -> list[str]:
    """The other values the check needs. One with a default is not needed:
    ``_optional`` names it, and it is read where a level sets it."""
    text = " ".join([str(row.check.get("request") or ""),
                     *map(str, (row.check.get("send") or {}).values()),
                     *map(str, (row.check.get("form") or {}).values())])
    names = [*re.findall(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}", text), *row.check.get("reads", [])]
    return list(dict.fromkeys(n for n in names if n != row.short))


def _request_url(check: dict, values: dict[str, str]) -> tuple[str, str]:
    """A check row's method and its URL with ``values`` filled in."""
    method, _, url = str(check["request"]).partition(" ")
    scheme, sep, rest = _expand(url.strip(), values).partition("://")
    # An optional value no level sets leaves no empty step in the path.
    return method.upper() or "GET", scheme + sep + re.sub("/{2,}", "/", rest) if sep else scheme


def _requests(check: dict, values: dict[str, str]) -> dict[str, str] | Answer:
    """The requests a row makes with these values, by region ("" for a row
    with one), or the answer when it makes none. Where a level sets a value
    under ``instead``, the key lives at that address, and only it is asked. A
    value under ``only`` names an address the row knows, or the key is sent
    nowhere: no answer from the addresses it knows would say anything of it."""
    for name, pattern in (check.get("shape") or {}).items():
        if name in values and not re.fullmatch(pattern, values[name]):
            return Answer("unknown", f"{name} is not in a form this check knows, so the key was not sent")
    for name, request in (check.get("instead") or {}).items():
        if values.get(name):
            return {"": request}
    for name, known in (check.get("only") or {}).items():
        if values.get(name, known[0]).rstrip("/") not in known:
            return Answer("unknown", f"{name} names an address this check does not know ({' or '.join(known)}), "
                                     "so the key was not sent")
    request = check["request"]
    return dict(request) if isinstance(request, dict) else {"": request}


def _addressed(check: dict, values: dict[str, str]) -> dict[str, str]:
    """The values as a request's address uses them. A host name holds no
    underscore, and Snowflake takes a hyphen in its place."""
    if check.get("kind") == "snowflake" and "SNOWFLAKE_ACCOUNT" in values:
        return {**values, "SNOWFLAKE_ACCOUNT": values["SNOWFLAKE_ACCOUNT"].replace("_", "-")}
    return values


def _hosts_of(*addresses: Callable[[], str]) -> tuple[str, ...]:
    """The hosts of these, each once. One that cannot be read, or is empty, is
    left out, and the row's own test then says what is wrong."""
    hosts: list[str] = []
    for address in addresses:
        try:
            host = _host(address())
        except (KeyError, TypeError, ValueError):
            continue
        if host and host not in hosts:
            hosts.append(host)
    return tuple(hosts)


def _key_hosts(check: dict, values: dict[str, str]) -> tuple[str, ...]:
    """The addresses that a check row sends its key to, or what the key signs:
    a signing kind's token request, and each request it makes with these
    values (``_requests``)."""
    values = _addressed(check, values)
    try:
        asks = _requests(check, values)
    except (KeyError, TypeError, ValueError):
        asks = {}
    return _hosts_of(lambda: _request_url({"request": check["token"]}, values)[1],
                     *(partial(lambda request: _request_url({"request": request}, values)[1], request)
                       for request in ({} if isinstance(asks, Answer) else asks).values()))


def _row_hosts(check: dict, values: dict[str, str]) -> tuple[str, ...]:
    """The addresses a check row contacts: those that get its key, and its
    status page."""
    status = _hosts_of(lambda: str(check["status_page"]["url"]))
    return tuple(dict.fromkeys((*_key_hosts(check, values), *status)))


def _http_check(session: _Session, row: Row, values: dict[str, str]) -> Answer:
    asks = _requests(row.check, values)
    if isinstance(asks, Answer):
        return asks
    if list(asks) != [""]:
        return _each_region(session, row, asks, values)
    sign = {"google": _google, "snowflake": _snowflake}.get(row.check["kind"])
    if sign is not None:
        return sign(session, row, values)
    check = {**row.check, "request": asks[""]}
    method, url = _request_url(check, values)
    # A header a level leaves empty (a role no level names) is not sent.
    headers = {k: v for k, v in ((k, _expand(str(v), values)) for k, v in (check.get("send") or {}).items()) if v}
    body = _body(check, headers, values)
    if check["kind"] == "graphql":
        headers.setdefault("Content-Type", "application/json")
        body = json.dumps({"query": check["query"]}).encode()
    reply = session.fetch(method, url, headers, body)
    host = _host(url) or "the provider"
    page = check.get("status_page")
    answer = _judge(session, check, reply, page, values)
    if answer is not None and answer.result == "rejected":
        answer = _refused(check, reply, answer)
    if answer is not None:
        if answer.result == "works" and check.get("means"):
            answer = replace(answer, detail=f"{check['means']} ({answer.detail})")
        return replace(answer, detail=f"{host}: {answer.detail}")
    if check["kind"] == "graphql":
        doc = reply.json()
        if isinstance(doc, dict) and doc.get("errors"):
            # A refusal can arrive as HTTP 200, the error in the body.
            first = doc["errors"][0] if isinstance(doc["errors"], list) else doc["errors"]
            message = first.get("message") if isinstance(first, dict) else first
            # A row that names its provider's codes has read them all by now,
            # so this error is one it does not know.
            return session.refusal("unknown" if check.get("error") else "rejected",
                                   f"{host} answered: {session.scrub(message or 'an error')}", page)
        if not isinstance(doc, dict) or doc.get("data") is None:
            return Answer("no_answer", f"HTTP {reply.status} from {host} with no data")
    if check.get("reaches"):
        return _reached(session, check, reply, host)
    return Answer("works", f"{host}: {check['means']}" if check.get("means")
                  else f"HTTP {reply.status} from {host}")


def _refused(check: dict, reply: _Reply, answer: Answer) -> Answer:
    """A refusal, said in the row's words. A provider that refuses a signed
    token the same way whatever is wrong with it (``clock``: the seconds it
    allows) is checked against its own ``Date``: this computer's clock that far
    off is the likelier cause, and says nothing of the key."""
    if check.get("clock"):
        try:
            theirs = parsedate_to_datetime(reply.headers["date"])
            off = abs((datetime.now(timezone.utc) - theirs).total_seconds())
        except (KeyError, TypeError, ValueError, IndexError):
            off = None
        if off is not None and off > check["clock"]:
            return Answer("unknown", f"{answer.detail}, and this computer's clock is {int(off)} seconds "
                                     "off the provider's, which alone makes it refuse a signed token")
    if check.get("refused"):
        return replace(answer, detail=f"{answer.detail}: {check['refused']}")
    return answer


def _body(check: dict, headers: dict, values: dict[str, str]) -> bytes | None:
    """The request's body, where the row has one, and its type in ``headers``."""
    if check.get("form"):
        headers.setdefault("Content-Type", "application/x-www-form-urlencoded")
        return urllib.parse.urlencode({k: _expand(str(v), values) for k, v in check["form"].items()}).encode()
    if check.get("json") is not None:
        headers.setdefault("Content-Type", "application/json")
        return json.dumps(check["json"]).encode()
    return None


def _at(doc: Any, path: str) -> Any:
    """The value at a dotted path, such as ``errors.0.code``; ``.`` is the
    whole answer. None when there is nothing there."""
    for part in filter(None, str(path).split(".")):
        if isinstance(doc, dict):
            doc = doc.get(part)
        elif isinstance(doc, list) and part.isdigit() and int(part) < len(doc):
            doc = doc[int(part)]
        else:
            return None
    return doc


def _judge(session: _Session, check: dict, reply: _Reply, page: dict | None,
           values: dict[str, str]) -> Answer | None:
    """The answer to a reply that did not succeed, or None for one that did:
    by the provider's own error code where the row says what the code means,
    else by the HTTP status."""
    status, said = reply.status, ""
    if check.get("error") and status is not None and status != 429 and status < 500:
        doc = reply.json()
        if not isinstance(doc, (dict, list)) and 200 <= status < 300:
            # The provider answers in JSON: a web page with HTTP 200 comes from a
            # captive portal or a proxy in front of it, which never read the key.
            return Answer("no_answer", f"HTTP {status}, not the provider's own answer")
        code = _at(doc, check["error"]) if isinstance(doc, (dict, list)) else None
        if code is not None:
            said = f" ({session.scrub(code)})"
            result = next((result for result, codes in (check.get("codes") or {}).items()
                           if any(fnmatchcase(str(code), str(known)) for known in codes)), None)
            if result == "rejected":
                return session.refusal(result, f"HTTP {status}{said}: the provider refused the key", page)
            if result == "lacks_permission":
                return session.refusal(result, f"HTTP {status}{said}: the key is valid but may not do this", page)
            if result is not None or 200 <= status < 300:
                return Answer(result or "unknown", f"HTTP {status}{said}")
    return session.verdict(reply, page=page, rejected=tuple(check.get("rejected", (401,))),
                           lacks_permission=tuple(check.get("lacks_permission", (403,))),
                           wrong_value={c: n for c, n in (check.get("wrong_value") or {}).items() if values.get(n)},
                           said=said)


def _reached(session: _Session, check: dict, reply: _Reply, host: str) -> Answer:
    """What an accepted key reaches. A key that reaches nothing cannot do what
    the bot needs, as a GitHub token that reaches no repository cannot."""
    (what, path), = check["reaches"].items()
    doc = reply.json()
    items = [] if doc == {} else _at(doc, path)  # Google leaves an empty list out
    fields = check.get("choices") or ()
    if items is None and fields and isinstance(doc, dict) and all(f in doc for f in fields):
        items = [doc]  # asked for one by its address, the answer is that one
    if not isinstance(items, list):
        return Answer("unknown", f"HTTP {reply.status} from {host}, with no list of {what}")
    if not items:
        # ``empty``: where an empty list can be the provider's own lag, it says nothing.
        return Answer(check.get("empty") or "lacks_permission", f"{host} accepts the key, but it reaches no {what}")
    return Answer("works", f"HTTP {reply.status} from {host}", choices=tuple(
        _choice(session, check, item) for item in items if fields and isinstance(item, dict)))


def _choice(session: _Session, check: dict, item: dict) -> dict:
    """One of the things a key reaches: the fields that the row passes on, the region it was found in, and what
    choosing it settles, each other value by its name. A value that the row's ``shape`` does not know settles nothing."""
    found = {name: item.get(name) for name in check["choices"]} | (
        {"region": check["region"]} if check.get("region") else {})
    settles = {name: what.get(found.get("region")) if isinstance(what, dict) else found.get(what)
               for name, what in (check.get("settles") or {}).items()}
    shape = check.get("shape") or {}
    return {**{name: value if value is None or isinstance(value, int) else session.scrub(value) for name, value in found.items()},
            "settles": {name: str(value) for name, value in settles.items()
                        if value not in (None, "") and re.fullmatch(shape.get(name, ".*"), str(value))}}


def _each_region(session: _Session, row: Row, asks: dict[str, str], values: dict[str, str]) -> Answer:
    """Ask a provider's regions in turn until one accepts the key, which
    settles the region. A key lives in one region and the others refuse it, so
    it is ``rejected`` only when every region refuses it."""
    answers = []
    for region, request in asks.items():
        answer = _http_check(session, replace(row, check={**row.check, "request": request, "region": region}), values)
        if answer.result == "works":
            return replace(answer, detail=f"{answer.detail}, the {region} region")
        answers.append(answer)
    result = next(r for r in ("lacks_permission", "no_answer", "unknown", "rejected")
                  if any(a.result == r for a in answers))
    return Answer(result, "; ".join(a.detail for a in answers if a.result == result))


def _bearer_check(session: _Session, row: Row, values: dict[str, str], token: str) -> Answer:
    """The row's own request, with the token the key signed for."""
    session.hold(token)
    send = {**(row.check.get("send") or {}), "Authorization": f"Bearer {token}"}
    return _http_check(session, replace(row, check={**row.check, "kind": "http", "send": send}), values)


#: What Google's token endpoint says of a service account's signed request.
_GOOGLE_REFUSALS = {
    "rejected": ["invalid_grant", "invalid_client", "deleted_client", "disabled_client"],
    "lacks_permission": ["unauthorized_client", "access_denied", "admin_policy_enforced", "org_internal",
                         "invalid_scope"]}


def _google(session: _Session, row: Row, values: dict[str, str]) -> Answer:
    """A service account's key file: sign a request for an access token with
    the key in it, then make the row's request with that token."""
    name, check = row.short, row.check
    try:
        account = json.loads(Path(values[name]).read_text(encoding="utf-8"))
    except OSError:
        return Answer("missing", f"the file {name} names cannot be read")
    except ValueError:
        return Answer("rejected", f"the file {name} names is not a Google key file")
    kind, email, key = (account.get(k) if isinstance(account, dict) else None
                        for k in ("type", "client_email", "private_key"))
    if kind != "service_account":
        return Answer("unknown", f"the file {name} names is not a service account's key, so it cannot be tested")
    if not (isinstance(email, str) and isinstance(key, str)):
        return Answer("rejected", f"the file {name} names holds no service account address or private key")
    method, _, url = str(check["token"]).partition(" ")
    now = int(time.time())
    jwt, failed = _jwt({"iss": email, "scope": check["scope"], "aud": url, "iat": now, "exp": now + 600},
                       key, f"the key in the file {name} names")
    if failed is not None:
        return failed
    session.hold(jwt)
    form = {"grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer", "assertion": jwt}
    reply = session.fetch(method, url, {"Content-Type": "application/x-www-form-urlencoded"},
                          urllib.parse.urlencode(form).encode())
    doc = reply.json()
    if "reasonable timeframe" in str(_at(doc, "error_description")):
        return Answer("unknown", "Google refused the time in the signed request: this computer's clock is wrong")
    answer = _judge(session, {"error": "error", "codes": _GOOGLE_REFUSALS}, reply, None, {})
    if answer is not None:
        return replace(answer, detail=f"Google, asking for an access token: {answer.detail}")
    token = _at(doc, "access_token")
    if not isinstance(token, str) or not token:
        return Answer("unknown", "Google's answer to the token request holds no token")
    return _bearer_check(session, row, values, token)


#: The algorithm an RSA public key names (rsaEncryption, 1.2.840.113549.1.1.1).
_RSA = bytes.fromhex("06092a864886f70d010101")


def _snowflake(session: _Session, row: Row, values: dict[str, str]) -> Answer:
    """A user's private key, in a file or as the value itself: sign a token
    that names the account, the user and the key's own fingerprint."""
    name, pem = row.short, values[row.short].replace("\\n", "\n")
    what = name
    if name.endswith("_PATH"):
        what = f"the file {name} names"
        try:
            pem = Path(values[name]).read_text(encoding="utf-8")
        except OSError:
            return Answer("missing", f"{what} cannot be read")
        except ValueError:
            return Answer("rejected", f"{what} is not a private key")
    if "ENCRYPTED" in pem:
        return Answer("unknown", f"{what} is encrypted with a passphrase, so it cannot be tested")
    if "-----BEGIN" not in pem:
        return Answer("unknown", f"{what} is not in PEM form, so it cannot be tested")
    if "-----END" not in pem:
        return Answer("unknown", f"{what} holds the key's first line and not its END line, so it "
                                 "cannot be tested")
    public, failed = _openssl(["pkey", "-pubout", "-outform", "DER"], pem.encode(), what)
    if failed is not None:
        return failed
    if _RSA not in public:
        return Answer("unknown", f"{what} is not an RSA key, which Snowflake's key-pair sign-in takes, "
                                 "so it cannot be tested")
    # The account without a locator's region, in capitals, as Snowflake asks.
    subject = f"{values['SNOWFLAKE_ACCOUNT'].partition('.')[0]}.{values['SNOWFLAKE_USER']}".upper()
    fingerprint = base64.b64encode(hashlib.sha256(public).digest()).decode()
    # Snowflake refuses a token issued more than a minute ago, so none is back-dated.
    now = int(time.time())
    jwt, failed = _jwt({"iss": f"{subject}.SHA256:{fingerprint}", "sub": subject, "iat": now, "exp": now + 600},
                       pem, what)
    if failed is not None:
        return failed
    return _bearer_check(session, row, _addressed(row.check, values), jwt)


def _github_headers(token: str | None = None) -> dict:
    return {**({"Authorization": f"Bearer {token}"} if token else {}), "Accept": "application/vnd.github+json",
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


def _openssl(args: list[str], stdin: bytes, what: str) -> tuple[bytes, Answer | None]:
    """Run ``openssl`` with a private key (the standard library has no RSA).
    The key is a file's path or comes on stdin: never an argument. An
    ``openssl`` that cannot run says nothing of the key. The empty passphrase
    keeps it from asking a person for one."""
    openssl = shutil.which("openssl", path=_SEARCH_PATH)
    if openssl is None:
        return b"", Answer("unknown", "openssl is not on this computer, so the key cannot be tested")
    try:
        proc = subprocess.run([openssl, args[0], "-passin", "pass:", *args[1:]], input=stdin,
                              capture_output=True, timeout=TIMEOUT_S, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        return b"", Answer("unknown", f"openssl could not be run ({type(exc).__name__}), so the "
                                      "key cannot be tested")
    if proc.returncode == 1:
        return b"", Answer("rejected", f"openssl cannot sign with {what}: it is not an RSA private key")
    if proc.returncode or not proc.stdout:
        # Killed, or unable to start (a missing library): nothing is learned of the key.
        return b"", Answer("unknown", f"openssl stopped with exit status {proc.returncode} and no "
                                      "answer, so the key cannot be tested")
    return proc.stdout, None


def _jwt(claims: dict, key: Path | str, what: str) -> tuple[str, Answer | None]:
    """The claims signed with a private key, or the answer when they cannot
    be. ``key`` is a key file's path, or the key's own text, which reaches
    openssl on stdin while the claims, no secret, wait in a file."""
    header = _b64url(json.dumps({"alg": "RS256", "typ": "JWT"}, separators=(",", ":")).encode())
    unsigned = f"{header}.{_b64url(json.dumps(claims, separators=(',', ':')).encode())}"
    sign = ["dgst", "-sha256", "-binary", "-sign"]
    if isinstance(key, Path):
        signature, failed = _openssl([*sign, str(key)], unsigned.encode(), what)
    else:
        with tempfile.NamedTemporaryFile() as message:
            message.write(unsigned.encode())
            message.flush()
            signature, failed = _openssl([*sign, "/dev/stdin", message.name], key.encode(), what)
    return f"{unsigned}.{_b64url(signature)}", failed


def app_jwt(session: _Session, app_id: str, key: Path | str, what: str) -> tuple[str, Answer | None]:
    """What a GitHub App shows GitHub for itself: its number, signed with its ``key``, as ``_jwt`` takes one. GitHub takes it for
    ten minutes at most, and it begins a minute ago, for a clock that is a little fast."""
    now = int(time.time())
    jwt, failed = _jwt({"iat": now - 60, "exp": now + 540, "iss": int(app_id)}, key, what)
    session.hold(jwt)
    return jwt, failed


def _github_app(session: _Session, app_id: str, installation: str, key_path: str) -> Answer:
    """Sign with the key under test, ask GitHub for a new installation token,
    and read the App's repositories with it: a wrong or revoked key can never
    read ``works``, whatever token was minted before."""
    for name, value in (("GITHUB_APP_ID", app_id), ("GITHUB_APP_INSTALLATION_ID", installation)):
        if not value.isdigit():
            return Answer("unknown", f"{name} is not a number, so the App's key cannot be tested",
                          at_fault=name)
    path = Path(key_path)
    try:
        readable = path.is_file() and os.access(path, os.R_OK)
    except OSError:
        readable = False
    if not readable:
        return Answer("missing", "the file GITHUB_APP_PRIVATE_KEY_PATH names cannot be read")
    jwt, failed = app_jwt(session, app_id, path, "the file GITHUB_APP_PRIVATE_KEY_PATH names")
    if failed is not None:
        return failed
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


def _gh_sign_in(session: _Session) -> Answer:
    """``_gh_token``, tested as a personal token."""
    token = _gh_token(session)
    return token if isinstance(token, Answer) else _github_token(session, token)


def _gh_token(session: _Session) -> str | Answer:
    """What ``gh auth token`` prints. A signed-out ``gh`` is ``missing``; a
    sign-in a scheduled job cannot read, such as one in a locked Mac
    keychain, is ``unknown`` and says so."""
    try:
        proc = subprocess.run([session.gh, "auth", "token", "--hostname", "github.com"],
                              capture_output=True, text=True, timeout=TIMEOUT_S, check=False,
                              env={k: v for k, v in os.environ.items() if k not in _GH_SHELL_VARS})
    except (OSError, subprocess.SubprocessError) as exc:
        return Answer("unknown", f"gh could not be run ({type(exc).__name__})")
    token = proc.stdout.strip()
    if proc.returncode == 0 and token:
        return token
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
    #: Those of them that get the key, or what it signs.
    sent_to: tuple[str, ...] = ()
    #: The other values its check reads, set or not.
    reads: tuple[str, ...] = ()
    #: Those of them that it can do without.
    optional: tuple[str, ...] = ()

    @property
    def pending(self) -> bool:
        """It has a request to send and no answer yet."""
        return self.run is not None and self.answer is None


def _host(url: str) -> str:
    """The address part of a URL: host, and port when it names one."""
    return urllib.parse.urlsplit(url).netloc.rpartition("@")[2]


def _github_hosts(session: _Session) -> tuple[str, ...]:
    return (_host(session.endpoints.github), _host(session.endpoints.github_status))


#: The forms a shell and ``dotenv.read`` read alike: single quotes, double
#: quotes around nothing a shell expands, or characters no shell reads
#: specially; then perhaps a comment, which neither sends.
_ALIKE = re.compile(r"""(?:'([^'\x00-\x1f]*)'|"([^"$`\\!\x00-\x1f]*)"|((?!=|[^ \t]*:=)[A-Za-z0-9_./,:@%+=-]*))"""
                    r"(?:[ \t]+#.*)?[ \t]*")
#: A key file's path may begin with the bot's home.
_HOME = re.compile(r'~/|("?)\$(?:HOME|\{HOME\})/')
#: Why a value in no form ``_ALIKE`` takes may read otherwise: the first that applies.
_OTHERWISE = (("[\x00-\x1f]", "holds a control character, such as a carriage return, which a shell keeps"),
              ("[^\x00-\x7f]", "holds a character outside ASCII, such as a non-breaking space, outside quotes"),
              ("^[ \t]", "has a space after =, which ends the value in a shell"),
              (r"\$\(|`", "runs a command"),
              (r"\$", "names another value or a shell expansion"),
              (r"\\$", "is carried on to the next line"),
              (r"""^[^'"]*(['"])(?!.*\1)""", "opens a quote that its line does not close"),
              ("", "is written in a form a shell may read otherwise"))


#: A level line that sets at most the one name it begins with. With a space before ``=`` it sets none.
_PLAIN = re.compile(r"[ \t]*(?:#.*|(?:export +)?[A-Za-z_][A-Za-z0-9_]*[ \t]*=.*|export(?: +[A-Za-z_][A-Za-z0-9_]*)+[ \t]*"
                    r"|set [-+].*)?\r?")


def _may_set(line: str, name: str) -> bool:
    """Whether a level line may set ``name`` where ``dotenv.read`` does not
    see it: it sources another file, or sets the name after something else."""
    if line.lstrip().startswith("#") or re.match(rf"[ \t]*(export +)?{name}[ \t]*=", line):
        return False
    return bool(re.search(rf"(?:^|[;&|])[ \t]*(?:\.|source)[ \t]+\S|(?<![\w$]){name}=", line))


#: Where a shell reads in a file, or runs or exports what something gives it, also behind a word such as ``then``.
_READS_IN = re.compile(r"""(?:^|[;&|(){!]|\b(?:if|elif|while|until|then|do|else|command|builtin)\b)[ \t]*"""
                       r"""(?:(?:\\?\.|source|eval)[ \t]+\S|(?:export|declare|typeset)[ \t]+(?:-\S*[ \t]+)*["']?[$`])""")
#: One value and perhaps a comment, whatever words those have in them.
_ONE_VALUE = re.compile(r"[ \t]*(?:export +)?[A-Za-z_][A-Za-z0-9_]*=" + _ALIKE.pattern)


def _may_set_at_all(line: str, name: str) -> bool:
    """``_may_set``, or a line that reads in values in any other way, or that is no plain one and has ``name`` in it, as
    ``read`` has. For who would save a value because there is none: a needless "perhaps" costs less there than a lost value."""
    return _may_set(line, name) or not line.lstrip().startswith("#") and not _ONE_VALUE.fullmatch(line) and bool(
        _READS_IN.search(line) or not _PLAIN.fullmatch(line) and re.search(rf"\b{name}\b", line))


def _set_unseen(session: _Session, values: dict, name: str, may_set: Callable[[str, str], bool]) -> Answer | None:
    """``unknown`` when a level file cannot be read, or a line in one may set
    ``name`` where ``dotenv.read`` does not see it."""
    for path in getattr(values, "files", ()):
        lines = session.level(path)[1]
        if lines is None:
            return Answer("unknown", f"{path} is not text this check can read, and may set {name}")
        if any(may_set(line, name) for line in lines):
            return Answer("unknown", f"a line in {path} may set {name} in a form this check cannot read")
    return None


def _none(session: _Session, values: dict, name: str) -> Answer:
    """The answer for a name no level gives a value: ``missing``, a definite
    answer, only when every line of every level is one that cannot set it, or
    fleet.yaml, which wins over them, sets it empty."""
    if _in_fleet_yaml(values, name):
        return _missing(values[name], name)
    return (_set_unseen(session, values, name, lambda line, n: _may_set(line, n) or not _PLAIN.fullmatch(line))
            or _missing(values.get(name), name))


def _in_fleet_yaml(values: dict, name: str) -> bool:
    return getattr(values.get(name), "tier", "") in env_tiers.IN_FLEET_YAML


def _a_path(values: dict, name: str) -> Answer | None:
    """The answer for a key that ``secret_files:`` gives as the path of a file
    while its check takes the key itself: the path is no key, and is not sent."""
    if getattr(values.get(name), "tier", "") != env_tiers.YAML_FILE or name.endswith("_PATH"):
        return None
    return Answer("unknown", f"Not checked: secret_files: in fleet.yaml gives the bot the path of a file as {name}, "
                             "and this check takes the value itself")


def _bot_value(session: _Session, values: dict, name: str) -> str | Answer:
    """What the bot has for ``name``: its value, or the answer when it has
    none (``missing``) or what it has is not known here (``unknown``).

    ``values`` come from ``dotenv.read``, while the bot's session sources each
    level in a shell. A value is taken only in a form both read alike
    (``_ALIKE``), and a key file's path may begin with ``~/`` or ``$HOME/``.
    That shell exports what it reads, so a line needs no ``export``. What
    fleet.yaml gives is taken as it is: the composer quotes it, and no level
    wins over it."""
    res = values.get(name)
    if _in_fleet_yaml(values, name):
        if not res.value:
            return _none(session, values, name)
        if (not_a_key := _a_path(values, name)) is not None:
            return not_a_key
        if name.endswith("_PATH") and not os.path.isabs(res.value):
            return Answer("unknown", f"{name} is a relative path, read from the folder the bot runs in")
        return res.value
    if (unseen := _set_unseen(session, values, name, _may_set)) is not None:
        return unseen
    if unset(res):
        return _none(session, values, name)
    path = name.endswith("_PATH")
    if getattr(res, "path", None) is None:  # no level file to read it from
        return os.path.expanduser(res.value) if path else res.value
    line = session.level(res.path)[0].get(name, "")
    m = re.fullmatch(rf"[ \t]*(?:export +)?{name}=(.*)", line)
    if m is None:
        return Answer("unknown", f"{name} is not set as {name}=value on a line of its own")
    raw, home = m[1], ""
    if path and (h := _HOME.match(raw)):
        if "HOME" in values:
            return Answer("unknown", f"{name} begins with ~ or $HOME, which a level sets")
        raw, home = (h[1] or "") + raw[h.end():], str(Path.home()) + "/"
    alike = _ALIKE.fullmatch(raw)
    if alike is None:
        return Answer("unknown", f"{name} {next(why for rx, why in _OTHERWISE if re.search(rx, raw))}")
    value = home + next(g for g in alike.groups() if g is not None)
    if not value:
        return Answer("missing", f"the {res.tier} level sets {name} empty")
    if path and not os.path.isabs(value):
        return Answer("unknown", f"{name} is a relative path, read from the folder the bot runs in")
    return value


def _level(res) -> str:
    return res.tier if res is not None else ""


def _missing(res, name: str) -> Answer:
    """The answer for a value ``credentials.unset`` finds missing or empty:
    either way the bot has no key, so both read ``missing``."""
    if unset(res) == "missing":
        return Answer("missing", f"no level sets {name}")
    where = f"{res.tier}: in fleet.yaml" if res.tier in env_tiers.IN_FLEET_YAML else f"the {res.tier} level"
    return Answer("missing", f"{where} sets {name} empty")


def without_value(detail: str) -> set[str]:
    """The names that an answer says had no value when it was given, by the words of ``_missing``. A file that a value
    names and that could not be read is not one of them: there was a value then."""
    return {name for found in re.findall(r"\bno level sets (\w+)|\bsets (\w+) empty\b", detail) for name in found if name}


def _canonical(service: str, instance: str | None, short: str, per_instance: bool) -> str:
    if not per_instance:
        return short
    return ConnectorEntry(name=service).instance_prefix(instance or "default") + short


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
    optional = tuple(_optional(row))
    target = _Target(bot_id, decl.name, row.service, _level(res),
                     reads=(*(name for name, _short in reads), *optional), optional=optional)
    key = _bot_value(session, values, decl.name)
    if isinstance(key, Answer) and key.result == "missing":
        detail = key.detail
        if row.check.get("kind") == "github" and decl.name == "GITHUB_PAT" and not decl.origin.startswith("github_login/"):
            detail += _stray_github(values)
        target.answer = Answer("missing", detail)
        return target
    not_checked = Answer("unknown", f"Not checked: {row.not_checked}") if row.not_checked else _a_path(values, decl.name)
    if not_checked is not None:
        target.answer, target.checked = not_checked, False
        return target
    inputs: dict[str, str] = {}
    for name, short in [(decl.name, row.short), *reads,
                        *((n, n) for n in _optional(row) if not unset(values.get(n)))]:
        value = _bot_value(session, values, name)
        if isinstance(value, Answer):
            missing = value.result == "missing"  # only another value: the key's own returned above
            target.answer = Answer("unknown", f"{value.detail}, so {decl.name} "
                                              f"{'cannot be' if missing else 'was not'} tested",
                                   at_fault=name if missing else None)
            target.checked = _a_path(values, name) is None
            return target
        inputs[short] = value
    session.hold(res.value, inputs[row.short])
    check = row.check
    if check["kind"] == "github" and check.get("login") == "app":
        target.signature = ("github-app", inputs["GITHUB_APP_PRIVATE_KEY_PATH"],
                            inputs["GITHUB_APP_ID"], inputs["GITHUB_APP_INSTALLATION_ID"])
        target.run = lambda: _github_app(session, inputs["GITHUB_APP_ID"],
                                         inputs["GITHUB_APP_INSTALLATION_ID"],
                                         inputs["GITHUB_APP_PRIVATE_KEY_PATH"])
        target.hosts = _github_hosts(session)
        target.sent_to = target.hosts[:1]
    elif check["kind"] == "github":
        token = inputs[row.short]
        target.signature = ("github-token", token)
        target.run = lambda: _github_token(session, token)
        target.hosts = _github_hosts(session)
        target.sent_to = target.hosts[:1]
    else:
        target.signature = (row.service, row.short, tuple(sorted(inputs.items())))
        target.run = lambda: _http_check(session, row, inputs)
        # The address from the other values only: the key never names a host.
        others = {k: v for k, v in inputs.items() if k != row.short}
        target.hosts, target.sent_to = _row_hosts(check, others), _key_hosts(check, others)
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


def runs_without_token(bot) -> bool:
    """Whether a Telegram bot has no token by design, so nobody misses one."""
    return str(bot.env.get("EXPECT_NO_TOKEN", "")) == "1"


def _telegram_target(session: _Session, bot_id: str, bot, values: dict) -> tuple[str, _Target] | None:
    """The token the bot's channel runs with, and its target: the variable
    ``token_env`` names, as ``start-bot.sh`` exports it, else the token the
    channel's own ``.env`` holds, which the channel reads when none is
    exported."""
    handle = telegram_handle(bot)
    if handle is None or runs_without_token(bot):
        return None  # not a channel bot, or one that runs without a token by design
    name = bot.telegram.token_env or TELEGRAM_PLUGIN_TOKEN_VAR
    level = _level(values.get(name))
    token = _bot_value(session, values, name)
    if isinstance(token, Answer) and token.result == "unknown":
        target = _Target(bot_id, name, "telegram", level)
        not_a_key = _a_path(values, name)
        target.answer = not_a_key or Answer("unknown", f"{token.detail}, so it was not tested")
        target.checked = not_a_key is None
        return "", target
    missing = token if isinstance(token, Answer) else None
    if missing is not None:
        token = channel_token(bot)
        level = "channel" if token else level
    target = _Target(bot_id, name, "telegram", level)
    if token is None:
        # Unreadable is never empty: what it holds is not known (#2968).
        target.level = "channel"
        target.answer = Answer("unknown", f"{missing.detail}, and the channel's own .env cannot be read")
        return "", target
    if not token:
        target.answer = Answer("missing", f"{missing.detail}, and the channel's own .env holds no token")
        return "", target
    session.hold(token)
    expected = bot.telegram.handle
    target.signature = ("telegram", token, expected)
    target.run = lambda: _telegram_token(session, token, expected)
    target.hosts = target.sent_to = (_host(session.endpoints.telegram),)
    return token, target


def _uses_sign_in(bot, gh: str | None) -> bool:
    """A bot's GitHub projects clone and push through ``gh``'s credential
    helper, which the composer writes unless the bot's App serves all of
    github.com (``composer._compose_project_gitconfig`` and
    ``compose_bot_gitconfig``). So does one whose ``github`` line gives every
    owner this sign-in: an update writes that for a bot that may never use
    GitHub. A line that names it beside another login needs it, projects or not."""
    line = github_login.named(bot)
    if line is not None and not line.plain:
        return bool(gh) and line.has(github_login.COMPUTER)
    app = getattr(bot, "github_app", None) if line is None else None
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


def _manager_tiers(manager_values: dict) -> dict[str, str]:
    """What every fleet notification hands the alert sender: the manager's own
    level values."""
    from .recording_alerts import _TIER_KEYS

    return {key: manager_values[key].value for key in _TIER_KEYS
            if manager_values.get(key) is not None}


def _alert_route(session: _Session, fleet, telegram: dict[str, tuple[str, Answer | None]],
                 manager_values: dict) -> AlertRoute | None:
    """The chat the fleet's alerts go to, the bot that sends them, and whether
    it can see the chat. A declared pair, the ``fleet_pulse`` escalation pair
    and then the manager's tier pair, is tested as declared (#542, #1771).
    Otherwise the sender is the first bot ``fleet_alert_sender`` could pick
    whose token works (#3127), so a broken token cannot silence the message
    about itself; the key check's own messages go out as that bot."""
    tiers = _manager_tiers(manager_values)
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


def ask(targets) -> None:
    """Send each distinct request of ``targets`` once, at the same time, and keep the answer in each of them that it
    is for. So the cuts of one plan (``FleetPlan.only``) can be asked together and then run one by one."""
    from concurrent.futures import ThreadPoolExecutor

    waiting = [target for target in targets if target.pending]

    def run(target: _Target) -> Answer:
        try:
            return target.run()
        except Exception as exc:  # noqa: BLE001 - one broken check never stops the rest
            return Answer("unknown", f"the check failed ({type(exc).__name__})")
    jobs = {target.signature: target for target in waiting}
    with ThreadPoolExecutor(max_workers=_WORKERS) as pool:
        answers = dict(zip(jobs, pool.map(run, jobs.values())))
    for target in waiting:
        target.answer = answers[target.signature]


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
    whole: bool = True
    #: What each bot declares that it needs (``credentials.Declared``): names, no value.
    needs: dict[str, list] = field(default_factory=dict, repr=False)
    #: The other key that a bot has in the place of one it lacks (``Row.either``), by bot and that one's name.
    instead: dict[tuple[str, str], str] = field(default_factory=dict, repr=False)
    #: The same for a bot that has neither. The other one's row says so, and this one has none.
    neither: dict[tuple[str, str], str] = field(default_factory=dict, repr=False)

    @property
    def reads(self) -> dict[str, set[str]]:
        """The names of the values each bot uses: those it declares, and those the check of one of them reads."""
        names = {bot: {need.name for need in needs} for bot, needs in self.needs.items()}
        for target in self.targets:
            names[target.bot].update(target.reads)
        return names

    def only(self, name: str, bots) -> FleetPlan:
        """This plan cut to what the value ``name`` can change for ``bots``: its
        own test, and that of each key whose check reads it. For a bot with
        neither key of a pair, the other one's row is the answer for both. The
        alert chat is not asked; the run's messages go where every fleet
        notification goes."""
        def of_it(others: dict) -> dict:
            return {who: other for who, other in others.items() if who[0] in bots and who[1] == name}

        neither = of_it(self.neither)
        main = {(t.bot, t.part_of or t.key) for t in self.targets
                if t.bot in bots and (name in (t.key, *t.reads) or t.key == neither.get((t.bot, name)))}
        return replace(self, whole=False, instead=of_it(self.instead), neither=neither, targets=[
            t for t in self.targets if (t.bot, t.part_of or t.key) in main])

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
        session, fleet, targets = self.session, self.fleet, self.targets
        ask(targets)
        by_key = {(t.bot, t.key): t for t in targets}
        results = []
        for target in targets:
            answer = target.answer
            if target.part_of is not None and answer is None:
                answer = by_key[(target.bot, target.part_of)].answer
                if answer is not None and answer.at_fault not in (None, target.key):
                    answer = Answer(answer.result, answer.detail)  # the fault is another value's
            answer = answer or Answer("unknown", "the check gave no answer")
            results.append(KeyResult(target.bot, target.key, target.service, target.level,
                                     answer.result, answer.detail, answer.at_fault,
                                     target.checked, target.part_of, answer.choices))
        telegram = {bot: (token, t.answer) for bot, (token, t) in self.telegram.items()}
        route = (_alert_route(session, fleet, telegram, self.manager_values) if self.whole
                 else AlertRoute("", None, _manager_tiers(self.manager_values)))
        if route is not None and route.answer is not None:
            answer = route.answer
            detail = f"sent as {route.sender}: {answer.detail}" if route.sender else answer.detail
            results.append(KeyResult(fleet.manager, ALERT_CHAT, "telegram", "computer", answer.result,
                                     detail, answer.at_fault))
        return FleetCheck(tuple(results), route, session.requests, time.monotonic() - self.started,
                          self.whole, self.instead, self.neither)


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
    cannot: either way its keys would read as needing nothing (#2968). A tool
    that cannot be read is one row that says so, beside the bot's other keys.
    """
    started = time.monotonic()
    # The installed gh: a bot's own tools/gh answers with the bot's login.
    session = _Session(endpoints, tool_resolve.installed_program("gh") if gh is _FIND else gh)
    table = load_table(paths.base_library) if table is None else table

    targets: list[_Target] = []
    instead: dict[tuple[str, str], str] = {}
    neither: dict[tuple[str, str], str] = {}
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
            if kind in ("git_credentials", "github_login"):
                its = "github" if kind == "github_login" else decl.origin
                row = Row(its, decl.name, False, {"kind": "github", "login": "token"})
            else:
                row = _row_for(table, service, decl.name, decl.instance)
            if row is not None and row.either and unset(values.get(decl.name)) and (
                    row.either in seen or not unset(values.get(row.either))):
                (neither if unset(values.get(row.either)) else instead)[bot_id, decl.name] = row.either
                continue  # the bot has the other key, or is told once that it has neither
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
                                           answer=_none(session, values, decl.name) if unset(res) else None))
            elif row is None:
                answer = _none(session, values, decl.name) if unset(res) else \
                    Answer("unknown", "Not checked: no check is written for this key")
                bot_targets.append(_Target(bot_id, decl.name, service, _level(res),
                                           answer=answer, checked=False))
            else:
                bot_targets.append(_service_target(session, bot_id, decl, row, reads, values))
        if _uses_sign_in(bot, session.gh):
            bot_targets.append(_Target(bot_id, SIGN_IN, "github", "computer", ("gh-sign-in",),
                                       run=lambda: _gh_sign_in(session),
                                       hosts=_github_hosts(session)))
        bot_targets += [_Target(bot_id, f"tool {tool}", tool, TOOL_FILE,
                                answer=Answer("unknown", f"which keys it reads is not known: {why}"))
                        for tool, why in getattr(declarations, "unread", {}).items()]
        targets.extend(bot_targets)
    manager_values = read[fleet.manager][1] if fleet.manager in read else {}
    # The fleet's notifications go where the manager's four levels say, whatever fleet.yaml gives its session.
    manager_values = getattr(manager_values, "levels", manager_values)
    return FleetPlan(session, fleet, targets, telegram_targets, manager_values, started,
                     needs={bot_id: read[bot_id][0] for bot_id in fleet.bots}, instead=instead, neither=neither)


def check_fleet(paths, fleet, **kwargs) -> FleetCheck:
    """Test every key the fleet's bots need, each distinct request once, and
    the alert chat, whose row is the manager's: ``plan_fleet`` (whose keyword
    arguments it takes), then its run. Raises as ``plan_fleet`` does, before
    any request is sent."""
    return plan_fleet(paths, fleet, **kwargs).run()
