from functools import partial

from clive.tools.mcp import mcp_result
from clive.tools.mcp import McpConnections
from clive.tools.mcp_cache import McpCatalogCache
from clive.tools.mcp_service import McpService


class DescriptionSummarizer:
    def summarize(self, tools, cancel):
        return {
            tool["name"]: tool.get("description") or tool["name"]
            for tool in tools
        }


def mcp_service(definitions, workspace, auth_store=None, **options):
    options.setdefault("protocol_version", "test")
    return McpService(
        definitions,
        workspace,
        {
            server: McpCatalogCache(
                workspace / f"{server}-catalog.json",
                server,
                DescriptionSummarizer(),
                freshness_seconds=60,
                wait_poll_seconds=0.01,
            )
            for server in definitions
        },
        timeout_seconds=2,
        transport_factory=partial(McpConnections, auth_store=auth_store),
        **options,
    )


def mcp_arguments(server, tool, revision, arguments=None, **envelope):
    return {
        "server": server,
        "tool": tool,
        "revision": revision,
        "arguments": {} if arguments is None else arguments,
        **envelope,
    }


def live_arguments(service, server, tool, arguments=None, **envelope):
    generation = service._transport.catalog_if_connected(server)
    revision = "unavailable" if generation is None else generation.revision
    return mcp_arguments(server, tool, revision, arguments, **envelope)


class ResponseService:
    def __init__(self, connection, image_store_directory=None):
        self._connection = connection
        self._image_store_directory = image_store_directory

    def invoke(self, server, tool, arguments, revision, cancel):
        response = self._connection.call(tool, arguments, cancel)
        return mcp_result(response, self._image_store_directory)
