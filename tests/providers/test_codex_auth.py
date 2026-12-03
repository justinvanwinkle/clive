import base64
import json
import queue
import re
import stat
import threading
from compression import zstd
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler
from urllib.parse import parse_qs
from urllib.parse import urlencode
from urllib.parse import urlsplit

import pytest

from clive.providers.codex_auth import CodexAuth
from clive.providers.codex_auth import Credentials
from clive.providers.codex_auth import CredentialStore
from tests.providers.http_support import running_server


def jwt(claims):
    payload = (
        base64
        .urlsafe_b64encode(json.dumps(claims).encode())
        .decode()
        .rstrip("=")
    )
    return f"header.{payload}.signature"


@pytest.fixture
def token_server():
    requests = queue.Queue()
    token = jwt({
        "https://api.openai.com/auth": {"chatgpt_account_id": "acct-1"}
    })

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers["Content-Length"])
            body = self.rfile.read(length)
            if self.path == "/oauth/token":
                requests.put((self.path, parse_qs(body.decode())))
                self._json({
                    "id_token": token,
                    "access_token": "access-1",
                    "refresh_token": "refresh-1",
                    "expires_in": 3600,
                })
                return
            self.send_error(404)

        def _json(self, value):
            body = json.dumps(value).encode()
            body = zstd.compress(body, level=4)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Encoding", "zstd")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):
            pass

    with running_server(Handler, timeout=2) as url:
        yield url, requests


def test_save_round_trips_with_owner_only_permissions(tmp_path):
    path = tmp_path / "clive" / "auth.json"
    store = CredentialStore(path)
    credentials = Credentials("access", "refresh", "account", 123.0)

    store.save(credentials)

    assert store.load() == credentials
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700


def test_independent_clients_refresh_the_shared_store_once(
    tmp_path, token_server
):
    issuer, requests = token_server
    path = tmp_path / "auth.json"
    CredentialStore(path).save(Credentials("old", "refresh", "acct-1", 1))
    config = {
        "issuer": issuer,
        "client_id": "client",
        "refresh_margin_seconds": 60,
    }
    clients = [
        CodexAuth(CredentialStore(path), config, lock_poll_seconds=0.01)
        for _ in range(2)
    ]
    ready = threading.Barrier(2, timeout=2)

    def refresh(client):
        ready.wait()
        return client.valid_credentials()

    with ThreadPoolExecutor(max_workers=2) as workers:
        results = tuple(workers.map(refresh, clients))
    assert results[0] == results[1] == CredentialStore(path).load()
    assert results[0].access_token == "access-1"
    assert requests.get_nowait()[1]["grant_type"] == ["refresh_token"]
    assert requests.empty()


def test_browser_authorization_exchanges_and_stores_credentials(
    tmp_path, token_server
):
    issuer, requests = token_server
    authorization_urls = []
    callback_threads = []

    def visit(authorization_url):
        authorization_urls.append(authorization_url)
        parameters = parse_qs(urlsplit(authorization_url).query)
        redirect = urlsplit(parameters["redirect_uri"][0])
        callback_query = urlencode({
            "code": "code-1",
            "state": parameters["state"][0],
        })

        def send_callback():
            connection = HTTPConnection(redirect.hostname, redirect.port)
            connection.request("GET", f"{redirect.path}?{callback_query}")
            response = connection.getresponse()
            response.read()
            connection.close()

        thread = threading.Thread(target=send_callback)
        callback_threads.append(thread)
        thread.start()

    store = CredentialStore(tmp_path / "auth.json")
    auth = CodexAuth(
        store,
        {
            "issuer": issuer,
            "client_id": "client-1",
            "callback_port": 0,
            "originator": "test-originator",
            "scope": "openid profile email offline_access",
            "login_timeout_seconds": 300,
            "refresh_margin_seconds": 60,
        },
        lock_poll_seconds=0.01,
    )

    credentials = auth.login(visit)
    for callback_thread in callback_threads:
        callback_thread.join()

    assert credentials.access_token == "access-1"
    assert credentials.account_id == "acct-1"
    assert store.load() == credentials
    authorization_parameters = parse_qs(urlsplit(authorization_urls[0]).query)
    assert authorization_parameters["client_id"] == ["client-1"]
    assert authorization_parameters["code_challenge_method"] == ["S256"]
    assert re.fullmatch(
        r"http://localhost:\d+/auth/callback",
        authorization_parameters["redirect_uri"][0],
    )
    assert authorization_parameters["originator"] == ["test-originator"]
    token_fields = requests.get(timeout=1)[1]
    assert isinstance(token_fields, dict)
    assert token_fields["grant_type"] == ["authorization_code"]
    assert (
        token_fields["redirect_uri"]
        == (authorization_parameters["redirect_uri"])
    )
