import json
import queue
import sys
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler
from http.server import ThreadingHTTPServer
from urllib.parse import parse_qs
from urllib.parse import urlencode
from urllib.parse import urlsplit
from urllib.request import urlopen

import pytest

from clive.providers.http import Cancellation
from clive.tools import mcp
from clive.tools.mcp import McpAuthStore
from clive.tools.mcp import McpConnections
from clive.tools.mcp import McpError
from clive.worker_thread import Shutdown
from tests.tools.test_mcp_cancellation import Call


class Endpoint(ThreadingHTTPServer):
    def __init__(self):
        super().__init__(("127.0.0.1", 0), Handler)
        self.requests = queue.Queue()
        self.slow_entered = threading.Event()
        self.release = threading.Event()
        self.token_rejected = False
        self.sessions = queue.Queue()

    @property
    def origin(self):
        return f"http://127.0.0.1:{self.server_port}"


class Handler(BaseHTTPRequestHandler):
    server: Endpoint

    def log_message(self, format, *args):
        pass

    def do_GET(self):
        path = urlsplit(self.path)
        if path.path == "/authorize":
            fields = parse_qs(path.query)
            redirect = fields["redirect_uri"][0]
            query = urlencode({
                "code": "authorized",
                "state": fields["state"][0],
            })
            self.send_response(302)
            self.send_header("Location", redirect + "?" + query)
            self.send_header("Content-Length", "0")
            self.end_headers()
        elif path.path.startswith("/.well-known/oauth-protected-resource"):
            self.reply({"authorization_servers": [self.server.origin]})
        elif path.path == "/.well-known/oauth-authorization-server":
            self.reply({
                "authorization_endpoint": self.server.origin + "/authorize",
                "token_endpoint": self.server.origin + "/token",
                "registration_endpoint": self.server.origin + "/register",
            })
        else:
            self.send_error(404)

    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        if self.path == "/token":
            fields = parse_qs(body.decode())
            self.server.requests.put(("token", fields))
            if self.server.token_rejected:
                self.reply({"error": "invalid_grant"}, status=400)
                return
            self.reply({
                "access_token": "browser-token",
                "refresh_token": "browser-refresh",
                "expires_in": 3600,
            })
            return
        if self.path == "/register":
            self.server.requests.put(("register", json.loads(body)))
            self.reply({"client_id": "registered"})
            return
        request = json.loads(body)
        self.server.requests.put((request, dict(self.headers)))
        if "id" not in request:
            self.send_response(202)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        method = request["method"]
        mode = request.get("params", {}).get("arguments", {}).get("mode")
        if mode == "slow":
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.wfile.flush()
            self.server.slow_entered.set()
            self.server.release.wait(5)
            return
        if method == "tools/list":
            result = {"tools": [{"name": "test", "inputSchema": {}}]}
        elif method == "tools/call":
            result = {"content": [{"type": "text", "text": mode}]}
        else:
            result = {}
        session = None
        if method == "initialize":
            session = request["id"]
            self.server.sessions.put(session)
        self.reply({"id": request["id"], "result": result}, session=session)

    def reply(self, value, *, status=200, session=None):
        body = json.dumps(value).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        if session is not None:
            self.send_header("Mcp-Session-Id", session)
        self.end_headers()
        self.wfile.write(body)


class Browser:
    """Complete browser authorization against the real loopback callback."""

    def __init__(self):
        self.threads = []
        self.results = queue.Queue()

    def open(self, url):
        thread = threading.Thread(target=self._visit, args=(url,))
        self.threads.append(thread)
        thread.start()
        return True

    def _visit(self, url):
        try:
            with urlopen(url, timeout=3) as response:
                self.results.put(response.read())
        except Exception as error:
            self.results.put(error)

    def finish(self):
        for thread in self.threads:
            thread.join(4)
            assert not thread.is_alive()


class PublicationGate:
    def __init__(self, *, cooperative=True):
        self.enabled = threading.Event()
        self.entered = threading.Event()
        self.release = threading.Event()
        self.cooperative = cooperative

    def __call__(self, name, scope):
        if name == "remote" and self.enabled.is_set():
            self.entered.set()
            if self.cooperative:
                with scope.blocking_on(self):
                    assert self.release.wait(4)
            else:
                assert self.release.wait(4)

    def interrupt(self):
        self.release.set()


class ReconnectAction:
    def __init__(self, client, cancel, *, force_login=False):
        self.results = queue.Queue()
        self._client = client
        self._cancel = cancel
        self._force_login = force_login
        self.thread = threading.Thread(target=self._run)
        self.thread.start()

    def _run(self):
        try:
            self.results.put(
                self._client.reconnect(
                    "remote", cancel=self._cancel, force_login=self._force_login
                )
            )
        except Exception as error:
            self.results.put(error)


class PausedReconnectClient(McpConnections):
    """Expose the boundary between connection publication and action commit."""

    def __init__(self, *args, **kwargs):
        self.pause = threading.Event()
        self.published = threading.Event()
        self.resume = threading.Event()
        super().__init__(*args, **kwargs)

    def _start_server(self, *args, **kwargs):
        result = super()._start_server(*args, **kwargs)
        if self.pause.is_set():
            self.published.set()
            assert self.resume.wait(4)
        return result


class SubscriptionCredentials:
    account_id = "test-account"
    access_token = "subscription-token"


class SubscriptionAuth:
    def valid_credentials(self):
        return SubscriptionCredentials()


@contextmanager
def running_client(
    tmp_path,
    *,
    static_file=None,
    saved_token=None,
    publication_gate=None,
    wait_ready=True,
    shutdown_timeout=1,
    client_factory=McpConnections,
    config_overrides=None,
    subscription_auths=None,
):
    server = Endpoint()
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.01}
    )
    thread.start()
    config = {
        "type": "remote",
        "enabled": True,
        "timeout_seconds": 3,
        "url": server.origin + "/mcp",
    }
    if static_file is not None:
        config["bearer_token_file"] = str(static_file)
    config.update(config_overrides or {})
    store = McpAuthStore(tmp_path / "auth.json")
    if saved_token is not None:
        store.set(
            "remote",
            config["url"],
            {
                "client": {"client_id": "existing-client"},
                "metadata": {"token_endpoint": server.origin + "/token"},
                "token": saved_token,
            },
        )
    shutdown = Shutdown()
    if publication_gate is not None:

        class PausedPublicationClient(McpConnections):
            def _publish_server(
                self, server_name, connection, definitions, scope
            ):
                publication_gate(server_name, scope)
                return super()._publish_server(
                    server_name, connection, definitions, scope
                )

        client_factory = PausedPublicationClient
    client = client_factory(
        {
            "remote": config,
            "other": {**config, "bearer_token_file": None},
            "disabled": {**config, "enabled": False},
        },
        tmp_path,
        store,
        shutdown=shutdown,
        shutdown_timeout_seconds=shutdown_timeout,
        protocol_version="test-protocol",
        catalog_ready=lambda _server, _generation: None,
        subscription_auths=subscription_auths,
        oauth_config={
            "callback_poll_seconds": 0.01,
            "refresh_margin_seconds": 0.01,
        },
    )
    try:
        if wait_ready:
            client.wait_until_ready(3)
        yield client, server, store
    finally:
        client.close()
        server.release.set()
        shutdown.close()
        server.shutdown()
        thread.join(3)
        server.server_close()


def tool_call(client, mode):
    cancel = Cancellation()
    generation = client.catalog_for("remote", 1, cancel)
    return call_generation(generation, mode, cancel)


def call_generation(generation, mode, cancel):
    try:
        response = generation.connection.call("test", {"mode": mode}, cancel)
    except McpError as error:
        return str(error)
    return response["content"][0]["text"]


def requests(server):
    result = []
    while True:
        try:
            result.append(server.requests.get_nowait())
        except queue.Empty:
            return result


def test_reconnect_replaces_only_selected_server_and_cancels_old_calls(
    tmp_path,
):
    with running_client(tmp_path) as (client, server, _store):
        previous = client.catalog_for("remote", 1, cancel=Cancellation())
        other = client.catalog_for("other", 1, cancel=Cancellation())
        slow = Call(
            client,
            "slow",
            Cancellation(),
            invoke=lambda _client, mode, cancel: call_generation(
                previous, mode, cancel
            ),
        )
        try:
            assert server.slow_entered.wait(1)
            assert (
                client.reconnect("remote", cancel=Cancellation())["status"]
                == "connected"
            )
            assert "interrupt" in slow.result(1)
            assert (
                client.catalog_for("remote", 1, cancel=Cancellation())
                is not previous
            )
            assert (
                client.catalog_for("other", 1, cancel=Cancellation()) is other
            )
            assert tool_call(client, "after") == "after"
            with pytest.raises(McpError, match="connection changed"):
                previous.resolve("remote", "test", None)
            modes = [
                request["params"]["arguments"]["mode"]
                for request, _headers in requests(server)
                if isinstance(request, dict)
                and request["method"] == "tools/call"
            ]
            assert modes == ["slow", "after"]
        finally:
            server.release.set()
            slow.thread.join(3)


def test_reconnect_rereads_static_file_instead_of_saved_oauth(tmp_path):
    token_file = tmp_path / "static-token"
    token_file.write_text("first")
    with running_client(
        tmp_path,
        static_file=token_file,
        saved_token={"access_token": "unused-cached-oauth"},
    ) as (client, server, _store):
        requests(server)
        token_file.write_text("second")
        assert (
            client.reconnect("remote", cancel=Cancellation())["status"]
            == "connected"
        )
        assert tool_call(client, "new-token") == "new-token"
        headers = [
            headers
            for request, headers in requests(server)
            if isinstance(request, dict)
        ]
        assert headers
        assert all(item["Authorization"] == "Bearer second" for item in headers)
        assert not client.supports_browser_login("remote")


@pytest.mark.parametrize("server_name", ["missing", "disabled"])
def test_reconnect_rejects_unavailable_configuration(tmp_path, server_name):
    with running_client(tmp_path) as (client, _server, _store):
        with pytest.raises(McpError):
            client.reconnect(server_name, cancel=Cancellation())
        assert tool_call(client, "unaffected") == "unaffected"


def test_force_login_bypasses_saved_tokens_and_reuses_registration(
    tmp_path, monkeypatch
):
    browser = Browser()
    monkeypatch.setattr(mcp, "webbrowser", browser)
    with running_client(
        tmp_path,
        saved_token={
            "access_token": "cached",
            "refresh_token": "rejected-refresh",
        },
    ) as (client, server, store):
        requests(server)
        try:
            assert client.supports_browser_login("remote")
            assert (
                client.reconnect(
                    "remote", cancel=Cancellation(), force_login=True
                )["status"]
                == "connected"
            )
            assert tool_call(client, "authenticated") == "authenticated"
            recorded = requests(server)
            grants = [
                fields for request, fields in recorded if request == "token"
            ]
            assert grants[0]["grant_type"] == ["authorization_code"]
            assert grants[0]["client_id"] == ["existing-client"]
            assert not any(
                request == "register" for request, _fields in recorded
            )
            saved = store.get("remote", server.origin + "/mcp")
            assert saved["token"]["access_token"] == "browser-token"
        finally:
            browser.finish()


def test_failed_browser_login_keeps_saved_credentials(tmp_path, monkeypatch):
    browser = Browser()
    monkeypatch.setattr(mcp, "webbrowser", browser)
    with running_client(tmp_path, saved_token={"access_token": "cached"}) as (
        client,
        server,
        store,
    ):
        saved = store.get("remote", server.origin + "/mcp")
        server.token_rejected = True
        try:
            with pytest.raises(McpError, match="OAuth HTTP 400"):
                client.reconnect(
                    "remote", cancel=Cancellation(), force_login=True
                )
            assert store.get("remote", server.origin + "/mcp") == saved
            status = next(
                item
                for item in client.server_statuses()
                if item["name"] == "remote"
            )
            assert status["status"] == "failed"
            assert "OAuth HTTP 400" in status["error"]
        finally:
            browser.finish()


def test_cancelled_reconnect_does_not_replace_connection(tmp_path):
    with running_client(tmp_path) as (client, _server, _store):
        previous = client.catalog_for("remote", 1, cancel=Cancellation())
        cancel = Cancellation()
        cancel.cancel()
        with pytest.raises(McpError, match="interrupt"):
            client.reconnect("remote", cancel=cancel)
        assert (
            client.catalog_for("remote", 1, cancel=Cancellation()) is previous
        )


def test_reconnect_recovers_after_static_token_file_becomes_readable(tmp_path):
    token_file = tmp_path / "created-after-startup"
    with running_client(tmp_path, static_file=token_file) as resources:
        client, _server, _store = resources
        with pytest.raises(McpError, match="could not read configured bearer"):
            client.catalog_for("remote", 1, cancel=Cancellation())
        token_file.write_text("recovered")
        assert (
            client.reconnect("remote", cancel=Cancellation())["status"]
            == "connected"
        )
        assert tool_call(client, "recovered") == "recovered"


class HoldingBrowser:
    def __init__(self):
        self.opened = threading.Event()

    def open(self, _url):
        self.opened.set()
        return True


def test_cancelled_browser_login_keeps_saved_credentials(tmp_path, monkeypatch):
    browser = HoldingBrowser()
    monkeypatch.setattr(mcp, "webbrowser", browser)
    with running_client(
        tmp_path, saved_token={"access_token": "cached"}
    ) as resources:
        client, server, store = resources
        saved = store.get("remote", server.origin + "/mcp")
        cancel = Cancellation()
        action = ReconnectAction(client, cancel, force_login=True)
        try:
            assert browser.opened.wait(1)
            cancel.cancel()
            result = action.results.get(timeout=1)
            assert isinstance(result, McpError)
            assert "interrupt" in str(result)
            assert store.get("remote", server.origin + "/mcp") == saved
        finally:
            cancel.cancel()
            action.thread.join(4)


def test_force_login_rejects_static_auth_without_disrupting_connection(
    tmp_path,
):
    token_file = tmp_path / "static-token"
    token_file.write_text("configured")
    with running_client(tmp_path, static_file=token_file) as resources:
        client, _server, _store = resources
        previous = client.catalog_for("remote", 1, cancel=Cancellation())
        with pytest.raises(McpError, match="managed HTTP OAuth"):
            client.reconnect("remote", cancel=Cancellation(), force_login=True)
        assert (
            client.catalog_for("remote", 1, cancel=Cancellation()) is previous
        )
        assert tool_call(client, "still-available") == "still-available"


def test_reconnect_waits_for_cancelled_startup_before_replacement(tmp_path):
    gate = PublicationGate()
    gate.enabled.set()
    with running_client(
        tmp_path, publication_gate=gate, wait_ready=False
    ) as resources:
        client, _server, _store = resources
        try:
            assert gate.entered.wait(1)
            assert (
                client.reconnect("remote", cancel=Cancellation())["status"]
                == "connected"
            )
            assert (
                client.catalog_for(
                    "remote", 1, cancel=Cancellation()
                ).connection.tools(Cancellation())[0]["name"]
                == "test"
            )
        finally:
            gate.release.set()


def test_retirement_timeout_does_not_start_competing_connection(tmp_path):
    gate = PublicationGate(cooperative=False)
    gate.enabled.set()
    with running_client(
        tmp_path, publication_gate=gate, wait_ready=False, shutdown_timeout=0.05
    ) as (client, server, _store):
        try:
            assert gate.entered.wait(1)
            client.catalog_for("other", 1, cancel=Cancellation())
            with pytest.raises(
                TimeoutError, match="no replacement was started"
            ):
                client.reconnect("remote", cancel=Cancellation())
            recorded = requests(server)
            initialize = [
                request
                for request, _headers in recorded
                if isinstance(request, dict)
                and request["method"] == "initialize"
            ]
            assert len(initialize) == 2
            gate.release.set()
            statuses = client.wait_until_ready(1)
            status = next(item for item in statuses if item["name"] == "remote")
            assert status["status"] == "failed"
            assert "no replacement was started" in status["error"]
            assert (
                client.reconnect("remote", cancel=Cancellation())["status"]
                == "connected"
            )
        finally:
            gate.release.set()


@pytest.mark.parametrize("stop", ["cancel", "close"])
def test_stopping_reconnect_prevents_late_publication(tmp_path, stop):
    gate = PublicationGate()
    with running_client(tmp_path, publication_gate=gate) as (
        client,
        _server,
        _store,
    ):
        gate.enabled.set()
        cancel = Cancellation()
        action = ReconnectAction(client, cancel)
        try:
            assert gate.entered.wait(1)
            with pytest.raises(TimeoutError, match="reconnect"):
                client.wait_until_ready(0.01)
            if stop == "cancel":
                cancel.cancel()
            else:
                client.close()
            result = action.results.get(timeout=1)
            assert isinstance(result, McpError)
            assert "interrupt" in str(result)
            with pytest.raises(McpError):
                client.catalog_for("remote", 1, cancel=Cancellation())
        finally:
            gate.release.set()
            action.thread.join(3)


def test_cancellation_after_publication_retires_published_connection(tmp_path):
    with running_client(
        tmp_path, client_factory=PausedReconnectClient
    ) as resources:
        client, server, _store = resources
        cancel = Cancellation()
        client.pause.set()
        action = ReconnectAction(client, cancel)
        try:
            assert client.published.wait(1)
            cancel.cancel()
            client.resume.set()
            result = action.results.get(timeout=1)
            assert isinstance(result, McpError)
            assert "interrupt" in str(result)
            requests(server)
            with pytest.raises(McpError, match="unavailable"):
                client.catalog_for("remote", 1, cancel=Cancellation())
            assert requests(server) == []
        finally:
            client.resume.set()
            action.thread.join(3)


@pytest.mark.parametrize("mode", ["local", "subscription"])
def test_force_login_rejects_other_auth_owners_without_disruption(
    tmp_path, mode
):
    overrides = None
    subscription_auths = None
    if mode == "local":
        script = tmp_path / "mcp_server.py"
        script.write_text(
            "import json, sys\n"
            "for line in sys.stdin:\n"
            "    request = json.loads(line)\n"
            "    if 'id' not in request:\n"
            "        continue\n"
            "    if request['method'] == 'tools/list':\n"
            "        result = {'tools': []}\n"
            "    else:\n"
            "        result = {}\n"
            "    response = {'id': request['id'], 'result': result}\n"
            "    print(json.dumps(response), flush=True)\n"
        )
        overrides = {"type": "local", "command": [sys.executable, str(script)]}
    else:
        subscription_auths = {"remote": (SubscriptionAuth(), "test-account")}
    with running_client(
        tmp_path,
        config_overrides=overrides,
        subscription_auths=subscription_auths,
    ) as (client, _server, _store):
        previous = client.catalog_for("remote", 1, cancel=Cancellation())
        assert not client.supports_browser_login("remote")
        with pytest.raises(McpError, match="managed HTTP OAuth"):
            client.reconnect("remote", cancel=Cancellation(), force_login=True)
        assert (
            client.catalog_for("remote", 1, cancel=Cancellation()) is previous
        )
        assert previous.connection.tools(Cancellation()) == (
            [] if mode == "local" else [{"name": "test", "inputSchema": {}}]
        )
        assert (
            client.reconnect("remote", cancel=Cancellation())["status"]
            == "connected"
        )
