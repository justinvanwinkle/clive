import base64
import io
import json
from importlib.metadata import version

import pytest

from clive.tools.openai_subscription_mcp import OpenAISubscriptionServer
from clive.tools.openai_subscription_mcp import serve


class Account:
    def __init__(self, token="subscription-token", account_id="account-1"):
        self.access_token = token
        self.account_id = account_id


class Auth:
    def __init__(self):
        self.credentials: Account | None = Account()
        self.reads = 0

    def valid_credentials(self):
        self.reads += 1
        if self.credentials is None:
            message = "Not signed in"
            raise RuntimeError(message)
        return self.credentials


class JsonEndpoint:
    def __init__(self, responses):
        self.responses = list(responses)
        self.requests = []

    def __call__(self, url, *, body, headers, timeout):
        self.requests.append((url, json.loads(body), headers, timeout))
        return self.responses.pop(0)


def server(auth, endpoint):
    return OpenAISubscriptionServer(
        auth,
        endpoint="https://example.com/backend-api/codex/responses",
        model="gpt-test",
        originator="clive",
        timeout_seconds=12,
        account_id="account-1",
        request=endpoint,
        session_id="session-1",
    )


def test_image_generation_returns_image_and_refreshes_credentials():
    png = b"\x89PNG\r\n\x1a\n" + b"image bytes"
    image = base64.b64encode(png).decode("ascii")
    endpoint = JsonEndpoint([
        {"created": 1, "data": [{"b64_json": image}]},
        {"created": 2, "data": [{"b64_json": image}]},
    ])
    auth = Auth()
    tool = server(auth, endpoint)

    first = tool.call(
        "image_gen.imagegen",
        {"prompt": "a garden", "transparent_background": True},
    )
    auth.credentials = Account("renewed-token", "account-1")
    second = tool.call("image_gen.imagegen", {"prompt": "a forest"})

    assert (
        first
        == second
        == {
            "content": [
                {"type": "image", "mimeType": "image/png", "data": image}
            ]
        }
    )
    assert auth.reads == 2
    assert [entry[:2] for entry in endpoint.requests] == [
        (
            "https://example.com/backend-api/codex/images/generations",
            {
                "prompt": "a garden",
                "model": "gpt-image-2",
                "background": "transparent",
                "quality": "auto",
                "size": "auto",
            },
        ),
        (
            "https://example.com/backend-api/codex/images/generations",
            {
                "prompt": "a forest",
                "model": "gpt-image-2",
                "background": "opaque",
                "quality": "auto",
                "size": "auto",
            },
        ),
    ]
    assert [entry[2]["Authorization"] for entry in endpoint.requests] == [
        "Bearer subscription-token",
        "Bearer renewed-token",
    ]
    assert all(
        entry[2]["ChatGPT-Account-ID"] == "account-1"
        and entry[2]["User-Agent"] == f"clive/{version('clive')}"
        and entry[2]["originator"] == "clive"
        and entry[3] == 12
        for entry in endpoint.requests
    )


def test_image_edit_reads_local_image_and_rejects_mixed_references(tmp_path):
    path = tmp_path / "source.png"
    path.write_bytes(b"\x89PNG\r\n\x1a\nexample")
    endpoint = JsonEndpoint([
        {
            "created": 1,
            "data": [
                {
                    "b64_json": base64.b64encode(path.read_bytes()).decode(
                        "ascii"
                    )
                }
            ],
        }
    ])
    tool = server(Auth(), endpoint)

    result = tool.call(
        "image_gen.imagegen",
        {"prompt": "add a hat", "referenced_image_paths": [str(path)]},
    )

    assert result["content"][0]["type"] == "image"
    assert endpoint.requests[0][:2] == (
        "https://example.com/backend-api/codex/images/edits",
        {
            "prompt": "add a hat",
            "model": "gpt-image-2",
            "background": "opaque",
            "quality": "auto",
            "size": "auto",
            "images": [
                {
                    "image_url": "data:image/png;base64,"
                    + base64.b64encode(path.read_bytes()).decode("ascii")
                }
            ],
        },
    )
    invalid = tool.call(
        "image_gen.imagegen",
        {
            "prompt": "edit",
            "referenced_image_paths": [str(path)],
            "referenced_image_data_urls": ["data:image/png;base64,AA=="],
        },
    )
    assert invalid["isError"] is True
    assert len(endpoint.requests) == 1


def test_web_run_preserves_commands_and_does_not_replay_on_failure():
    endpoint = JsonEndpoint([{"output": "Found result", "results": []}])
    auth = Auth()
    tool = server(auth, endpoint)
    commands = {
        "search_query": [{"q": "example"}],
        "open": [{"ref_id": "https://example.com"}],
        "response_length": "short",
    }

    result = tool.call("web.run", commands)

    assert result == {"content": [{"type": "text", "text": "Found result"}]}
    assert endpoint.requests[0][:2] == (
        "https://example.com/backend-api/codex/alpha/search",
        {
            "id": "session-1",
            "model": "gpt-test",
            "commands": commands,
            "settings": {
                "allowed_callers": ["direct"],
                "external_web_access": True,
            },
        },
    )
    auth.credentials = None
    denied = tool.call("web.run", commands)
    assert denied["isError"] is True
    assert len(endpoint.requests) == 1


def test_account_switch_disables_catalog_and_tool_calls():
    auth = Auth()
    endpoint = JsonEndpoint([{"output": "unused"}])
    tool = server(auth, endpoint)
    auth.credentials = Account("other-token", "other-account")

    result = tool.call("web.run", {"search_query": [{"q": "example"}]})
    with pytest.raises(RuntimeError, match="OpenAI account changed"):
        tool.tools()

    assert result == {
        "isError": True,
        "content": [
            {
                "type": "text",
                "text": "OpenAI account changed; restart the MCP server",
            }
        ],
    }
    assert endpoint.requests == []


def test_image_generation_rejects_empty_backend_data():
    endpoint = JsonEndpoint([{"created": 1, "data": []}])

    result = server(Auth(), endpoint).call(
        "image_gen.imagegen", {"prompt": "an orchard"}
    )

    assert result == {
        "isError": True,
        "content": [
            {"type": "text", "text": "OpenAI image response has no image data"}
        ],
    }


def test_web_run_rejects_malformed_response_and_commands():
    endpoint = JsonEndpoint([{"results": []}])
    tool = server(Auth(), endpoint)

    invalid = tool.call("web.run", {"search_query": [{"q": 5}]})
    missing = tool.call("web.run", {"search_query": [{"q": "news"}]})

    assert invalid["isError"] is True
    assert missing["isError"] is True
    assert len(endpoint.requests) == 1


def test_stdio_protocol_lists_and_calls_without_leaking_errors():
    endpoint = JsonEndpoint([{"output": "result"}])
    requests = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {
                "name": "web.run",
                "arguments": {"search_query": [{"q": "today"}]},
            },
        },
    ]
    source = io.StringIO("".join(json.dumps(item) + "\n" for item in requests))
    destination = io.StringIO()
    serve(
        server(Auth(), endpoint), source, destination, protocol_version="test"
    )
    responses = [
        json.loads(line) for line in destination.getvalue().splitlines()
    ]

    assert [item["id"] for item in responses] == [1, 2, 3]
    assert responses[0]["result"]["protocolVersion"] == "test"
    assert {item["name"] for item in responses[1]["result"]["tools"]} == {
        "image_gen.imagegen",
        "web.run",
    }
    assert responses[2]["result"]["content"] == [
        {"type": "text", "text": "result"}
    ]
