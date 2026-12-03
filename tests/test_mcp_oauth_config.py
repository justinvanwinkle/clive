import threading

import pytest

from clive.configuration import load_config
from clive.tools import mcp


def test_mcp_oauth_defaults_and_layered_overrides(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text("")
    with load_config(path, workspace=tmp_path) as config:
        assert config.mcp.oauth.as_dict() == {
            "callback_poll_seconds": 1.0,
            "refresh_margin_seconds": 30.0,
        }

    path.write_text("[mcp.oauth]\ncallback_poll_seconds = 0.25\n")
    project = tmp_path / ".clive" / ".clive.toml"
    project.parent.mkdir()
    project.write_text("[mcp.oauth]\nrefresh_margin_seconds = 12.5\n")
    with load_config(path, workspace=tmp_path) as config:
        assert config.mcp.oauth.as_dict() == {
            "callback_poll_seconds": 0.25,
            "refresh_margin_seconds": 12.5,
        }


@pytest.mark.parametrize(
    "setting", ["callback_poll_seconds", "refresh_margin_seconds"]
)
@pytest.mark.parametrize("value", ["0.0", "-1.0", "inf", "nan"])
def test_mcp_oauth_rejects_invalid_durations(tmp_path, setting, value):
    path = tmp_path / "config.toml"
    path.write_text(f"[mcp.oauth]\n{setting} = {value}\n")
    with pytest.raises(ValueError, match=rf"mcp\.oauth\.{setting}"):
        load_config(path, workspace=tmp_path)


@pytest.mark.parametrize(
    "setting", ["callback_poll_seconds", "refresh_margin_seconds"]
)
@pytest.mark.parametrize("value", ["true", '"1.0"', "1"])
def test_mcp_oauth_rejects_wrong_duration_types(tmp_path, setting, value):
    path = tmp_path / "config.toml"
    path.write_text(f"[mcp.oauth]\n{setting} = {value}\n")
    with pytest.raises(TypeError, match=rf"mcp\.oauth\.{setting}"):
        load_config(path, workspace=tmp_path)


class CallbackClock:
    def __init__(self):
        self.now = 0.0
        self.waits = []

    def monotonic(self):
        return self.now

    def handle_request(self, server):
        self.waits.append(server.timeout)
        self.now += server.timeout


@pytest.mark.parametrize(
    ("poll_seconds", "expected_waits"),
    [(0.25, [0.25, 0.25, 0.125]), (10.0, [0.625])],
)
def test_callback_polling_uses_configured_interval_and_remaining_deadline(
    monkeypatch, poll_seconds, expected_waits
):
    clock = CallbackClock()
    monkeypatch.setattr(mcp, "time", clock)
    request = mcp.McpRequest(5, threading.Condition())
    callback = mcp.OAuthCallback(0.625, poll_seconds, request)
    server = callback._server
    monkeypatch.setattr(
        server, "handle_request", lambda: clock.handle_request(server)
    )

    with pytest.raises(mcp.McpError, match="invalid OAuth state"):
        callback.wait("expected-state")

    assert clock.waits == expected_waits
    assert server.fileno() == -1


class RefreshingOAuth(mcp.McpOAuth):
    def _refresh(self, saved, operation):
        assert saved["token"]["refresh_token"] == "refresh-token"
        return {"access_token": "refreshed"}


class FixedTime:
    def time(self):
        return 1000.0


@pytest.mark.parametrize(
    ("margin", "has_refresh_token", "expected"),
    [
        (5.0, True, "Bearer cached"),
        (10.0, True, "Bearer refreshed"),
        (20.0, True, "Bearer refreshed"),
        (20.0, False, "Bearer cached"),
    ],
)
def test_oauth_refresh_uses_configured_margin_including_boundary(
    tmp_path, monkeypatch, margin, has_refresh_token, expected
):
    request = mcp.McpRequest(5, threading.Condition())
    monkeypatch.setattr(mcp, "time", FixedTime())
    store = mcp.McpAuthStore(tmp_path / "auth.json")
    token = {"access_token": "cached", "expires_at": 1010.0}
    if has_refresh_token:
        token["refresh_token"] = "refresh-token"
    store.set("docs", "https://example.test/mcp", {"token": token})
    oauth = RefreshingOAuth(
        "docs",
        "https://example.test/mcp",
        "test-agent",
        2,
        store,
        oauth_config={
            "callback_poll_seconds": 0.25,
            "refresh_margin_seconds": margin,
        },
    )

    authorization, _ = oauth.credentials(request)
    assert authorization == expected
