"""How each service's keys are tested (#3400, part 2d): the ``check`` in its ``connector.yaml``.

The rows are the shipped ones, with every provider address sent to the local
fake of ``tests/test_key_checks.py`` instead, so what is tested is the request
each row makes and how it reads each answer its provider documents. Every key
is an obviously fake placeholder or is made here for the test, and no real
provider is contacted.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import re
import shlex
import shutil
import subprocess
from types import SimpleNamespace
import urllib.parse

import pytest

from claudlobby import connectors, key_checks as kc, key_problems
from claudlobby.config import FleetConfig
from tests.conftest import make_paths
from tests.fixtures.fake_provider import LIBRARY, decl, endpoints, fake  # noqa: F401
from tests.test_key_checks import estate, one  # noqa: F401

REPO = Path(__file__).resolve().parent.parent
MARK = "LEAKMARK5d2b8e"
TOKEN = f"not-a-real-key-{MARK}"

#: Where the fake answers for a provider's host.
GOOGLE_TOKEN = "/oauth2.googleapis.com/token"


def shipped(base: str) -> dict:
    """The shipped table with every provider address moved to the fake."""
    def moved(value, key=None):
        if isinstance(value, dict):
            return {k: moved(v, k) for k, v in value.items()}
        if isinstance(value, list):
            return [moved(v) for v in value]
        return value.replace("https://", f"{base}/") if isinstance(value, str) and key != "scope" else value
    return {service: {short: kc.Row(row.service, row.short, row.per_instance, moved(row.check),
                                    row.not_checked, row.either) for short, row in rows.items()}
            for service, rows in kc.load_table(LIBRARY).items()}


@dataclass(frozen=True)
class Case:
    """One key: what the bot's levels hold, the request its row makes, the
    answer that works, and the answers its provider documents for the rest,
    as (HTTP status, body, the result they mean)."""

    service: str
    key: str
    path: str
    works: object
    answers: tuple
    method: str = "GET"
    others: dict = field(default_factory=dict)
    sends: dict = field(default_factory=dict)
    short: str = ""


def graph_error(code):
    return {"error": {"message": "no", "type": "OAuthException", "code": code}}


def google_error(reason, status=403):
    return {"error": {"code": status, "message": "no", "errors": [{"reason": reason}]}}


def typed(kind, where="type"):
    return {"errors": [{"message": "no", "extensions": {where: kind}}]}


META = ((400, graph_error(190), "rejected"), (400, graph_error(102), "rejected"),
        (400, graph_error(10), "lacks_permission"), (403, graph_error(200), "lacks_permission"),
        (400, graph_error(17), "no_answer"), (400, graph_error(80004), "no_answer"),
        (400, graph_error(100), "unknown"))

CASES = [
    Case("gitguardian", "GITGUARDIAN_API_KEY", "/api.gitguardian.com/v1/incidents/secrets?per_page=1", [], (
        (401, {"detail": "Invalid API key."}, "rejected"),
        (403, {"detail": "Permission denied"}, "lacks_permission"),
        (404, {"detail": "Not found."}, "unknown")),
        sends={"authorization": f"Token {TOKEN}"}),
    Case("google-analytics", "GA4_SA_KEY_PATH", "/analyticsadmin.googleapis.com/v1beta/accountSummaries?pageSize=1",
         {"accountSummaries": [{"name": "accountSummaries/1"}]}, (
             (403, {"error": {"code": 403, "status": "PERMISSION_DENIED"}}, "lacks_permission"),
             (200, {}, "lacks_permission"),
             (401, {"error": {"code": 401, "status": "UNAUTHENTICATED"}}, "rejected")),
         sends={"authorization": "Bearer not-a-real-access-token"}),
    Case("google-search-console", "GSC_SA_KEY_PATH", "/www.googleapis.com/webmasters/v3/sites",
         {"siteEntry": [{"siteUrl": "https://example.com/"}]}, (
             (403, google_error("insufficientPermissions"), "lacks_permission"),
             (403, google_error("quotaExceeded"), "no_answer"),
             *((403, google_error(reason), "no_answer") for reason in (
                 "limitExceeded", "concurrentLimitExceeded", "servingLimitExceeded",
                 "variableTermLimitExceeded", "variableTermExpiredDailyExceeded")),
             (403, google_error("forbidden"), "unknown"),
             (403, {"error": {"code": 403, "message": "no"}}, "unknown"),
             (200, {}, "lacks_permission"),
             (401, google_error("authError", 401), "rejected")),
         sends={"authorization": "Bearer not-a-real-access-token"}),
    Case("gws", "GOOGLE_OAUTH_CLIENT_SECRET", GOOGLE_TOKEN, None, (
        (400, {"error": "invalid_grant", "error_description": "Bad Request"}, "works"),
        (401, {"error": "invalid_client"}, "rejected"),
        (400, {"error": "unauthorized_client"}, "rejected"),
        (400, {"error": "invalid_request"}, "unknown")),
        method="POST", others={"GOOGLE_OAUTH_CLIENT_ID": "not-a-real-client"}),
    Case("homeassistant", "HA_TOKEN", "/ha/api/states", [{"entity_id": "sun.sun"}], (
        (401, "401: Unauthorized", "rejected"),
        (403, "403: Forbidden", "unknown")),
        others={"HA_URL": "{base}/ha/"}, sends={"authorization": f"Bearer {TOKEN}"}),
    Case("linear", "LINEAR_API_KEY", "/api.linear.app/graphql", {"data": {"issues": {"nodes": []}}}, (
        (400, typed("authentication error"), "rejected"),
        (200, typed("forbidden"), "lacks_permission"),
        (400, typed("ratelimited"), "no_answer"),
        (200, typed("graphql error"), "unknown"),
        (200, {"errors": [{"message": "no"}]}, "unknown"),
        (200, {"data": None}, "no_answer")),
        method="POST", sends={"authorization": TOKEN}, short="API_KEY"),
    Case("meta-ads", "META_ACCESS_TOKEN", "/graph.facebook.com/v27.0/me/adaccounts?fields=id&limit=1",
         {"data": [{"id": "act_1"}]}, (*META, (200, {"data": []}, "lacks_permission")),
         sends={"authorization": f"Bearer {TOKEN}"}),
    Case("meta-business", "INSTAGRAM_ACCESS_TOKEN", "/graph.facebook.com/v27.0/1000000/media?fields=id&limit=1",
         {"data": []}, META, others={"INSTAGRAM_BUSINESS_ACCOUNT_ID": "1000000"},
         sends={"authorization": f"Bearer {TOKEN}"}),
    Case("neon", "NEON_API_KEY", "/console.neon.tech/api/v2/projects?limit=1", {"projects": []}, (
        (400, {"code": "", "message": "org_id is required, you can find it on your organization settings page"},
         "works"),
        (401, {"code": "", "message": "authentication failed"}, "rejected"),
        (403, {"code": "", "message": "not allowed"}, "unknown"),
        (400, {"code": "", "message": "something else"}, "unknown")),
        sends={"authorization": f"Bearer {TOKEN}"}),
    Case("notion", "NOTION_TOKEN", "/api.notion.com/v1/search", {"object": "list", "results": [{"id": "1"}]}, (
        (401, {"object": "error", "code": "unauthorized"}, "rejected"),
        (403, {"object": "error", "code": "restricted_resource"}, "lacks_permission"),
        (200, {"object": "list", "results": []}, "unknown"),
        (400, {"object": "error", "code": "validation_error"}, "unknown")),
        method="POST", sends={"authorization": f"Bearer {TOKEN}", "notion-version": "2026-12-01"}, short="TOKEN"),
    Case("posthog", "POSTHOG_API_KEY", "/us.posthog.com/api/projects/", {"results": [{"id": 7, "name": "Example"}]}, (
        (401, {"code": "invalid_personal_api_key", "detail": "Invalid personal API key."}, "rejected"),
        (403, {"code": "permission_denied", "detail": "API key missing required scope 'project:read'"},
         "lacks_permission"),
        (403, {"code": "permission_denied", "detail": "Something else."}, "unknown"),
        (200, {"results": []}, "lacks_permission")),
        sends={"authorization": f"Bearer {TOKEN}"}),
    Case("printify", "PRINTIFY_API_KEY", "/api.printify.com/v1/shops/12/products.json?limit=1", {"data": []}, (
        (401, {"error": "Unauthenticated."}, "rejected"),
        (403, {"error": "Forbidden"}, "lacks_permission"),
        (404, {"error": "Not found"}, "works")),
        others={"PRINTIFY_SHOP_ID": "12"}, sends={"authorization": f"Bearer {TOKEN}"}),
    Case("sentry", "SENTRY_ACCESS_TOKEN", "/sentry.io/api/0/organizations/example-org/issues/?limit=1", [], (
        (401, {"detail": "Invalid token"}, "rejected"),
        (403, {"detail": "You do not have permission to perform this action."}, "lacks_permission"),
        # The person behind the token has to sign in again: nothing about the token.
        (401, {"detail": {"code": "sso-required", "message": "Must login via SSO", "extra": {}}}, "unknown"),
        # The organization's short name is wrong, not the token.
        (404, {"detail": "The requested resource does not exist"}, "works"),
        # A name no organization has: sentry.io answers before it reads the token.
        (404, "", "unknown")),
        others={"SENTRY_ORG": "example-org"}, sends={"authorization": f"Bearer {TOKEN}"}),
    Case("shopify", "SHOPIFY_ACCESS_TOKEN", "/example.myshopify.com/admin/api/2026-10/graphql.json",
         {"data": {"products": {"nodes": []}}}, (
             (401, {"errors": "[API] Invalid API key or access token"}, "rejected"),
             (200, typed("ACCESS_DENIED", "code"), "lacks_permission"),
             (200, typed("THROTTLED", "code"), "no_answer"),
             (200, typed("SHOP_INACTIVE", "code"), "unknown"),
             (403, {"errors": "Forbidden"}, "unknown"),
             (402, {"errors": "Payment required"}, "unknown")),
         method="POST", others={"SHOPIFY_STORE_DOMAIN": "example.myshopify.com"},
         sends={"x-shopify-access-token": TOKEN}),
    Case("slack", "SLACK_TOKEN", "/slack.com/api/conversations.list?limit=1", {"ok": True, "channels": []}, (
        (200, {"ok": False, "error": "invalid_auth"}, "rejected"),
        (200, {"ok": False, "error": "token_revoked"}, "rejected"),
        (200, {"ok": False, "error": "missing_scope", "needed": "channels:read"}, "lacks_permission"),
        (200, {"ok": False, "error": "fatal_error"}, "no_answer"),
        (200, {"ok": False, "error": "a_new_error"}, "unknown")),
        sends={"authorization": f"Bearer {TOKEN}"}),
    *(Case("snowflake", key, "/example-account-1.snowflakecomputing.com/api/v2/databases?showLimit=1",
           [{"name": "EXAMPLE"}], (
               (401, {"code": "390144", "message": "JWT token is invalid."}, "rejected"),
               (401, {"code": "394304", "message": "no"}, "unknown"),
               (401, {"code": "390186", "message": "Role not granted."}, "unknown"),
               (200, [], "lacks_permission")),
           others={"SNOWFLAKE_ACCOUNT": "example-account_1", "SNOWFLAKE_USER": "example_bot"},
           sends={"x-snowflake-authorization-token-type": "KEYPAIR_JWT"})
      for key in ("SNOWFLAKE_PRIVATE_KEY_PATH", "SNOWFLAKE_PRIVATE_KEY")),
]
BY_KEY = {case.key: case for case in CASES}
each_key = pytest.mark.parametrize("case", CASES, ids=lambda c: c.key)


@pytest.fixture(scope="module")
def pem(tmp_path_factory) -> Path:
    """A private key made for this run alone."""
    path = tmp_path_factory.mktemp("keys") / "key.pem"
    subprocess.run(["openssl", "genrsa", "-out", str(path), "2048"], check=True, capture_output=True)
    return path


@pytest.fixture
def google_file(pem, tmp_path) -> Path:
    path = tmp_path / "service-account.json"
    path.write_text(json.dumps({"type": "service_account", "private_key": pem.read_text(),
                                "client_email": "someone@example.iam.gserviceaccount.com"}))
    return path


@pytest.fixture
def service(estate, fake, pem, google_file):  # noqa: F811
    """Give the manager one service's key, and check it with its shipped row."""
    estate.table = shipped(fake.base)
    fake.on("POST", GOOGLE_TOKEN, body={"access_token": "not-a-real-access-token"})

    def key_value(case):
        return {"GA4_SA_KEY_PATH": str(google_file), "GSC_SA_KEY_PATH": str(google_file),
                "SNOWFLAKE_PRIVATE_KEY_PATH": str(pem),
                # One line, as an .env level holds it.
                "SNOWFLAKE_PRIVATE_KEY": pem.read_text().replace("\n", "\\n")}.get(case.key, TOKEN)

    def check(case, run=True, **levels):
        values = {case.key: key_value(case),
                  **{k: v.replace("{base}", fake.base) for k, v in case.others.items()}, **levels}
        origin = f"mcp/{case.service}"
        estate.add("manager", decl(case.key, origin, instance="default" if case.short else None),
                   *(decl(name, origin, secret=name in SECRET_OTHERS) for name in values if name != case.key),
                   levels={name: (value, "fleet") for name, value in values.items() if value is not None})
        return estate.check() if run else None

    return check


#: Secret values another key's check reads, so they have no row of their own.
SECRET_OTHERS = {"GOOGLE_OAUTH_CLIENT_ID", "SNOWFLAKE_USER", "SNOWFLAKE_PRIVATE_KEY", "SNOWFLAKE_PRIVATE_KEY_PATH"}


def play(fake, case, status, body):  # noqa: F811
    fake.on(case.method, re.escape(case.path), status=status, body=body)
    if case.key == "POSTHOG_API_KEY":  # the other region refuses the key
        fake.on("GET", "/eu.posthog.com/.*", status=401,
                body={"code": "invalid_personal_api_key", "detail": "Invalid personal API key."})


# ----------------------------------------------------------------------
# Every key the library declares
# ----------------------------------------------------------------------


def declared_keys():
    """(service, key, what is declared of it) for every key the library declares."""
    paths = make_paths(REPO)
    for service in (*connectors.servers(paths), *connectors.all_guides(paths)):
        for name, entry in service.keys.items():
            yield service.name, name, entry


def test_every_secret_key_the_library_declares_has_a_check_or_a_reason():
    """A new service's key fails here until its connector.yaml says how it is
    tested: a request its provider documents, or why there is none (``not_checked``)."""
    table = kc.load_table(LIBRARY)
    read = {name for rows in table.values() for row in rows.values() for name in kc._placeholders(row)}
    without = [f"{service}.{name}" for service, name, entry in declared_keys()
               if entry["secret"] and name not in table.get(service, {}) and name not in read]
    assert without == []


def test_every_row_is_a_key_its_service_declares():
    declared = {(service, name): entry for service, name, entry in declared_keys()}
    for service, rows in kc.load_table(LIBRARY).items():
        for short, row in rows.items():
            entry = declared[service, short]
            assert entry["secret"] is True, f"{service}.{short} is not a secret, so it is not a key"
            assert row.per_instance == (entry.get("scope") == "instance"), f"{service}.{short}"
            assert row.either == "" or row.either in rows, f"{service}.{short}"


def test_every_service_row_names_its_pages_and_what_the_bot_needs():
    tested = {case.service: set() for case in CASES}
    for case in CASES:
        tested[case.service].add(case.short or case.key)
    for service, rows in connectors.key_tests(LIBRARY).items():
        if service in {"github", "github-app", "railway"}:
            continue  # written in part 2a, from measurements
        for short, row in rows.items():
            assert row["docs"] and all(url.startswith("https://") for url in row["docs"]), short
            assert isinstance(row["read"], date), short
            if "check" in row:
                assert row["check"]["needs"], short
                assert short in tested[service], f"{service}.{short} has no case in this file"


# ----------------------------------------------------------------------
# Every row against the fake
# ----------------------------------------------------------------------


@each_key
def test_a_key_that_works(service, fake, case, pem):  # noqa: F811
    status, body = (200, case.works) if case.works is not None else next(
        (status, body) for status, body, result in case.answers if result == "works")
    play(fake, case, status, body)
    found = service(case)
    result = one(found, case.key)
    assert (result.result, result.at_fault, result.checked) == ("works", None, True), result.detail
    request = next(s for s in fake.seen if s.path == case.path)
    assert {name: request.headers.get(name) for name in case.sends} == case.sends
    assert request.headers["user-agent"] == kc.CLIENT_NAME
    # The key is in the header or the form its provider takes it in, and nowhere else.
    secret = pem.read_text().splitlines()[1]
    for sent in fake.seen:
        assert MARK not in sent.path
        assert MARK.encode() not in sent.body or case.service == "gws"
        assert secret not in f"{sent.path}{sent.headers}{sent.body}"
    assert all(r.result == "works" for r in found.results)


@each_key
def test_each_answer_the_provider_documents(service, fake, case):  # noqa: F811
    for status, body, result in case.answers:
        play(fake, case, status, body)
        found = one(service(case), case.key)
        assert found.result == result, (status, body, found.detail)
        assert MARK not in found.detail


@each_key
def test_no_answer_is_never_a_verdict_on_the_key(service, fake, case):  # noqa: F811
    for status in (503, 429):
        play(fake, case, status, {"message": "busy"})
        if case.key == "POSTHOG_API_KEY":
            fake.on("GET", "/eu.posthog.com/.*", status=status, body={})
        assert one(service(case), case.key).result == "no_answer"


@each_key
def test_a_provider_that_cannot_be_reached_is_no_answer(service, fake, case, monkeypatch):  # noqa: F811
    monkeypatch.setattr(kc._Session, "fetch", lambda *a, **k: kc._Reply(None, {}, b"", "TimeoutError"))
    assert one(service(case), case.key).result == "no_answer"


@each_key
def test_a_key_no_level_sets_is_missing_and_sends_nothing(service, fake, case):  # noqa: F811
    assert one(service(case, **{case.key: None}), case.key).result == "missing"
    assert fake.seen == []


@pytest.mark.parametrize("case", [c for c in CASES if kc.load_table(LIBRARY)[c.service][c.short or c.key].check.get("error")],
                         ids=lambda c: c.key)
def test_a_page_in_the_providers_place_is_no_answer(service, fake, case):  # noqa: F811
    """A proxy or a captive portal answers for a provider that answers in JSON:
    its sign-in page with HTTP 200, or its refusal, never read the key."""
    row = kc.load_table(LIBRARY)[case.service][case.short or case.key]
    for status, result in ((200, "no_answer"),
                           (403, "no_answer" if 403 in row.check.get("lacks_permission", [403]) else "unknown")):
        play(fake, case, status, "<html>Sign in to the network</html>")
        if case.key == "POSTHOG_API_KEY":
            fake.on("GET", "/eu.posthog.com/.*", status=status, body="<html></html>")
        assert one(service(case), case.key).result == result, status


# ----------------------------------------------------------------------
# The addresses host doctor --live names first
# ----------------------------------------------------------------------


ADDRESSED = [
    *((case.key, {}, True) for case in CASES),
    ("GITGUARDIAN_API_KEY", {"GITGUARDIAN_API_URL": "https://api.eu1.gitguardian.com"}, True),
    ("POSTHOG_API_KEY", {"POSTHOG_BASE_URL": "https://posthog.example.com"}, True),
    ("POSTHOG_API_KEY", {"POSTHOG_PROJECT_ID": "7"}, True),
    # A server pointed at another proxy is asked nothing, and nothing is named.
    ("POSTHOG_API_KEY", {"POSTHOG_HOST": "mcp.example.com"}, False),
    # Neither is a value that can't be an organization's short name.
    ("SENTRY_ACCESS_TOKEN", {"SENTRY_ORG": "https://example-org.sentry.io"}, False),
    ("SENTRY_ACCESS_TOKEN", {"SENTRY_ORG": "example-org/../other"}, False),
]


@pytest.mark.parametrize("key,levels,asks", ADDRESSED,
                         ids=lambda v: v if isinstance(v, str) else "-".join(v) if isinstance(v, dict) else "")
def test_live_names_every_address_the_run_contacts(service, estate, fake, monkeypatch, key, levels, asks):  # noqa: F811
    """The plan's addresses, from the shipped rows, against every address the
    run then asks, each request sent on to the fake."""
    case = BY_KEY[key]
    contacted, real = [], kc._Session.fetch

    def fetch(self, method, url, *args, **kwargs):
        contacted.append(kc._host(url))
        return real(self, method, url.replace("https://", f"{fake.base}/", 1), *args, **kwargs)

    monkeypatch.setattr(kc._Session, "fetch", fetch)
    fake.on("POST", GOOGLE_TOKEN, body={"access_token": "not-a-real-access-token"})
    fake.on("GET", "/[^/]*posthog[^/]*/api/projects/.*", status=401, body={"detail": "Invalid personal API key."})
    fake.on("GET", "/api.eu1.gitguardian.com/.*", body=[])
    status, body = (200, case.works) if case.works is not None else (400, {"error": "invalid_grant"})
    play(fake, case, status, body)
    if key == "POSTHOG_API_KEY":  # the US region refuses the key, so both are asked
        fake.on("GET", "/us.posthog.com/api/projects/.*", status=401, body={"detail": "Invalid personal API key."})
        fake.on("GET", "/eu.posthog.com/api/projects/.*", body=case.works)
    service(case, run=False, **({"HA_URL": "https://ha"} if key == "HA_TOKEN" else {}), **levels)
    fleet = FleetConfig(name="f", manager="manager", service_prefix="t", bots=estate.bots)
    plan = kc.plan_fleet(SimpleNamespace(), fleet, endpoints=endpoints(fake), table=kc.load_table(LIBRARY),
                         resolve=estate.resolve, gh=None)
    named = plan.hosts
    plan.run()
    assert bool(contacted) == asks
    assert set(contacted) == set(named)
    assert "" not in named


def test_the_page_that_says_whether_a_service_is_up_gets_no_key(estate, fake):  # noqa: F811
    estate.add("manager", decl("RAILWAY_PERSONAL_TOKEN", "mcp/railway"),
               levels={"RAILWAY_PERSONAL_TOKEN": (TOKEN, "fleet")})
    fleet = FleetConfig(name="f", manager="manager", service_prefix="t", bots=estate.bots)
    [target] = kc.plan_fleet(SimpleNamespace(), fleet, endpoints=endpoints(fake), table=kc.load_table(LIBRARY),
                             resolve=estate.resolve, gh=None).targets
    assert (target.hosts, target.sent_to) == (("backboard.railway.app", "status.railway.com"), ("backboard.railway.app",))


def test_an_address_that_is_empty_is_not_named():
    page = {"url": "", "component": "API"}
    assert kc._row_hosts({"request": "GET http://api.example/x", "status_page": page}, {}) == ("api.example",)


# ----------------------------------------------------------------------
# PostHog's two regions
# ----------------------------------------------------------------------


def test_what_is_saved_from_a_providers_answer_has_a_form_that_the_row_gives():
    for service, rows in kc.load_table(LIBRARY).items():
        for row in rows.values():
            taken = {name for name, field in (row.check.get("settles") or {}).items() if isinstance(field, str)}
            assert taken <= {*(row.check.get("shape") or {})}, f"{service}.{row.short}"


class TestPostHog:
    CASE = BY_KEY["POSTHOG_API_KEY"]
    REFUSED = (401, {"code": "invalid_personal_api_key", "detail": "Invalid personal API key."})
    PROJECTS = (200, {"count": 2, "results": [{"id": 7, "name": "Example", "api_token": "phc_x"},
                                              {"id": 8, "name": "Other"}]})

    def ask(self, service, fake, us, eu):  # noqa: F811
        for region, (status, body) in (("us", us), ("eu", eu)):
            fake.on("GET", f"/{region}.posthog.com/api/projects/", status=status, body=body)
        return one(service(self.CASE), "POSTHOG_API_KEY")

    @pytest.mark.parametrize("region", ["US", "EU"])
    def test_the_region_that_accepts_the_key_settles_it_and_lists_the_projects(
            self, service, fake, region):  # noqa: F811
        order = (self.PROJECTS, self.REFUSED) if region == "US" else (self.REFUSED, self.PROJECTS)
        found = self.ask(service, fake, *order)
        assert found.result == "works" and f"the {region} region" in found.detail
        host = {"US": "mcp.posthog.com", "EU": "mcp-eu.posthog.com"}[region]
        assert found.choices == tuple(
            {"id": at, "name": name, "region": region, "settles": {"POSTHOG_PROJECT_ID": str(at), "POSTHOG_HOST": host}}
            for at, name in ((7, "Example"), (8, "Other")))

    def test_a_key_both_regions_refuse_is_rejected(self, service, fake):  # noqa: F811
        assert self.ask(service, fake, self.REFUSED, self.REFUSED).result == "rejected"

    def test_a_refusal_with_the_other_region_silent_is_no_answer(self, service, fake):  # noqa: F811
        """The silent region may be the key's own."""
        assert self.ask(service, fake, self.REFUSED, (503, {})).result == "no_answer"
        assert self.ask(service, fake, (503, {}), self.REFUSED).result == "no_answer"

    def test_a_self_hosted_posthog_is_asked_at_its_own_address_alone(self, service, fake):  # noqa: F811
        fake.on("GET", "/posthog.example.com/api/projects/", body=self.PROJECTS[1])
        found = one(service(self.CASE, POSTHOG_BASE_URL=f"{fake.base}/posthog.example.com/"), "POSTHOG_API_KEY")
        assert found.result == "works" and found.choices[0] == {
            "id": 7, "name": "Example", "settles": {"POSTHOG_PROJECT_ID": "7"}}  # its own address says where it is
        assert [s.path for s in fake.seen] == ["/posthog.example.com/api/projects/"]
        fake.on("GET", "/posthog.example.com/api/projects/", status=401, body=self.REFUSED[1])
        assert one(service(self.CASE, POSTHOG_BASE_URL=f"{fake.base}/posthog.example.com"),
                   "POSTHOG_API_KEY").result == "rejected"

    def test_a_server_pointed_at_another_proxy_leaves_the_key_unknown(self, service, fake):  # noqa: F811
        """Cloud's refusal would say nothing of a key that lives elsewhere."""
        found = one(service(self.CASE, POSTHOG_HOST="mcp.example.com"), "POSTHOG_API_KEY")
        assert (found.result, found.at_fault, found.failing) == ("unknown", None, False)
        assert fake.seen == []
        for host in ("mcp.posthog.com", "mcp-eu.posthog.com"):
            fake.on("GET", "/us.posthog.com/api/projects/", body=self.PROJECTS[1])
            assert one(service(self.CASE, POSTHOG_HOST=host), "POSTHOG_API_KEY").result == "works"

    def test_a_key_pinned_to_one_project_is_asked_for_that_project(self, service, fake):  # noqa: F811
        """A key limited to one project is refused the list of them all."""
        fake.on("GET", "/us.posthog.com/api/projects/7/", body={"id": 7, "name": "Example", "api_token": "phc_x"})
        fake.on("GET", "/us.posthog.com/api/projects/", status=403, body={"detail": "Something else."})
        found = one(service(self.CASE, POSTHOG_PROJECT_ID="7"), "POSTHOG_API_KEY")
        assert found.result == "works", found.detail
        assert [(choice["id"], choice["settles"]["POSTHOG_HOST"]) for choice in found.choices] == [(7, "mcp.posthog.com")]
        assert [s.path for s in fake.seen] == ["/us.posthog.com/api/projects/7/"]

    def test_a_project_the_key_cannot_find_names_its_variable(self, service, fake):  # noqa: F811
        fake.on("GET", "/us.posthog.com/api/projects/7/", status=404, body={"detail": "Not found."})
        found = one(service(self.CASE, POSTHOG_PROJECT_ID="7"), "POSTHOG_API_KEY")
        assert found.at_fault == "POSTHOG_PROJECT_ID" and "POSTHOG_PROJECT_ID was not found" in found.detail

    @pytest.mark.parametrize(("project", "body"), [
        ({}, {"detail": "Not found."}), ({"POSTHOG_PROJECT_ID": "7"}, "<html>Not here</html>")],
        ids=["no project set", "a web page"])
    def test_another_404_says_nothing_of_the_key_or_the_project(self, service, fake, project, body):  # noqa: F811
        fake.on("GET", "/[ue][su].posthog.com/api/projects/.*", status=404, body=body)
        found = one(service(self.CASE, **project), "POSTHOG_API_KEY")
        assert (found.result, found.at_fault) == ("unknown", None), found.detail

    @pytest.mark.parametrize("project", ["7/../..", "seven"])
    def test_a_project_id_that_is_not_a_number_is_never_sent_the_key(self, service, fake, project):  # noqa: F811
        found = one(service(self.CASE, POSTHOG_PROJECT_ID=project), "POSTHOG_API_KEY")
        assert (found.result, found.failing) == ("unknown", False)
        assert "POSTHOG_PROJECT_ID is not in a form this check knows" in found.detail
        assert fake.seen == []

    def test_nobody_is_asked_for_a_host_or_a_project(self, service, fake):  # noqa: F811
        found = self.ask(service, fake, self.PROJECTS, self.REFUSED)
        assert found.at_fault is None and found.result == "works"

    def test_the_projects_are_passed_on_and_never_stored(self, service, fake):  # noqa: F811
        found = self.ask(service, fake, self.REFUSED, self.PROJECTS)
        now = datetime.now(timezone.utc)
        assert "Example" not in json.dumps(key_problems.samples("f", [found], now))
        assert "Example" not in repr(key_problems.group_results([found]))


# ----------------------------------------------------------------------
# GitGuardian's address, and the keys with no check
# ----------------------------------------------------------------------


def test_gitguardian_is_asked_at_the_address_the_bot_uses(service, fake):  # noqa: F811
    case = BY_KEY["GITGUARDIAN_API_KEY"]
    fake.on("GET", "/api.eu1.gitguardian.com/v1/incidents/secrets.*", body=[])
    found = one(service(case, GITGUARDIAN_API_URL=f"{fake.base}/api.eu1.gitguardian.com"), case.key)
    assert found.result == "works", found.detail
    assert [s.path for s in fake.seen] == ["/api.eu1.gitguardian.com/v1/incidents/secrets?per_page=1"]


def test_the_gitguardian_key_is_sent_to_no_other_host(service, fake):  # noqa: F811
    case = BY_KEY["GITGUARDIAN_API_KEY"]
    found = one(service(case, GITGUARDIAN_API_URL=f"{fake.base}/elsewhere"), case.key)
    assert found.result == "unknown" and "GITGUARDIAN_API_URL names an address" in found.detail
    assert fake.seen == []


@pytest.mark.parametrize("key,name,value", [
    ("SHOPIFY_ACCESS_TOKEN", "SHOPIFY_STORE_DOMAIN", "shop.example.com"),
    ("SHOPIFY_ACCESS_TOKEN", "SHOPIFY_STORE_DOMAIN", "example.myshopify.com.example.net"),
    ("SHOPIFY_ACCESS_TOKEN", "SHOPIFY_STORE_DOMAIN", "example.net/x.myshopify.com"),
    ("SNOWFLAKE_PRIVATE_KEY_PATH", "SNOWFLAKE_ACCOUNT", "example.net/x"),
    ("SNOWFLAKE_PRIVATE_KEY_PATH", "SNOWFLAKE_ACCOUNT", "x@example.net"),
])
def test_a_value_outside_the_form_of_an_address_is_never_sent_the_key(service, fake, key, name, value):  # noqa: F811
    found = one(service(BY_KEY[key], **{name: value}), key)
    assert (found.result, found.failing) == ("unknown", False)
    assert f"{name} is not in a form this check knows" in found.detail
    assert fake.seen == []


def test_a_google_workspace_pass_says_only_the_client_is_tested(service, fake):  # noqa: F811
    case = BY_KEY["GOOGLE_OAUTH_CLIENT_SECRET"]
    play(fake, case, 400, {"error": "invalid_grant", "error_description": "Bad Request"})
    found = one(service(case), case.key)
    assert found.result == "works"
    assert "Google accepts the OAuth client. Whether each person is still signed in is not tested" in found.detail
    form = urllib.parse.parse_qs(fake.seen[-1].body.decode())
    assert form["grant_type"] == ["refresh_token"] and form["client_id"] == ["not-a-real-client"]


def test_modal_says_why_it_is_not_checked(estate, fake):  # noqa: F811
    estate.table = shipped(fake.base)
    names = ("MODAL_TOKEN_ID", "MODAL_TOKEN_SECRET")
    estate.add("manager", *(decl(n, "integration/modal") for n in names),
               levels={n: (TOKEN, "fleet") for n in names})
    found = estate.check()
    for name in names:
        result = one(found, name)
        assert (result.result, result.checked) == ("unknown", False)
        assert result.detail.startswith("Not checked: Modal publishes no web API")
    assert fake.seen == []
    assert [g.state for g in key_problems.group_results(found.results)] == ["unchecked", "unchecked"]


# ----------------------------------------------------------------------
# Keys that sign
# ----------------------------------------------------------------------


def unsigned(jwt: str, pem: Path, tmp_path: Path) -> dict:
    """A signed token's claims, once its signature has been verified."""
    body, _, signature = jwt.rpartition(".")
    public, sig = tmp_path / "pub.pem", tmp_path / "sig"
    subprocess.run(["openssl", "rsa", "-in", str(pem), "-pubout", "-out", str(public)], check=True,
                   capture_output=True)
    sig.write_bytes(base64.urlsafe_b64decode(signature + "=" * (-len(signature) % 4)))
    subprocess.run(["openssl", "dgst", "-sha256", "-verify", str(public), "-signature", str(sig)],
                   input=body.encode(), check=True, capture_output=True)
    claims = body.partition(".")[2]
    return json.loads(base64.urlsafe_b64decode(claims + "=" * (-len(claims) % 4)))


class TestGoogle:
    CASE = BY_KEY["GA4_SA_KEY_PATH"]

    def test_the_file_signs_for_the_scope_the_bot_needs(self, service, fake, pem, tmp_path):  # noqa: F811
        play(fake, self.CASE, 200, self.CASE.works)
        service(self.CASE)
        form = urllib.parse.parse_qs(next(s for s in fake.seen if s.path == GOOGLE_TOKEN).body.decode())
        claims = unsigned(form["assertion"][0], pem, tmp_path)
        assert form["grant_type"] == ["urn:ietf:params:oauth:grant-type:jwt-bearer"]
        assert claims["iss"] == "someone@example.iam.gserviceaccount.com"
        assert claims["scope"] == "https://www.googleapis.com/auth/analytics.readonly"
        assert claims["aud"] == f"{fake.base}{GOOGLE_TOKEN}"
        assert 0 < claims["exp"] - claims["iat"] <= 3600

    @pytest.mark.parametrize("body,result,says", [
        ({"error": "invalid_grant", "error_description": "Invalid JWT Signature."}, "rejected", "invalid_grant"),
        ({"error": "invalid_grant", "error_description":
            "Invalid JWT: Token must be a short-lived token (60 minutes) and in a reasonable timeframe."},
         "unknown", "this computer's clock is wrong"),
        ({"error": "unauthorized_client"}, "lacks_permission", "unauthorized_client"),
        ({"error": "a_new_error"}, "unknown", "a_new_error"),
    ])
    def test_what_google_says_of_the_signed_request(self, service, fake, body, result, says):  # noqa: F811
        fake.on("POST", GOOGLE_TOKEN, status=400, body=body)
        found = one(service(self.CASE), self.CASE.key)
        assert found.result == result and says in found.detail

    @pytest.mark.parametrize("text,result", [
        (None, "missing"),
        ("not json", "rejected"),
        ("{}", "unknown"),
        (json.dumps({"type": "authorized_user"}), "unknown"),
        (json.dumps({"type": "service_account"}), "rejected"),
        (json.dumps({"type": "service_account", "client_email": "a@example.com", "private_key": "no"}), "rejected"),
    ])
    def test_a_file_that_is_not_a_service_accounts_key(
            self, service, fake, google_file, text, result):  # noqa: F811
        google_file.unlink() if text is None else google_file.write_text(text)
        assert one(service(self.CASE), self.CASE.key).result == result
        assert fake.seen == []


class TestSnowflake:
    PATH, INLINE = BY_KEY["SNOWFLAKE_PRIVATE_KEY_PATH"], BY_KEY["SNOWFLAKE_PRIVATE_KEY"]

    def test_the_token_names_the_account_the_user_and_the_key(self, service, fake, pem, tmp_path):  # noqa: F811
        path = "/xy12345.us-east-2.aws.snowflakecomputing.com/api/v2/databases.*"
        fake.on("GET", path, body=[{"name": "EXAMPLE"}])
        found = one(service(self.PATH, SNOWFLAKE_ACCOUNT="xy12345.us-east-2.aws", SNOWFLAKE_ROLE="EXAMPLE_ROLE"),
                    self.PATH.key)
        assert found.result == "works", found.detail
        sent = fake.seen[-1].headers
        public = subprocess.run(["openssl", "rsa", "-in", str(pem), "-pubout", "-outform", "DER"], check=True,
                                capture_output=True).stdout
        fingerprint = base64.b64encode(hashlib.sha256(public).digest()).decode()
        claims = unsigned(sent["authorization"].removeprefix("Bearer "), pem, tmp_path)
        assert claims["sub"] == "XY12345.EXAMPLE_BOT"
        assert claims["iss"] == f"XY12345.EXAMPLE_BOT.SHA256:{fingerprint}"
        assert sent["x-snowflake-role"] == "EXAMPLE_ROLE"

    def test_no_role_set_asks_for_none(self, service, fake):  # noqa: F811
        play(fake, self.PATH, 200, self.PATH.works)
        service(self.PATH)
        assert "x-snowflake-role" not in fake.seen[-1].headers

    @pytest.mark.parametrize("have,lack", [(PATH, INLINE), (INLINE, PATH)], ids=["file", "inline"])
    def test_a_bot_with_one_of_the_two_keys_lacks_nothing(self, service, fake, have, lack):  # noqa: F811
        play(fake, have, 200, have.works)
        found = service(have, **{lack.key: None})
        assert {r.key: r.result for r in found.results} == {have.key: "works", "SNOWFLAKE_USER": "works"}

    def test_a_bot_with_neither_is_told_once(self, service, fake):  # noqa: F811
        found = service(self.PATH, SNOWFLAKE_PRIVATE_KEY_PATH=None, SNOWFLAKE_PRIVATE_KEY=None)
        groups = [g for g in key_problems.group_results(found.results) if g.state == "failing"]
        assert [g.key for g in groups] == ["SNOWFLAKE_PRIVATE_KEY_PATH"]

    @pytest.mark.parametrize("text,result,says", [
        (None, "missing", "cannot be read"),
        ("-----BEGIN ENCRYPTED PRIVATE KEY-----\nx\n", "unknown", "encrypted with a passphrase"),
        ("not a key", "unknown", "not in PEM form"),
        ("-----BEGIN PRIVATE KEY-----\nAAAA\n-----END PRIVATE KEY-----\n", "rejected", "not an RSA private key"),
    ])
    def test_a_file_that_cannot_sign(self, service, fake, tmp_path, text, result, says):  # noqa: F811
        path = tmp_path / "other.pem"
        if text is not None:
            path.write_text(text)
        found = one(service(self.PATH, SNOWFLAKE_PRIVATE_KEY_PATH=str(path)), self.PATH.key)
        assert found.result == result and says in found.detail
        assert fake.seen == []

    def test_an_inline_key_with_no_end_line_is_unknown(self, service, fake):  # noqa: F811
        """What a level parsed line by line holds of a key written over several lines."""
        found = one(service(self.INLINE, SNOWFLAKE_PRIVATE_KEY='"-----BEGIN PRIVATE KEY-----'), self.INLINE.key)
        assert (found.result, found.failing) == ("unknown", False) and "not its END line" in found.detail
        assert fake.seen == []

    def test_a_key_that_is_not_rsa_is_unknown(self, service, fake, tmp_path):  # noqa: F811
        path = tmp_path / "ec.pem"
        subprocess.run(["openssl", "genpkey", "-algorithm", "EC", "-pkeyopt", "ec_paramgen_curve:P-256",
                        "-out", str(path)], check=True, capture_output=True)
        found = one(service(self.PATH, SNOWFLAKE_PRIVATE_KEY_PATH=str(path)), self.PATH.key)
        assert (found.result, found.failing) == ("unknown", False) and "not an RSA key" in found.detail
        assert fake.seen == []

    REFUSED = {"code": "390144", "message": "JWT token is invalid."}

    def test_a_refused_token_names_what_may_be_wrong(self, service, fake):  # noqa: F811
        """The fake's Date is this computer's own clock."""
        play(fake, self.PATH, 401, self.REFUSED)
        found = one(service(self.PATH), self.PATH.key)
        assert found.result == "rejected"
        assert "the private key, SNOWFLAKE_ACCOUNT or SNOWFLAKE_USER may be wrong" in found.detail

    @pytest.mark.parametrize("off", [timedelta(seconds=45), -timedelta(seconds=45)])
    def test_a_refused_token_with_this_computers_clock_off_names_the_clock(
            self, service, fake, monkeypatch, off):  # noqa: F811
        class Off(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime.now(tz) + off

        monkeypatch.setattr(kc, "datetime", Off)
        play(fake, self.PATH, 401, self.REFUSED)
        found = one(service(self.PATH), self.PATH.key)
        assert (found.result, found.failing) == ("unknown", False), found.detail
        assert re.search(r"this computer's clock is 4[3-7] seconds off the provider's", found.detail)


def test_no_private_key_reaches_a_command_line(service, fake, pem, monkeypatch):  # noqa: F811
    commands, real = [], subprocess.run

    def run(args, **kwargs):
        commands.append(args)
        return real(args, **kwargs)

    monkeypatch.setattr(kc.subprocess, "run", run)
    for key in ("GA4_SA_KEY_PATH", "SNOWFLAKE_PRIVATE_KEY"):
        play(fake, BY_KEY[key], 200, BY_KEY[key].works)
        assert one(service(BY_KEY[key]), key).result == "works"
    assert commands and not any(line in " ".join(args) for args in commands
                                for line in pem.read_text().splitlines())


@pytest.mark.parametrize("returncode", [-9, 2, 127])
def test_an_openssl_that_stops_says_nothing_of_the_key(service, fake, monkeypatch, returncode):  # noqa: F811
    """Only exit status 1 is openssl's verdict on the key: a killed process
    or one that cannot load its library learns nothing of it."""
    monkeypatch.setattr(kc.subprocess, "run",
                        lambda args, **kw: subprocess.CompletedProcess(args, returncode, b"", b""))
    for key in ("GA4_SA_KEY_PATH", "SNOWFLAKE_PRIVATE_KEY_PATH", "SNOWFLAKE_PRIVATE_KEY"):
        found = one(service(BY_KEY[key]), key)
        assert (found.result, found.failing) == ("unknown", False), key
        assert f"openssl stopped with exit status {returncode}" in found.detail
    assert fake.seen == []


def test_without_openssl_a_signing_key_is_unknown(service, fake, monkeypatch):  # noqa: F811
    monkeypatch.setattr(kc.shutil, "which", lambda *a, **k: None)
    for key in ("GA4_SA_KEY_PATH", "SNOWFLAKE_PRIVATE_KEY"):
        found = one(service(BY_KEY[key]), key)
        assert found.result == "unknown" and "openssl is not on this computer" in found.detail
    assert fake.seen == []


# ----------------------------------------------------------------------
# A level as the bot's shell reads it
# ----------------------------------------------------------------------


@pytest.fixture
def sourced(service, estate):  # noqa: F811
    """Check one service's key with the bot's levels in a real .env file: each
    value quoted as ``shlex.quote`` writes it, except those given here,
    which are written as they stand."""
    def check(case, extra="", **written):
        service(case, run=False)
        lines = {name: shlex.quote(value) for name, (value, _tier) in estate.levels["manager"].items()}
        lines.update(written)
        estate.sourced("manager", "".join(f"{name}={raw}\n" for name, raw in lines.items() if raw is not None)
                       + extra)
        return estate.check()

    return check


@each_key
def test_a_level_the_shell_reads_as_written_is_tested(sourced, fake, case):  # noqa: F811
    status, body = (200, case.works) if case.works is not None else next(
        (status, body) for status, body, result in case.answers if result == "works")
    play(fake, case, status, body)
    found = one(sourced(case), case.key)
    assert found.result == "works", found.detail


#: Values a shell reads otherwise than a line-by-line reader, and what is said of each.
SHELL_FORMS = [
    ("$OTHER", "names another value"),
    ('"${OTHER}"', "names another value"),
    ("$(cat key)", "runs a command"),
    ("`cat key`", "runs a command"),
    ("key\\", "is carried on to the next line"),
    ('"key', "opens a quote that its line does not close"),
]


@each_key
@pytest.mark.parametrize("written,says", SHELL_FORMS, ids=[form for form, _ in SHELL_FORMS])
def test_a_key_the_shell_would_read_otherwise_is_never_sent(sourced, fake, case, written, says):  # noqa: F811
    """What the bot has is not known, so nothing is said of the key."""
    found = one(sourced(case, **{case.key: written}, OTHER="not-a-real-key"), case.key)
    assert (found.result, found.failing) == ("unknown", False), found.detail
    assert found.detail.startswith(f"{case.key} ") and says in found.detail
    assert fake.seen == []


@pytest.mark.parametrize("key,name", [("SHOPIFY_ACCESS_TOKEN", "SHOPIFY_STORE_DOMAIN"),
                                      ("SNOWFLAKE_PRIVATE_KEY_PATH", "SNOWFLAKE_ROLE"),
                                      ("GOOGLE_OAUTH_CLIENT_SECRET", "GOOGLE_OAUTH_CLIENT_ID")])
def test_another_value_the_shell_would_read_otherwise_is_never_sent(sourced, fake, key, name):  # noqa: F811
    found = one(sourced(BY_KEY[key], **{name: "$(cat value)"}), key)
    assert (found.result, found.failing) == ("unknown", False)
    assert f"{name} runs a command, so {key} was not tested" in found.detail
    assert fake.seen == []


@pytest.mark.parametrize("written,sent", [
    ("'xoxb-$notavariable'", "xoxb-$notavariable"),
    ('"xoxb-plain"', "xoxb-plain"),
    ("xoxb-unquoted", "xoxb-unquoted"),
    ("xoxb-noted # the token", "xoxb-noted"),
    ("'xoxb-noted'  # the bot's token", "xoxb-noted"),
])
def test_a_secret_quoted_as_the_shell_reads_it_is_tested(sourced, fake, written, sent):  # noqa: F811
    """A ``$`` inside single quotes is the secret's own."""
    case = BY_KEY["SLACK_TOKEN"]
    play(fake, case, 200, case.works)
    assert one(sourced(case, SLACK_TOKEN=written), case.key).result == "works"
    assert fake.seen[-1].headers["authorization"] == f"Bearer {sent}"


@pytest.mark.parametrize("written,says", [
    ("'xoxb-'\"'\"'quoted'", "in a form a shell may read otherwise"),
    ("=cmd", "in a form a shell may read otherwise"),
    ("a{b,c}", "in a form a shell may read otherwise"),
    ("x:~/y", "in a form a shell may read otherwise"),
    ("x:=ls", "in a form a shell may read otherwise"),
    ('"xoxb-\\$x"', "names another value or a shell expansion"),
    ('"xoxb!x"', "in a form a shell may read otherwise"),
    ("xoxb-abc\r", "holds a control character, such as a carriage return"),
    ("xoxb-abc\xa0", "holds a character outside ASCII, such as a non-breaking space"),
    (" xoxb-abc", "has a space after =, which ends the value in a shell"),
])
def test_a_form_a_shell_may_read_otherwise_is_never_sent(sourced, fake, written, says):  # noqa: F811
    """Only the forms a shell and the level's reader read alike are taken."""
    case = BY_KEY["SLACK_TOKEN"]
    found = one(sourced(case, SLACK_TOKEN=written), case.key)
    assert (found.result, found.failing) == ("unknown", False), found.detail
    assert found.detail.startswith("SLACK_TOKEN ") and says in found.detail
    assert fake.seen == []


@pytest.mark.parametrize("line", ["SLACK_TOKEN='xoxb;abc'", "export SLACK_TOKEN='xoxb;abc'"], ids=["bare", "export"])
def test_a_key_is_taken_with_or_without_export(sourced, fake, line):  # noqa: F811
    """The bot's shell exports what it reads (test_env_writer.py), also a line that start-bot.sh's own reader refuses."""
    case = BY_KEY["SLACK_TOKEN"]
    play(fake, case, 200, case.works)
    found = one(sourced(case, SLACK_TOKEN=None, extra=f"{line}\n"), case.key)
    assert found.result == "works", found.detail
    assert fake.seen[-1].headers["authorization"] == "Bearer xoxb;abc"


@pytest.mark.parametrize("line", ["export A=1 SLACK_TOKEN=xoxb-abc", "A=1; SLACK_TOKEN=xoxb-abc",
                                  "export\tSLACK_TOKEN=xoxb-abc", '[ -n "$A" ] && SLACK_TOKEN=xoxb-abc',
                                  ". /elsewhere/more.env", "source /elsewhere/more.env"])
@pytest.mark.parametrize("above", ["A=1\n", ""], ids=["beside another name", "alone in its file"])
@pytest.mark.parametrize("level", ["xoxb-unquoted", None], ids=["set", "unset"])
def test_a_line_the_levels_reader_skips_leaves_the_key_unknown(sourced, estate, fake, line, level, above):  # noqa: F811
    """Such a line may set the key, or set it otherwise: never missing, never tested."""
    case = BY_KEY["SLACK_TOKEN"]
    found = one(sourced(case, SLACK_TOKEN=level, extra=f"{above}{line}\n"), case.key)
    assert (found.result, found.failing) == ("unknown", False), found.detail
    assert found.detail.startswith(f"a line in {estate.home / 'manager.env'} may set SLACK_TOKEN")
    assert "xoxb" not in found.detail and fake.seen == []


@pytest.mark.parametrize("line", ["if [ -f more.env ]; then . more.env; fi", 'eval "$(cat more.env)"',
                                  "load_my_keys", "# caf\u00e9".encode("latin-1")])
def test_a_missing_key_is_never_called_missing_beside_a_line_that_may_set_it(sourced, estate, fake, line):  # noqa: F811
    case = BY_KEY["SLACK_TOKEN"]
    sourced(case, SLACK_TOKEN=None)
    level = estate.home / "manager.env"
    level.write_bytes(b"OTHER=1\n" + (line if isinstance(line, bytes) else line.encode()) + b"\n")
    estate.sourced_file("manager", level)
    found = one(estate.check(), case.key)
    assert (found.result, found.failing) == ("unknown", False), found.detail


def test_a_key_no_level_can_be_setting_is_missing(sourced, fake):  # noqa: F811
    lines = "# a comment\n\nset -a\nexport OTHER='1'\nTHIRD=\"x y\"\nexport OTHER THIRD\n"
    found = one(sourced(BY_KEY["SLACK_TOKEN"], SLACK_TOKEN=None, extra=lines), "SLACK_TOKEN")
    assert (found.result, found.failing) == ("missing", True), found.detail


def test_an_inline_key_written_over_several_lines_is_never_sent(sourced, fake, pem):  # noqa: F811
    case = BY_KEY["SNOWFLAKE_PRIVATE_KEY"]
    found = one(sourced(case, SNOWFLAKE_PRIVATE_KEY=f'"{pem.read_text().strip()}"'), case.key)
    assert (found.result, found.failing) == ("unknown", False)
    assert "opens a quote that its line does not close" in found.detail
    assert fake.seen == []


@pytest.mark.parametrize("key", ["GA4_SA_KEY_PATH", "GSC_SA_KEY_PATH", "SNOWFLAKE_PRIVATE_KEY_PATH"])
@pytest.mark.parametrize("written", ["~/keys/key", '"$HOME/keys/key"', "${HOME}/keys/key", "$HOME/keys/key"])
def test_a_key_files_path_from_home_is_found_as_the_shell_finds_it(
        sourced, estate, fake, google_file, pem, key, written):  # noqa: F811
    case = BY_KEY[key]
    (estate.home / "keys").mkdir()
    shutil.copy(pem if key.startswith("SNOWFLAKE") else google_file, estate.home / "keys/key")
    play(fake, case, 200, case.works)
    found = one(sourced(case, **{key: written}), key)
    assert found.result == "works", found.detail


@pytest.mark.parametrize("written,levels,says", [
    ("$KEYS/key", {"KEYS": "/keys"}, "names another value"),
    ("~/keys/key", {"HOME": "/elsewhere"}, "begins with ~ or $HOME, which a level sets"),
    ("$HOME/keys/key", {"HOME": "/elsewhere"}, "begins with ~ or $HOME, which a level sets"),
    ("~someone/key", {}, "in a form a shell may read otherwise"),
    ('"~/keys/key"', {}, "is a relative path"),
    ("~/'keys'/key", {}, "in a form a shell may read otherwise"),
    ("keys/key", {}, "is a relative path"),
    ("'~/keys/key'", {}, "is a relative path"),
])
def test_a_key_files_path_the_check_cannot_follow_is_unknown(sourced, fake, written, levels, says):  # noqa: F811
    """Where the bot's shell could find another file, none is read."""
    case = BY_KEY["GA4_SA_KEY_PATH"]
    found = one(sourced(case, GA4_SA_KEY_PATH=written, **levels), case.key)
    assert (found.result, found.failing) == ("unknown", False), found.detail
    assert says in found.detail
    assert fake.seen == []
