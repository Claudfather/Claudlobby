"""What the key check sends, and how it reads a 403 (#3588).

One server on 127.0.0.1 plays the provider and its status page. No real key,
provider or network is touched.
"""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import threading

import pytest

from claudlobby import key_checks as kc
from tests.fixtures.fake_provider import LIBRARY

DENIED = b'{"message": "Resource not accessible by personal access token", "status": "403"}'


class Provider:
    """Answers every request with ``reply`` and keeps the client names it was sent."""

    base = ""
    reply = (200, {}, b"{}")

    def __init__(self):
        self.clients = []

    def check(self, service: str) -> kc.Answer:
        """Run the shipped check of one service against this server."""
        session = kc._Session(kc.Endpoints(github=self.base, github_status=f"{self.base}/status"), None)
        if service == "github":
            return kc._github_token(session, "ghp_xxxxxxxxxxxxxxxxxxxx")
        row = kc.load_table(LIBRARY)["railway"]["RAILWAY_PERSONAL_TOKEN"]
        row.check["request"] = f"POST {self.base}/graphql/v2"
        row.check["status_page"] = {"url": f"{self.base}/status", "component": "API"}
        return kc._http_check(session, row, {"RAILWAY_PERSONAL_TOKEN": "tok-123456"})


@pytest.fixture
def provider():
    state = Provider()

    class Handler(BaseHTTPRequestHandler):
        def _serve(self):
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            state.clients.append(self.headers.get_all("User-Agent"))
            status, headers, body = state.reply
            self.send_response(status)
            for name, value in headers.items():
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        do_GET = do_POST = _serve

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
    state.base = f"http://127.0.0.1:{server.server_address[1]}"
    yield state
    server.shutdown()
    server.server_close()


SERVICES = pytest.mark.parametrize("service", ["railway", "github"])


@SERVICES
def test_the_key_request_and_the_status_page_request_carry_the_client_name(provider, service):
    provider.reply = (403, {}, DENIED)
    provider.check(service)
    assert provider.clients == [["key-check"], ["key-check"]]


def test_a_client_name_the_caller_passes_wins(provider):
    kc._Session(kc.Endpoints(), None).fetch("GET", provider.base, {"user-agent": "another"})
    assert provider.clients == [["another"]]


@SERVICES
@pytest.mark.parametrize("body", [b"error code: 1010", b"<html>Forbidden</html>", b""],
                         ids=["text", "page", "empty"])
def test_a_403_that_is_not_json_neither_opens_nor_ends_a_problem(provider, service, body):
    provider.reply = (403, {}, body)
    answer = provider.check(service)
    assert answer.result == "no_answer" and answer.result not in kc.DEFINITE
    assert answer.detail.endswith("HTTP 403, not the provider's own answer")


@SERVICES
def test_a_403_with_the_providers_json_error_still_lacks_permission(provider, service):
    provider.reply = (403, {}, DENIED)
    assert provider.check(service).result == "lacks_permission"


@SERVICES
@pytest.mark.parametrize("body", [DENIED, b"slow down"], ids=["json", "text"])
@pytest.mark.parametrize("headers", [{"X-RateLimit-Remaining": "0"}, {"Retry-After": "60"}],
                         ids=["remaining", "retry-after"])
def test_a_rate_limited_403_reads_as_one(provider, service, headers, body):
    provider.reply = (403, headers, body)
    answer = provider.check(service)
    assert answer.result == "no_answer"
    assert answer.detail.endswith("HTTP 403, rate limited")
