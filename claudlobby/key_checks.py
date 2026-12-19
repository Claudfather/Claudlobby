"""The one module that contacts a provider to test a key (#3400).

Everything that decides whether a key works is here: the table of checks in
``key_checks.yaml`` and its five kinds of request (``http``, ``graphql``,
``google``, ``snowflake`` and ``github``), each bot's Telegram token, the provider status pages, and the
choice of the bot that sends the fleet's alerts. ``key_problems`` records what this module
answers and decides who hears about it; ``credential_check`` runs both.

**Six results, one meaning each.**

- ``works``: the provider accepted the key for the operation the bot needs.
- ``rejected``: the provider said the key is not valid.
- ``lacks_permission``: the key is valid but cannot do what is needed.
- ``missing``: no level supplies a value, or the value is empty.
- ``no_answer``: a timeout, a 429, a 5xx, or an open incident at the provider.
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
from fnmatch import fnmatchcase
from functools import lru_cache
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

import yaml

from . import dotenv, env_tiers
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
#: Requests in flight at once.
_WORKERS = 4
_BODY_LIMIT = 1_000_000
#: The name every request gives, as Printify and Snowflake require of a client.
_AGENT = "claudlobby-key-check/1"
#: What a ``key_checks.yaml`` row's request can be.
KINDS = frozenset({"http", "graphql", "google", "snowflake", "github"})
_DEGRADED = frozenset({"degraded_performance", "partial_outage", "major_outage",
                       "under_maintenance"})
_SEARCH_PATH = "/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin:/usr/local/bin"
#: ``check_fleet``'s default for ``gh``: look for it on the search path.
_FIND = object()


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
    #: What the key reaches, where the row asks for it (``choices``), so nobody
    #: is asked for a value the provider can list. Passed on, never stored.
    choices: tuple[dict, ...] = ()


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
    #: ``Answer.choices``: passed on to the caller, never stored.
    choices: tuple[dict, ...] = ()

    @property
    def label(self) -> str:
        return {SIGN_IN: SIGN_IN_LABEL, ALERT_CHAT: ALERT_CHAT_LABEL}.get(self.key, self.key)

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
    #: Why the key has no check, for a row that has none.
    not_checked: str = ""
    #: The other key a bot can have in this one's place.
    either: str = ""


def load_table() -> dict[str, dict[str, Row]]:
    """The table, by service and by each key's own short name."""
    raw = yaml.safe_load(TABLE.read_text()) or {}
    table: dict[str, dict[str, Row]] = {}
    for service, keys in raw.items():
        for short, spec in (keys or {}).items():
            check = dict(spec.get("check") or {})
            why = " ".join(str(spec.get("not_checked") or "").split())
            if bool(check) == bool(why) or (check and check.get("kind") not in KINDS):
                raise ValueError(f"{TABLE}: {service}.{short} needs a check of a known kind, "
                                 "or the reason it has none")
            table.setdefault(service, {})[short] = Row(service, short, bool(spec.get("per_instance")),
                                                       check, why, str(spec.get("either") or ""))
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
        sent = {"User-Agent": _AGENT, **{k: v for k, v in (headers or {}).items() if v}}
        request = urllib.request.Request(url, data=body, method=method, headers=sent)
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
            return self.refusal("lacks_permission",
                                f"HTTP {status}{said}: the key is valid but may not do this", page)
        for code, name in (wrong_value or {}).items():
            if int(code) == status:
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
    """The values the check reads where a level sets them (``${NAME:-default}``)."""
    return [m[1] for m in _VALUE.finditer(str(row.check)) if m[2] is not None]


def _placeholders(row: Row) -> list[str]:
    """The other values the check needs. One with a default is not needed:
    ``_optional`` names it, and it is read where a level sets it."""
    text = " ".join([str(row.check.get("request") or ""),
                     *map(str, (row.check.get("send") or {}).values()),
                     *map(str, (row.check.get("form") or {}).values())])
    names = [*re.findall(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}", text), *row.check.get("reads", [])]
    return list(dict.fromkeys(n for n in names if n != row.short))


def _http_check(session: _Session, row: Row, values: dict[str, str]) -> Answer:
    if isinstance(row.check["request"], dict):
        return _each_region(session, row, values)
    sign = {"google": _google, "snowflake": _snowflake}.get(row.check["kind"])
    if sign is not None:
        return sign(session, row, values)
    check = row.check
    method, _, url = str(check["request"]).partition(" ")
    url = _expand(url.strip(), values)
    headers = {k: _expand(str(v), values) for k, v in (check.get("send") or {}).items()}
    body = _body(check, headers, values)
    for name, allowed in (check.get("only") or {}).items():
        if values.get(name, allowed[0]).rstrip("/") not in allowed:
            return Answer("unknown", f"{name} may only be {' or '.join(allowed)}, so the key was not sent",
                          at_fault=name)
    if check["kind"] == "graphql":
        headers.setdefault("Content-Type", "application/json")
        body = json.dumps({"query": check["query"]}).encode()
    reply = session.fetch(method.upper() or "GET", url, headers, body)
    host = urllib.parse.urlsplit(url).hostname or "the provider"
    page = check.get("status_page")
    answer = _judge(session, check, reply, page)
    if answer is not None:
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
        return _reached(check, reply, host)
    return Answer("works", f"HTTP {reply.status} from {host}")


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


def _judge(session: _Session, check: dict, reply: _Reply, page: dict | None) -> Answer | None:
    """The answer to a reply that did not succeed, or None for one that did:
    by the provider's own error code where the row says what the code means,
    else by the HTTP status."""
    status, said = reply.status, ""
    if check.get("error") and status is not None and status != 429 and status < 500:
        doc = reply.json()
        if not isinstance(doc, (dict, list)):
            # A proxy or a captive portal can answer in the provider's place.
            return Answer("unknown", f"HTTP {status}, and not in the provider's own format")
        code = _at(doc, check["error"])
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
                           wrong_value=check.get("wrong_value"), said=said)


def _reached(check: dict, reply: _Reply, host: str) -> Answer:
    """What an accepted key reaches. A key that reaches nothing cannot do what
    the bot needs, as a GitHub token that reaches no repository cannot."""
    (what, path), = check["reaches"].items()
    doc = reply.json()
    items = [] if doc == {} else _at(doc, path)  # Google leaves an empty list out
    if not isinstance(items, list):
        return Answer("unknown", f"HTTP {reply.status} from {host}, with no list of {what}")
    if not items:
        return Answer("lacks_permission", f"{host} accepts the key, but it reaches no {what}")
    fields = check.get("choices") or ()
    return Answer("works", f"HTTP {reply.status} from {host}", choices=tuple(
        {name: item.get(name) for name in fields} for item in items if fields and isinstance(item, dict)))


def _each_region(session: _Session, row: Row, values: dict[str, str]) -> Answer:
    """Ask a provider's regions in turn until one accepts the key, which
    settles the region. A key lives in one region and the others refuse it, so
    it is ``rejected`` only when every region refuses it."""
    answers = []
    for region, request in row.check["request"].items():
        answer = _http_check(session, replace(row, check={**row.check, "request": request}), values)
        if answer.result == "works":
            return replace(answer, detail=f"{answer.detail}, the {region} region",
                           choices=tuple({**choice, "region": region} for choice in answer.choices))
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
    reply = session.fetch(method, url, {"Content-Type": "application/x-www-form-urlencoded"}, urllib.parse.urlencode(
        {"grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer", "assertion": jwt}).encode())
    doc = reply.json()
    if "reasonable timeframe" in str(_at(doc, "error_description")):
        return Answer("unknown", "Google refused the time in the signed request: this computer's clock is wrong")
    answer = _judge(session, {"error": "error", "codes": _GOOGLE_REFUSALS}, reply, None)
    if answer is not None:
        return replace(answer, detail=f"Google, asking for an access token: {answer.detail}")
    token = _at(doc, "access_token")
    if not isinstance(token, str) or not token:
        return Answer("unknown", "Google's answer to the token request holds no token")
    return _bearer_check(session, row, values, token)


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
    if "ENCRYPTED" in pem or "-----BEGIN" not in pem:
        return Answer("unknown", f"{what} is encrypted with a passphrase, so it cannot be tested" if "ENCRYPTED" in pem
                      else f"{what} is not in PEM form, so it cannot be tested")
    public, failed = _openssl(["pkey", "-pubout", "-outform", "DER"], pem.encode(), what)
    if failed is not None:
        return failed
    # The account without a locator's region, in capitals, as Snowflake asks.
    subject = f"{values['SNOWFLAKE_ACCOUNT'].partition('.')[0]}.{values['SNOWFLAKE_USER']}".upper()
    fingerprint = base64.b64encode(hashlib.sha256(public).digest()).decode()
    # Snowflake refuses a token issued more than a minute ago, so none is back-dated.
    now = int(time.time())
    jwt, failed = _jwt({"iss": f"{subject}.SHA256:{fingerprint}", "sub": subject, "iat": now, "exp": now + 600},
                       pem, what)
    if failed is not None:
        return failed
    # A host name holds no underscore; Snowflake takes a hyphen in its place.
    host = values["SNOWFLAKE_ACCOUNT"].replace("_", "-")
    answer = _bearer_check(session, row, {**values, "SNOWFLAKE_ACCOUNT": host}, jwt)
    if "(394302)" in answer.detail:
        return Answer("unknown", "Snowflake refused the time in the signed token: this computer's clock is wrong")
    return answer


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
    if proc.returncode or not proc.stdout:
        return b"", Answer("rejected", f"openssl cannot sign with {what}: it is not an RSA private key")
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
    now = int(time.time())
    jwt, failed = _jwt({"iat": now - 60, "exp": now + 540, "iss": int(app_id)}, path,
                       "the file GITHUB_APP_PRIVATE_KEY_PATH names")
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


def _gh_executable() -> str | None:
    return shutil.which("gh", path=os.pathsep.join([os.environ.get("PATH", ""), _SEARCH_PATH]))


def _gh_sign_in(session: _Session) -> Answer:
    """``gh auth token``, tested as a personal token. A signed-out ``gh``
    is ``missing``; a sign-in a scheduled job cannot read, such as one in a
    locked Mac keychain, is ``unknown`` and says so."""
    try:
        proc = subprocess.run([session.gh, "auth", "token", "--hostname", "github.com"],
                              capture_output=True, text=True, timeout=TIMEOUT_S, check=False)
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


def _level(res) -> str:
    return res.tier if res is not None else ""


def _missing(res, name: str) -> Answer:
    if res is None:
        return Answer("missing", f"no level sets {name}")
    return Answer("missing", f"the {res.tier} level sets {name} empty")


def _set(values: dict, name: str) -> bool:
    return values.get(name) is not None and bool(values[name].value)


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
    if res is None or not res.value:
        detail = _missing(res, decl.name).detail
        if row.check.get("kind") == "github" and decl.name == "GITHUB_PAT":
            detail += _stray_github(values)
        target.answer = Answer("missing", detail)
        return target
    if row.not_checked:
        target.answer, target.checked = Answer("unknown", f"Not checked: {row.not_checked}"), False
        return target
    inputs = {row.short: res.value}
    for name, short in reads:
        other = values.get(name)
        if other is None or not other.value:
            target.answer = Answer("unknown", f"{_missing(other, name).detail}, so {decl.name} "
                                              "cannot be tested", at_fault=name)
            return target
        inputs[short] = other.value
    inputs.update({name: values[name].value for name in _optional(row) if _set(values, name)})
    session.hold(res.value)
    check = row.check
    if check["kind"] == "github" and check.get("login") == "app":
        target.signature = ("github-app", inputs["GITHUB_APP_PRIVATE_KEY_PATH"],
                            inputs["GITHUB_APP_ID"], inputs["GITHUB_APP_INSTALLATION_ID"])
        target.run = lambda: _github_app(session, inputs["GITHUB_APP_ID"],
                                         inputs["GITHUB_APP_INSTALLATION_ID"],
                                         inputs["GITHUB_APP_PRIVATE_KEY_PATH"])
    elif check["kind"] == "github":
        target.signature = ("github-token", res.value)
        target.run = lambda: _github_token(session, res.value)
    else:
        target.signature = (row.service, row.short, tuple(sorted(inputs.items())))
        target.run = lambda: _http_check(session, row, inputs)
    return target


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
    token, level = (res.value, res.tier) if res is not None and res.value else ("", _level(res))
    if not token:
        token = _channel_token(str(Path.home() / telegram_channel_rel(handle)))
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
    pulse = fleet.fleet_pulse
    token: str | None = ""
    if pulse is not None and pulse.escalation_chat_id:
        chat, state_dir, source = str(pulse.escalation_chat_id), pulse.escalation_state_dir, "escalation"
    elif tiers.get("TELEGRAM_GROUP_CHAT_ID") and tiers.get("TELEGRAM_STATE_DIR"):
        chat, state_dir, source = tiers["TELEGRAM_GROUP_CHAT_ID"], tiers["TELEGRAM_STATE_DIR"], "tiers"
        token = tiers.get(TELEGRAM_PLUGIN_TOKEN_VAR, "")
    else:
        chat = _own_chat(fleet, fleet.bots[fleet.manager])
        if not chat:
            return None  # no chat anywhere: there is nothing to send to
        fit, _why = alert_sender_candidates(fleet, chat)
        for bot_id, state_dir in fit:
            token, answer = telegram.get(bot_id, ("", None))
            if token and answer is not None and answer.result == "works":
                chosen = {"TELEGRAM_GROUP_CHAT_ID": chat, "TELEGRAM_STATE_DIR": state_dir,
                          TELEGRAM_PLUGIN_TOKEN_VAR: token}
                return AlertRoute(chat, bot_id, chosen, _telegram_chat(session, token, chat))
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


def check_fleet(paths, fleet, *, endpoints: Endpoints = Endpoints(),
                table: dict[str, dict[str, Row]] | None = None,
                resolve: Callable = env_tiers.resolve, gh: str | None | object = _FIND) -> FleetCheck:
    """Test every key the fleet's bots need, each distinct request once, and
    the alert chat, whose row is the manager's.

    Raises ``credentials.DeclarationsUnreadable`` when a bot's declarations
    cannot be read and ``env_tiers.ResolverUnavailable`` when its levels
    cannot: either way its keys would read as needing nothing (#2968).
    """
    from concurrent.futures import ThreadPoolExecutor

    from .credentials import declared_by_bot

    started = time.monotonic()
    session = _Session(endpoints, _gh_executable() if gh is _FIND else gh)
    table = load_table() if table is None else table
    names = sorted(fleet.bots)

    def read_bot(bot_id):
        # Each bot's levels come from one run of the runtime's resolver: run
        # them side by side, not one after another.
        return (declared_by_bot(bot_id, fleet.bots[bot_id], paths),
                resolve(paths, bot_name=bot_id, fleet_name=fleet.name))

    targets: list[_Target] = []
    telegram_targets: dict[str, tuple[str, _Target]] = {}
    with ThreadPoolExecutor(max_workers=_WORKERS) as pool:
        read = dict(zip(names, pool.map(read_bot, names)))
    for bot_id in names:
        bot = fleet.bots[bot_id]
        declarations, values = read[bot_id]
        declared = {d.name for d in declarations}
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
            if row is not None and row.either and not _set(values, decl.name) and (
                    row.either in seen or _set(values, row.either)):
                continue  # the bot has the other key, or is told once that it has neither
            reads = _read_names(row, decl, declared) if row else []
            planned.append((decl, service, row, reads))
            for name, _short in reads:
                covered.setdefault(name, decl.name)
        for decl, service, row, reads in planned:
            res = values.get(decl.name)
            if decl.name in covered:
                # Tested by the key whose check reads it (the App's ID under
                # its private key): it takes that answer and opens no problem.
                bot_targets.append(_Target(bot_id, decl.name, service, _level(res),
                                           part_of=covered[decl.name], answer=None
                                           if res is not None and res.value else _missing(res, decl.name)))
            elif row is None:
                answer = _missing(res, decl.name) if res is None or not res.value else \
                    Answer("unknown", "Not checked: no check is written for this key")
                bot_targets.append(_Target(bot_id, decl.name, service, _level(res),
                                           answer=answer, checked=False))
            else:
                bot_targets.append(_service_target(session, bot_id, decl, row, reads, values))
        if _uses_sign_in(bot, session.gh):
            bot_targets.append(_Target(bot_id, SIGN_IN, "github", "computer", ("gh-sign-in",),
                                       run=lambda: _gh_sign_in(session)))
        targets.extend(bot_targets)

    answers: dict[tuple, Answer] = {}
    jobs = {t.signature: t.run for t in targets if t.run is not None and t.answer is None}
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
                                 target.checked, target.part_of, answer.choices))
    telegram = {bot: (token, t.answer or answers.get(t.signature))
                for bot, (token, t) in telegram_targets.items()}
    route = _alert_route(session, fleet, telegram, read[fleet.manager][1] if fleet.manager in read else {})
    if route is not None and route.answer is not None:
        answer = route.answer
        detail = f"sent as {route.sender}: {answer.detail}" if route.sender else answer.detail
        results.append(KeyResult(fleet.manager, ALERT_CHAT, "telegram", "computer", answer.result,
                                 detail, answer.at_fault))
    return FleetCheck(tuple(results), route, session.requests, time.monotonic() - started)
