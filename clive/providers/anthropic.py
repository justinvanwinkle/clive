import json
import logging
import uuid
from importlib.metadata import version
from urllib.parse import urlsplit
from urllib.parse import urlunsplit

from clive.auth import AuthenticationUnavailable
from clive.auth import NotAuthenticated
from clive.constants import ANTHROPIC_BREAKPOINT_CAP
from clive.constants import ANTHROPIC_MIN_THINKING_TOKENS
from clive.constants import ANTHROPIC_PROVIDER
from clive.constants import CLAUDE_OAUTH_MESSAGES_QUERY
from clive.constants import METERED_BILLING
from clive.providers.client import SwitchableProvider
from clive.providers.client import validate_response_format
from clive.providers.content import encoded_image
from clive.providers.effort import anthropic_thinking_mode
from clive.providers.effort import resolve_effort
from clive.providers.events import ContentEvents
from clive.providers.http import iter_server_sent_events
from clive.providers.http import StreamingClient

log = logging.getLogger(__name__)


class AnthropicAuth:
    billing_mode = METERED_BILLING

    def __init__(self, api_key):
        self._api_key = api_key

    @property
    def is_authenticated(self):
        return bool(self._api_key)

    def valid_api_key(self):
        if self._api_key:
            return self._api_key
        message = "Set ANTHROPIC_API_KEY to use the Anthropic provider."
        raise NotAuthenticated(message)

    def request_headers(self):
        return {"x-api-key": self.valid_api_key()}

    def login(self, visit, read_line=None):
        del visit, read_line
        message = (
            "Anthropic uses ANTHROPIC_API_KEY; browser login is unavailable."
        )
        raise AuthenticationUnavailable(message)

    def logout(self):
        message = "Anthropic uses ANTHROPIC_API_KEY; Clive cannot remove it."
        raise AuthenticationUnavailable(message)


class Anthropic(SwitchableProvider):
    supports_ephemeral_tail = True
    supports_cache_upgrade = True

    def __init__(
        self,
        auth,
        config,
        system_prompt,
        *,
        retry_delays_seconds,
        timeout_seconds,
        provider=ANTHROPIC_PROVIDER,
        client=None,
        recorder=None,
        transport_options,
        thinking_budgets=None,
    ):
        super().__init__(
            auth, provider, config, client, uses_config_effort=False
        )
        self._thinking_budgets = thinking_budgets
        self._system_prompt = system_prompt
        self._retry_delays_seconds = retry_delays_seconds
        self._timeout_seconds = timeout_seconds
        self._recorder = recorder
        self._transport_options = transport_options

    @property
    def output_token_limit(self):
        return self._config["max_tokens"]

    def set_reasoning_effort(self, effort):
        with self._settings_lock:
            if effort is not None:
                if anthropic_thinking_mode(self._model) is None:
                    message = (
                        "reasoning effort is unavailable for Anthropic "
                        f"model {self._model!r}"
                    )
                    raise ValueError(message)
                effort = resolve_effort(
                    self.provider, self._model, effort, protocol="anthropic"
                )
            self._reasoning_effort = effort

    def validate_response_format(self, response_format):
        _validate_anthropic_format(response_format)

    def stream_response(
        self,
        input_items,
        tools=None,
        *,
        cancel,
        instructions=None,
        response_format=None,
        max_tokens=None,
        cache_ttl=None,
        ephemeral_tail=0,
    ):
        self.validate_response_format(response_format)
        with self._settings_lock:
            model = self._model
            effort = self._reasoning_effort
        headers = self.auth.request_headers()
        client = self._messages_client()
        system = "\n\n".join(filter(None, (self._system_prompt, instructions)))
        messages, cache_anchor = _messages(
            input_items, ephemeral_tail=ephemeral_tail
        )
        if max_tokens is None:
            max_tokens = self._config["max_tokens"]
        request = {
            "model": model,
            "messages": messages,
            "cache_anchor": cache_anchor,
            "system_prompt": system,
            "max_tokens": max_tokens,
            "tools": tools,
            "cancel": cancel,
            "headers": headers,
            "cache_ttl": cache_ttl,
        }
        if response_format is not None:
            request["response_format"] = response_format
        if effort is not None:
            thinking, native_effort = _thinking_settings(
                model, effort, request["max_tokens"], self._thinking_budgets
            )
            request["thinking"] = thinking
            request["reasoning_effort"] = native_effort
        return client.stream_text(**request)

    def _messages_client(self):
        if self._client is None:
            self._client = MessagesClient(
                self._config["endpoint"],
                {
                    "anthropic-version": "2023-06-01",
                    "User-Agent": f"clive/{version('clive')}",
                },
                retry_delays_seconds=self._retry_delays_seconds,
                timeout_seconds=self._timeout_seconds,
                recorder=self._recorder,
                transport_options=self._transport_options,
            )
        return self._client


class MessagesClient(StreamingClient):
    def __init__(
        self,
        endpoint,
        headers,
        *,
        retry_delays_seconds,
        timeout_seconds,
        recorder=None,
        system_prefix_texts=None,
        transport_options,
    ):
        super().__init__(
            endpoint,
            headers,
            retry_delays_seconds=retry_delays_seconds,
            timeout_seconds=timeout_seconds,
            recorder=recorder,
            transport_options=transport_options,
        )
        # Returns identity blocks the endpoint expects ahead of the caller's
        # prompt, each as its own system block; None sends the prompt alone.
        self._system_prefix_texts = system_prefix_texts

    def stream_text(
        self,
        *,
        model,
        messages,
        system_prompt,
        max_tokens,
        tools=None,
        cancel,
        headers=None,
        response_format=None,
        cache_ttl=None,
        cache_anchor=None,
        thinking=None,
        reasoning_effort=None,
    ):
        log.info(
            "Anthropic response starting model=%s messages=%d",
            model,
            len(messages),
        )
        payload = {"model": model, "max_tokens": max_tokens, "stream": True}
        output_config = {}
        if thinking is not None:
            payload["thinking"] = thinking
        if reasoning_effort is not None:
            output_config["effort"] = reasoning_effort
        cache_marker = _cache_control(cache_ttl)
        # One breakpoint each for tools and system fits within the cap;
        # the messages receive whatever the cap leaves.
        breakpoints_used = 0
        if tools:
            tool_payload = [_tool(tool) for tool in tools]
            tool_payload[-1]["cache_control"] = cache_marker
            breakpoints_used += 1
            payload["tools"] = tool_payload
        system_texts = []
        if self._system_prefix_texts is not None:
            system_texts.extend(self._system_prefix_texts())
        if system_prompt:
            system_texts.append(system_prompt)
        if system_texts:
            system_blocks = [
                {"type": "text", "text": text} for text in system_texts
            ]
            system_blocks[-1]["cache_control"] = cache_marker
            breakpoints_used += 1
            payload["system"] = system_blocks
        payload["messages"] = _with_message_cache_control(
            messages,
            anchor=cache_anchor,
            available_breakpoints=ANTHROPIC_BREAKPOINT_CAP - breakpoints_used,
            cache_control=cache_marker,
        )
        if response_format is not None:
            output_config["format"] = {
                "type": "json_schema",
                "schema": response_format["schema"],
            }
        if output_config:
            payload["output_config"] = output_config
        request_headers = {**self._headers, **(headers or {})}
        transcript = ContentEvents()
        return (
            yield from transcript.enclose(
                self._stream_events(
                    payload,
                    request_headers,
                    cancel,
                    response_format,
                    transcript,
                )
            )
        )

    def _stream_events(
        self, payload, request_headers, cancel, response_format, transcript
    ):
        with self._http.open(
            payload=payload,
            headers=request_headers,
            timeout=self._timeout_seconds,
            cancel=cancel,
        ) as response:
            message_id = None
            blocks = {}
            usage = {}
            stop_reason = None
            for event in iter_server_sent_events(response):
                event_type = event["type"]
                if event_type == "message_start":
                    message = event["message"]
                    message_id = message["id"]
                    _update_usage(usage, message.get("usage"))
                elif event_type == "content_block_start":
                    index = event["index"]
                    block = event["content_block"]
                    if closing := transcript.close():
                        yield closing
                    kind = block["type"]
                    if kind in {
                        "text",
                        "tool_use",
                        "thinking",
                        "redacted_thinking",
                    }:
                        blocks[index] = dict(block)
                    if kind == "text":
                        if chunk := transcript.text(block["text"]):
                            yield chunk
                    elif kind == "thinking" and (
                        chunk := transcript.reasoning(block.get("thinking", ""))
                    ):
                        yield chunk
                elif event_type == "content_block_delta":
                    block = blocks.get(event["index"])
                    if block is None:
                        continue
                    delta = event["delta"]
                    kind = delta["type"]
                    if kind == "text_delta":
                        text = delta["text"]
                        block["text"] += text
                        if chunk := transcript.text(text):
                            yield chunk
                    elif kind == "input_json_delta":
                        block["arguments"] = (
                            block.get("arguments", "") + delta["partial_json"]
                        )
                    elif kind == "thinking_delta":
                        block["thinking"] += delta["thinking"]
                        if chunk := transcript.reasoning(delta["thinking"]):
                            yield chunk
                    elif kind == "signature_delta":
                        block["signature"] = (
                            block.get("signature", "") + delta["signature"]
                        )
                elif event_type == "content_block_stop":
                    if closing := transcript.close():
                        yield closing
                elif event_type == "message_delta":
                    _update_usage(usage, event.get("usage"))
                    if event.get("delta", {}).get("stop_reason") is not None:
                        stop_reason = event["delta"]["stop_reason"]
                elif event_type == "error":
                    log.error("Anthropic response error event")
                    error = event["error"]
                    message = f"{error['type']}: {error['message']}"
                    raise RuntimeError(message)
                elif event_type == "message_stop":
                    if response_format is not None:
                        has_tools = any(
                            block["type"] == "tool_use"
                            for block in blocks.values()
                        )
                        expected = "tool_use" if has_tools else "end_turn"
                        if stop_reason != expected:
                            message = (
                                "structured response did not complete: "
                                f"stop_reason={stop_reason!r}"
                            )
                            raise RuntimeError(message)
                    if message_id is None:
                        message = (
                            "Anthropic stream stopped before message start"
                        )
                        raise RuntimeError(message)
                    completed = _completed_message(
                        message_id,
                        [blocks[index] for index in sorted(blocks)],
                        usage,
                    )
                    completed["outcome"] = _message_outcome(stop_reason)
                    measured = completed["usage"]
                    if measured is None:
                        log.info(
                            "Anthropic response completed id=%s without usage",
                            message_id,
                        )
                    else:
                        log.info(
                            "Anthropic response completed id=%s "
                            "input_tokens=%d output_tokens=%d",
                            message_id,
                            measured["input_tokens"],
                            measured["output_tokens"],
                        )
                    return completed
        message = "Anthropic stream ended before message stop"
        raise RuntimeError(message)


def claude_subscription_client(
    endpoint,
    auth,
    *,
    retry_delays_seconds,
    timeout_seconds,
    recorder=None,
    transport_options,
):
    """Messages client for OAuth tokens issued to a Claude plan.

    The endpoint bills those tokens against the plan only when the request
    carries Claude Code's identity: the auth object supplies the headers per
    request and the leading system blocks, since both name the installed
    CLI version.
    """
    # Every header Claude Code 2.1.281 sends, as captured from the CLI.
    # Authorization and User-Agent come from the auth object per request.
    return MessagesClient(
        _oauth_endpoint(endpoint),
        {
            "anthropic-version": "2023-06-01",
            "Accept": "application/json",
            "Accept-Encoding": "zstd",
            "anthropic-beta": (
                "claude-code-20250219,oauth-2025-04-20,"
                "interleaved-thinking-2025-05-14,"
                "thinking-token-count-2026-05-13,"
                "context-management-2025-06-27,"
                "prompt-caching-scope-2026-01-05,effort-2025-11-24,"
                "dangerous-tool-use-2026-09-03,afk-mode-2026-01-31,"
                "extended-cache-ttl-2025-04-11"
            ),
            "anthropic-dangerous-direct-browser-access": "true",
            "x-app": "cli",
            "X-Claude-Code-Session-Id": str(uuid.uuid4()),
            "X-Stainless-Arch": "x64",
            "X-Stainless-Lang": "js",
            "X-Stainless-OS": "Linux",
            "X-Stainless-Package-Version": "0.112.1",
            "X-Stainless-Retry-Count": "0",
            "X-Stainless-Runtime": "node",
            "X-Stainless-Runtime-Version": "v26.3.0",
            "X-Stainless-Timeout": "600",
        },
        retry_delays_seconds=retry_delays_seconds,
        timeout_seconds=timeout_seconds,
        recorder=recorder,
        transport_options=transport_options,
        system_prefix_texts=auth.system_prefix_texts,
    )


def _oauth_endpoint(endpoint):
    parts = urlsplit(endpoint)
    if CLAUDE_OAUTH_MESSAGES_QUERY in parts.query.split("&"):
        return endpoint
    query = "&".join(filter(None, (parts.query, CLAUDE_OAUTH_MESSAGES_QUERY)))
    return urlunsplit(parts._replace(query=query))


def _message_outcome(stop_reason):
    if stop_reason == "tool_use":
        return "tool_calls"
    if stop_reason == "refusal":
        return "refused"
    if stop_reason in {"end_turn", "stop_sequence"}:
        return "completed"
    return "incomplete"


def _validate_anthropic_format(response_format):
    validate_response_format(response_format)
    if response_format is not None and response_format["type"] != "json_schema":
        message = "Anthropic structured output requires a JSON schema"
        raise ValueError(message)


def _thinking_settings(model, effort, max_tokens, budgets):
    mode = anthropic_thinking_mode(model)
    if mode is None:
        message = f"thinking protocol is unknown for Anthropic model {model!r}"
        raise ValueError(message)
    effort = resolve_effort("anthropic", model, effort)
    if effort == "none":
        if "sonnet-5-5" in model.lower().replace(".", "-"):
            # This model rejects disabled. Without tools, between_tools has
            # no thinking phase and low keeps its native effort valid.
            return {"type": "between_tools"}, "low"
        return {"type": "disabled"}, None
    if mode == "adaptive":
        return {"type": "adaptive"}, effort
    if budgets is None or effort not in budgets:
        message = f"thinking budget is not configured for effort {effort!r}"
        raise ValueError(message)
    if max_tokens <= ANTHROPIC_MIN_THINKING_TOKENS:
        message = (
            "Anthropic thinking requires max_tokens of at least "
            f"{ANTHROPIC_MIN_THINKING_TOKENS + 1}"
        )
        raise ValueError(message)
    budget = min(budgets[effort], max_tokens - 1)
    if budget < ANTHROPIC_MIN_THINKING_TOKENS:
        message = (
            "Anthropic thinking budget must be at least "
            f"{ANTHROPIC_MIN_THINKING_TOKENS}"
        )
        raise ValueError(message)
    return {"type": "enabled", "budget_tokens": budget}, None


def _messages(input_items, *, ephemeral_tail=0):
    # A cache breakpoint is only reusable when the next request resends the
    # block it marks. Trailing reminder items are rebuilt every turn, so the
    # anchor records where the persistent prefix ends before they convert.
    input_items = list(input_items)
    stable_through = len(input_items) - max(0, ephemeral_tail)
    messages = []
    anchor_block = None
    for index, item in enumerate(input_items):
        if index == stable_through:
            # Remembered by identity: a later tool result can be inserted
            # ahead of this block within the same user message.
            anchor_block = _last_block(messages)
        kind = item.get("type", "message")
        if kind == "message":
            role = item["role"]
            if role not in {"assistant", "developer", "user"}:
                message = f"unsupported conversation role {role!r}"
                raise ValueError(message)
            anthropic_role = "assistant" if role == "assistant" else "user"
            content = [_message_block(part) for part in item["content"]]
            _append_message(messages, anthropic_role, content)
        elif kind == "reasoning" and "anthropic_content" in item:
            _append_message(messages, "assistant", item["anthropic_content"])
        elif kind == "function_call":
            block = {
                "type": "tool_use",
                "id": item["call_id"],
                "name": item["name"],
                "input": _tool_input(item["arguments"]),
            }
            _append_message(messages, "assistant", [block])
        elif kind == "function_call_output":
            result = item["output"]
            if isinstance(result, list):
                content = [_tool_result_block(part) for part in result]
            else:
                content = result
            block = {
                "type": "tool_result",
                "tool_use_id": item["call_id"],
                "content": content,
            }
            _append_message(messages, "user", [block])
        else:
            message = f"unsupported conversation item {kind!r}"
            raise ValueError(message)
    if not 0 <= stable_through < len(input_items):
        return messages, _last_block_position(messages)
    return messages, _block_position(messages, anchor_block)


def _message_block(part):
    kind = part["type"]
    if kind == "input_image":
        mime, data = encoded_image(part)
        return {
            "type": "image",
            "source": {"type": "base64", "media_type": mime, "data": data},
        }
    if kind in {"input_text", "output_text"}:
        return {"type": "text", "text": part["text"]}
    message = f"unsupported conversation content {kind!r}"
    raise ValueError(message)


def _tool_result_block(part):
    if part["type"] not in {"input_text", "input_image"}:
        message = "unsupported tool-result content"
        raise ValueError(message)
    return _message_block(part)


def _last_block(messages):
    position = _last_block_position(messages)
    if position is not None:
        index, block = position
        return messages[index]["content"][block]
    return None


def _block_position(messages, block):
    if block is None:
        return None
    for index, message in enumerate(messages):
        for block_index, candidate in enumerate(message["content"]):
            if candidate is block:
                return (index, block_index)
    return None


def _last_block_position(messages):
    for index in range(len(messages) - 1, -1, -1):
        content = messages[index]["content"]
        if content:
            return (index, len(content) - 1)
    return None


def _append_message(messages, role, content):
    if not messages or messages[-1]["role"] != role:
        messages.append({"role": role, "content": list(content)})
        return
    existing = messages[-1]["content"]
    # Anthropic matches a tool_use only against tool_result blocks at the
    # front of the next user message; a text block ends that run. Runtime
    # reminders journaled between two results would otherwise orphan the
    # later result, so results join the leading run and text stays after.
    results = [block for block in content if block["type"] == "tool_result"]
    others = [block for block in content if block["type"] != "tool_result"]
    leading = 0
    while (
        leading < len(existing) and existing[leading]["type"] == "tool_result"
    ):
        leading += 1
    existing[leading:leading] = results
    existing.extend(others)


def _tool_input(arguments_text):
    # A truncated or otherwise malformed argument string still has to
    # replay. The tool client already answered the call with an error
    # result, so failing here would strand the conversation on a call the
    # model can never see or correct. Anthropic requires an object.
    try:
        value = json.loads(arguments_text)
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def _tool(tool):
    return {
        "name": tool["name"],
        "description": tool.get("description", ""),
        "input_schema": tool["parameters"],
    }


def _cache_control(ttl=None):
    if ttl:
        return {"type": "ephemeral", "ttl": ttl}
    return {"type": "ephemeral"}


def _with_marker(item, *, keep, cache_control):
    if "cache_control" not in item:
        return item
    if not keep:
        return {k: v for k, v in item.items() if k != "cache_control"}
    if cache_control == _cache_control():
        return item
    return {**item, "cache_control": cache_control}


def _normalize_cache_controls(messages, *, max_keep, cache_control):
    # Keeps the first max_keep existing breakpoints and drops the rest. A
    # non-default marker also replaces the kept ones so they share one TTL.
    kept = 0
    result = []
    for message in messages:
        message = _with_marker(
            message, keep=kept < max_keep, cache_control=cache_control
        )
        kept += "cache_control" in message
        blocks = []
        for block in message["content"]:
            block = _with_marker(
                block, keep=kept < max_keep, cache_control=cache_control
            )
            kept += "cache_control" in block
            blocks.append(block)
        result.append({**message, "content": blocks})
    return result, kept


def _with_message_cache_control(
    messages, *, anchor=None, available_breakpoints=1, cache_control=None
):
    if not messages:
        return messages
    if cache_control is None:
        cache_control = _cache_control()
    messages, existing = _normalize_cache_controls(
        messages, max_keep=available_breakpoints, cache_control=cache_control
    )
    if available_breakpoints <= existing:
        return messages
    if anchor is None:
        anchor = _last_block_position(messages)
    if anchor is None:
        return messages
    anchor_index, anchor_block = anchor

    for user_index in range(anchor_index, -1, -1):
        target = messages[user_index]
        if target["role"] == "user" and target["content"]:
            break
    else:
        return messages
    content = target["content"]
    block_index = (
        anchor_block if user_index == anchor_index else len(content) - 1
    )
    block = content[block_index]
    if "cache_control" in block:
        return messages
    content[block_index] = {**block, "cache_control": cache_control}
    return messages


def _update_usage(usage, reported):
    if isinstance(reported, dict):
        usage.update(reported)


def _normalize_usage(usage):
    if not all(
        type(usage.get(field)) is int
        for field in ("input_tokens", "output_tokens")
    ):
        return None
    cached_tokens = usage.get("cache_read_input_tokens", 0)
    cache_write_tokens = usage.get("cache_creation_input_tokens", 0)
    return {
        "input_tokens": (
            usage["input_tokens"] + cached_tokens + cache_write_tokens
        ),
        "output_tokens": usage["output_tokens"],
        "input_tokens_details": {
            "cached_tokens": cached_tokens,
            "cache_write_tokens": cache_write_tokens,
        },
    }


def _completed_message(message_id, blocks, usage):
    output = []
    for block in blocks:
        if block["type"] == "text":
            if block["text"]:
                if output:
                    block_id = f"{message_id}_{len(output)}"
                else:
                    block_id = message_id
                output.append({
                    "id": block_id,
                    "type": "message",
                    "role": "assistant",
                    "phase": "final",
                    "content": [{"type": "output_text", "text": block["text"]}],
                })
            continue
        if block["type"] in {"thinking", "redacted_thinking"}:
            if block["type"] == "thinking":
                summary = [{"type": "summary_text", "text": block["thinking"]}]
            else:
                summary = []
            output.append({
                "type": "reasoning",
                "summary": summary,
                "anthropic_content": [block],
            })
            continue
        if block["type"] != "tool_use":
            continue
        arguments = block.get("arguments")
        if not arguments:
            arguments = json.dumps(
                block.get("input", {}), separators=(",", ":")
            )
        output.append({
            "type": "function_call",
            "call_id": block["id"],
            "name": block["name"],
            "arguments": arguments,
        })
    return {"output": output, "usage": _normalize_usage(usage)}
