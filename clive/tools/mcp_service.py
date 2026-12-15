import threading
import time
from functools import partial

from clive.constants import MCP_CALL_TOOL_NAME
from clive.constants import MCP_HELP_TOOL_NAME
from clive.constants import PREFIX_LOG_FILENAME
from clive.constants import TOOL_PREVIEW_LINE_CHARS
from clive.constants import TOOL_PREVIEW_LINES
from clive.tools.catalog import RefreshingToolClient
from clive.tools.catalog import ToolCatalog
from clive.tools.mcp import mcp_call_error
from clive.tools.mcp import mcp_result
from clive.tools.mcp import McpConnections
from clive.tools.mcp import McpError
from clive.tools.mcp import McpStatusTool
from clive.tools.mcp import McpWorker
from clive.tools.result import ToolResult
from clive.tools.tool import AICallableTool
from clive.tools.tool import ResultPresentation
from clive.tools.tool import safe_display_text
from clive.tools.tool import tool_failure_summary


class McpService(RefreshingToolClient):
    """Own live MCP access behind a fixed, cached documentation interface."""

    def __init__(
        self,
        definitions,
        workspace,
        caches,
        *,
        shutdown,
        shutdown_timeout_seconds,
        oauth_config,
        protocol_version,
        timeout_seconds,
        subscription_auths=None,
        image_store_directory=None,
        startup_index=None,
        transport_factory=McpConnections,
        owner=None,
    ):
        self._caches = dict(caches)
        self._subscription_auths = dict(subscription_auths or {})
        self._enabled = frozenset(
            name for name, config in definitions.items() if config["enabled"]
        )
        if self._enabled - self._caches.keys():
            message = "each enabled MCP server requires a catalog cache"
            raise ValueError(message)
        self._timeout = timeout_seconds
        self._image_store_directory = image_store_directory
        self._lock = threading.RLock()
        self._refreshes = {}
        self._shutdown = shutdown
        self._shutdown_timeout = shutdown_timeout_seconds
        self._closed = threading.Event()
        self._startup_index = (
            self._brief_index() if startup_index is None else startup_index
        )
        self._client = ToolCatalog(
            (
                McpHelpTool(self, self._startup_index),
                McpCallTool(self),
                McpStatusTool(self.server_statuses),
            ),
            workspace,
        )
        # The complete advertised catalog exists before any connection starts.
        self._transport = transport_factory(
            definitions,
            workspace,
            shutdown=shutdown,
            shutdown_timeout_seconds=shutdown_timeout_seconds,
            oauth_config=oauth_config,
            protocol_version=protocol_version,
            subscription_auths=subscription_auths,
            catalog_ready=self._catalog_ready,
        )
        if owner is not None:
            try:
                owner.add(self)
            except BaseException:
                self.close()
                raise

    @property
    def startup_index(self):
        return self._startup_index

    def _brief_index(self):
        lines = []
        for name in sorted(self._enabled):
            cached = self._caches[name].load()
            if cached is None:
                lines.append(f"{name}: no cached tool index available.")
                continue
            summaries = cached["summaries"]
            lines.extend(
                f"{name}/{tool}: {summaries[tool]}"
                for tool in sorted(summaries)
            )
            if not summaries:
                lines.append(f"{name}: no tools in the cached catalog.")
        return "\n".join(lines) if lines else "No MCP servers configured."

    def _catalog_ready(self, server, generation):
        self._check_subscription(server)
        with self._lock:
            if self._closed.is_set():
                return
            previous = self._refreshes.get(server)
            worker = McpWorker(
                f"mcp-catalog-{server}",
                partial(self._enrich, server, generation),
                self._shutdown,
                shutdown_timeout_seconds=self._shutdown_timeout,
            )
            worker.start()
            self._refreshes[server] = worker
        if previous is not None:
            previous.stop()

    def _enrich(self, server, generation, scope):
        cancel = McpStartupCancellation(scope, self._closed)
        try:
            self._refresh_documentation(
                server, generation, generation.definitions, cancel
            )
        except Exception:
            return

    def _documentation(self, server, cancel):
        if self._closed.is_set():
            message = "MCP service is closed"
            raise McpError(message)
        if server not in self._enabled:
            message = f"unknown or disabled MCP server {server!r}"
            raise McpError(message)
        self._check_subscription(server)
        cache = self._caches[server]
        saved = cache.load()
        try:
            if saved is not None and cache.is_fresh(saved):
                generation = self._transport.catalog_if_connected(server)
                if generation is None or (
                    generation.error is None
                    and generation.revision == saved["revision"]
                ):
                    return saved, None
            generation = self._transport.catalog_for(
                server, self._timeout, cancel
            )
            if saved is not None and not cache.is_fresh(saved):
                fetch = generation.refresh
            else:
                fetch = generation.definitions
            snapshot = self._refresh_documentation(
                server, generation, fetch, cancel
            )
            return snapshot, None
        except Exception as failure:
            if cancel.is_cancelled:
                raise
            snapshot = cache.load()
            if snapshot is None:
                raise
            return snapshot, str(failure)

    def _refresh_documentation(self, server, generation, fetch, cancel):
        return self._caches[server].refresh(
            fetch, cancel, timeout_seconds=self._timeout, generation=generation
        )

    def help(self, requests, cancel):
        snapshots = {}
        results = []
        for server, tool in requests:
            if server not in snapshots:
                try:
                    snapshots[server] = self._documentation(server, cancel)
                except Exception as error:
                    snapshots[server] = (None, str(error))
            snapshot, error = snapshots[server]
            result = {"server": server, "tool": tool}
            if error is not None:
                result["error"] = error
            if snapshot is not None:
                result.update(
                    revision=snapshot["revision"],
                    fetched_at=snapshot["fetched_at"],
                    stale=error is not None,
                )
                definition = _definition(snapshot["tools"], tool)
                if definition is None:
                    result["error"] = "tool is not in this catalog"
                else:
                    result["definition"] = definition
            results.append(result)
        return {"results": results}

    def invoke(self, server, tool, arguments, revision, cancel):
        if self._closed.is_set():
            return mcp_call_error("MCP service is closed")
        if server not in self._enabled:
            return mcp_call_error(f"unknown or disabled MCP server {server!r}")
        try:
            self._check_subscription(server)
        except Exception as error:
            return mcp_call_error(str(error))
        generation = self._transport.catalog_for(server, self._timeout, cancel)
        cache = self._caches[server]
        saved = cache.load()
        if saved is not None and not cache.is_fresh(saved):
            generation.refresh(cancel)
        try:
            connection = generation.resolve(server, tool, revision)
        except McpError as error:
            return mcp_call_error(str(error))
        # The MCP server validates its complete JSON Schema. Preserve nested
        # remote arguments, including fields also used by Clive's envelope.
        # Keep the validated connection. A concurrent reconnect cancels it,
        # rather than sending this call to an unvalidated replacement.
        response = connection.call(tool, arguments, cancel)
        try:
            return mcp_result(response, self._image_store_directory)
        except (McpError, OSError) as error:
            return ToolResult.error(f"MCP image result failed: {error}")

    def supports_browser_login(self, server):
        return (
            server in self._enabled
            and self._transport.supports_browser_login(server)
        )

    def reconnect(self, server, cancel):
        return self._replace_connection(server, cancel, force_login=False)

    def authenticate(self, server, cancel):
        if not self.supports_browser_login(server):
            message = "Browser login is unavailable for this MCP server"
            raise McpError(message)
        return self._replace_connection(server, cancel, force_login=True)

    def _replace_connection(self, server, cancel, *, force_login):
        if self._closed.is_set():
            message = "MCP service is closed"
            raise McpError(message)
        if server not in self._enabled:
            message = f"unknown or disabled MCP server {server!r}"
            raise McpError(message)
        self._check_subscription(server)
        return self._transport.reconnect(
            server, force_login=force_login, cancel=cancel
        )

    def server_statuses(self):
        statuses = self._transport.server_statuses()
        for item in statuses:
            try:
                self._check_subscription(item["name"])
            except Exception as error:
                item["status"] = "disabled"
                item["auth_error"] = str(error)
        return statuses

    def _check_subscription(self, server):
        subscription = self._subscription_auths.get(server)
        if subscription is None:
            return
        auth, account_id = subscription
        if not auth.matches_account(account_id):
            message = "OpenAI subscription account changed or signed out"
            raise McpError(message)

    def snapshot(self):
        return self._client

    def wait_until_ready(self, timeout):
        self._transport.wait_until_ready(timeout)
        return self.server_statuses()

    def wait_for_catalogs(self, timeout):
        deadline = time.monotonic() + timeout
        self._transport.wait_until_ready(timeout)
        with self._lock:
            refreshes = tuple(self._refreshes.values())
        for worker in refreshes:
            if not worker.wait_finished(max(0, deadline - time.monotonic())):
                message = f"MCP catalog startup did not finish: {worker.name}"
                raise TimeoutError(message)
        return self.server_statuses()

    def mcp_health_targets(self):
        return self._transport.mcp_health_targets()

    def close(self):
        self._closed.set()
        with self._lock:
            refreshes = tuple(self._refreshes.values())
        for worker in refreshes:
            worker.stop()
        self._transport.close()


def _definition(tools, name):
    return next((tool for tool in tools if tool["name"] == name), None)


class McpStartupCancellation:
    def __init__(self, scope, closed):
        self._scope = scope
        self._closed = closed

    @property
    def is_cancelled(self):
        return self._closed.is_set() or self._scope.is_cancelled()

    def blocking_on(self, resource):
        return self._scope.blocking_on(resource)


class McpHelpTool(AICallableTool):
    def __init__(self, service, brief_index, *, selections=()):
        super().__init__(
            MCP_HELP_TOOL_NAME,
            "Get documentation and full input schemas for any combination of "
            "MCP tools across integrations in one call. Supply requests with "
            "both server and tool for each selection. Results "
            "include the revision required by mcp_call. Cached startup index "
            "(availability and definitions may change):\n" + brief_index,
            {
                "type": "object",
                "properties": {
                    "requests": {
                        "type": "array",
                        "minItems": 1,
                        "items": {
                            "type": "object",
                            "properties": {
                                "server": {"type": "string", "minLength": 1},
                                "tool": {"type": "string", "minLength": 1},
                            },
                            "required": ["server", "tool"],
                            "additionalProperties": False,
                        },
                    }
                },
                "required": ["requests"],
                "additionalProperties": False,
            },
        )
        self._service = service
        self._brief_index = brief_index
        self._selections = selections

    def present_compact(self, arguments, output, *, detail_path=None):
        if output.failed:
            reason = (
                tool_failure_summary(output)
                or "MCP documentation request failed"
            )
            detail = detail_path or PREFIX_LOG_FILENAME
            return ResultPresentation(
                "error", f"{reason}\nFull context: {detail}", self.name
            )
        if output.details is None:
            detail = detail_path or PREFIX_LOG_FILENAME
            return ResultPresentation(
                "error",
                f"invalid MCP documentation response\nFull context: {detail}",
                self.name,
            )
        rows = []
        failures = []
        for selection in output.details["results"]:
            server = safe_display_text(selection.get("server"), fallback="?")
            tool = safe_display_text(selection.get("tool"), fallback="?")
            target = f"{server}/{tool}"
            if "error" in selection:
                stale = (
                    " (stale documentation)" if selection.get("stale") else ""
                )
                reason = safe_display_text(selection["error"])
                failures.append(f"{target}{stale}: {reason}")
            else:
                rows.append(f"Documentation: {target}")
        return _mcp_summary([*failures, *rows], detail_path)

    def from_dict(self, fields, inputs):
        if fields.keys() != {"requests"}:
            msg = "provide requests: an array of MCP selections"
            raise ValueError(msg)
        requests = fields["requests"]
        if not isinstance(requests, list) or not requests:
            msg = "requests must be a nonempty array"
            raise ValueError(msg)
        selections = []
        for item in requests:
            if not isinstance(item, dict) or set(item) != {"server", "tool"}:
                msg = "each request needs server and tool"
                raise ValueError(msg)
            for value in item.values():
                if not isinstance(value, str) or not value:
                    msg = "each request needs server and tool"
                    raise ValueError(msg)
            selections.append((item["server"], item["tool"]))
        return McpHelpTool(
            self._service, self._brief_index, selections=tuple(selections)
        )

    def execute(self, cancel, output_path=None):
        if cancel.is_cancelled:
            message = "tool call interrupted"
            return ToolResult(message, failed=True, failure_summary=message)
        return ToolResult.from_details(
            self._service.help(self._selections, cancel)
        )


class McpCallTool(AICallableTool):
    def __init__(
        self,
        service,
        *,
        server=None,
        remote_tool=None,
        revision=None,
        payload=None,
    ):
        super().__init__(
            MCP_CALL_TOOL_NAME,
            "Invoke one MCP tool using documentation from mcp_help. Supply "
            "its server, exact tool identifier, catalog revision and nested "
            "arguments matching its inputSchema. A changed revision is "
            "rejected before dispatch. Remote arguments are passed unchanged.",
            {
                "type": "object",
                "properties": {
                    "server": {"type": "string", "minLength": 1},
                    "tool": {"type": "string", "minLength": 1},
                    "revision": {"type": "string", "minLength": 1},
                    "arguments": {"type": "object"},
                },
                "required": ["server", "tool", "revision", "arguments"],
                "additionalProperties": False,
            },
        )
        self._service = service
        self._server = server
        self._remote_tool = remote_tool
        self._revision = revision
        self._payload = payload

    def present(self, arguments, output):
        # Remote text is data, not a Clive command-output envelope.
        return ResultPresentation("text", output.display_text or output.text)

    def present_compact(self, arguments, output, *, detail_path=None):
        server = safe_display_text(arguments.get("server"), fallback="?")
        tool = safe_display_text(arguments.get("tool"), fallback="?")
        target = f"{server}/{tool}"
        if output.failed:
            reason = tool_failure_summary(output) or "MCP tool failed"
            detail = detail_path or PREFIX_LOG_FILENAME
            key = safe_display_text(arguments.get("key"), fallback=self.name)
            return ResultPresentation(
                "error", f"{target}: {reason}\nFull context: {detail}", key
            )
        return _mcp_summary([f"Result: {target}"], detail_path)

    def from_dict(self, fields, inputs):
        if fields.keys() != {"server", "tool", "revision", "arguments"}:
            msg = "provide server, tool, revision and arguments"
            raise ValueError(msg)
        for field in ("server", "tool", "revision"):
            value = fields[field]
            if not isinstance(value, str) or not value:
                msg = "server, tool and revision must be nonempty text"
                raise ValueError(msg)
        if not isinstance(fields["arguments"], dict):
            msg = "arguments must be an object"
            raise ValueError(msg)
        return McpCallTool(
            self._service,
            server=fields["server"],
            remote_tool=fields["tool"],
            revision=fields["revision"],
            payload=fields["arguments"],
        )

    def execute(self, cancel, output_path=None):
        if cancel.is_cancelled:
            message = "tool call interrupted"
            return ToolResult(message, failed=True, failure_summary=message)
        try:
            return self._service.invoke(
                self._server,
                self._remote_tool,
                self._payload,
                self._revision,
                cancel,
            )
        except Exception as error:
            return ToolResult.error(f"MCP tool failed: {error}")


def _mcp_summary(rows, detail_path):
    visible = []
    for row in rows[:TOOL_PREVIEW_LINES]:
        row = " ".join(row.split())
        if len(row) > TOOL_PREVIEW_LINE_CHARS:
            row = row[: TOOL_PREVIEW_LINE_CHARS - 3] + "..."
        visible.append(row)
    omitted = len(rows) - len(visible)
    if omitted:
        visible.append(f"+{omitted} MCP results omitted (errors shown first)")
    visible.append(f"Full context: {detail_path or PREFIX_LOG_FILENAME}")
    return ResultPresentation("text", "\n".join(visible))
