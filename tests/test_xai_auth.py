import base64
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler
from http.server import HTTPServer
from urllib.parse import parse_qs
from urllib.parse import urlsplit

import pytest

from clive.auth import NotAuthenticated
from clive.providers.http import HttpError
from clive.providers.xai_auth import XaiAuth
from clive.providers.xai_auth import XaiCredentialStore


class Clock:
    def __init__(self):
        self.now = 1000
        self.waits = []

    def time(self):
        return self.now

    def wait(self, seconds):
        self.waits.append(seconds)
        self.now += seconds


class Issuer:
    def __init__(self, outcomes):
        self.outcomes = list(outcomes)
        self.refresh = "refresh-old"

    def request(self, url, *, body, headers, timeout):
        assert timeout > 0
        assert headers["Content-Type"] == ("application/x-www-form-urlencoded")
        fields = parse_qs(body.decode())
        assert fields["client_id"] == ["test-client"]
        if url.endswith("/device"):
            assert fields["scope"] == ["test-scope"]
            return {
                "device_code": "secret-device",
                "user_code": "ABCD-EFGH",
                "verification_uri": "https://example.test/verify?existing=1",
                "interval": 2,
                "expires_in": 100,
            }
        if fields["grant_type"] == ["refresh_token"]:
            assert fields["refresh_token"] == [self.refresh]
        else:
            assert fields["device_code"] == ["secret-device"]
            assert fields["grant_type"] == [
                "urn:ietf:params:oauth:grant-type:device_code"
            ]
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, str):
            raise HttpError(400, json.dumps({"error": outcome}))
        if outcome.get("refresh_token"):
            self.refresh = outcome["refresh_token"]
        return outcome


@pytest.fixture
def config():
    return {
        "device_authorization_url": "https://example.test/device",
        "token_url": "https://example.test/token",
        "client_id": "test-client",
        "scope": "test-scope",
        "login_timeout_seconds": 30,
        "request_timeout_seconds": 5,
        "refresh_margin_seconds": 10,
        "poll_interval_seconds": 1,
    }


def make_auth(tmp_path, config, outcomes):
    store = XaiCredentialStore(tmp_path / "auth.json")
    clock = Clock()
    issuer = Issuer(outcomes)
    auth = XaiAuth(
        store,
        config,
        clock=clock.time,
        wall_clock=clock.time,
        wait=clock.wait,
        request=issuer.request,
    )
    return auth, store, clock


def tokens():
    return {
        "access_token": "access-new",
        "refresh_token": "refresh-new",
        "expires_in": 3600,
    }


def test_login_pending_and_slow_down_saves_private_credentials(
    tmp_path, config
):
    auth, store, clock = make_auth(
        tmp_path, config, ["authorization_pending", "slow_down", tokens()]
    )
    visited = []
    credentials = auth.login(visited.append)
    assert clock.waits == [2, 2, 7]
    query = parse_qs(urlsplit(visited[0]).query)
    assert query == {"existing": ["1"], "user_code": ["ABCD-EFGH"]}
    assert store.load() == credentials
    assert (tmp_path / "auth.json").stat().st_mode & 0o777 == 0o600
    assert auth.valid_api_key() == "access-new"
    assert auth.is_authenticated
    auth.logout()
    assert not auth.is_authenticated
    with pytest.raises(NotAuthenticated):
        auth.valid_api_key()


@pytest.mark.parametrize(
    ("error", "exception"),
    [
        ("access_denied", RuntimeError),
        ("authorization_denied", RuntimeError),
        ("expired_token", TimeoutError),
        ("invalid_client", HttpError),
    ],
)
def test_login_failure_preserves_existing_credentials(
    tmp_path, config, error, exception
):
    auth, store, _ = make_auth(tmp_path, config, [error])
    old = {"access_token": "old", "refresh_token": "old", "expires_at": 5000}
    store.save(old)
    with pytest.raises(exception):
        auth.login(lambda url: None)
    assert store.load() == old


def test_login_deadline_stops_polling(tmp_path, config):
    config["login_timeout_seconds"] = 3
    auth, store, clock = make_auth(tmp_path, config, ["authorization_pending"])
    with pytest.raises(TimeoutError):
        auth.login(lambda url: None)
    assert clock.now == 1003
    assert store.load() is None


@pytest.mark.parametrize("rotated", [True, False])
def test_refresh_persists_rotation_or_retains_previous_token(
    tmp_path, config, rotated
):
    response = tokens()
    if not rotated:
        response.pop("refresh_token")
    auth, store, _ = make_auth(tmp_path, config, [response])
    store.save({
        "access_token": "expired",
        "refresh_token": "refresh-old",
        "expires_at": 999,
    })
    assert auth.valid_api_key() == "access-new"
    expected = "refresh-new" if rotated else "refresh-old"
    assert store.load()["refresh_token"] == expected
    assert auth.valid_api_key() == "access-new"


def test_jwt_expiration_without_expires_in_triggers_refresh(tmp_path, config):
    payload = base64.urlsafe_b64encode(json.dumps({"exp": 1020}).encode())
    jwt = f"header.{payload.decode().rstrip('=')}.signature"
    auth, store, clock = make_auth(
        tmp_path,
        config,
        [{"access_token": jwt, "refresh_token": "refresh-old"}, tokens()],
    )
    auth.login(lambda url: None)
    assert store.load()["expires_at"] == 1020
    assert auth.valid_api_key() == jwt
    clock.now = 1010
    assert auth.valid_api_key() == "access-new"


def test_separate_auth_owners_refresh_rotating_token_once(tmp_path, config):
    store = XaiCredentialStore(tmp_path / "auth.json")
    store.save({
        "access_token": "expired",
        "refresh_token": "refresh-old",
        "expires_at": 0,
    })
    issuer = Issuer([tokens()])
    barrier = threading.Barrier(2, timeout=5)

    def access():
        auth = XaiAuth(store, config, request=issuer.request)
        barrier.wait()
        return auth.valid_api_key()

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(access)
        second = pool.submit(access)
        assert first.result(timeout=5) == "access-new"
        assert second.result(timeout=5) == "access-new"
    assert store.load()["refresh_token"] == "refresh-new"


def test_file_lock_wait_is_bounded(tmp_path, config):
    auth, store, clock = make_auth(tmp_path, config, [])
    with store.locked(2000, clock.time, clock.wait, 1):
        with pytest.raises(TimeoutError):
            auth.logout()
    assert clock.now == 1030


@pytest.mark.parametrize(
    "response",
    [
        {"refresh_token": "rotated", "expires_in": 3600},
        {"access_token": "new", "expires_in": float("nan")},
        {"access_token": "new", "expires_in": -1},
        "invalid_grant",
    ],
)
def test_invalid_refresh_preserves_saved_credentials(
    tmp_path, config, response
):
    auth, store, _ = make_auth(tmp_path, config, [response])
    old = {
        "access_token": "old",
        "refresh_token": "refresh-old",
        "expires_at": 0,
    }
    store.save(old)
    with pytest.raises(ValueError if isinstance(response, dict) else HttpError):
        auth.valid_api_key()
    assert store.load() == old


def test_unknown_expiry_refreshes_before_next_use(tmp_path, config):
    auth, store, _ = make_auth(
        tmp_path,
        config,
        [{"access_token": "opaque", "refresh_token": "refresh-old"}, tokens()],
    )
    auth.login(lambda url: None)
    assert store.load()["expires_at"] == 0
    assert auth.valid_api_key() == "access-new"


def test_real_http_refresh_encodes_form_and_stores_result(tmp_path, config):
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            fields = parse_qs(body.decode())
            if fields != {
                "client_id": ["test-client"],
                "grant_type": ["refresh_token"],
                "refresh_token": ["refresh-old"],
            }:
                self.send_error(400)
                return
            response = json.dumps(tokens()).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(response)))
            self.end_headers()
            self.wfile.write(response)

        def log_message(self, format, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    server.timeout = 5
    thread = threading.Thread(target=server.handle_request)
    thread.start()
    try:
        config["token_url"] = f"http://127.0.0.1:{server.server_port}/token"
        store = XaiCredentialStore(tmp_path / "auth.json")
        store.save({
            "access_token": "old",
            "refresh_token": "refresh-old",
            "expires_at": 0,
        })
        auth = XaiAuth(store, config)
        assert auth.valid_api_key() == "access-new"
        assert store.load()["refresh_token"] == "refresh-new"
    finally:
        thread.join(timeout=6)
        server.server_close()
    assert not thread.is_alive()
