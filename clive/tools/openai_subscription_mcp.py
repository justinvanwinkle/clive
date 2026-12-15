import argparse
import base64
import binascii
import json
import math
import sys
import uuid
from importlib.metadata import version
from pathlib import Path

from clive.constants import OPENAI_IMAGE_EDITS_PATH
from clive.constants import OPENAI_IMAGE_GENERATIONS_PATH
from clive.constants import OPENAI_IMAGE_MODEL
from clive.constants import OPENAI_IMAGE_TOOL
from clive.constants import OPENAI_WEB_SEARCH_PATH
from clive.constants import OPENAI_WEB_TOOL
from clive.providers.codex_auth import CodexAuth
from clive.providers.codex_auth import CredentialStore
from clive.providers.http import HttpError
from clive.providers.http import request_json

_MAX_REFERENCE_IMAGE_BYTES = 32 * 1024 * 1024
_IMAGE_FORMATS = (
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"GIF87a", "image/gif"),
    (b"GIF89a", "image/gif"),
    (b"RIFF", "image/webp"),
)


def _tool_definitions():
    text = {"type": "string"}
    number = {"type": "integer", "minimum": 0}

    def entries(fields, required):
        return {
            "type": "array",
            "items": {
                "type": "object",
                "properties": fields,
                "required": required,
                "additionalProperties": False,
            },
        }

    image_schema = {
        "type": "object",
        "properties": {
            "prompt": {"type": "string", "minLength": 1},
            "transparent_background": {"type": "boolean"},
            "referenced_image_paths": {
                "type": "array",
                "maxItems": 5,
                "items": {
                    "type": "string",
                    "description": "Absolute image path",
                },
            },
            "referenced_image_data_urls": {
                "type": "array",
                "maxItems": 5,
                "items": {"type": "string", "description": "Image data URL"},
            },
        },
        "required": ["prompt"],
        "additionalProperties": False,
    }
    search_schema = {
        "type": "object",
        "properties": {
            "search_query": entries(
                {
                    "q": text,
                    "recency": number,
                    "domains": {"type": "array", "items": text},
                },
                ["q"],
            )
            | {"maxItems": 4},
            "image_query": entries(
                {
                    "q": text,
                    "recency": number,
                    "domains": {"type": "array", "items": text},
                },
                ["q"],
            ),
            "open": entries({"ref_id": text, "lineno": number}, ["ref_id"]),
            "click": entries({"ref_id": text, "id": number}, ["ref_id", "id"]),
            "find": entries(
                {"ref_id": text, "pattern": text}, ["ref_id", "pattern"]
            ),
            "screenshot": entries(
                {"ref_id": text, "pageno": number}, ["ref_id", "pageno"]
            ),
            "finance": entries(
                {
                    "ticker": text,
                    "type": {
                        "type": "string",
                        "enum": ["equity", "fund", "crypto", "index"],
                    },
                    "market": text,
                },
                ["ticker", "type"],
            ),
            "weather": entries(
                {"location": text, "start": text, "duration": number},
                ["location"],
            ),
            "sports": entries(
                {
                    "tool": {"type": "string", "enum": ["sports"]},
                    "fn": {"type": "string", "enum": ["schedule", "standings"]},
                    "league": {
                        "type": "string",
                        "enum": [
                            "nba",
                            "wnba",
                            "nfl",
                            "nhl",
                            "mlb",
                            "epl",
                            "ncaamb",
                            "ncaawb",
                            "ipl",
                        ],
                    },
                    "team": text,
                    "opponent": text,
                    "date_from": text,
                    "date_to": text,
                    "num_games": number,
                    "locale": text,
                },
                ["fn", "league"],
            ),
            "time": entries({"utc_offset": text}, ["utc_offset"]),
            "response_length": {
                "type": "string",
                "enum": ["short", "medium", "long"],
            },
        },
        "additionalProperties": False,
    }
    return [
        {
            "name": OPENAI_IMAGE_TOOL,
            "description": (
                "Generate an image from a prompt, or edit up to five reference "
                "images. Returns image content. Supply local absolute image "
                "paths or image data URLs for edits."
            ),
            "inputSchema": image_schema,
        },
        {
            "name": OPENAI_WEB_TOOL,
            "description": (
                "Search the web or images, open pages, click links, find text, "
                "capture PDF screenshots, or query finance, weather, sports, "
                "and time. Reference IDs returned by this tool work in later "
                "calls to the same server."
            ),
            "inputSchema": search_schema,
        },
    ]


def _image_mime(data):
    for signature, mime in _IMAGE_FORMATS:
        if data.startswith(signature):
            if signature == b"RIFF" and data[8:12] != b"WEBP":
                continue
            return mime
    msg = "image must be PNG, JPEG, GIF, or WebP"
    raise ValueError(msg)


def _image_data_url(data):
    if not data or len(data) > _MAX_REFERENCE_IMAGE_BYTES:
        msg = "reference image is empty or exceeds 32 MiB"
        raise ValueError(msg)
    mime = _image_mime(data)
    return f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}"


def _reference_images(arguments):
    paths = arguments.get("referenced_image_paths", [])
    urls = arguments.get("referenced_image_data_urls", [])
    if not isinstance(paths, list) or not isinstance(urls, list):
        msg = "image references must be arrays"
        raise ValueError(msg)
    if paths and urls:
        msg = "choose paths or data URLs, not both"
        raise ValueError(msg)
    if len(paths) > 5 or len(urls) > 5:
        msg = "at most five reference images are supported"
        raise ValueError(msg)
    images = []
    for name in paths:
        if not isinstance(name, str) or not Path(name).is_absolute():
            msg = "reference images need absolute file paths"
            raise ValueError(msg)
        with Path(name).open("rb") as stream:
            data = stream.read(_MAX_REFERENCE_IMAGE_BYTES + 1)
        images.append({"image_url": _image_data_url(data)})
    for url in urls:
        if not isinstance(url, str) or not url.startswith("data:image/"):
            msg = "reference images need image data URLs"
            raise ValueError(msg)
        prefix, separator, encoded = url.partition(",")
        if not separator or not prefix.endswith(";base64"):
            msg = "reference images need base64 data URLs"
            raise ValueError(msg)
        if len(encoded) > (_MAX_REFERENCE_IMAGE_BYTES + 2) // 3 * 4:
            msg = "reference image exceeds 32 MiB"
            raise ValueError(msg)
        try:
            data = base64.b64decode(encoded, validate=True)
        except binascii.Error as error:
            msg = "reference image is not base64"
            raise ValueError(msg) from error
        images.append({"image_url": _image_data_url(data)})
    return images


class OpenAISubscriptionServer:
    def __init__(
        self,
        auth,
        *,
        endpoint,
        model,
        originator,
        timeout_seconds,
        account_id,
        request=request_json,
        session_id=None,
    ):
        if not endpoint.endswith("/responses"):
            msg = "Codex endpoint must end in /responses"
            raise ValueError(msg)
        if not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
            msg = "OpenAI tool timeout must be positive"
            raise ValueError(msg)
        self._auth = auth
        if not isinstance(account_id, str) or not account_id:
            msg = "OpenAI account ID is required"
            raise ValueError(msg)
        self._account_id = account_id
        self._base = endpoint.removesuffix("responses")
        self._model = model
        self._originator = originator
        self._timeout = timeout_seconds
        self._request = request
        self._session_id = session_id or str(uuid.uuid4())

    def tools(self):
        # A login may have been removed since this process started.
        self._credentials()
        return _tool_definitions()

    def _credentials(self):
        credentials = self._auth.valid_credentials()
        if credentials.account_id != self._account_id:
            msg = "OpenAI account changed; restart the MCP server"
            raise RuntimeError(msg)
        return credentials

    def call(self, name, arguments):
        try:
            if not isinstance(arguments, dict):
                msg = "tool arguments must be an object"
                raise ValueError(msg)
            if name == OPENAI_IMAGE_TOOL:
                return self._image(arguments)
            if name == OPENAI_WEB_TOOL:
                return self._web(arguments)
            msg = f"unknown OpenAI tool {name!r}"
            raise ValueError(msg)
        except HttpError as error:
            return _error_result(f"OpenAI HTTP {error.status}")
        except (
            OSError,
            ValueError,
            RuntimeError,
            TypeError,
            KeyError,
        ) as error:
            return _error_result(str(error))

    def _post(self, path, payload):
        credentials = self._credentials()
        headers = {
            "Authorization": f"Bearer {credentials.access_token}",
            "ChatGPT-Account-ID": credentials.account_id,
            "Content-Type": "application/json",
            "User-Agent": f"clive/{version('clive')}",
            "originator": self._originator,
        }
        return self._request(
            self._base + path,
            body=json.dumps(payload).encode("utf-8"),
            headers=headers,
            timeout=self._timeout,
        )

    def _image(self, arguments):
        if set(arguments) - {
            "prompt",
            "transparent_background",
            "referenced_image_paths",
            "referenced_image_data_urls",
        }:
            msg = "unknown image generation argument"
            raise ValueError(msg)
        prompt = arguments.get("prompt")
        if not isinstance(prompt, str) or not prompt:
            msg = "image prompt must be nonempty text"
            raise ValueError(msg)
        transparent = arguments.get("transparent_background", False)
        if not isinstance(transparent, bool):
            msg = "transparent_background must be boolean"
            raise ValueError(msg)
        images = _reference_images(arguments)
        payload = {
            "prompt": prompt,
            "background": "transparent" if transparent else "opaque",
            "model": OPENAI_IMAGE_MODEL,
            "quality": "auto",
            "size": "auto",
        }
        if images:
            payload["images"] = images
        path = (
            OPENAI_IMAGE_EDITS_PATH if images else OPENAI_IMAGE_GENERATIONS_PATH
        )
        response = self._post(path, payload)
        data_entries = response.get("data")
        if not isinstance(data_entries, list) or not data_entries:
            msg = "OpenAI image response has no image data"
            raise ValueError(msg)
        if not isinstance(data_entries[0], dict):
            msg = "OpenAI image response has no image data"
            raise ValueError(msg)
        image = data_entries[0].get("b64_json")
        if not isinstance(image, str):
            msg = "OpenAI image response has no image data"
            raise ValueError(msg)
        if len(image) > (_MAX_REFERENCE_IMAGE_BYTES + 2) // 3 * 4:
            msg = "OpenAI image response exceeds 32 MiB"
            raise ValueError(msg)
        try:
            data = base64.b64decode(image, validate=True)
        except binascii.Error as error:
            msg = "OpenAI image response is not base64"
            raise ValueError(msg) from error
        if len(data) > _MAX_REFERENCE_IMAGE_BYTES:
            msg = "OpenAI image response exceeds 32 MiB"
            raise ValueError(msg)
        return {
            "content": [
                {"type": "image", "mimeType": _image_mime(data), "data": image}
            ]
        }

    def _web(self, arguments):
        schema = _tool_definitions()[1]["inputSchema"]
        _validate_web(arguments, schema)
        # SearchInput is optional on the backend. A standalone MCP process has
        # no access to the model's conversation; never invent a history item.
        response = self._post(
            OPENAI_WEB_SEARCH_PATH,
            {
                "id": self._session_id,
                "model": self._model,
                "commands": arguments,
                "settings": {
                    "allowed_callers": ["direct"],
                    "external_web_access": True,
                },
            },
        )
        output = response.get("output")
        if not isinstance(output, str):
            msg = "OpenAI search response has no text output"
            raise ValueError(msg)
        return {"content": [{"type": "text", "text": output}]}


def _error_result(message):
    return {"isError": True, "content": [{"type": "text", "text": message}]}


def _validate_web(arguments, schema):
    properties = schema["properties"]
    for name, value in arguments.items():
        if name not in properties:
            msg = f"unknown web command {name}"
            raise ValueError(msg)
        field = properties[name]
        if name == "response_length":
            if value not in field["enum"]:
                msg = "invalid web response_length"
                raise ValueError(msg)
            continue
        if not isinstance(value, list):
            msg = f"{name} must be an array"
            raise ValueError(msg)
        if len(value) > field.get("maxItems", len(value)):
            msg = f"{name} exceeds its query limit"
            raise ValueError(msg)
        for item in value:
            if not isinstance(item, dict):
                msg = f"{name} entries must be objects"
                raise ValueError(msg)
            spec = field["items"]
            if (
                set(item) - spec["properties"].keys()
                or set(spec["required"]) - item.keys()
            ):
                msg = f"{name} entry has missing or unknown fields"
                raise ValueError(msg)
            for key, item_value in item.items():
                expected = spec["properties"][key]
                kind = expected["type"]
                valid = (
                    (kind == "string" and isinstance(item_value, str))
                    or (
                        kind == "integer"
                        and type(item_value) is int
                        and item_value >= 0
                    )
                    or (
                        kind == "array"
                        and isinstance(item_value, list)
                        and all(isinstance(entry, str) for entry in item_value)
                    )
                )
                if not valid or (
                    "enum" in expected and item_value not in expected["enum"]
                ):
                    msg = f"{name}.{key} has an invalid value"
                    raise ValueError(msg)


def serve(server, source, destination, *, protocol_version):
    for raw in source:
        request_id = None
        try:
            request = json.loads(raw)
            if not isinstance(request, dict):
                continue
            request_id = request.get("id")
            if request_id is None:
                continue
            method = request.get("method")
            if method == "initialize":
                result = {
                    "protocolVersion": protocol_version,
                    "capabilities": {"tools": {}},
                    "serverInfo": {
                        "name": "openai-subscription-tools",
                        "version": "1",
                    },
                }
            elif method == "tools/list":
                result = {"tools": server.tools()}
            elif method == "tools/call":
                params = request.get("params") or {}
                result = server.call(
                    params["name"], params.get("arguments", {})
                )
            else:
                destination.write(
                    json.dumps({
                        "jsonrpc": "2.0",
                        "id": request_id,
                        "error": {
                            "code": -32601,
                            "message": "method not found",
                        },
                    })
                    + "\n"
                )
                destination.flush()
                continue
            reply = {"jsonrpc": "2.0", "id": request_id, "result": result}
        except Exception as error:
            if request_id is None:
                continue
            reply = {
                "jsonrpc": "2.0",
                "id": request_id,
                "error": {"code": -32603, "message": str(error)},
            }
        destination.write(json.dumps(reply) + "\n")
        destination.flush()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--protocol-version", required=True)
    parser.add_argument("--endpoint", required=True)
    parser.add_argument("--model", required=True)
    parser.add_argument("--originator", required=True)
    parser.add_argument("--timeout-seconds", required=True, type=float)
    parser.add_argument("--issuer", required=True)
    parser.add_argument("--client-id", required=True)
    parser.add_argument("--refresh-margin-seconds", required=True, type=float)
    parser.add_argument("--lock-poll-seconds", required=True, type=float)
    parser.add_argument("--account-id", required=True)
    args = parser.parse_args()
    auth = CodexAuth(
        CredentialStore.default(),
        {
            "issuer": args.issuer,
            "client_id": args.client_id,
            "refresh_margin_seconds": args.refresh_margin_seconds,
        },
        lock_poll_seconds=args.lock_poll_seconds,
    )
    server = OpenAISubscriptionServer(
        auth,
        endpoint=args.endpoint,
        model=args.model,
        originator=args.originator,
        timeout_seconds=args.timeout_seconds,
        account_id=args.account_id,
    )
    serve(server, sys.stdin, sys.stdout, protocol_version=args.protocol_version)


if __name__ == "__main__":
    main()
