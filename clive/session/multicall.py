import json
import logging

from clive.constants import PARALLEL_TOOL_ALIAS
from clive.constants import PARALLEL_TOOL_NAME
from clive.constants import TOOL_RECIPIENT_PREFIX
from clive.ids import random_id
from clive.providers.content import replay_output_item
from clive.tools.arguments import decode_tool_arguments

log = logging.getLogger(__name__)


def parallel_definition():
    return {
        "type": "function",
        "name": PARALLEL_TOOL_NAME,
        "description": (
            "Submit independent tool calls together without a model round "
            "between them. Also accepts the alias multi_tool_use.parallel. "
            "Each entry becomes an ordinary call with its own call ID and "
            "result. Calls are dispatched in order; subagents and tools with "
            "background=true run concurrently, foreground tools run serially. "
            "Batch independent subagent launches here; subagents already run "
            "in the background and do not accept background=true. Use only "
            "offered tools and their normal parameters. Nested wrappers are "
            "flattened in order. Do not batch calls that depend on each "
            "other's results or effects. Set cwd on each child "
            "call that needs an override."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "cwd": {
                    "type": "string",
                    "minLength": 1,
                    "description": "Per-call working directory override.",
                },
                "tool_uses": {
                    "type": "array",
                    "minItems": 1,
                    "items": {
                        "type": "object",
                        "properties": {
                            "recipient_name": {
                                "type": "string",
                                "description": (
                                    "Offered tool name, optionally prefixed "
                                    "with functions., e.g. functions.subagent."
                                ),
                            },
                            "parameters": {"type": "object"},
                        },
                        "required": ["recipient_name", "parameters"],
                        "additionalProperties": False,
                    },
                },
            },
            "required": ["tool_uses"],
            "additionalProperties": False,
        },
        "strict": False,
    }


class PreparedOutput:
    def __init__(self, item, arguments=None, *, rejection=None, problem=None):
        self.item = item
        self.replay = replay_output_item(item)
        self.arguments = arguments
        self.rejection = rejection
        self.problem = problem

    @classmethod
    def from_provider(cls, item):
        if item.get("type") != "function_call":
            return cls(item)
        text = item.get("arguments") or ""
        try:
            return cls(item, decode_tool_arguments(text))
        except (ValueError, RecursionError) as error:
            rejection = (
                "arguments were not valid JSON and were discarded: "
                f"{error}. {len(text.encode())} bytes were dropped and the "
                "tool did not run. Send the call again with complete "
                "arguments, splitting the work into smaller calls if they "
                "were long."
            )
            result = cls(
                item, {}, rejection=rejection, problem=f"Invalid JSON: {error}"
            )
            result.replay["arguments"] = "{}"
            log.warning(
                "tool call arguments discarded name=%s: %s",
                item["name"],
                rejection,
            )
            return result


def expand_multicalls(items, tools, history):
    offered = {tool["name"] for tool in tools or ()}
    used_ids = {
        item["call_id"] for item in (*history, *items) if "call_id" in item
    }
    expanded = []
    originals = []
    for item in items:
        if item.get("type") != "function_call" or item.get("name") not in {
            PARALLEL_TOOL_NAME,
            PARALLEL_TOOL_ALIAS,
        }:
            expanded.append(PreparedOutput.from_provider(item))
            continue
        originals.append(item)
        arguments = None
        try:
            arguments = json.loads(item.get("arguments", ""))
            entries = _entries(arguments, offered)
        except (TypeError, ValueError, RecursionError) as error:
            # Keep one answerable, provider-safe call on rejection. The exact
            # original arguments remain in the audit transcript.
            safe_item = {**item, "name": PARALLEL_TOOL_NAME, "arguments": "{}"}
            parsed = isinstance(arguments, dict)
            expanded.append(
                PreparedOutput(
                    safe_item,
                    arguments if parsed else {},
                    rejection=str(error),
                    problem=None if parsed else str(error),
                )
            )
            continue
        for name, parameters in entries:
            call_id = random_id()
            while call_id in used_ids:
                call_id = random_id()
            used_ids.add(call_id)
            leaf = {
                "type": "function_call",
                "call_id": call_id,
                "name": name,
                "arguments": json.dumps(parameters),
            }
            expanded.append(PreparedOutput(leaf, parameters))
    return expanded, originals


def _entries(arguments, offered):
    if PARALLEL_TOOL_NAME not in offered:
        message = "multicall wrapper was not offered"
        raise ValueError(message)
    pending = list(reversed(_tool_uses(arguments)))
    validated = []
    while pending:
        entry = pending.pop()
        if not isinstance(entry, dict) or set(entry) != {
            "recipient_name",
            "parameters",
        }:
            message = "each tool use needs recipient_name and parameters"
            raise ValueError(message)
        name = entry["recipient_name"]
        if not isinstance(name, str):
            message = "recipient_name must be an offered tool name"
            raise ValueError(message)
        if name not in offered:
            name = name.removeprefix(TOOL_RECIPIENT_PREFIX)
        parameters = entry["parameters"]
        if not isinstance(parameters, dict):
            message = "tool parameters must be an object"
            raise ValueError(message)
        if name in {PARALLEL_TOOL_NAME, PARALLEL_TOOL_ALIAS}:
            pending.extend(reversed(_tool_uses(parameters)))
            continue
        if name not in offered:
            message = f"tool was not offered: {name}"
            raise ValueError(message)
        validated.append((name, parameters))
    return validated


def _tool_uses(arguments):
    if (
        not isinstance(arguments, dict)
        or "tool_uses" not in arguments
        or arguments.keys() - {"tool_uses", "cwd"}
    ):
        message = "multicall arguments require tool_uses and optional cwd"
        raise ValueError(message)
    if "cwd" in arguments and (
        not isinstance(arguments["cwd"], str) or not arguments["cwd"]
    ):
        message = "cwd must be a nonempty string"
        raise ValueError(message)
    entries = arguments["tool_uses"]
    if not isinstance(entries, list) or not entries:
        message = "tool_uses must be a nonempty array"
        raise ValueError(message)
    return entries
