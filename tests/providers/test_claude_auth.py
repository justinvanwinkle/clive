import json
import queue
import stat
from http.server import BaseHTTPRequestHandler
from urllib.parse import parse_qs
from urllib.parse import urlsplit

import pytest

from clive.auth import AuthenticationUnavailable
from clive.auth import NotAuthenticated
from clive.providers.claude_auth import ClaudeCredentialStore
from clive.providers.claude_auth import ClaudeSubscriptionAuth
from tests.providers.http_support import running_server


class Clock:
    def __init__(self, now=1_000.0):
        self.now = now

    def __call__(self):
        return self.now


@pytest.fixture
def token_server():
    requests = queue.Queue()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers["Content-Length"])
            body = json.loads(self.rfile.read(length))
            requests.put((self.path, dict(self.headers), body))
            if body.get("grant_type") == "refresh_token":
                payload = {
                    "access_token": "access-2",
                    "refresh_token": "refresh-2",
                    "expires_in": 3600,
                }
            else:
                payload = {
                    "access_token": "access-1",
                    "refresh_token": "refresh-1",
                    "expires_in": 3600,
                }
            encoded = json.dumps(payload).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def log_message(self, format, *args):
            pass

    with running_server(Handler, timeout=2) as url:
        yield url, requests


@pytest.fixture
def claude_command(tmp_path):
    script = tmp_path / "claude"
    script.write_text("#!/bin/sh\nprintf '2.1.281 (Claude Code)\\n'\n")
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return [str(script)]


def config(token_url, claude_command=("false",)):
    return {
        "claude_command": list(claude_command),
        "authorize_url": "https://claude.example/oauth/authorize",
        "token_url": f"{token_url}/v1/oauth/token",
        "redirect_uri": "https://console.example/oauth/code/callback",
        "client_id": "client-1",
        "scope": "user:inference",
        "request_timeout_seconds": 5,
        "refresh_margin_seconds": 60,
    }


def test_save_round_trips_with_owner_only_permissions(tmp_path):
    path = tmp_path / "clive" / "claude-auth.json"
    store = ClaudeCredentialStore(path)
    credentials = {
        "access_token": "access",
        "refresh_token": "refresh",
        "expires_at": 123.0,
    }

    store.save(credentials)

    assert store.load() == credentials
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700


def test_login_exchanges_pasted_code_with_pkce_verifier(
    tmp_path, token_server, claude_command
):
    url, requests = token_server
    clock = Clock()
    store = ClaudeCredentialStore(tmp_path / "claude-auth.json")
    auth = ClaudeSubscriptionAuth(
        store, config(url, claude_command), wall_clock=clock
    )
    visited = []

    def read_line(prompt_text):
        assert "authorization code" in prompt_text
        state = parse_qs(urlsplit(visited[0]).query)["state"][0]
        return f"  code-1#{state}\n"

    credentials = auth.login(visited.append, read_line)

    authorize = urlsplit(visited[0])
    parameters = parse_qs(authorize.query)
    assert f"{authorize.scheme}://{authorize.netloc}{authorize.path}" == (
        "https://claude.example/oauth/authorize"
    )
    assert parameters["client_id"] == ["client-1"]
    assert parameters["code"] == ["true"]
    assert parameters["code_challenge_method"] == ["S256"]
    assert parameters["redirect_uri"] == [
        "https://console.example/oauth/code/callback"
    ]
    path, headers, body = requests.get(timeout=1)
    assert path == "/v1/oauth/token"
    assert headers["Content-Type"] == "application/json"
    assert headers["User-Agent"] == "claude-cli/2.1.281 (external, sdk-cli)"
    assert body == {
        "code": "code-1",
        "state": parameters["state"][0],
        "grant_type": "authorization_code",
        "client_id": "client-1",
        "redirect_uri": "https://console.example/oauth/code/callback",
        "code_verifier": parameters["state"][0],
    }
    assert credentials == {
        "access_token": "access-1",
        "refresh_token": "refresh-1",
        "expires_at": clock.now + 3600,
    }
    assert store.load() == credentials
    assert auth.is_authenticated


def test_login_rejects_code_from_a_different_login(tmp_path, token_server):
    url, requests = token_server
    store = ClaudeCredentialStore(tmp_path / "claude-auth.json")
    auth = ClaudeSubscriptionAuth(store, config(url))

    with pytest.raises(RuntimeError, match="different login"):
        auth.login(lambda _url: None, lambda _prompt: "code-1#other-state")

    assert requests.empty()
    assert not auth.is_authenticated


def test_login_without_line_reader_is_unavailable(tmp_path, token_server):
    url, _requests = token_server
    auth = ClaudeSubscriptionAuth(
        ClaudeCredentialStore(tmp_path / "claude-auth.json"), config(url)
    )

    with pytest.raises(AuthenticationUnavailable, match="interactive"):
        auth.login(lambda _url: None, None)


def test_access_token_refreshes_inside_margin_and_stores_rotation(
    tmp_path, token_server, claude_command
):
    url, requests = token_server
    clock = Clock()
    store = ClaudeCredentialStore(tmp_path / "claude-auth.json")
    store.save({
        "access_token": "access-1",
        "refresh_token": "refresh-1",
        "expires_at": clock.now + 30,
    })
    auth = ClaudeSubscriptionAuth(
        store, config(url, claude_command), wall_clock=clock
    )

    assert auth.access_token() == "access-2"

    _path, _headers, body = requests.get(timeout=1)
    assert body == {
        "grant_type": "refresh_token",
        "refresh_token": "refresh-1",
        "client_id": "client-1",
    }
    assert store.load() == {
        "access_token": "access-2",
        "refresh_token": "refresh-2",
        "expires_at": clock.now + 3600,
    }
    assert auth.access_token() == "access-2"
    assert requests.empty()


def test_request_headers_carry_installed_claude_code_version(
    tmp_path, token_server, claude_command
):
    url, _requests = token_server
    clock = Clock()
    store = ClaudeCredentialStore(tmp_path / "claude-auth.json")
    store.save({
        "access_token": "access-1",
        "refresh_token": "refresh-1",
        "expires_at": clock.now + 3600,
    })
    auth = ClaudeSubscriptionAuth(
        store, config(url, claude_command), wall_clock=clock
    )

    headers = auth.request_headers()

    assert headers == {
        "Authorization": "Bearer access-1",
        "User-Agent": "claude-cli/2.1.281 (external, sdk-cli)",
    }
    billing = "x-anthropic-billing-header: cc_version=2.1.281.def; "
    assert auth.system_prefix_texts() == [
        f"{billing}cc_entrypoint=sdk-cli;",
        "You are Claude Code, Anthropic's official CLI for Claude.",
    ]


@pytest.mark.parametrize(
    ("command", "match"),
    [
        (["missing-claude-command"], "was not found"),
        (["false"], "--version failed"),
        (["echo", "Claude Code"], "printed no version"),
    ],
)
def test_missing_or_unparseable_claude_version_fails_the_request(
    tmp_path, token_server, command, match
):
    url, _requests = token_server
    store = ClaudeCredentialStore(tmp_path / "claude-auth.json")
    store.save({
        "access_token": "access-1",
        "refresh_token": "refresh-1",
        "expires_at": 10.0**10,
    })
    auth = ClaudeSubscriptionAuth(store, config(url, command))

    with pytest.raises(RuntimeError, match=match):
        auth.request_headers()


def test_logout_deletes_credentials_and_next_use_fails(tmp_path, token_server):
    url, _requests = token_server
    store = ClaudeCredentialStore(tmp_path / "claude-auth.json")
    store.save({
        "access_token": "access-1",
        "refresh_token": "refresh-1",
        "expires_at": 10.0**10,
    })
    auth = ClaudeSubscriptionAuth(store, config(url))

    auth.logout()

    assert not auth.is_authenticated
    with pytest.raises(NotAuthenticated, match="/login"):
        auth.access_token()
