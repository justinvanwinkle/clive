import hashlib
import json
import logging
import math
import threading
import time
from copy import deepcopy
from pathlib import Path

from clive.constants import MCP_BRIEF_MAX_CHARS
from clive.constants import MCP_CATALOG_SUMMARY_FORMAT
from clive.constants import MCP_CATALOG_SUMMARY_PROMPT
from clive.providers.private_file import write_private_json
from clive.providers.stream import consume_stream
from clive.providers.stream import response_text_parts

log = logging.getLogger(__name__)


class McpCatalogCache:
    """Own one server's last complete catalog and a single refresh flight."""

    def __init__(
        self,
        path,
        identity,
        summarizer,
        *,
        freshness_seconds,
        wait_poll_seconds,
        clock=time.time,
    ):
        _require_positive(freshness_seconds, "MCP cache freshness")
        _require_positive(wait_poll_seconds, "MCP cache wait poll")
        self._path = Path(path)
        self._identity = _digest(identity)
        self._summarizer = summarizer
        self._freshness = freshness_seconds
        self._wait_poll = wait_poll_seconds
        self._clock = clock
        self._condition = threading.Condition()
        self._flights = {}
        self._snapshot = self._read()

    def load(self):
        with self._condition:
            return deepcopy(self._snapshot)

    def is_fresh(self, snapshot):
        if snapshot is None:
            return False
        age = self._clock() - snapshot["fetched_at"]
        return 0 <= age < self._freshness

    def refresh(self, fetch, cancel, *, timeout_seconds, generation):
        _require_positive(timeout_seconds, "MCP refresh wait timeout")
        deadline = time.monotonic() + timeout_seconds
        with self._condition:
            _check_cancel(cancel)
            flight = self._flights.get(generation)
            if flight is not None:
                while not flight["done"]:
                    _check_cancel(cancel)
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        message = "waiting for MCP catalog refresh timed out"
                        raise TimeoutError(message)
                    self._condition.wait(min(remaining, self._wait_poll))
                _check_cancel(cancel)
                if flight["error"] is not None:
                    message = f"MCP catalog refresh failed: {flight['error']}"
                    raise RuntimeError(message) from flight["error"]
                return deepcopy(flight["snapshot"])
            saved = self._snapshot
            flight = {"done": False, "error": None, "snapshot": None}
            self._flights[generation] = flight
        try:
            tools, revision = catalog_revision(fetch(cancel))
            fetched_at = self._clock()
            _check_cancel(cancel)
            if saved is not None and saved["revision"] == revision:
                summaries = saved["summaries"]
            elif tools:
                summaries = self._summarizer.summarize(deepcopy(tools), cancel)
            else:
                summaries = {}
            _validate_summaries(tools, summaries)
            result = {
                "tools": tools,
                "summaries": deepcopy(summaries),
                "fetched_at": fetched_at,
                "revision": revision,
            }
            _check_cancel(cancel)
            with generation.publish(revision), self._condition:
                _check_cancel(cancel)
                write_private_json(
                    self._path, {"identity": self._identity, "catalog": result}
                )
                self._snapshot = result
                flight["snapshot"] = result
                generation.record_error(None)
            return deepcopy(result)
        except BaseException as error:
            if not cancel.is_cancelled:
                generation.record_error(str(error))
            with self._condition:
                flight["error"] = error
            raise
        finally:
            with self._condition:
                flight["done"] = True
                del self._flights[generation]
                self._condition.notify_all()

    def _read(self):
        try:
            document = json.loads(self._path.read_text(encoding="utf-8"))
            if document["identity"] != self._identity:
                return None
            saved = document["catalog"]
            tools = _canonical_tools(saved["tools"])
            _validate_summaries(tools, saved["summaries"])
            if saved["revision"] != _digest(tools):
                message = "MCP cache catalog revision does not match"
                raise ValueError(message)
            timestamp = saved["fetched_at"]
            if (
                isinstance(timestamp, bool)
                or not isinstance(timestamp, int | float)
                or not math.isfinite(timestamp)
            ):
                message = "MCP cache timestamp must be finite"
                raise ValueError(message)
            return {**saved, "tools": tools}
        except FileNotFoundError:
            return None
        except (OSError, ValueError, KeyError, TypeError) as error:
            log.warning(
                "Cannot load MCP catalog cache %s: %s", self._path, error
            )
            return None


class McpCatalogSummarizer:
    """Use an isolated, caller-configured utility client only on changes."""

    def __init__(self, client_factory):
        self._client_factory = client_factory

    def summarize(self, tools, cancel):
        schema = {
            "type": "object",
            "properties": {
                tool["name"]: {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": MCP_BRIEF_MAX_CHARS,
                }
                for tool in tools
            },
            "required": [tool["name"] for tool in tools],
            "additionalProperties": False,
        }
        with self._client_factory() as client:
            stream = client.stream_response(
                [
                    {
                        "role": "user",
                        "content": [
                            {"type": "input_text", "text": json.dumps(tools)}
                        ],
                    }
                ],
                tools=None,
                cancel=cancel,
                instructions=MCP_CATALOG_SUMMARY_PROMPT,
                response_format={
                    "type": "json_schema",
                    "name": MCP_CATALOG_SUMMARY_FORMAT,
                    "strict": True,
                    "schema": schema,
                },
            )
            response = consume_stream(
                stream, check=lambda: _check_cancel(cancel)
            )
        text = "".join(response_text_parts(response))
        summaries = json.loads(text)
        _validate_summaries(tools, summaries)
        return summaries


def _canonical_tools(tools):
    if not isinstance(tools, list):
        message = "MCP catalog must be an array"
        raise ValueError(message)
    seen = set()
    for tool in tools:
        if (
            not isinstance(tool, dict)
            or not isinstance(tool.get("name"), str)
            or not tool["name"]
            or not isinstance(tool.get("inputSchema"), dict)
        ):
            message = "MCP tool requires a name and inputSchema object"
            raise ValueError(message)
        if tool["name"] in seen:
            message = f"duplicate MCP tool {tool['name']!r}"
            raise ValueError(message)
        seen.add(tool["name"])
    return deepcopy(sorted(tools, key=lambda tool: tool["name"]))


def catalog_revision(tools):
    canonical = _canonical_tools(tools)
    return canonical, _digest(canonical)


def _validate_summaries(tools, summaries):
    if not isinstance(summaries, dict) or set(summaries) != {
        tool["name"] for tool in tools
    }:
        message = "MCP summaries must cover exactly the catalog tools"
        raise ValueError(message)
    for text in summaries.values():
        if (
            not isinstance(text, str)
            or not text.strip()
            or not text.isprintable()
            or len(text) > MCP_BRIEF_MAX_CHARS
        ):
            message = (
                "MCP summaries must be brief printable text of at most "
                f"{MCP_BRIEF_MAX_CHARS} characters"
            )
            raise ValueError(message)


def _digest(value):
    data = json.dumps(value, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


def _require_positive(value, name):
    if not math.isfinite(value) or value <= 0:
        message = f"{name} must be finite and positive"
        raise ValueError(message)


def _check_cancel(cancel):
    if cancel.is_cancelled:
        message = "MCP catalog operation interrupted"
        raise RuntimeError(message)
