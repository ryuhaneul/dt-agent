"""Isolated tests of the GitHub REST helper."""

import http.client
import importlib.util
import io
import json
import os
import ssl
import sys
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import ModuleType

import pytest

TOOL = (
    Path(__file__).resolve().parents[2] / "ductor_bot/_home_defaults/workspace/tools/github_api.py"
)
TOKEN = "test-only-primary"
OTHER = "test-only-secondary"


class SecretsError(RuntimeError):
    pass


@pytest.fixture
def helper(monkeypatch):
    for key in ("GH_TOKEN", "GITHUB_TOKEN"):
        monkeypatch.delenv(key, raising=False)
    fake = ModuleType("_secrets")
    values = {"GH_TOKEN": TOKEN}
    reads = []

    def store(*keys):
        reads.append(keys)
        return values.copy()

    fake.store_secrets = store
    fake.SecretsError = SecretsError
    monkeypatch.syspath_prepend(str(TOOL.parent))
    monkeypatch.setitem(sys.modules, "_secrets", fake)
    spec = importlib.util.spec_from_file_location("github_api_test", TOOL)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert reads == []
    requests = []

    def open_request(request):
        requests.append(request)
        return io.BytesIO(b'{"ok": true}')

    monkeypatch.setattr(module, "_open", open_request)
    return module, values, reads, requests, fake


def test_token_is_private(helper, capsys):
    module, _, reads, requests, _ = helper
    before = dict(os.environ)
    assert module.api("GET", "/user") == {"ok": True}
    assert reads == [("GH_TOKEN", "GITHUB_TOKEN")]
    assert requests[0].get_header("Authorization") == f"Bearer {TOKEN}"
    assert requests[0].get_header("Accept") == "application/vnd.github+json"
    assert dict(os.environ) == before
    for value in (
        *vars(module).values(),
        module.api.__dict__,
        module.api.__defaults__,
        module.api.__kwdefaults__,
    ):
        assert TOKEN not in repr(value)
    assert TOKEN not in "".join(capsys.readouterr())


@pytest.mark.parametrize(
    ("env", "stored", "expected", "count"),
    [
        ({"GH_TOKEN": TOKEN, "GITHUB_TOKEN": OTHER}, {"GH_TOKEN": OTHER}, TOKEN, 0),
        ({"GH_TOKEN": "", "GITHUB_TOKEN": TOKEN}, {"GH_TOKEN": OTHER}, TOKEN, 0),
        ({}, {"GH_TOKEN": TOKEN, "GITHUB_TOKEN": OTHER}, TOKEN, 1),
        ({}, {"GH_TOKEN": "", "GITHUB_TOKEN": TOKEN}, TOKEN, 1),
    ],
)
def test_precedence(helper, monkeypatch, env, stored, expected, *, count):
    module, values, reads, requests, _ = helper
    values.clear()
    values.update(stored)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    module.api("GET", "/user")
    assert requests[0].get_header("Authorization") == f"Bearer {expected}"
    assert len(reads) == count


def test_success_cached(helper, monkeypatch):
    module, _, reads, requests, fake = helper
    module.api("GET", "/user")

    def locked(*_keys):
        reads.append(_keys)
        raise SecretsError("SECRETS_LOCKED")

    monkeypatch.setattr(fake, "store_secrets", locked)
    monkeypatch.setenv("GH_TOKEN", OTHER)
    module.api("GET", "/user")
    assert len(reads) == 1
    assert [r.get_header("Authorization") for r in requests] == [f"Bearer {TOKEN}"] * 2


@pytest.mark.parametrize("failure", ["missing", "locked"])
def test_failure_not_cached(helper, monkeypatch, failure):
    module, values, _, requests, fake = helper
    original = fake.store_secrets
    values.clear()

    def locked(*_keys):
        raise SecretsError("SECRETS_LOCKED")

    if failure == "locked":
        monkeypatch.setattr(fake, "store_secrets", locked)
    with pytest.raises(SecretsError if failure == "locked" else module.GitHubApiError):
        module.api("GET", "/user")
    assert not requests
    monkeypatch.setattr(fake, "store_secrets", original)
    values["GH_TOKEN"] = TOKEN
    module.api("GET", "/user")
    assert requests[0].get_header("Authorization") == f"Bearer {TOKEN}"


@pytest.mark.parametrize("value", [TOKEN + "\n", TOKEN + "\r\n", " " + TOKEN + "\t"])
def test_token_whitespace_stripped(helper, monkeypatch, value):
    module, _, reads, requests, _ = helper
    monkeypatch.setenv("GH_TOKEN", value)
    module.api("GET", "/user")
    assert requests[0].get_header("Authorization") == f"Bearer {TOKEN}"
    assert reads == []
    with pytest.raises(module.GitHubApiError):
        module.api("POST", "/items", {"note": TOKEN})
    assert len(requests) == 1


@pytest.mark.parametrize("value", ["test-only\nprimary", "test-only primary", "test-only-é", " \n"])
def test_unsendable_token_rejected(helper, monkeypatch, value):
    module, _, _, requests, _ = helper
    monkeypatch.setenv("GH_TOKEN", value)
    with pytest.raises(module.GitHubApiError) as error:
        module.api("GET", "/user")
    assert not value.strip() or value.strip() not in str(error.value)
    assert error.value.__cause__ is None
    assert not requests
    monkeypatch.setenv("GH_TOKEN", TOKEN)
    module.api("GET", "/user")
    assert requests[0].get_header("Authorization") == f"Bearer {TOKEN}"


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("/items", {"nested": [{"value": TOKEN}]}),
        ("/items", {TOKEN: 1}),
        (f"/{TOKEN}", None),
        (f"/items?q={TOKEN}", None),
    ],
)
def test_plain_token_rejected(helper, path, body):
    module, _, _, requests, _ = helper
    with pytest.raises(module.GitHubApiError) as error:
        module.api("POST", path, body)
    assert TOKEN not in str(error.value)
    assert not requests


@pytest.mark.parametrize("token", ['test-only-quote"', "test-only-slash\\", "test-only-café"])
@pytest.mark.parametrize("as_key", [False, True])
def test_escaped_token_rejected(helper, token, as_key):
    module, values, _, requests, _ = helper
    values["GH_TOKEN"] = token
    body = {token: 1} if as_key else {"nested": [token]}
    with pytest.raises(module.GitHubApiError) as error:
        module.api("POST", "/items", body)
    assert token not in str(error.value)
    assert json.dumps(token)[1:-1] not in str(error.value)
    assert not requests


@pytest.mark.parametrize("method", ["get", "POST", "PATCH", "PUT", "DELETE"])
def test_method_and_url(helper, method):
    module, _, _, requests, _ = helper
    module.api(method, "/items?q=hello%20world")
    assert requests[0].get_method() == method.upper()
    assert requests[0].full_url == "https://api.github.com/items?q=hello%20world"


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "items"),
        ("GET", "https://example.invalid/items"),
        ("GET", "/bad space"),
        ("GET", "/bad\npath"),
        ("GET", "/café"),
        ("GET", "/bad#fragment"),
        ("GET", "/bad\\path"),
        ("GET", 42),
        (42, "/items"),
        ("TRACE", "/items"),
    ],
)
def test_invalid_arguments(helper, method, path):
    module, _, _, requests, _ = helper
    with pytest.raises(ValueError, match="Invalid") as error:
        module.api(method, path)
    assert str(path) not in str(error.value)
    assert str(method) not in str(error.value)
    assert not requests


@pytest.mark.parametrize("base", ["https://example.invalid", "http://api.github.com"])
def test_destination_guard(helper, monkeypatch, base):
    module, _, _, requests, _ = helper
    monkeypatch.setattr(module, "_BASE_URL", base)
    with pytest.raises(ValueError, match="Invalid"):
        module.api("GET", "/items")
    assert not requests


@pytest.mark.parametrize("body", [None, {}, {"name": "café"}])
def test_body(helper, body):
    module, _, _, requests, _ = helper
    module.api("POST", "/items", body)
    request = requests[0]
    assert request.data == (None if body is None else json.dumps(body).encode())
    assert request.get_header("Content-type") == (None if body is None else "application/json")


@pytest.mark.parametrize(("raw", "expected"), [(b"", None), (b"[1, true]", [1, True])])
def test_response(helper, monkeypatch, raw, expected):
    module, _, _, _, _ = helper
    monkeypatch.setattr(module, "_open", lambda _request: io.BytesIO(raw))
    assert module.api("GET", "/items") == expected


def test_invalid_json(helper, monkeypatch):
    module, _, _, _, _ = helper
    monkeypatch.setattr(module, "_open", lambda _request: io.BytesIO(b"not json"))
    with pytest.raises(module.GitHubApiError):
        module.api("GET", "/items")


@pytest.mark.parametrize(
    ("status", "body", "expected"),
    [
        (422, b'{"message":"invalid"}', "invalid"),
        (422, b"plain error", "plain error"),
        (500, b'{"message":"server error"}', "server error"),
        (422, json.dumps({"message": TOKEN}).encode(), "<token>"),
        (500, TOKEN.encode(), "<token>"),
    ],
)
def test_http_error(helper, monkeypatch, status, body, expected):
    module, _, _, _, _ = helper

    def fail(request):
        raise urllib.error.HTTPError(request.full_url, status, "error", {}, io.BytesIO(body))

    monkeypatch.setattr(module, "_open", fail)
    with pytest.raises(module.GitHubApiError) as error:
        module.api("GET", "/items")
    assert error.value.status == status
    assert str(error.value) == expected
    assert error.value.__cause__ is None


@pytest.mark.parametrize(
    "failure",
    [
        urllib.error.URLError(TOKEN),
        TimeoutError(TOKEN),
        http.client.IncompleteRead(TOKEN.encode()),
        http.client.BadStatusLine(TOKEN),
    ],
)
def test_connection_error(helper, monkeypatch, failure):
    module, _, _, _, _ = helper

    def fail(_request):
        raise failure

    monkeypatch.setattr(module, "_open", fail)
    with pytest.raises(module.GitHubApiError) as error:
        module.api("GET", "/items")
    assert error.value.status is None
    assert TOKEN not in str(error.value)
    assert error.value.__cause__ is None


def test_response_read_failure(helper, monkeypatch):
    module, _, _, _, _ = helper

    class BrokenResponse(io.BytesIO):
        def read(self, *_args):
            raise http.client.IncompleteRead(TOKEN.encode())

    monkeypatch.setattr(module, "_open", lambda _request: BrokenResponse())
    with pytest.raises(module.GitHubApiError) as error:
        module.api("GET", "/items")
    assert error.value.status is None
    assert error.value.__cause__ is None
    assert TOKEN not in str(error.value)


def test_error_response_read_failure(helper, monkeypatch):
    module, _, _, _, _ = helper

    class BrokenResponse(io.BytesIO):
        def read(self, *_args):
            raise OSError(TOKEN)

    def fail(request):
        raise urllib.error.HTTPError(request.full_url, 422, "error", {}, BrokenResponse())

    monkeypatch.setattr(module, "_open", fail)
    with pytest.raises(module.GitHubApiError) as error:
        module.api("GET", "/items")
    assert error.value.status == 422
    assert error.value.__cause__ is None
    assert TOKEN not in str(error.value)


@pytest.fixture
def listeners():
    servers = []

    def start(status=200, location=None):
        hits = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                hits.append(self.path)
                self.send_response(status if self.path != "/next" else 200)
                if location is not None:
                    self.send_header("Location", location)
                self.end_headers()

            def log_message(self, *args):
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        servers.append((server, thread))
        return f"http://127.0.0.1:{server.server_port}", hits

    yield start
    for server, thread in servers:
        server.shutdown()
        server.server_close()
        thread.join()


@pytest.mark.parametrize("location", ["/next", None, "file:///invalid"])
def test_redirect_not_followed(helper, listeners, location):
    module, _, _, _, _ = helper
    url, hits = listeners(302, location)
    with pytest.raises(urllib.error.HTTPError) as error:
        module._build_opener().open(url + "/start", timeout=5)
    error.value.close()
    assert error.value.code == 302
    assert hits == ["/start"]


def test_api_redirect_status(helper, listeners, monkeypatch):
    module, _, _, _, _ = helper
    url, hits = listeners(302, "/next")
    monkeypatch.setattr(
        module, "_open", lambda _request: module._build_opener().open(url + "/start", timeout=5)
    )
    with pytest.raises(module.GitHubApiError) as error:
        module.api("GET", "/items")
    assert error.value.status == 302
    assert hits == ["/start"]


def test_proxy_disabled(helper, listeners, monkeypatch):
    module, _, _, _, _ = helper
    target, hits = listeners()
    proxy, proxy_hits = listeners()
    for key in list(os.environ):
        if key.lower() in {"http_proxy", "https_proxy", "all_proxy", "no_proxy"}:
            monkeypatch.delenv(key)
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
        monkeypatch.setenv(key, proxy)
    with module._build_opener().open(target + "/items", timeout=5) as response:
        assert response.status == 200
    assert hits == ["/items"]
    assert proxy_hits == []


def test_tls_verification(helper):
    module, _, _, _, _ = helper
    (handler,) = [
        h for h in module._build_opener().handlers if isinstance(h, urllib.request.HTTPSHandler)
    ]
    assert handler._context.verify_mode == ssl.CERT_REQUIRED
    assert handler._context.check_hostname


def test_missing_token(helper):
    module, values, _, requests, _ = helper
    values.clear()
    with pytest.raises(module.GitHubApiError, match="GH_TOKEN"):
        module.api("GET", "/items")
    assert not requests


@pytest.mark.parametrize("code", ["SECRETS_LOCKED", "SECRETS_RATE_LIMITED"])
def test_store_error_preserved(helper, monkeypatch, code):
    module, _, _, requests, fake = helper
    failure = SecretsError(code)

    def fail(*_keys):
        raise failure

    monkeypatch.setattr(fake, "store_secrets", fail)
    with pytest.raises(SecretsError) as error:
        module.api("GET", "/items")
    assert error.value is failure
    assert not requests
