import json
import queue
import socket
import sys
import threading
from contextlib import closing
from contextlib import contextmanager
from copy import deepcopy

import pytest

from clive.tools.mcp import CombinedToolClient
from clive.tools.mcp import McpConnectionCatalog
from clive.tools.mcp_cache import catalog_revision
from clive.tools.mcp_cache import McpCatalogCache
from clive.tools.mcp_service import McpService
from clive.tools.result import ToolResult
from clive.tools.tool import prepare_tool_result
from clive.worker_thread import Shutdown
from clive.worker_thread import WorkScope
from tests.tool_server import run_tool


class Clock:
    def __init__(self):
        self.value = 100.0

    def __call__(self):
        return self.value


class Summarizer:
    def __init__(self):
        self.error = None
        self.entered = threading.Event()
        self.release = None
        self.blocked_description = None

    def summarize(self, tools, cancel):
        if self.error is not None:
            raise self.error
        if self.release is not None and (
            self.blocked_description is None
            or tools[0]["description"] == self.blocked_description
        ):
            self.entered.set()
            assert self.release.wait(3)
        return {
            item["name"]: "Find the requested record by identifier."
            for item in tools
        }


class Transport:
    def __init__(self):
        self.catalogs = {}
        self.fetches = []
        self.executed = []
        self.closed = False
        self.error = None
        self.callback = None
        self.generations = {}
        self.replacements = {}

    def create(self, definitions, workspace, **options):
        self.callback = options["catalog_ready"]
        return self

    def publish(self, server, tools, *, connection=None):
        self.catalogs[server] = deepcopy(tools)
        assert self.callback is not None
        if connection is None:
            connection = Connection(self, server)
        generation = McpConnectionCatalog(connection, tools)
        self.generations[server] = generation
        self.callback(server, generation)

    def catalog_for(self, server, timeout, cancel):
        if self.error is not None:
            raise self.error
        if server not in self.catalogs:
            message = "connection pending"
            raise TimeoutError(message)
        return self.generations[server]

    def catalog_if_connected(self, server):
        if self.error is not None:
            return None
        return self.generations.get(server)

    def supports_browser_login(self, server):
        return server == "jira"

    def reconnect(self, server, *, cancel, force_login=False):
        previous = self.catalog_for(server, 1, cancel)
        previous.retire()
        previous.connection.closed = True
        tools = self.replacements.get(server, self.catalogs[server])
        self.publish(server, tools)
        return next(
            item for item in self.server_statuses() if item["name"] == server
        )

    def fetch(self, server):
        if self.error is not None:
            raise self.error
        self.fetches.append(server)
        return deepcopy(self.catalogs[server])

    def call_server(self, server, tool, arguments, timeout, cancel):
        self.executed.append((server, tool, deepcopy(arguments)))
        return {"content": [{"type": "text", "text": json.dumps(arguments)}]}

    def server_statuses(self):
        return [
            {
                "name": name,
                "status": "connected",
                "tools": len(tools),
                **(
                    {"catalog_error": self.generations[name].error}
                    if self.generations[name].error is not None
                    else {}
                ),
            }
            for name, tools in self.catalogs.items()
        ]

    def wait_until_ready(self, timeout):
        return self.server_statuses()

    def mcp_health_targets(self):
        return ()

    def close(self):
        self.closed = True
        for generation in self.generations.values():
            generation.retire()


class Connection:
    def __init__(self, transport, server):
        self.transport = transport
        self.server = server
        self.closed = False

    def tools(self, cancel):
        return self.transport.fetch(self.server)

    def call(self, tool, arguments, cancel):
        if self.closed:
            message = "MCP connection interrupted"
            raise RuntimeError(message)
        return self.transport.call_server(
            self.server, tool, arguments, 1, cancel
        )


def definition(name, description="Detailed vendor documentation"):
    return {
        "name": name,
        "description": description,
        "inputSchema": {
            "type": "object",
            "properties": {"id": {"type": "string"}},
        },
        "annotations": {"readOnlyHint": True},
    }


def cache_at(path, clock, summarizer):
    return McpCatalogCache(
        path,
        {"endpoint": str(path)},
        summarizer,
        freshness_seconds=10,
        clock=clock,
        wait_poll_seconds=0.01,
    )


def service_at(
    tmp_path, *, warm=False, startup_index=None, subscription_auths=None
):
    clock = Clock()
    summarizer = Summarizer()
    caches = {
        name: cache_at(tmp_path / f"{name}.json", clock, summarizer)
        for name in ("jira", "github")
    }
    if warm:
        for cache in caches.values():
            cache.refresh(
                lambda _cancel: [definition("lookup")],
                Cancellation(),
                generation=McpConnectionCatalog(None, [definition("lookup")]),
                timeout_seconds=1,
            )
    transport = Transport()
    service = McpService(
        {name: {"enabled": True} for name in caches},
        tmp_path,
        caches,
        shutdown=Shutdown(),
        shutdown_timeout_seconds=1,
        oauth_config={},
        protocol_version="test",
        timeout_seconds=1,
        subscription_auths=subscription_auths,
        transport_factory=transport.create,
        startup_index=startup_index,
    )
    return service, transport, caches, clock, summarizer


def invoke_result(client, name, **arguments):
    return run_tool(
        client,
        name,
        {**arguments, "key": "test", "expect": {"expected_bytes": 10000}},
    )


def invoke(client, name, **arguments):
    return invoke_result(client, name, **arguments).text


def test_startup_and_discovery_keep_advertised_catalog_unchanged(tmp_path):
    service, transport, _caches, _clock, _summarizer = service_at(tmp_path)
    before = deepcopy(service.responses_tools())
    transport.publish("jira", [definition("lookup")])
    assert service.responses_tools() == before
    assert [tool["name"] for tool in before] == [
        "mcp_help",
        "mcp_call",
        "mcp_status",
    ]
    result = json.loads(
        invoke(
            service, "mcp_help", requests=[{"server": "jira", "tool": "lookup"}]
        )
    )
    assert result["results"][0]["definition"] == definition("lookup")


def test_fixed_mcp_call_treats_error_key_as_domain_data(tmp_path):
    class ErrorFieldFilter:
        def apply(
            self, output, filter_name, expression, cancel=None, *, cwd=None
        ):
            del cancel
            assert filter_name == "json_query_filter"
            assert expression == ".error"
            return ToolResult(json.loads(output.text)["error"])

    service, transport, _caches, _clock, _summarizer = service_at(tmp_path)
    with closing(service):
        transport.publish("jira", [definition("lookup")])
        help_result = json.loads(
            invoke(
                service,
                "mcp_help",
                requests=[{"server": "jira", "tool": "lookup"}],
            )
        )
        arguments = {
            "server": "jira",
            "tool": "lookup",
            "revision": help_result["results"][0]["revision"],
            "arguments": {"error": "record field"},
        }
        client = CombinedToolClient(service, result_filter=ErrorFieldFilter())
        output = invoke_result(client, "mcp_call", **arguments)
        assert not output.failed
        presentation, model_output = prepare_tool_result(
            client.find_tool("mcp_call"), arguments, output, compact=True
        )
        assert presentation.kind != "error"
        assert json.loads(model_output) == arguments["arguments"]
        filtered = invoke(
            client, "mcp_call", json_query_filter=".error", **arguments
        )
        assert filtered == "record field"


def test_warm_startup_uses_brief_index_and_help_reads_exact_definition(
    tmp_path,
):
    service, _transport, _caches, _clock, _summarizer = service_at(
        tmp_path, warm=True
    )
    assert "jira/lookup" in service.startup_index
    assert "Detailed vendor documentation" not in json.dumps(
        service.responses_tools()
    )
    result = json.loads(
        invoke(
            service,
            "mcp_help",
            requests=[
                {"server": "jira", "tool": "lookup"},
                {"server": "github", "tool": "lookup"},
            ],
        )
    )
    assert [item["server"] for item in result["results"]] == ["jira", "github"]
    assert all(
        item["definition"] == definition("lookup") for item in result["results"]
    )


def test_help_refreshes_each_selected_server_once_and_preserves_partial_errors(
    tmp_path,
):
    service, transport, _caches, clock, _summarizer = service_at(tmp_path)
    transport.publish("jira", [definition("lookup"), definition("search")])
    transport.publish("github", [definition("lookup")])
    service.wait_for_catalogs(1)
    clock.value += 11
    result = json.loads(
        invoke(
            service,
            "mcp_help",
            requests=[
                {"server": "jira", "tool": "lookup"},
                {"server": "github", "tool": "lookup"},
                {"server": "jira", "tool": "search"},
                {"server": "unknown", "tool": "lookup"},
                {"server": "jira", "tool": "absent"},
            ],
        )
    )["results"]
    assert transport.fetches == ["jira", "github"]
    assert all("definition" in item for item in result[:3])
    assert "error" in result[3] and "error" in result[4]


def test_refresh_failure_returns_marked_stale_documentation(tmp_path):
    service, transport, _caches, clock, _summarizer = service_at(tmp_path)
    transport.publish("jira", [definition("lookup")])
    service.wait_for_catalogs(1)
    clock.value += 11
    transport.error = OSError("offline")
    result = json.loads(
        invoke(
            service, "mcp_help", requests=[{"server": "jira", "tool": "lookup"}]
        )
    )["results"][0]
    assert result["definition"] == definition("lookup")
    assert result["stale"] is True
    assert "offline" in result["error"]


def test_call_preserves_nested_remote_envelope_fields(tmp_path):
    service, transport, caches, _clock, _summarizer = service_at(tmp_path)
    transport.publish("jira", [definition("lookup")])
    service.wait_for_catalogs(1)
    arguments = {
        "id": "1",
        "key": "remote",
        "expect": "remote",
        "json_query_filter": "remote",
        "background": True,
    }
    result = invoke(
        CombinedToolClient(service),
        "mcp_call",
        server="jira",
        tool="lookup",
        revision=caches["jira"].load()["revision"],
        arguments=arguments,
    )
    assert json.loads(result) == arguments
    assert transport.executed == [("jira", "lookup", arguments)]


def test_call_rejects_old_revision_without_remote_effect(tmp_path):
    service, transport, caches, clock, _summarizer = service_at(tmp_path)
    transport.publish("jira", [definition("lookup")])
    service.wait_for_catalogs(1)
    revision = caches["jira"].load()["revision"]
    transport.catalogs["jira"] = [
        definition("lookup", "Changed schema contract")
    ]
    clock.value += 11
    result = invoke(
        service,
        "mcp_call",
        server="jira",
        tool="lookup",
        revision=revision,
        arguments={},
    )
    assert "MCP catalog changed" in result
    assert transport.executed == []


def test_subscription_logout_blocks_cached_help_and_call(tmp_path):
    class Account:
        def __init__(self):
            self.active = True

        def matches_account(self, account_id):
            return self.active and account_id == "first"

    account = Account()
    service, transport, caches, _clock, _summarizer = service_at(
        tmp_path, subscription_auths={"jira": (account, "first")}
    )
    transport.publish("jira", [definition("lookup")])
    service.wait_for_catalogs(1)
    account.active = False
    help_result = service.help([("jira", "lookup")], Cancellation())
    assert "definition" not in help_result["results"][0]
    result = service.invoke(
        "jira", "lookup", {}, caches["jira"].load()["revision"], Cancellation()
    )
    assert result.failed
    assert "signed out" in result.text
    assert transport.executed == []
    statuses = service.server_statuses()
    assert statuses[0]["status"] == "disabled"


def test_summary_failure_never_dispatches_using_old_documentation(tmp_path):
    service, transport, caches, clock, summarizer = service_at(tmp_path)
    transport.publish("jira", [definition("lookup")])
    service.wait_for_catalogs(1)
    previous = caches["jira"].load()
    summarizer.error = RuntimeError("utility unavailable")
    transport.catalogs["jira"] = [definition("lookup", "New contract")]
    clock.value += 11
    documentation = service.help([("jira", "lookup")], Cancellation())[
        "results"
    ][0]
    assert documentation["stale"]
    assert "utility unavailable" in documentation["error"]
    result = invoke(
        service,
        "mcp_call",
        server="jira",
        tool="lookup",
        revision=previous["revision"],
        arguments={},
    )
    assert "MCP catalog changed" in result
    assert transport.executed == []
    assert caches["jira"].load() == previous


def test_borrowed_snapshot_keeps_live_routes_without_owning_services(tmp_path):
    service, transport, caches, _clock, _summarizer = service_at(tmp_path)
    borrowed = service.snapshot()
    borrowed.close()
    assert not transport.closed
    transport.publish("jira", [definition("lookup")])
    service.wait_for_catalogs(1)
    result = invoke(
        borrowed,
        "mcp_call",
        server="jira",
        tool="lookup",
        revision=caches["jira"].load()["revision"],
        arguments={"id": "2"},
    )
    assert json.loads(result) == {"id": "2"}
    service.close()
    assert transport.closed
    assert "closed" in invoke(
        borrowed,
        "mcp_call",
        server="jira",
        tool="lookup",
        revision="anything",
        arguments={},
    )


def test_successful_refresh_clears_startup_summary_error(tmp_path):
    service, transport, _caches, _clock, summarizer = service_at(tmp_path)
    summarizer.error = RuntimeError("utility unavailable")
    transport.publish("jira", [definition("lookup")])
    service.wait_for_catalogs(1)
    assert "catalog_error" in service.server_statuses()[0]
    summarizer.error = None
    result = service.help([("jira", "lookup")], Cancellation())
    assert "definition" in result["results"][0]
    assert "catalog_error" not in service.server_statuses()[0]


@pytest.mark.parametrize(
    "requests", [[], [{}], [{"server": 1}], [{"server": "jira", "tool": ""}]]
)
def test_invalid_help_selection_fails_before_discovery(tmp_path, requests):
    service, transport, _caches, _clock, _summarizer = service_at(tmp_path)
    assert "error" in invoke(service, "mcp_help", requests=requests)
    assert transport.fetches == []


def test_restored_startup_index_ignores_new_cache_snapshot(tmp_path):
    service, _transport, _caches, _clock, _summarizer = service_at(
        tmp_path, warm=True, startup_index="previous immutable index"
    )
    assert service.startup_index == "previous immutable index"


def test_reconnect_updates_borrowed_routes_without_changing_index(tmp_path):
    service, transport, caches, _clock, _summarizer = service_at(tmp_path)
    transport.publish("jira", [definition("lookup")])
    service.wait_for_catalogs(1)
    borrowed = service.snapshot()
    index = service.responses_tools()
    previous = caches["jira"].load()["revision"]
    transport.replacements["jira"] = [definition("lookup", "New contract")]

    assert service.reconnect("jira", Cancellation())["status"] == "connected"
    assert service.responses_tools() == index
    assert "MCP catalog changed" in invoke(
        borrowed,
        "mcp_call",
        server="jira",
        tool="lookup",
        revision=previous,
        arguments={},
    )
    current = service.help([("jira", "lookup")], Cancellation())["results"][0][
        "revision"
    ]
    assert json.loads(
        invoke(
            borrowed,
            "mcp_call",
            server="jira",
            tool="lookup",
            revision=current,
            arguments={"id": "after-reconnect"},
        )
    ) == {"id": "after-reconnect"}


def test_reconnect_rejects_unknown_or_closed_service(tmp_path):
    service, _transport, _caches, _clock, _summarizer = service_at(tmp_path)
    with pytest.raises(RuntimeError, match="unknown or disabled"):
        service.reconnect("absent", Cancellation())
    service.close()
    with pytest.raises(RuntimeError, match="closed"):
        service.reconnect("jira", Cancellation())


def test_reconnect_does_not_redirect_a_validated_call_to_new_connection(
    tmp_path,
):
    class PausedConnection(Connection):
        def call(self, tool, arguments, cancel):
            entered.set()
            assert release.wait(3)
            return super().call(tool, arguments, cancel)

    entered = threading.Event()
    release = threading.Event()
    results = queue.Queue()
    service, transport, caches, _clock, _summarizer = service_at(tmp_path)
    transport.publish(
        "jira",
        [definition("lookup")],
        connection=PausedConnection(transport, "jira"),
    )
    service.wait_for_catalogs(1)
    revision = caches["jira"].load()["revision"]
    thread = threading.Thread(
        target=lambda: results.put(
            invoke(
                service,
                "mcp_call",
                server="jira",
                tool="lookup",
                revision=revision,
                arguments={"id": "must-not-replay"},
            )
        )
    )
    thread.start()
    try:
        assert entered.wait(1)
        assert (
            service.reconnect("jira", Cancellation())["status"] == "connected"
        )
        release.set()
        assert "interrupted" in results.get(timeout=1)
        assert transport.executed == []
    finally:
        release.set()
        thread.join(3)
        service.close()


def test_reconnect_rejects_late_catalog_write_from_old_connection(tmp_path):
    service, transport, caches, clock, summarizer = service_at(tmp_path)
    transport.publish("jira", [definition("lookup")])
    transport.publish("github", [definition("lookup")])
    service.wait_for_catalogs(1)
    clock.value += 11
    transport.catalogs["jira"] = [definition("lookup", "Updated docs")]
    transport.replacements["jira"] = [definition("lookup", "After reconnect")]
    summarizer.blocked_description = "Updated docs"
    summarizer.release = threading.Event()
    help_results = queue.Queue()
    help_thread = threading.Thread(
        target=lambda: help_results.put(
            service.help([("jira", "lookup")], Cancellation())
        )
    )
    help_thread.start()
    try:
        assert summarizer.entered.wait(1)
        assert (
            "definition"
            in service.help([("github", "lookup")], Cancellation())["results"][
                0
            ]
        )
        assert (
            service.reconnect("jira", Cancellation())["status"] == "connected"
        )
        service.wait_for_catalogs(1)
        assert not summarizer.release.is_set()
        current = caches["jira"].load()
        assert current["tools"] == transport.replacements["jira"]
        summarizer.release.set()
        stale = help_results.get(timeout=1)["results"][0]
        assert stale["stale"] and "connection changed" in stale["error"]
        assert caches["jira"].load() == current
        reopened = cache_at(tmp_path / "jira.json", clock, summarizer)
        assert reopened.load() == current
        assert "catalog_error" not in service.server_statuses()[1]
        result = service.help([("jira", "lookup")], Cancellation())
        assert result["results"][0]["definition"]["description"] == (
            "After reconnect"
        )
    finally:
        summarizer.release.set()
        help_thread.join(3)
        service.close()


@pytest.mark.parametrize(
    "requests",
    [
        [{"server": "jira"}],
        [{"server": "jira", "tool": "lookup"}, {"server": "github"}],
    ],
)
def test_server_only_help_rejects_entire_batch(tmp_path, requests):
    service, _transport, _caches, _clock, _summarizer = service_at(
        tmp_path, warm=True
    )
    result = invoke(service, "mcp_help", requests=requests)
    assert "error" in result
    assert "results" not in result


def test_real_stdio_service_reconnects_without_changing_native_tools(tmp_path):
    server = tmp_path / "server.py"
    server.write_text(
        "import json, sys\n"
        "for line in sys.stdin:\n"
        " request=json.loads(line)\n"
        " if 'id' not in request: continue\n"
        " method=request['method']\n"
        " if method == 'initialize': result={'serverInfo':{'name':'local'}}\n"
        " elif method == 'tools/list': result={'tools':[{'name':'lookup', "
        "'description':'Lookup records', 'inputSchema':{'type':'object'}}]}\n"
        " else: result={'content':[{'type':'text', "
        "'text':json.dumps(request['params']['arguments'])}]}\n"
        " print(json.dumps({'jsonrpc':'2.0','id':request['id'],"
        "'result':result}),flush=True)\n"
    )
    clock = Clock()
    cache = cache_at(tmp_path / "catalog.json", clock, Summarizer())
    with Shutdown() as shutdown:
        service = McpService(
            {
                "local": {
                    "type": "local",
                    "enabled": True,
                    "command": [sys.executable, str(server)],
                    "timeout_seconds": 2,
                }
            },
            tmp_path,
            {"local": cache},
            shutdown=shutdown,
            shutdown_timeout_seconds=1,
            protocol_version="test",
            oauth_config={
                "callback_poll_seconds": 1,
                "refresh_margin_seconds": 30,
            },
            timeout_seconds=2,
        )
        try:
            initial = deepcopy(service.responses_tools())
            details = json.loads(
                invoke(
                    service,
                    "mcp_help",
                    requests=[{"server": "local", "tool": "lookup"}],
                )
            )["results"][0]
            assert "definition" in details, details
            assert service.responses_tools() == initial
            result = invoke(
                service,
                "mcp_call",
                server="local",
                tool="lookup",
                revision=details["revision"],
                arguments={"id": "3"},
            )
            assert json.loads(result) == {"id": "3"}
            borrowed = service.snapshot()
            assert (
                service.reconnect("local", Cancellation())["status"]
                == "connected"
            )
            assert service.responses_tools() == initial
            result = invoke(
                borrowed,
                "mcp_call",
                server="local",
                tool="lookup",
                revision=details["revision"],
                arguments={"id": "after-reconnect"},
            )
            assert json.loads(result) == {"id": "after-reconnect"}
        finally:
            service.close()


class Cancellation:
    def __init__(self):
        self.scope = WorkScope(lambda resource: resource.interrupt())

    @property
    def is_cancelled(self):
        return self.scope.is_cancelled()

    @contextmanager
    def blocking_on(self, resource):
        with self.scope.blocking_on(resource):
            yield


def test_real_startup_wait_is_cancellable_without_cancelling_server(tmp_path):
    server = tmp_path / "slow.py"
    server.write_text("import sys\nfor line in sys.stdin: pass\n")
    cache = cache_at(tmp_path / "cache.json", Clock(), Summarizer())
    with Shutdown() as shutdown:
        service = McpService(
            {
                "slow": {
                    "type": "local",
                    "enabled": True,
                    "command": [sys.executable, str(server)],
                    "timeout_seconds": 2,
                }
            },
            tmp_path,
            {"slow": cache},
            shutdown=shutdown,
            shutdown_timeout_seconds=1,
            timeout_seconds=1,
            protocol_version="test",
            oauth_config={
                "callback_poll_seconds": 1,
                "refresh_margin_seconds": 30,
            },
        )
        cancel = Cancellation()
        cancel.scope.cancel()
        try:
            result = service.help([("slow", "lookup")], cancel)
            assert "interrupted" in result["results"][0]["error"]
            assert service.server_statuses()[0]["status"] == "connecting"
        finally:
            service.close()


def test_close_during_catalog_summary_terminates_local_process(tmp_path):
    tools = [definition("lookup")]
    _, revision = catalog_revision(tools)
    summarizer = Summarizer()
    summarizer.release = threading.Event()
    cache = cache_at(tmp_path / "catalog.json", Clock(), summarizer)

    with socket.socket() as listener, Shutdown() as shutdown:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        listener.settimeout(2)
        port = listener.getsockname()[1]
        server = tmp_path / "summary_server.py"
        server.write_text(
            "import json, socket, sys\n"
            f"lifetime = socket.create_connection(('127.0.0.1', {port}), 2)\n"
            "lifetime.sendall(b'R')\n"
            "for line in sys.stdin:\n"
            " request = json.loads(line)\n"
            " if 'id' not in request: continue\n"
            " if request['method'] == 'initialize':\n"
            "  result = {'serverInfo': {'name': 'local'}}\n"
            " elif request['method'] == 'tools/list':\n"
            f"  result = {{'tools': {tools!r}}}\n"
            " else:\n"
            "  result = {'content': [{'type': 'text', 'text': 'called'}]}\n"
            " print(json.dumps({'jsonrpc': '2.0', 'id': request['id'],\n"
            "                   'result': result}), flush=True)\n"
        )
        client = McpService(
            {
                "local": {
                    "type": "local",
                    "enabled": True,
                    "command": [sys.executable, str(server)],
                    "timeout_seconds": 2,
                }
            },
            tmp_path,
            {"local": cache},
            shutdown=shutdown,
            shutdown_timeout_seconds=1,
            timeout_seconds=1,
            protocol_version="test",
            oauth_config={
                "callback_poll_seconds": 1,
                "refresh_margin_seconds": 30,
            },
        )
        try:
            peer, _address = listener.accept()
            with peer:
                peer.settimeout(1)
                assert peer.recv(1) == b"R"
                assert summarizer.entered.wait(2)
                assert client.wait_until_ready(1)[0]["status"] == "connected"
                with pytest.raises(TimeoutError, match="catalog startup"):
                    client.wait_for_catalogs(0.01)
                assert cache.load() is None
                result = client.invoke(
                    "local", "lookup", {}, revision, Cancellation()
                )
                assert result.text == "called"
                client.close()
                # EOF observes process termination without racing PID reaping.
                assert peer.recv(1) == b""
                assert not summarizer.release.is_set()
        finally:
            summarizer.release.set()
            client.close()
            client.wait_for_catalogs(2)
