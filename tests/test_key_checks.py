"""The key check against a local fake provider (#3400, part 2a).

Every request ``key_checks`` makes goes to a server on 127.0.0.1 that plays
GitHub, Telegram, a GraphQL provider and an HTTP provider, with the captured
status pages in ``tests/fixtures/provider-status``. Declarations and the
bots' ``.env`` levels are given directly, so each case names exactly what a
bot needs and what each level holds. No real key, provider or network is
touched.
"""

from __future__ import annotations

import base64
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import time
from types import SimpleNamespace

import pytest

from claudlobby import key_checks as kc
from claudlobby import composer, tool_resolve
from claudlobby.config import (BotConfig, ConnectorEntry, FleetConfig, FleetPulseConfig, GitProject,
                               GithubAppConfig, TelegramConfig)
from claudlobby.github_login import APP, COMPUTER, Login
from tests.fixtures.fake_provider import LIBRARY, Estate, Fake, decl, endpoints, fake, table  # noqa: F401
from tests.conftest import make_paths

MARK = "LEAKMARK7f3a9c"
PAT = f"ghp_{MARK}000000000000000000"
TG = f"123456:{MARK}AAAAAAAAAAAAAAAAAAAA"


@pytest.fixture
def estate(fake, tmp_path, monkeypatch):
    return Estate(fake, tmp_path, monkeypatch)


def answers(found: kc.FleetCheck) -> dict:
    return {(r.bot, r.key): (r.result, r.level) for r in found.results}


def one(found: kc.FleetCheck, key: str, bot: str = "manager") -> kc.KeyResult:
    return next(r for r in found.results if r.key == key and r.bot == bot)


RAILWAY = decl("RAILWAY_TOKEN", "integration/railway")


# ----------------------------------------------------------------------
# Six results, one meaning each
# ----------------------------------------------------------------------


class TestSixResults:
    @pytest.mark.parametrize("status,headers,result", [
        (200, {}, "works"),
        (401, {}, "rejected"),
        (403, {}, "lacks_permission"),
        (403, {"X-RateLimit-Remaining": "0"}, "no_answer"),
        (429, {}, "no_answer"),
        (503, {}, "no_answer"),
        (418, {}, "unknown"),
    ])
    def test_each_answer_reads_as_one_result(self, estate, fake, status, headers, result):
        fake.on("GET", "/example/projects/12", status=status, headers=headers, body={"ok": 1})
        estate.add("manager", decl("TOKEN", "integration/example"),
                   decl("PROJECT", "integration/example", secret=False),
                   levels={"TOKEN": ("tok-123456", "fleet"), "PROJECT": ("12", "fleet")})
        assert one(estate.check(), "TOKEN").result == result

    def test_a_key_no_level_sets_and_an_empty_one_are_missing(self, estate):
        estate.add("manager", RAILWAY).add("worker", RAILWAY, levels={"RAILWAY_TOKEN": ("", "bot")})
        found = estate.check()
        assert one(found, "RAILWAY_TOKEN").result == "missing"
        assert one(found, "RAILWAY_TOKEN").detail == "no level sets RAILWAY_TOKEN"
        worker = one(found, "RAILWAY_TOKEN", "worker")
        assert (worker.result, worker.level, worker.detail) == (
            "missing", "bot", "the bot level sets RAILWAY_TOKEN empty")

    def test_no_reply_at_all_is_no_answer(self, estate, monkeypatch):
        fake_down = kc.Row("railway", "RAILWAY_TOKEN", False, {
            "kind": "graphql", "request": "POST http://127.0.0.1:9/graphql", "query": "q",
            "send": {"Authorization": "Bearer ${RAILWAY_TOKEN}"}})
        estate.add("manager", RAILWAY, levels={"RAILWAY_TOKEN": ("tok-123456", "fleet")})
        rows = table(estate.fake)
        rows["railway"] = {"RAILWAY_TOKEN": fake_down}
        fleet = FleetConfig(name="f", manager="manager", service_prefix="t", bots=estate.bots)
        found = kc.check_fleet(SimpleNamespace(), fleet, endpoints=endpoints(estate.fake),
                               table=rows, resolve=estate.resolve, gh=None)
        answer = one(found, "RAILWAY_TOKEN")
        assert answer.result == "no_answer" and "URLError" in answer.detail

    @pytest.mark.parametrize("broken", [
        {"kind": "http"},
        {"kind": "http", "request": "GET http://127.0.0.1:9/x", "status_page": {"component": "API"}},
        {"kind": "http", "request": "GET http://[bad/x"},
    ])
    def test_a_row_that_cannot_be_read_fails_only_its_own_key(self, estate, fake, broken):
        fake.on("POST", "/railway/graphql", body={"data": {"me": {"email": "x"}}})
        rows = table(fake)
        rows["example"] = {"TOKEN": kc.Row("example", "TOKEN", False, broken)}
        estate.table = rows
        estate.add("manager", RAILWAY, decl("TOKEN", "integration/example"),
                   levels={"RAILWAY_TOKEN": ("tok-123456", "fleet"), "TOKEN": ("tok-abcdef", "fleet")})
        found = estate.check()
        assert one(found, "RAILWAY_TOKEN").result == "works"
        answer = one(found, "TOKEN")
        assert answer.checked and answer.result in {"unknown", "no_answer"}

    @pytest.mark.parametrize("page", [{"component": "API"}, "https://status.example",
                                      {"url": "https://[bad"}, None])
    def test_a_row_names_its_address_even_when_its_status_page_cannot_be_read(self, page):
        assert kc._row_hosts({"request": "GET http://api.example/x", "status_page": page},
                             {}) == ("api.example",)

    def test_a_request_that_outlasts_its_timeout_is_no_answer(self, estate, fake, monkeypatch):
        monkeypatch.setattr(kc, "TIMEOUT_S", 0.3)

        def slow(req):
            time.sleep(1.5)
            return 200, {}, {"data": {}}

        fake.on("POST", "/railway/graphql", fn=slow)
        estate.add("manager", RAILWAY, levels={"RAILWAY_TOKEN": ("tok-123456", "fleet")})
        assert one(estate.check(), "RAILWAY_TOKEN").result == "no_answer"

    def test_a_key_with_no_check_written_reads_not_checked(self, estate):
        estate.add("manager", decl("SPOTIFY_TOKEN", "mcp/spotify"),
                   levels={"SPOTIFY_TOKEN": ("abcdef", "fleet")})
        answer = one(estate.check(), "SPOTIFY_TOKEN")
        assert (answer.result, answer.checked) == ("unknown", False)
        assert answer.detail == "Not checked: no check is written for this key"

    def test_another_value_at_fault_is_named(self, estate, fake):
        fake.on("GET", "/example/projects/99", status=404, body={"error": "no such project"})
        estate.add("manager", decl("TOKEN", "integration/example"),
                   decl("PROJECT", "integration/example", secret=False),
                   levels={"TOKEN": ("tok-123456", "fleet"), "PROJECT": ("99", "fleet")})
        answer = one(estate.check(), "TOKEN")
        assert (answer.result, answer.at_fault) == ("works", "PROJECT")
        assert "The key works. PROJECT was not found" in answer.detail

    def test_a_value_the_check_reads_that_is_missing_is_named_and_nothing_is_sent(self, estate, fake):
        estate.add("manager", decl("TOKEN", "integration/example"),
                   decl("PROJECT", "integration/example", secret=False),
                   levels={"TOKEN": ("tok-123456", "fleet")})
        answer = one(estate.check(), "TOKEN")
        assert (answer.result, answer.at_fault) == ("unknown", "PROJECT")
        assert fake.count(r"/example/.*") == 0

    def test_a_redirect_is_never_followed(self, estate, fake):
        fake.on("GET", "/linear/viewer", status=302, headers={"Location": f"{fake.base}/elsewhere"})
        estate.add("manager", decl("LINEAR_API_KEY", "mcp/linear"),
                   levels={"LINEAR_API_KEY": ("lin_123456", "fleet")})
        assert one(estate.check(), "LINEAR_API_KEY").result == "unknown"
        assert fake.count("/elsewhere") == 0

    def test_a_per_instance_key_is_found_by_its_instance_name(self, estate, fake):
        fake.on("GET", "/linear/viewer", body={"data": {}})
        estate.add("manager", decl("LINEAR_WORK_API_KEY", "mcp/linear", instance="work"),
                   levels={"LINEAR_WORK_API_KEY": ("lin_work_123", "fleet")})
        assert one(estate.check(), "LINEAR_WORK_API_KEY").result == "works"
        assert fake.seen[-1].headers["authorization"] == "lin_work_123"

    def test_cuts_that_are_asked_together_send_a_shared_request_once(self, estate, fake):
        fake.on("GET", "/linear/viewer", body={"data": {}})
        shared = {"LINEAR_API_KEY": ("lin_123456", "fleet")}
        other = {"LINEAR_API_KEY": ("lin_other1", "bot")}
        for name, levels in (("one", shared), ("two", shared), ("three", other)):
            estate.add(name, decl("LINEAR_API_KEY", "mcp/linear"), levels=levels)
        fleet = FleetConfig(name="f", manager="one", service_prefix="t", bots=estate.bots)

        def plan():
            return kc.plan_fleet(SimpleNamespace(), fleet, endpoints=endpoints(fake), table=table(fake),
                                 resolve=estate.resolve, gh=None)

        cuts = [plan().only("LINEAR_API_KEY", {name}) for name in estate.bots]  # each with targets of its own
        kc.ask([target for cut in cuts for target in cut.targets])
        assert sorted(seen.headers["authorization"] for seen in fake.seen) == ["lin_123456", "lin_other1"]
        assert [[(r.bot, r.result) for r in cut.run().results] for cut in cuts] == [
            [("one", "works")], [("two", "works")], [("three", "works")]]
        assert fake.count("/linear/viewer") == 2  # and running a cut asks nothing again

    def test_a_check_that_breaks_is_unknown_and_the_rest_still_run(self, estate, fake, monkeypatch):
        fake.on("GET", "/linear/viewer", body={})
        real = kc._http_check

        def breaks(session, row, values):
            if row.service == "railway":
                raise RuntimeError("boom")
            return real(session, row, values)

        monkeypatch.setattr(kc, "_http_check", breaks)
        estate.add("manager", RAILWAY, decl("LINEAR_API_KEY", "mcp/linear"),
                   levels={"RAILWAY_TOKEN": ("tok-123456", "fleet"),
                           "LINEAR_API_KEY": ("lin_123456", "fleet")})
        found = estate.check()
        assert one(found, "RAILWAY_TOKEN").result == "unknown"
        assert "RuntimeError" in one(found, "RAILWAY_TOKEN").detail
        assert one(found, "LINEAR_API_KEY").result == "works"


# ----------------------------------------------------------------------
# GraphQL and the status pages
# ----------------------------------------------------------------------


class TestGraphqlAndStatusPages:
    def setup_estate(self, estate):
        estate.add("manager", RAILWAY, levels={"RAILWAY_TOKEN": ("tok-123456", "fleet")})

    def test_a_refusal_inside_a_200_is_rejected(self, estate, fake):
        fake.on("POST", "/railway/graphql", body={"errors": [{"message": "Not Authorized"}]})
        fake.page("/railwaystatus", "railway-operational")
        self.setup_estate(estate)
        answer = one(estate.check(), "RAILWAY_TOKEN")
        assert answer.result == "rejected" and "Not Authorized" in answer.detail

    def test_a_200_with_no_data_is_no_answer(self, estate, fake):
        fake.on("POST", "/railway/graphql", body={"data": None})
        self.setup_estate(estate)
        assert one(estate.check(), "RAILWAY_TOKEN").result == "no_answer"

    @pytest.mark.parametrize("page,result", [
        ("railway-api-incident", "no_answer"),
        ("railway-builds-incident", "rejected"),
        ("railway-operational", "rejected"),
        (None, "rejected"),
    ])
    def test_a_rejection_reads_through_the_status_page(self, estate, fake, page, result):
        fake.on("POST", "/railway/graphql", status=401)
        if page:
            fake.page("/railwaystatus", page)
        self.setup_estate(estate)
        assert one(estate.check(), "RAILWAY_TOKEN").result == result

    def test_a_working_key_works_during_an_incident(self, estate, fake):
        fake.on("POST", "/railway/graphql", body={"data": {"me": {"email": "x"}}})
        fake.page("/railwaystatus", "railway-api-incident")
        self.setup_estate(estate)
        assert one(estate.check(), "RAILWAY_TOKEN").result == "works"

    def test_each_status_page_is_read_once_a_run(self, estate, fake):
        fake.on("POST", "/railway/graphql", status=401)
        fake.page("/railwaystatus", "railway-operational")
        estate.add("manager", RAILWAY, levels={"RAILWAY_TOKEN": ("tok-aaaaaa", "bot")})
        estate.add("worker", RAILWAY, levels={"RAILWAY_TOKEN": ("tok-bbbbbb", "bot")})
        estate.check()
        assert fake.count("/railwaystatus") == 1 and fake.count("/railway/graphql") == 2

    def test_two_components_on_one_page_each_read_their_own(self, estate, fake):
        """GitHub's page in an API incident: the token check, which needs the
        API, reads no answer; a check that names Git Operations on the same
        page still reads its refusal. The page is read once."""
        fake.page("/ghstatus", "github-api-incident")
        fake.on("GET", r"/gh/user/repos\?per_page=1", status=401)
        fake.on("POST", "/railway/graphql", status=401)
        rows = table(fake)
        rows["railway"]["RAILWAY_TOKEN"].check["status_page"] = {
            "url": f"{fake.base}/ghstatus", "component": "Git Operations"}
        estate.add("manager", GITHUB, RAILWAY, levels={"GITHUB_PAT": (PAT, "fleet"),
                                                      "RAILWAY_TOKEN": ("tok-123456", "fleet")})
        estate.table = rows
        found = estate.check()
        assert one(found, "GITHUB_PAT").result == "no_answer"
        assert one(found, "RAILWAY_TOKEN").result == "rejected"
        assert fake.count("/ghstatus") == 1


# ----------------------------------------------------------------------
# GitHub: a personal token, an App, and this computer's sign-in
# ----------------------------------------------------------------------


GITHUB = decl("GITHUB_PAT", "mcp/github")


class TestGithubToken:
    def test_a_token_that_reaches_repositories_works(self, estate, fake):
        fake.on("GET", r"/gh/user/repos\?per_page=1", body=[{"id": 1}])
        estate.add("manager", GITHUB, levels={"GITHUB_PAT": (PAT, "fleet")})
        assert one(estate.check(), "GITHUB_PAT").result == "works"
        assert fake.seen[-1].headers["authorization"] == f"Bearer {PAT}"

    def test_a_token_that_reaches_nothing_lacks_permission(self, estate, fake):
        fake.on("GET", r"/gh/user/repos\?per_page=1", body=[])
        estate.add("manager", GITHUB, levels={"GITHUB_PAT": (PAT, "fleet")})
        assert one(estate.check(), "GITHUB_PAT").result == "lacks_permission"

    @pytest.mark.parametrize("page,result", [("github-operational", "rejected"),
                                             ("github-api-incident", "no_answer")])
    def test_a_refusal_reads_through_githubs_status_page(self, estate, fake, page, result):
        fake.on("GET", r"/gh/user/repos\?per_page=1", status=401)
        fake.page("/ghstatus", page)
        estate.add("manager", GITHUB, levels={"GITHUB_PAT": (PAT, "fleet")})
        assert one(estate.check(), "GITHUB_PAT").result == result

    def test_a_status_word_it_does_not_know_does_not_hide_a_refusal(self, estate, fake):
        fake.on("GET", r"/gh/user/repos\?per_page=1", status=401)
        fake.on("GET", "/ghstatus", body={"components": [{"name": "API Requests",
                                                          "status": "something_new"}]})
        estate.add("manager", GITHUB, levels={"GITHUB_PAT": (PAT, "fleet")})
        assert one(estate.check(), "GITHUB_PAT").result == "rejected"

    def test_an_empty_github_pat_names_the_names_its_server_does_not_read(self, estate):
        estate.add("manager", GITHUB, levels={"GITHUB_PAT": ("", "fleet"),
                                              "GITHUB_TOKEN": (PAT, "fleet")})
        answer = one(estate.check(), "GITHUB_PAT")
        assert answer.result == "missing" and "GITHUB_TOKEN has a value" in answer.detail

    def test_a_push_token_is_checked_as_a_github_token_of_its_own(self, estate, fake):
        fake.on("GET", r"/gh/user/repos\?per_page=1", body=[{"id": 1}])
        estate.add("manager", decl("ACME_PUSH_TOKEN", "git_credentials/acme"),
                   levels={"ACME_PUSH_TOKEN": (PAT, "fleet")})
        answer = one(estate.check(), "ACME_PUSH_TOKEN")
        assert (answer.result, answer.service) == ("works", "git_credentials/acme")

    def test_a_key_that_the_github_line_names_is_checked_as_a_github_token(self, estate, fake):
        fake.on("GET", r"/gh/user/repos\?per_page=1", body=[{"id": 1}])
        estate.add("manager", decl("ONE_KEY", "github_login/OneOrg"), decl("GITHUB_PAT", "github_login/*"),
                   levels={"ONE_KEY": (PAT, "fleet"), "GITHUB_PAT": ("", "fleet"), "GITHUB_TOKEN": (PAT, "fleet")})
        found = estate.check()
        assert [(one(found, key).result, one(found, key).service) for key in ("ONE_KEY", "GITHUB_PAT")] == [
            ("works", "github"), ("missing", "github")]
        # There is no server here that could read another name.
        assert one(found, "GITHUB_PAT").detail == "the fleet level sets GITHUB_PAT empty"

    def test_bots_that_share_a_value_share_one_request(self, estate, fake):
        fake.on("GET", r"/gh/user/repos\?per_page=1", body=[{"id": 1}])
        for name in ("manager", "worker", "writer"):
            estate.add(name, GITHUB, levels={"GITHUB_PAT": (PAT, "fleet")})
        found = estate.check()
        assert fake.count(r"/gh/user/repos.*") == 1
        assert {r.result for r in found.results} == {"works"} and len(found.results) == 3

    def test_bots_with_their_own_values_each_get_a_request(self, estate, fake):
        fake.on("GET", r"/gh/user/repos\?per_page=1", body=[{"id": 1}])
        estate.add("manager", GITHUB, levels={"GITHUB_PAT": (PAT, "bot")})
        estate.add("worker", GITHUB, levels={"GITHUB_PAT": (PAT + "x", "bot")})
        estate.check()
        assert fake.count(r"/gh/user/repos.*") == 2


@pytest.fixture
def app_key(tmp_path):
    key = tmp_path / "app.pem"
    pub = tmp_path / "app.pub"
    subprocess.run(["openssl", "genrsa", "-out", str(key), "2048"], check=True, capture_output=True)
    subprocess.run(["openssl", "rsa", "-in", str(key), "-pubout", "-out", str(pub)], check=True,
                   capture_output=True)
    return key, pub


def _b64(part: str) -> bytes:
    return base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))


def github_app(fake: Fake, pub: Path, tmp_path: Path, *, total=3, installation="777"):
    """GitHub's App endpoints: a token for a JWT this App's key signed, a 401
    for any other, and the installation's repositories for that token."""
    def mint(req):
        jwt = req.headers.get("authorization", "").removeprefix("Bearer ")
        header, payload, signature = jwt.split(".")
        sig = tmp_path / "sig"
        sig.write_bytes(_b64(signature))
        ok = subprocess.run(["openssl", "dgst", "-sha256", "-verify", str(pub), "-signature", str(sig)],
                            input=f"{header}.{payload}".encode(), capture_output=True).returncode == 0
        if not ok or json.loads(_b64(payload))["iss"] != 42:
            return 401, {}, {"message": "A JSON web token could not be decoded"}
        return 201, {}, {"token": f"ghs_{MARK}minted"}

    fake.on("POST", f"/gh/app/installations/{installation}/access_tokens", fn=mint)
    fake.on("GET", r"/gh/installation/repositories\?per_page=1",
            fn=lambda req: (200, {}, {"total_count": total, "repositories": []})
            if req.headers.get("authorization") == f"Bearer ghs_{MARK}minted" else (401, {}, {}))


def app_needs(key_path, app_id="42", installation="777"):
    names = ("GITHUB_APP_PRIVATE_KEY_PATH", "GITHUB_APP_ID", "GITHUB_APP_INSTALLATION_ID")
    values = (str(key_path), app_id, installation)
    return ([decl(n, "mcp/github-app") for n in names],
            {n: (v, "fleet") for n, v in zip(names, values) if v is not None})


class TestGithubApp:
    def test_a_key_github_accepts_works_and_its_id_and_installation_mirror_it(
            self, estate, fake, app_key, tmp_path):
        key, pub = app_key
        github_app(fake, pub, tmp_path)
        needs, levels = app_needs(key)
        estate.add("manager", *needs, levels=levels)
        # The plan's pairs are the job's grouping: the ID and installation
        # are the private key's (``part_of``), so they are not pairs of their own.
        fleet = FleetConfig(name="f", manager="manager", service_prefix="t", bots=estate.bots)
        keys = {key for _bot, key in kc.plan_fleet(
            SimpleNamespace(), fleet, endpoints=endpoints(fake), table=table(fake),
            resolve=estate.resolve, gh=None).pairs}
        assert "GITHUB_APP_PRIVATE_KEY_PATH" in keys
        assert not keys & {"GITHUB_APP_ID", "GITHUB_APP_INSTALLATION_ID"}
        found = estate.check()
        main = one(found, "GITHUB_APP_PRIVATE_KEY_PATH")
        assert main.result == "works" and "reaches 3 repositories" in main.detail
        for key_name in ("GITHUB_APP_ID", "GITHUB_APP_INSTALLATION_ID"):
            mirror = one(found, key_name)
            assert (mirror.result, mirror.part_of) == ("works", "GITHUB_APP_PRIVATE_KEY_PATH")

    def test_another_key_can_never_read_works(self, estate, fake, app_key, tmp_path):
        _key, pub = app_key
        github_app(fake, pub, tmp_path)
        other = tmp_path / "other.pem"
        subprocess.run(["openssl", "genrsa", "-out", str(other), "2048"], check=True, capture_output=True)
        needs, levels = app_needs(other)
        estate.add("manager", *needs, levels=levels)
        assert one(estate.check(), "GITHUB_APP_PRIVATE_KEY_PATH").result == "rejected"

    def test_an_installation_github_does_not_have_is_named(self, estate, fake, app_key, tmp_path):
        key, pub = app_key
        github_app(fake, pub, tmp_path)
        fake.on("POST", "/gh/app/installations/999/access_tokens", status=404)
        needs, levels = app_needs(key, installation="999")
        estate.add("manager", *needs, levels=levels)
        found = estate.check()
        main = one(found, "GITHUB_APP_PRIVATE_KEY_PATH")
        assert (main.result, main.at_fault) == ("works", "GITHUB_APP_INSTALLATION_ID")
        assert one(found, "GITHUB_APP_INSTALLATION_ID").at_fault == "GITHUB_APP_INSTALLATION_ID"
        assert one(found, "GITHUB_APP_ID").at_fault is None

    def test_an_installation_that_reaches_no_repository_lacks_permission(
            self, estate, fake, app_key, tmp_path):
        key, pub = app_key
        github_app(fake, pub, tmp_path, total=0)
        needs, levels = app_needs(key)
        estate.add("manager", *needs, levels=levels)
        assert one(estate.check(), "GITHUB_APP_PRIVATE_KEY_PATH").result == "lacks_permission"

    def test_a_key_file_that_cannot_be_read_is_missing(self, estate, tmp_path):
        needs, levels = app_needs(tmp_path / "absent.pem")
        estate.add("manager", *needs, levels=levels)
        assert one(estate.check(), "GITHUB_APP_PRIVATE_KEY_PATH").result == "missing"

    def test_a_file_that_is_not_a_key_is_rejected_without_asking_github(self, estate, fake, tmp_path):
        junk = tmp_path / "junk.pem"
        junk.write_text("not a key\n")
        needs, levels = app_needs(junk)
        estate.add("manager", *needs, levels=levels)
        assert one(estate.check(), "GITHUB_APP_PRIVATE_KEY_PATH").result == "rejected"
        assert fake.count(r"/gh/app/.*") == 0

    def test_an_id_that_is_not_a_number_is_named(self, estate, app_key):
        key, _pub = app_key
        needs, levels = app_needs(key, app_id="my-app")
        estate.add("manager", *needs, levels=levels)
        main = one(estate.check(), "GITHUB_APP_PRIVATE_KEY_PATH")
        assert (main.result, main.at_fault) == ("unknown", "GITHUB_APP_ID")

    def test_no_openssl_says_nothing_of_the_key(self, estate, fake, app_key, tmp_path, monkeypatch):
        key, _pub = app_key
        empty = tmp_path / "no-tools"
        empty.mkdir()
        monkeypatch.setattr(kc, "_SEARCH_PATH", str(empty))
        needs, levels = app_needs(key)
        estate.add("manager", *needs, levels=levels)
        main = one(estate.check(), "GITHUB_APP_PRIVATE_KEY_PATH")
        assert main.result == "unknown" and "openssl is not on this computer" in main.detail
        assert fake.count(r"/gh/app/.*") == 0

    def test_an_id_no_level_sets_is_its_own_missing_and_nothing_is_signed(self, estate, fake, app_key):
        key, _pub = app_key
        needs, levels = app_needs(key, app_id=None)
        estate.add("manager", *needs, levels=levels)
        found = estate.check()
        assert one(found, "GITHUB_APP_ID").result == "missing"
        assert one(found, "GITHUB_APP_PRIVATE_KEY_PATH").at_fault == "GITHUB_APP_ID"
        assert fake.count(r"/gh/app/.*") == 0

    @pytest.mark.parametrize("returncode", [-9, 2])
    def test_an_openssl_that_stops_says_nothing_of_the_key(self, estate, fake, app_key, monkeypatch, returncode):
        """Only exit status 1 is openssl's verdict on the key."""
        key, _pub = app_key
        monkeypatch.setattr(kc.subprocess, "run",
                            lambda args, **kw: subprocess.CompletedProcess(args, returncode, b"", b""))
        needs, levels = app_needs(key)
        estate.add("manager", *needs, levels=levels)
        main = one(estate.check(), "GITHUB_APP_PRIVATE_KEY_PATH")
        assert (main.result, main.failing) == ("unknown", False)
        assert f"openssl stopped with exit status {returncode}" in main.detail
        assert fake.count(r"/gh/app/.*") == 0

    def test_the_key_never_rides_a_command_line(self, estate, fake, app_key, tmp_path, monkeypatch):
        key, pub = app_key
        github_app(fake, pub, tmp_path)
        argv = []
        real = subprocess.run
        monkeypatch.setattr(kc.subprocess, "run",
                            lambda cmd, **kw: (argv.append(list(cmd)), real(cmd, **kw))[1])
        needs, levels = app_needs(key)
        estate.add("manager", *needs, levels=levels)
        estate.check()
        body = key.read_text()
        assert argv and all(body not in arg and MARK not in arg for cmd in argv for arg in cmd)


def gh_stub(tmp_path: Path, *, out="", err="", code=0) -> str:
    stub = tmp_path / "gh"
    stub.write_text(f"#!/bin/sh\nprintf '%s' '{out}'\nprintf '%s' '{err}' >&2\nexit {code}\n")
    stub.chmod(0o755)
    return str(stub)


class TestGhSignIn:
    def project_bot(self, estate):
        estate.add("manager", projects=[GitProject("site", github="acme/site")])

    def test_a_bot_with_github_projects_has_the_sign_in_checked(self, estate, fake, tmp_path):
        fake.on("GET", r"/gh/user/repos\?per_page=1", body=[{"id": 1}])
        self.project_bot(estate)
        answer = one(estate.check(gh=gh_stub(tmp_path, out=PAT)), kc.SIGN_IN)
        assert (answer.result, answer.level, answer.label) == (
            "works", "computer", "This computer's GitHub sign-in")
        assert fake.seen[-1].headers["authorization"] == f"Bearer {PAT}"

    def test_a_signed_out_gh_is_missing(self, estate, tmp_path):
        self.project_bot(estate)
        stub = gh_stub(tmp_path, err="You are not logged into any GitHub hosts. Run gh auth login", code=1)
        assert one(estate.check(gh=stub), kc.SIGN_IN).result == "missing"

    def test_a_sign_in_the_job_cannot_read_is_unknown_and_says_so(self, estate, tmp_path):
        self.project_bot(estate)
        stub = gh_stub(tmp_path, err="keychain locked", code=1)
        answer = one(estate.check(gh=stub), kc.SIGN_IN)
        assert answer.result == "unknown" and "keychain locked" in answer.detail

    def test_a_bot_with_no_github_project_or_no_gh_checks_no_sign_in(self, estate, tmp_path):
        estate.add("manager")
        assert not [r for r in estate.check(gh=gh_stub(tmp_path, out=PAT)).results if r.key == kc.SIGN_IN]
        self.project_bot(estate)
        assert not [r for r in estate.check(gh=None).results if r.key == kc.SIGN_IN]

    def test_an_app_that_serves_all_of_github_takes_the_sign_ins_place(self, estate, tmp_path):
        estate.add("manager", projects=[GitProject("site", github="acme/site")],
                   github_app=GithubAppConfig())
        assert not [r for r in estate.check(gh=gh_stub(tmp_path, out=PAT)).results
                    if r.key == kc.SIGN_IN]

    @pytest.mark.parametrize("login, owners, checked", [
        (COMPUTER, {}, ["worker"]), (APP, {"OneOrg": COMPUTER}, ["manager", "worker"]), (APP, {}, []),
        (Login("key", "ONE_KEY"), {"OneOrg": APP}, [])])
    def test_a_github_line_says_whether_a_bot_uses_the_sign_in(self, estate, fake, tmp_path, login, owners, checked):
        """One that gives every owner this computer's changes nothing, so the manager, without a project, has none to check."""
        fake.on("GET", r"/gh/user/repos\?per_page=1", body=[{"id": 1}])
        line = ConnectorEntry("github", server=False, login=login, owners=owners)
        estate.add("manager").add("worker", projects=[GitProject("site", github="acme/site")])
        for bot in estate.bots.values():
            bot.connectors, bot.github_app = [line], GithubAppConfig()  # an older setting, which the line stands in for
        found = [(r.bot, r.result) for r in estate.check(gh=gh_stub(tmp_path, out=PAT)).results if r.key == kc.SIGN_IN]
        assert found == [(bot, "works") for bot in checked]

    def test_only_the_computers_sign_in_is_sent(self, estate, fake, tmp_path, monkeypatch):
        """#1377, for `host credentials check` and `host doctor --live` alike: a token
        or a gh profile only in the caller's shell, and a bot's own tools/gh first on
        PATH, are not the computer's sign-in, and none of them reaches GitHub."""
        tools = tmp_path / "a-fleet-kept-anywhere/runtime/bots/manager/tools"
        # The bot's composed wrapper, made to answer with the bot's login if it ran.
        bot = BotConfig(bot_id="manager", name="manager", expertise=["eng"])
        composed = composer.compose_tool_outputs(
            bot, FleetConfig(name="f", service_prefix="p", manager="manager", bots={"manager": bot}),
            make_paths(tmp_path), tmp_path)["gh"].splitlines()
        wrapper = "\n".join([*composed[:2], "echo ghs_the_bots_own_login", "exit 0", *composed[2:]])
        installed = tmp_path / "an-unusual-folder"
        shell = "$GH_CONFIG_DIR$GH_TOKEN$GITHUB_TOKEN$GH_ENTERPRISE_TOKEN$GITHUB_ENTERPRISE_TOKEN"
        for folder, text in ((tools, wrapper), (installed, (
                f'#!/bin/sh\n[ -z "{shell}" ] && echo {PAT} || echo ghp_from_the_shell'))):
            folder.mkdir(parents=True)
            (folder / "gh").write_text(text + "\n")
            (folder / "gh").chmod(0o755)
        monkeypatch.setenv("PATH", os.pathsep.join([str(tools), str(installed), os.environ["PATH"]]))
        for name in ("GH_CONFIG_DIR", "GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN",
                     "GITHUB_ENTERPRISE_TOKEN"):
            monkeypatch.setenv(name, "only-in-the-shell")
        fake.on("GET", r"/gh/user/repos\?per_page=1", body=[{"id": 1}])
        self.project_bot(estate)
        assert one(estate.check(gh=kc._FIND), kc.SIGN_IN).result == "works"
        assert [r.headers["authorization"] for r in fake.seen if r.path.startswith("/gh/")] == [
            f"Bearer {PAT}"]


def test_without_gh_no_sign_in_is_checked_and_the_keys_still_are(estate, fake, tmp_path, monkeypatch):
    """gh is optional on Linux. Where it is not installed, the composer writes
    no gh credential helper, so a bot's GitHub projects do not use the sign-in:
    the check looks for gh, finds none, and tests every key as before."""

    nowhere = tmp_path / "no-gh"
    nowhere.mkdir()
    monkeypatch.setenv("PATH", str(nowhere))
    monkeypatch.setattr(tool_resolve, "PROGRAM_FOLDERS", str(nowhere))
    fake.on("GET", r"/gh/user/repos\?per_page=1", body=[{"id": 1}])
    estate.add("manager", GITHUB, projects=[GitProject("site", github="acme/site")],
               levels={"GITHUB_PAT": (PAT, "fleet")})
    found = estate.check(gh=kc._FIND)
    assert [(r.key, r.result) for r in found.results] == [("GITHUB_PAT", "works")]


# ----------------------------------------------------------------------
# Telegram: each bot's token, and the alert chat
# ----------------------------------------------------------------------


def telegram(fake: Fake, tokens: dict[str, str], chats: dict[str, set] | None = None):
    """getMe for each token (to its @username), getChat for the chats each
    token's bot is in; any other token is refused as Telegram refuses it."""
    chats = chats or {}

    def answer(req):
        token, method = re.fullmatch(r"/tg/bot(.+)/(getMe|getChat)", req.path).groups()
        if token not in tokens:
            return 401, {}, {"ok": False, "error_code": 401, "description": f"Unauthorized {token}"}
        if method == "getMe":
            return 200, {}, {"ok": True, "result": {"username": tokens[token]}}
        chat = dict(x.split("=") for x in req.body.decode().split("&"))["chat_id"]
        if chat in chats.get(token, set()):
            return 200, {}, {"ok": True, "result": {"id": chat}}
        return 400, {}, {"ok": False, "error_code": 400, "description": "Bad Request: chat not found"}

    fake.on("GET", r"/tg/bot.+/getMe", fn=answer)
    fake.on("POST", r"/tg/bot.+/getChat", fn=answer)


class TestTelegramTokens:
    def test_a_token_whose_bot_answers_works(self, estate, fake):
        telegram(fake, {TG: "acme_manager_bot"})
        estate.add("manager", telegram=True, handle="acme_manager_bot", token_env="MANAGER_TG",
                   levels={"MANAGER_TG": (TG, "fleet")})
        answer = one(estate.check(), "MANAGER_TG")
        assert (answer.result, answer.level, answer.service) == ("works", "fleet", "telegram")

    def test_another_bots_token_is_rejected(self, estate, fake):
        telegram(fake, {TG: "someone_else_bot"})
        estate.add("manager", telegram=True, handle="acme_manager_bot", token_env="MANAGER_TG",
                   levels={"MANAGER_TG": (TG, "fleet")})
        answer = one(estate.check(), "MANAGER_TG")
        assert answer.result == "rejected" and "another bot's token" in answer.detail

    def test_an_undeclared_username_is_never_compared(self, estate, fake):
        telegram(fake, {TG: "anything_bot"})
        estate.add("manager", telegram=True, token_env="MANAGER_TG", levels={"MANAGER_TG": (TG, "fleet")})
        assert one(estate.check(), "MANAGER_TG").result == "works"

    def test_a_revoked_token_is_rejected_and_its_text_never_holds_it(self, estate, fake):
        telegram(fake, {})
        estate.add("manager", telegram=True, token_env="MANAGER_TG", levels={"MANAGER_TG": (TG, "fleet")})
        answer = one(estate.check(), "MANAGER_TG")
        assert answer.result == "rejected" and "error_code 401" in answer.detail
        assert MARK not in answer.detail

    def test_telegram_failing_is_no_answer(self, estate, fake):
        fake.on("GET", r"/tg/bot.+/getMe", status=502, body={"ok": False, "error_code": 502})
        estate.add("manager", telegram=True, token_env="MANAGER_TG", levels={"MANAGER_TG": (TG, "fleet")})
        assert one(estate.check(), "MANAGER_TG").result == "no_answer"

    def test_with_no_token_in_the_levels_the_channels_own_env_is_checked(self, estate, fake):
        telegram(fake, {TG: "manager_bot"})
        estate.add("manager", telegram=True)
        estate.channel("manager", TG)
        answer = one(estate.check(), "TELEGRAM_BOT_TOKEN")
        assert (answer.result, answer.level) == ("works", "channel")

    def test_no_token_anywhere_is_missing(self, estate):
        estate.add("manager", telegram=True)
        answer = one(estate.check(), "TELEGRAM_BOT_TOKEN")
        assert answer.result == "missing" and "channel's own .env holds no token" in answer.detail

    def test_a_channel_env_that_cannot_be_read_is_unknown_not_missing(self, estate):
        estate.add("manager", telegram=True)
        estate.channel("manager", TG)
        (estate.home / ".claude/channels/telegram-manager/.env").write_bytes(b"\xff\xfe\n")
        answer = one(estate.check(), "TELEGRAM_BOT_TOKEN")
        assert (answer.result, answer.level) == ("unknown", "channel")

    def test_a_bot_marked_to_run_without_a_token_and_a_non_channel_bot_are_left_out(self, estate):
        estate.add("manager", telegram=True, env={"EXPECT_NO_TOKEN": "1"}).add("worker")
        assert estate.check().results == ()


class TestWhatFleetYamlGivesTheBot:
    """`env:` and `secret_files:` of the bot win over its four levels, as `bot.conf` does (#3401)."""

    EXAMPLE = (decl("TOKEN", "integration/example"), decl("PROJECT", "integration/example", secret=False))

    def test_the_value_that_env_gives_is_the_one_that_is_sent(self, estate, fake):
        fake.on("GET", "/example/projects/12", body={"ok": 1})
        estate.add("manager", *self.EXAMPLE, env={"TOKEN": "tok-from-yaml", "PROJECT": 12})
        # No level wins over it, and no line of one makes it uncertain.
        estate.sourced("manager", "export TOKEN='tok-of-the-level'\n[ 1 ] && TOKEN=another\n")
        answer = one(estate.check(), "TOKEN")
        assert (answer.result, answer.level, answer.where, answer.problem) == (
            "works", "env", "env: of manager in fleet.yaml", "TOKEN@env:manager")
        assert fake.seen[-1].headers["authorization"] == "Bearer tok-from-yaml"

    def test_an_empty_one_leaves_the_bot_without_the_key(self, estate, fake):
        estate.add("manager", *self.EXAMPLE, env={"TOKEN": ""})
        # A line that this check cannot read changes nothing: no level wins over fleet.yaml.
        estate.sourced("manager", "export TOKEN='tok-123456'\nexport PROJECT=12\n[ 1 ] && TOKEN=another\n")
        answer = one(estate.check(), "TOKEN")
        assert (answer.result, answer.level, answer.detail) == (
            "missing", "env", "env: in fleet.yaml sets TOKEN empty")
        assert fake.count(r"/example/.*") == 0

    @pytest.mark.parametrize("name", ["TOKEN", "PROJECT", "MANAGER_TG"])
    def test_the_path_that_secret_files_gives_for_a_key_is_not_sent(self, estate, fake, name):
        levels = {"TOKEN": ("tok-123456", "fleet"), "PROJECT": ("12", "fleet"), "MANAGER_TG": (TG, "fleet")}
        telegram(fake, {TG: "manager_bot"})
        fake.on("GET", "/example/projects/12", body={"ok": 1})
        estate.add("manager", *self.EXAMPLE, telegram=True, token_env="MANAGER_TG", levels=levels,
                   secret_files={name: "secrets/one"})
        found = estate.check()
        answer = one(found, name if name != "PROJECT" else "TOKEN")
        assert (answer.result, answer.checked, answer.at_fault) == ("unknown", False, None)
        assert answer.detail.startswith(f"Not checked: secret_files: in fleet.yaml gives the bot the path of a file as {name}")
        assert not any("secrets" in str(vars(seen)) for seen in fake.seen) and "secrets/one" not in repr(found)
        assert fake.count(r"/tg/.*") == (name != "MANAGER_TG") and fake.count(r"/example/.*") == (name == "MANAGER_TG")

    def test_a_key_that_is_a_files_path_is_checked_with_it(self, estate, fake, app_key, tmp_path):
        key, pub = app_key
        github_app(fake, pub, tmp_path)
        needs, levels = app_needs(key)
        shutil.copyfile(key, estate.home / "app.pem")
        levels.pop("GITHUB_APP_PRIVATE_KEY_PATH")
        estate.add("manager", *needs, levels=levels, secret_files={"GITHUB_APP_PRIVATE_KEY_PATH": "app.pem"})
        answer = one(estate.check(), "GITHUB_APP_PRIVATE_KEY_PATH")
        assert (answer.result, answer.level) == ("works", "secret_files")

    def test_the_alert_chat_is_still_the_one_the_managers_levels_name(self, estate, fake):
        """A fleet notification reads those four alone, whatever fleet.yaml gives the manager's session."""
        chat, state = TestAlertChat.CHAT, estate.home / ".claude/channels/telegram-pair"
        telegram(fake, {TG: "pair_bot"}, {TG: {chat}})
        estate.add("manager", env={"TELEGRAM_GROUP_CHAT_ID": "-1009999999999", "TELEGRAM_BOT_TOKEN": "made-up"},
                   levels={"TELEGRAM_GROUP_CHAT_ID": (chat, "fleet"), "TELEGRAM_STATE_DIR": (str(state), "fleet"),
                           "TELEGRAM_BOT_TOKEN": (TG, "bot")})
        route = estate.check().route
        assert (route.chat, route.answer.result, route.tiers["TELEGRAM_BOT_TOKEN"]) == (chat, "works", TG)


class TestAlertChat:
    CHAT = "-1001234567890"

    def test_a_working_manager_sends_and_its_chat_is_checked(self, estate, fake):
        telegram(fake, {TG: "m_bot"}, {TG: {self.CHAT}})
        estate.chat = self.CHAT
        estate.add("manager", telegram=True, token_env="M_TG", levels={"M_TG": (TG, "fleet")})
        found = estate.check()
        route = found.route
        assert (route.sender, route.source, route.answer.result) == ("manager", "chosen", "works")
        assert route.tiers["TELEGRAM_GROUP_CHAT_ID"] == self.CHAT
        chat = one(found, kc.ALERT_CHAT)
        assert (chat.level, chat.result) == ("computer", "works")
        assert chat.detail.startswith("sent as manager: ")

    def test_a_dead_manager_token_cannot_silence_the_alert_about_it(self, estate, fake):
        live = TG + "live"
        telegram(fake, {live: "w_bot"}, {live: {self.CHAT}})
        estate.chat = self.CHAT
        estate.add("manager", telegram=True, token_env="M_TG", levels={"M_TG": (TG, "fleet")})
        estate.add("worker", telegram=True, token_env="W_TG", levels={"W_TG": (live, "fleet")})
        found = estate.check()
        assert one(found, "M_TG").result == "rejected"
        assert (found.route.sender, found.route.answer.result) == ("worker", "works")
        assert found.route.tiers["TELEGRAM_BOT_TOKEN"] == live

    def test_a_sender_that_cannot_see_the_chat_is_rejected(self, estate, fake):
        telegram(fake, {TG: "m_bot"}, {})
        estate.chat = self.CHAT
        estate.add("manager", telegram=True, token_env="M_TG", levels={"M_TG": (TG, "fleet")})
        answer = estate.check().route.answer
        assert answer.result == "rejected" and "chat not found" in answer.detail

    def test_no_working_bot_in_the_chat_is_rejected(self, estate, fake):
        telegram(fake, {})
        estate.chat = self.CHAT
        estate.add("manager", telegram=True, token_env="M_TG", levels={"M_TG": (TG, "fleet")})
        assert estate.check().route.answer.detail == "no bot in the alert chat has a working Telegram token"

    def test_a_chat_whose_every_token_got_no_answer_is_no_answer(self, estate, fake):
        """An outage says nothing of the tokens, so it says nothing of the chat."""
        fake.on("GET", r"/tg/bot.+/getMe", status=502, body={"ok": False, "error_code": 502})
        estate.chat = self.CHAT
        estate.add("manager", telegram=True, token_env="M_TG", levels={"M_TG": (TG, "fleet")})
        estate.add("worker", telegram=True, token_env="W_TG", levels={"W_TG": (TG + "worker", "fleet")})
        found = estate.check()
        assert found.route.sender is None
        assert found.route.answer == kc.Answer(
            "no_answer", "no bot in the alert chat has a Telegram token that could be confirmed; "
                         "manager: getMe: error_code 502")
        assert not one(found, kc.ALERT_CHAT).failing

    def test_a_token_without_an_answer_beside_a_refused_one_is_no_answer(self, estate, fake):
        telegram(fake, {})
        fake.on("GET", rf"/tg/bot{TG}worker/getMe", status=502, body={"ok": False, "error_code": 502})
        estate.chat = self.CHAT
        estate.add("manager", telegram=True, token_env="M_TG", levels={"M_TG": (TG, "fleet")})
        estate.add("worker", telegram=True, token_env="W_TG", levels={"W_TG": (TG + "worker", "fleet")})
        found = estate.check()
        assert one(found, "M_TG").result == "rejected"
        assert found.route.answer.result == "no_answer"
        assert found.route.answer.detail.endswith("; worker: getMe: error_code 502")

    def test_a_channel_file_that_cannot_be_read_beside_a_refused_token_is_unknown(self, estate, fake):
        telegram(fake, {})
        estate.chat = self.CHAT
        estate.add("manager", telegram=True, token_env="M_TG", levels={"M_TG": (TG, "fleet")})
        estate.add("worker", telegram=True)
        estate.channel("worker", TG)
        (estate.home / ".claude/channels/telegram-worker/.env").write_bytes(b"\xff\xfe\n")
        answer = estate.check().route.answer
        assert answer.result == "unknown" and "; worker: " in answer.detail
        assert answer.detail.endswith("the channel's own .env cannot be read")

    def test_a_run_with_no_answers_opens_no_problem_and_ends_none(self, estate, fake):
        from claudlobby import key_problems as kp

        fake.on("GET", r"/tg/bot.+/getMe", status=502, body={"ok": False, "error_code": 502})
        estate.chat = self.CHAT
        estate.add("manager", telegram=True, token_env="M_TG", levels={"M_TG": (TG, "fleet")})
        groups = kp.group_results(estate.check().results)
        before, now = (datetime(2026, 12, day, tzinfo=timezone.utc) for day in (1, 3))
        chat = f"{kc.ALERT_CHAT}@computer"
        first_run = kp.Record({}, {}, {}, {})
        assert kp.decide(groups, first_run, now, "f") == []
        open_already = kp.Record({chat: kp.Episode(before, 0)}, {}, {chat: now}, {})
        assert kp.decide(groups, open_already, now, "f") == []

    def test_a_fleet_with_no_chat_has_no_route(self, estate):
        estate.add("manager")
        found = estate.check()
        assert found.route is None and not [r for r in found.results if r.key == kc.ALERT_CHAT]

    def test_the_alert_chats_address_is_named_before_it_is_asked(self, estate, fake, tmp_path):
        """#1377: the manager's tier pair, with no channel bot whose own check
        would name Telegram, is among the addresses a plan names before its
        run asks Telegram about the chat."""
        state = tmp_path / "telegram-m_bot"
        state.mkdir()
        (state / ".env").write_text(f"TELEGRAM_BOT_TOKEN={TG}\n")
        telegram(fake, {TG: "m_bot"}, {TG: {self.CHAT}})
        estate.add("manager", levels={"TELEGRAM_GROUP_CHAT_ID": (self.CHAT, "fleet"),
                                      "TELEGRAM_STATE_DIR": (str(state), "fleet")})
        fleet = FleetConfig(name="f", manager="manager", service_prefix="t", bots=estate.bots)
        plan = kc.plan_fleet(SimpleNamespace(), fleet, endpoints=endpoints(fake), table=table(fake),
                             resolve=estate.resolve, gh=None)
        assert plan.targets == [] and not plan.answers_nothing
        assert plan.pairs == {("manager", kc.ALERT_CHAT)}
        assert plan.hosts == (fake.base.removeprefix("http://"),) and fake.seen == []
        found = plan.run()
        assert (found.route.source, found.route.answer.result) == ("tiers", "works")
        assert {(r.bot, r.key) for r in found.results} == plan.pairs
        assert fake.count(r"/tg/bot.+/getChat") == 1


# ----------------------------------------------------------------------
# A key never leaves the process
# ----------------------------------------------------------------------


def test_a_marked_fake_key_appears_in_no_result_record_or_argument(estate, fake, tmp_path, monkeypatch):
    """Every kind of check, each answering with the key echoed back where a
    provider might: no result, route, sample, event or command line holds it."""
    from claudlobby import key_problems

    fake.on("GET", r"/gh/user/repos\?per_page=1", status=401, body={"message": f"bad {PAT}"})
    fake.on("POST", "/railway/graphql", body={"errors": [{"message": f"bad token {PAT}"}]})
    fake.page("/railwaystatus", "railway-operational")
    telegram(fake, {})
    argv = []
    real = subprocess.run
    monkeypatch.setattr(kc.subprocess, "run", lambda cmd, **kw: (argv.append(list(cmd)), real(cmd, **kw))[1])
    estate.chat = "-1001234567890"
    estate.add("manager", GITHUB, RAILWAY, telegram=True, token_env="M_TG",
               projects=[GitProject("site", github="acme/site")],
               levels={"GITHUB_PAT": (PAT, "fleet"), "RAILWAY_TOKEN": (PAT, "fleet"), "M_TG": (TG, "fleet")})
    found = estate.check(gh=gh_stub(tmp_path, out=PAT))
    assert {r.result for r in found.results} == {"rejected"}
    rows = found.results
    assert one(found, kc.ALERT_CHAT).result == "rejected"
    groups = key_problems.group_results(rows)
    now = datetime.now(timezone.utc)
    notices = key_problems.decide(groups, key_problems.Record({}, {}, {}, {}), now, "f")
    written = json.dumps([key_problems.samples("f", rows, now), key_problems.events("f", notices, now),
                          [n.text for n in notices]])
    assert notices and MARK not in written
    assert MARK not in repr(found.results) and MARK not in repr(found.route)
    assert all(MARK not in arg for cmd in argv for arg in cmd)


def test_declarations_that_cannot_be_read_stop_the_check(estate, monkeypatch):
    from claudlobby.credentials import DeclarationsUnreadable

    def unreadable(name, b, paths, **_):
        raise DeclarationsUnreadable(name, OSError("library/mcp/github.json cannot be read"))

    monkeypatch.setattr("claudlobby.credentials.declared_by_bot", unreadable)
    estate.add("manager")
    with pytest.raises(DeclarationsUnreadable):
        estate.check()


def test_the_shipped_table_loads_and_names_only_known_kinds():
    rows = kc.load_table(LIBRARY)
    assert {"github", "github-app", "railway"} <= set(rows)
    assert {row.check["kind"] for service in rows.values() for row in service.values() if row.check} <= kc.KINDS


# ----------------------------------------------------------------------
# Cases carried over from the shell check's tests (#3400)
# ----------------------------------------------------------------------


def test_a_key_no_bot_declares_gets_no_request_and_no_row(estate, fake):
    """A value in a level is not a need: only what a bot declares is tested."""
    estate.add("manager", levels={"RAILWAY_TOKEN": ("tok-123456", "fleet"), "GITHUB_PAT": (PAT, "fleet")})
    assert estate.check().results == () and fake.seen == []


def test_a_key_two_declarations_name_is_one_row(estate, fake):
    """GITHUB_PAT named by the GitHub server and as an org's push token is one
    key: one row, one request."""
    fake.on("GET", r"/gh/user/repos\?per_page=1", body=[{"id": 1}])
    estate.add("manager", GITHUB, decl("GITHUB_PAT", "git_credentials/acme"),
               levels={"GITHUB_PAT": (PAT, "fleet")})
    found = estate.check()
    assert [(r.key, r.service, r.result) for r in found.results] == [("GITHUB_PAT", "github", "works")]
    assert fake.count(r"/gh/user/repos.*") == 1


def test_a_telegram_declaration_adds_no_second_row(estate, fake):
    telegram(fake, {TG: "m_bot"})
    estate.add("manager", decl("M_TG", "telegram/manager"), telegram=True, token_env="M_TG",
               levels={"M_TG": (TG, "fleet")})
    assert [(r.key, r.service) for r in estate.check().results] == [("M_TG", "telegram")]


def test_a_value_in_the_process_environment_never_stands_in_for_a_level(estate, fake, monkeypatch):
    """The check reads each bot's levels, never its own environment: a token
    the job happens to inherit cannot make a bot's missing key work."""
    monkeypatch.setenv("GITHUB_PAT", PAT)
    monkeypatch.setenv("RAILWAY_TOKEN", "tok-123456")
    estate.add("manager", GITHUB, RAILWAY)
    found = estate.check()
    assert {r.key: r.result for r in found.results} == {"GITHUB_PAT": "missing", "RAILWAY_TOKEN": "missing"}
    assert fake.seen == []


@pytest.mark.parametrize("body", ["not json", "[]", '{"page": {}}'])
def test_a_status_page_it_cannot_read_never_hides_a_refusal(estate, fake, body):
    fake.on("POST", "/railway/graphql", status=401)
    fake.on("GET", "/railwaystatus", body=body)
    estate.add("manager", RAILWAY, levels={"RAILWAY_TOKEN": ("tok-123456", "fleet")})
    assert one(estate.check(), "RAILWAY_TOKEN").result == "rejected"


@pytest.mark.parametrize("status,result", [(502, "no_answer"), (429, "no_answer"), (403, "lacks_permission")])
def test_github_answers_read_as_their_results(estate, fake, status, result):
    fake.on("GET", r"/gh/user/repos\?per_page=1", status=status)
    estate.add("manager", GITHUB, levels={"GITHUB_PAT": (PAT, "fleet")})
    assert one(estate.check(), "GITHUB_PAT").result == result


@pytest.mark.parametrize("page,status,result", [
    ("github-api-incident", 401, "no_answer"),
    ("github-operational", 403, "lacks_permission"),
    ("github-operational", 503, "no_answer"),
])
def test_the_apps_token_request_reads_through_githubs_state(estate, fake, app_key, page, status, result):
    key, _pub = app_key
    fake.page("/ghstatus", page)
    fake.on("POST", "/gh/app/installations/777/access_tokens", status=status)
    needs, levels = app_needs(key)
    estate.add("manager", *needs, levels=levels)
    assert one(estate.check(), "GITHUB_APP_PRIVATE_KEY_PATH").result == result


def test_the_shipped_railway_rows_ask_what_each_token_can_answer(estate, fake):
    """An account token answers `me`, a workspace token `projects`; each is
    tested on its own, so one that is refused never condemns the other."""
    def answer(req):
        query = json.loads(req.body)["query"]
        token = req.headers["authorization"].removeprefix("Bearer ")
        if token == "account-token" and "me{" in query:
            return 200, {}, {"data": {"me": {"email": "x"}}}
        return 200, {}, {"errors": [{"message": "Not Authorized"}]}

    fake.on("POST", "/backboard/graphql/v2", fn=answer)
    fake.page("/railwaystatus", "railway-operational")
    rows = kc.load_table(LIBRARY)
    for row in rows["railway"].values():
        row.check["request"] = f"POST {fake.base}/backboard/graphql/v2"
        row.check["status_page"] = {"url": f"{fake.base}/railwaystatus", "component": "API"}
    estate.table = rows
    estate.add("manager", decl("RAILWAY_PERSONAL_TOKEN", "integration/railway"),
               decl("RAILWAY_PERSONAL_PROJECT_TOKEN", "integration/railway"),
               levels={"RAILWAY_PERSONAL_TOKEN": ("account-token", "fleet"),
                       "RAILWAY_PERSONAL_PROJECT_TOKEN": ("workspace-token", "fleet")})
    found = estate.check()
    assert one(found, "RAILWAY_PERSONAL_TOKEN").result == "works"
    assert one(found, "RAILWAY_PERSONAL_PROJECT_TOKEN").result == "rejected"
    asked = {json.loads(s.body)["query"] for s in fake.seen if s.path.startswith("/backboard")}
    assert asked == {"query{me{email}}", "query{projects{edges{node{id}}}}"}


def test_a_declared_username_equal_to_the_bot_id_is_still_compared(estate, fake):
    telegram(fake, {TG: "someone_else_bot"})
    estate.add("manager", telegram=True, handle="manager", token_env="M_TG", levels={"M_TG": (TG, "fleet")})
    assert one(estate.check(), "M_TG").result == "rejected"


class TestWhoSendsTheAlerts:
    CHAT = "-1001234567890"

    def test_the_manager_sends_though_a_working_bot_sorts_before_it(self, estate, fake):
        early = TG + "early"
        telegram(fake, {TG: "m_bot", early: "a_bot"}, {TG: {self.CHAT}, early: {self.CHAT}})
        estate.chat = self.CHAT
        estate.add("aaa", telegram=True, token_env="A_TG", levels={"A_TG": (early, "fleet")})
        estate.add("manager", telegram=True, token_env="M_TG", levels={"M_TG": (TG, "fleet")})
        assert estate.check().route.sender == "manager"

    def test_a_working_bot_outside_the_chat_never_carries_its_alert(self, estate, fake):
        outside = TG + "outside"
        telegram(fake, {outside: "w_bot"}, {outside: {"-1009999999999"}})
        estate.chat = self.CHAT
        estate.add("manager", telegram=True, token_env="M_TG", levels={"M_TG": (TG, "fleet")})
        estate.add("worker", telegram=True, chat="-1009999999999", token_env="W_TG",
                   levels={"W_TG": (outside, "fleet")})
        route = estate.check().route
        assert route.sender is None
        assert route.answer.detail == "no bot in the alert chat has a working Telegram token"

    def test_the_managers_tier_pair_is_tested_as_declared(self, estate, fake):
        telegram(fake, {TG: "pair_bot"}, {TG: {self.CHAT}})
        state_dir = estate.home / ".claude/channels/telegram-pair"
        estate.add("manager", levels={"TELEGRAM_GROUP_CHAT_ID": (self.CHAT, "fleet"),
                                      "TELEGRAM_STATE_DIR": (str(state_dir), "fleet"),
                                      "TELEGRAM_BOT_TOKEN": (TG, "bot")})
        route = estate.check().route
        assert (route.source, route.sender, route.answer.result) == ("tiers", "pair", "works")
        assert route.tiers["TELEGRAM_STATE_DIR"] == str(state_dir)

    def test_a_tier_pair_with_no_token_reads_from_its_channel_or_is_missing(self, estate, fake):
        telegram(fake, {TG: "pair_bot"}, {TG: {self.CHAT}})
        state_dir = estate.home / ".claude/channels/telegram-pair"
        estate.add("manager", levels={"TELEGRAM_GROUP_CHAT_ID": (self.CHAT, "fleet"),
                                      "TELEGRAM_STATE_DIR": (str(state_dir), "fleet")})
        route = estate.check().route
        assert route.answer.result == "missing" and "pair has no token" in route.answer.detail
        estate.channel("pair", TG)
        assert estate.check().route.answer.result == "works"

    def test_an_escalation_chat_declared_without_its_sender_is_refused(self, estate):
        estate.pulse = FleetPulseConfig(escalation_chat_id="-1007777777777")
        estate.add("manager")
        route = estate.check().route
        assert (route.source, route.refused, route.answer.result) == ("escalation", True, "rejected")
        assert "fleet_pulse.escalation_state_dir" in route.answer.detail

    def test_an_escalation_pair_is_tested_through_its_senders_channel(self, estate, fake):
        telegram(fake, {TG: "esc_bot"}, {TG: {"-1007777777777"}})
        estate.channel("esc", TG)
        estate.pulse = FleetPulseConfig(escalation_chat_id="-1007777777777",
                                        escalation_state_dir=str(estate.home / ".claude/channels/telegram-esc"))
        estate.chat = self.CHAT
        estate.add("manager")
        route = estate.check().route
        assert (route.chat, route.sender, route.source, route.answer.result) == (
            "-1007777777777", "esc", "escalation", "works")


@pytest.fixture
def library_paths(tmp_path, monkeypatch):
    from dataclasses import replace

    from claudlobby.paths import Paths
    from tests.package_fixtures import git_package

    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    root = tmp_path / "root"
    fleet_root = root / "local" / "f"
    fleet_root.mkdir(parents=True)
    package = git_package(root)
    return Paths(root=root, fleet_dir=fleet_root, package=replace(package, native=package.runtime_native))


ROSTERS = {
    "connectors only": {"manager": {"connectors": ["github"]}, "worker": {"connectors": ["railway"]}},
    "github_app only": {"manager": {"github_app": True}},
    "github_app and the App connector": {"manager": {"github_app": True, "connectors": ["github-app"]}},
    "git_credentials only": {"manager": {"git_credentials": {"Acme-Org": "ACME_PUSH_TOKEN"}}},
    "a github line": {"manager": {"line": (APP, {"OneOrg": Login("key", "ONE_KEY"), "TwoOrg": COMPUTER})},
                      "worker": {"line": (Login("key", "MAIN_KEY"), {})}},
    "telegram token only": {"manager": {}, "worker": {"telegram": ("w_bot", "WORKER_TG_TOKEN")}},
    "all of them": {
        "manager": {"github_app": True, "connectors": ["github"],
                    "git_credentials": {"Acme-Org": "ACME_PUSH_TOKEN", "Gamma": "GITHUB_PAT"}},
        "worker": {"connectors": ["railway"], "telegram": ("w_bot", "WORKER_TG_TOKEN"),
                   "git_credentials": {"Beta": "BETA_PUSH_TOKEN"}}},
}


@pytest.mark.parametrize("roster", sorted(ROSTERS))
def test_the_key_check_and_the_reconcile_read_one_walk(fake, library_paths, roster):
    """#2968: the key check, the reconcile and the doctor read one walk for
    what a bot declares (``credentials.declared_by_bot``), so for the same
    roster the check tests exactly the keys the reconcile counts, each for
    the bots that declare it. Here no level sets any, so each is missing and
    nothing is sent."""
    from claudlobby.credentials import declared_for_fleet

    def equipment(spec):
        out = {"channels": []}
        if "connectors" in spec:
            out["connectors"] = [ConnectorEntry(name) for name in spec["connectors"]]
        if "line" in spec:
            login, owners = spec["line"]
            out["connectors"] = [ConnectorEntry("github", server=False, login=login, owners=owners)]
        if spec.get("github_app"):
            out["github_app"] = GithubAppConfig()
        if "git_credentials" in spec:
            out["git_credentials"] = spec["git_credentials"]
        if "telegram" in spec:
            handle, token_env = spec["telegram"]
            out["telegram"] = TelegramConfig(handle=handle, token_env=token_env)
        return out

    fleet = FleetConfig(name="f", manager="manager", service_prefix="t", bots={
        name: BotConfig(bot_id=name, name=name, expertise=["x"], **equipment(spec))
        for name, spec in ROSTERS[roster].items()})
    declarations, _ = declared_for_fleet(fleet, library_paths)
    counted = {(bot, d.var) for d in declarations for bot in d.equipped_by}
    found = kc.check_fleet(library_paths, fleet, endpoints=endpoints(fake),
                           resolve=lambda paths, **kwargs: {}, gh=None)
    assert {(r.bot, r.key) for r in found.results} == counted and counted
    assert {r.result for r in found.results} == {"missing"} and fake.seen == []


def test_a_projects_declared_key_is_in_the_one_walk(fake, library_paths):
    """#2489: a key a project declares (`validation.preview.bypass_env`) is a
    surface of the one walk, so the key check lists it for exactly the bots
    the reconcile counts: the bot whose scope reaches the project (written
    bare, with its org, and in another case) and the bot that keeps its git
    copy, never the third. No check is written for it, so a set value reads
    "Not checked"; an unset one is missing."""
    from claudlobby.config import ProjectConfig, ProjectValidationConfig, ScopeConfig
    from claudlobby.credentials import declared_for_fleet

    shop = ProjectConfig(key="shop", title="Shop", repos=["Acme/Storefront"],
                         validation=ProjectValidationConfig(
                             tier="preview", preview={"bypass_env": "SHOP_BYPASS_SECRET"}))
    fleet = FleetConfig(name="f", manager="manager", service_prefix="t", projects={"shop": shop},
                        bots={
        "manager": BotConfig(bot_id="manager", name="manager", expertise=["x"], channels=[],
                             scope=ScopeConfig(org="acme", repos=["storefront"])),
        "worker": BotConfig(bot_id="worker", name="worker", expertise=["x"], channels=[],
                            projects=[GitProject(name="shop", local="/srv/git/shop.git")]),
        "other": BotConfig(bot_id="other", name="other", expertise=["x"], channels=[],
                           scope=ScopeConfig(org="acme", repos=["elsewhere"]))})
    declarations, _ = declared_for_fleet(fleet, library_paths)
    counted = {(bot, d.var) for d in declarations for bot in d.equipped_by}
    assert counted == {("manager", "SHOP_BYPASS_SECRET"), ("worker", "SHOP_BYPASS_SECRET")}
    assert {(d.kind, d.source) for d in declarations} == {("project", "shop")}

    def levels(paths, *, bot_name, fleet_name):
        value = SimpleNamespace(name="SHOP_BYPASS_SECRET", value="bypass-xxxxxxxx", tier="fleet")
        return {"SHOP_BYPASS_SECRET": value} if bot_name == "manager" else {}

    found = kc.check_fleet(library_paths, fleet, endpoints=endpoints(fake), resolve=levels, gh=None)
    assert {(r.bot, r.key): (r.result, r.checked) for r in found.results} == {
        ("manager", "SHOP_BYPASS_SECRET"): ("unknown", False),
        ("worker", "SHOP_BYPASS_SECRET"): ("missing", False)}
    assert fake.seen == []


# ----------------------------------------------------------------------
# A level as the bot's shell reads it
# ----------------------------------------------------------------------


class TestAsTheShellReadsIt:
    """A bot's session sources each level in a shell, while the check reads it
    line by line: where the two could differ, nothing is sent."""

    def test_a_telegram_token_that_names_another_value_is_never_sent(self, estate, fake):
        telegram(fake, {TG: "acme_manager_bot"})
        estate.add("manager", telegram=True, token_env="MANAGER_TG")
        estate.sourced("manager", f"MANAGER_TG=$OTHER\nOTHER={TG}\n")
        answer = one(estate.check(), "MANAGER_TG")
        assert (answer.result, answer.failing) == ("unknown", False)
        assert "MANAGER_TG names another value" in answer.detail
        assert fake.seen == []

    def test_a_quoted_telegram_token_is_tested(self, estate, fake):
        telegram(fake, {TG: "acme_manager_bot"})
        estate.add("manager", telegram=True, handle="acme_manager_bot", token_env="MANAGER_TG")
        estate.sourced("manager", f"export MANAGER_TG='{TG}'\n")
        assert one(estate.check(), "MANAGER_TG").result == "works"

    def test_a_line_with_a_space_before_its_sign_sets_nothing_else(self, estate, fake):
        """To a shell it is a command with that name, so it neither gives the name a value nor any other one."""
        telegram(fake, {TG: "acme_manager_bot"})
        estate.add("manager", telegram=True, token_env="MANAGER_TG")
        for text, result in ((f"MANAGER_TG='{TG}'\nOTHER = MANAGER_TG\n", "works"), ("OTHER = MANAGER_TG\n", "missing")):
            estate.sourced("manager", text)
            assert one(estate.check(), "MANAGER_TG").result == result

    @pytest.mark.parametrize("token_env, name", [("MANAGER_TG", "MANAGER_TG"), (None, "TELEGRAM_BOT_TOKEN")])
    def test_a_token_without_export_is_tested(self, estate, fake, token_env, name):
        """The session's own shell reads the variable token_env names, and exports the channel's own to it."""
        token = f"{TG}|x"
        telegram(fake, {token: "acme_manager_bot"})
        estate.add("manager", telegram=True, token_env=token_env)
        estate.sourced("manager", f"{name}='{token}'\n")
        assert one(estate.check(), name).result == "works"

    def test_a_github_token_that_runs_a_command_is_never_sent(self, estate, fake):
        estate.add("manager", GITHUB)
        estate.sourced("manager", "GITHUB_PAT=$(gh auth token)\n")
        found = one(estate.check(), "GITHUB_PAT")
        assert (found.result, found.failing) == ("unknown", False) and "runs a command" in found.detail
        assert fake.count(r"/gh/user/.*") == 0

    @pytest.mark.parametrize("written", ["~/app.pem", '"$HOME/app.pem"', "${HOME}/app.pem"])
    def test_an_apps_key_path_from_home_is_found_as_the_shell_finds_it(
            self, estate, fake, app_key, tmp_path, written):
        key, pub = app_key
        github_app(fake, pub, tmp_path)
        shutil.copy(key, estate.home / "app.pem")
        needs, _levels = app_needs(key)
        estate.add("manager", *needs)
        estate.sourced("manager", f"GITHUB_APP_PRIVATE_KEY_PATH={written}\nGITHUB_APP_ID=42\n"
                                  "GITHUB_APP_INSTALLATION_ID=777\n")
        assert one(estate.check(), "GITHUB_APP_PRIVATE_KEY_PATH").result == "works"

    def test_an_apps_id_that_names_another_value_is_never_sent(self, estate, fake, app_key):
        key, _pub = app_key
        needs, _levels = app_needs(key)
        estate.add("manager", *needs)
        estate.sourced("manager", f"GITHUB_APP_PRIVATE_KEY_PATH={key}\nGITHUB_APP_ID=$ID\nID=42\n"
                                  "GITHUB_APP_INSTALLATION_ID=777\n")
        main = one(estate.check(), "GITHUB_APP_PRIVATE_KEY_PATH")
        assert (main.result, main.failing) == ("unknown", False)
        assert "GITHUB_APP_ID names another value" in main.detail
        assert fake.count(r"/gh/app/.*") == 0
