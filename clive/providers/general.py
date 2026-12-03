import hashlib
import json
import os
from importlib.metadata import version
from pathlib import Path
from urllib.parse import urlsplit

from clive.auth import AuthenticationUnavailable
from clive.auth import NotAuthenticated
from clive.constants import CHAT_MAX_TOKENS_DOMAINS
from clive.constants import CHAT_MAX_TOKENS_PROVIDERS
from clive.constants import CODEX_SESSION_HEADER
from clive.constants import META_PROVIDER
from clive.constants import METERED_BILLING
from clive.constants import OPENAI_API_HOST
from clive.constants import RESPONSES_WEBSOCKET_HOSTS
from clive.constants import XAI_API_HOST
from clive.constants import XAI_PROVIDER
from clive.constants import XAI_REASONING_DISABLED_MODELS
from clive.constants import XAI_REASONING_EFFORTS
from clive.providers.client import SwitchableProvider
from clive.providers.content import image_data_url
from clive.providers.events import ContentEvents
from clive.providers.http import iter_server_sent_events
from clive.providers.http import StreamingClient
from clive.providers.openai import ResponsesClient


class ApiKeyAuth:
    billing_mode = METERED_BILLING

    def __init__(
        self,
        provider,
        environment,
        key_file,
        headers=None,
        json_path=(),
        *,
        api_key="",
    ):
        self._provider = provider
        self._environment = tuple(environment)
        self._key_file = key_file
        self._headers = dict(headers or {})
        self._json_path = tuple(json_path)
        self._api_key = api_key

    @property
    def is_authenticated(self):
        return self._read_key() is not None

    def valid_api_key(self):
        key = self._read_key()
        if key is not None:
            return key
        names = ", ".join(self._environment)
        message = f"Set one of {names} to use the {self._provider} provider."
        raise NotAuthenticated(message)

    def request_headers(self):
        return {**self._headers, "x-api-key": self.valid_api_key()}

    def login(self, visit, read_line=None):
        del visit, read_line
        message = (
            f"{self._provider} uses an API key; browser login is unavailable."
        )
        raise AuthenticationUnavailable(message)

    def logout(self):
        message = f"{self._provider} uses an API key; Clive cannot remove it."
        raise AuthenticationUnavailable(message)

    def _read_key(self):
        for name in self._environment:
            value = os.environ.get(name)
            if value:
                return value
        if self._api_key:
            return self._api_key
        if self._key_file:
            try:
                text = Path(self._key_file).expanduser().read_text()
                value = (
                    self._json_key(text) if self._json_path else text.strip()
                )
            except OSError, TypeError, ValueError:
                return None
            return value or None
        return None

    def _json_key(self, text):
        value = json.loads(text)
        for name in self._json_path:
            value = value[name]
        return value if isinstance(value, str) else None


class GeneralProvider(SwitchableProvider):
    def __init__(
        self,
        auth,
        config,
        system_prompt,
        prompt_cache_key=None,
        *,
        provider,
        retry_delays_seconds,
        timeout_seconds,
        recorder=None,
        transport_options,
    ):
        # Meta documents prompt_cache_key for cache routing, not the
        # Codex-specific session-id header.
        if prompt_cache_key and provider != META_PROVIDER:
            affinity_headers = {CODEX_SESSION_HEADER: prompt_cache_key}
        else:
            affinity_headers = {}
        uses_responses = config["protocol"] != "openai-chat"
        client_type = (
            ResponsesClient if uses_responses else ChatCompletionsClient
        )
        options = {}
        request_encoding = "identity"
        if uses_responses:
            try:
                declared_websocket = config["websocket"]
            except KeyError:
                declared_websocket = False
            hostname = urlsplit(config["endpoint"]).hostname
            options["websocket_supported"] = provider != META_PROVIDER and (
                hostname in RESPONSES_WEBSOCKET_HOSTS or declared_websocket
            )
            options["continuation_inherits_instructions"] = (
                hostname == XAI_API_HOST
            )
            if hostname == OPENAI_API_HOST:
                request_encoding = "zstd"
        client = client_type(
            config["endpoint"],
            affinity_headers,
            request_encoding=request_encoding,
            retry_delays_seconds=retry_delays_seconds,
            timeout_seconds=timeout_seconds,
            recorder=recorder,
            transport_options=transport_options,
            **options,
        )
        super().__init__(auth, provider, config, client)
        self._system_prompt = system_prompt
        self._prompt_cache_key = prompt_cache_key
        self._prompt_cache_retention = _prompt_cache_retention(config)
        self._uses_responses = uses_responses

    def stream_response(
        self,
        input_items,
        tools=None,
        *,
        cancel,
        instructions=None,
        response_format=None,
        max_tokens=None,
    ):
        self.validate_response_format(response_format)
        with self._settings_lock:
            model = self._model
            reasoning_effort = self._reasoning_effort
        reasoning_effort = _request_reasoning_effort(
            self.provider, model, reasoning_effort
        )
        system = "\n\n".join(filter(None, (self._system_prompt, instructions)))
        prompt_cache_key = None
        prompt_cache_retention = None
        if self.provider == META_PROVIDER:
            # Runtime snapshots contain unique baseline identifiers. Exclude
            # them from routing so sessions can share the common prefix;
            # Meta still checks the actual prompt for exact cache matches.
            prompt_cache_key = _prefix_cache_key(
                model, self._system_prompt, tools
            )
            if self._uses_responses:
                prompt_cache_retention = self._prompt_cache_retention
        elif self._uses_responses:
            prompt_cache_key = self._prompt_cache_key
        options = {}
        if prompt_cache_retention:
            options["prompt_cache_retention"] = prompt_cache_retention
        if not self._uses_responses:
            options["max_tokens_field"] = _chat_max_tokens_field(
                self.provider, self._config["endpoint"]
            )
        return self._client.stream_text(
            model=model,
            input_items=input_items,
            instructions=system,
            reasoning_effort=reasoning_effort,
            prompt_cache_key=prompt_cache_key,
            tools=tools,
            cancel=cancel,
            response_format=response_format,
            max_tokens=max_tokens,
            headers=self._headers(),
            **options,
        )

    def _headers(self):
        headers = self._config["headers"].as_dict()
        headers["Authorization"] = f"Bearer {self.auth.valid_api_key()}"
        headers["User-Agent"] = f"clive/{version('clive')}"
        return headers


class ChatCompletionsClient(StreamingClient):
    def stream_text(
        self,
        *,
        model,
        input_items,
        instructions,
        reasoning_effort,
        prompt_cache_key=None,
        tools=None,
        cancel,
        headers=None,
        response_format=None,
        max_tokens=None,
        max_tokens_field="max_completion_tokens",
    ):
        payload = {
            "model": model,
            "messages": _chat_messages(input_items, instructions),
            "stream": True,
            "stream_options": {"include_usage": True},
        }
        if prompt_cache_key:
            payload["prompt_cache_key"] = prompt_cache_key
        if reasoning_effort is not None:
            payload["reasoning_effort"] = reasoning_effort
        if max_tokens is not None:
            if max_tokens_field not in {"max_completion_tokens", "max_tokens"}:
                message = f"unsupported token limit field: {max_tokens_field!r}"
                raise ValueError(message)
            payload[max_tokens_field] = max_tokens
        if tools:
            payload["tools"] = [_chat_tool(tool) for tool in tools]
        if response_format is not None:
            if response_format["type"] == "json_schema":
                payload["response_format"] = {
                    "type": "json_schema",
                    "json_schema": {
                        key: value
                        for key, value in response_format.items()
                        if key != "type"
                    },
                }
            else:
                payload["response_format"] = dict(response_format)
        request_headers = {**self._headers, **(headers or {})}
        content = ContentEvents()
        return (
            yield from content.enclose(
                self._stream_events(payload, request_headers, cancel, content)
            )
        )

    def _stream_events(self, payload, request_headers, cancel, content):
        structured = "response_format" in payload
        with self._http.open(
            payload=payload,
            headers=request_headers,
            timeout=self._timeout_seconds,
            cancel=cancel,
        ) as response:
            text = []
            calls = {}
            usage = None
            finish_reason = None
            refusals = []
            for event in iter_server_sent_events(response, include_done=True):
                if event is None:
                    if structured:
                        valid_finishes = (
                            {"tool_calls", "stop"} if calls else {"stop"}
                        )
                        if finish_reason not in valid_finishes:
                            message = (
                                "structured response did not complete: "
                                f"finish_reason={finish_reason!r}"
                            )
                            raise RuntimeError(message)
                    return _chat_completed(
                        text, calls, usage, finish_reason, refusals
                    )
                if event.get("usage") is not None:
                    usage = event["usage"]
                choices = event.get("choices", ())
                if not choices:
                    continue
                delta = choices[0].get("delta", {})
                if choices[0].get("finish_reason") is not None:
                    finish_reason = choices[0]["finish_reason"]
                if structured and delta.get("refusal"):
                    message = "structured response was refused"
                    raise RuntimeError(message)
                if isinstance(delta.get("refusal"), str):
                    refusals.append(delta["refusal"])
                thought = delta.get("reasoning_content")
                if isinstance(thought, str) and (
                    chunk := content.reasoning(thought)
                ):
                    yield chunk
                delta_text = delta.get("content")
                if isinstance(delta_text, str):
                    text.append(delta_text)
                    if chunk := content.text(delta_text):
                        yield chunk
                tool_calls = delta.get("tool_calls", ())
                if tool_calls and (closing := content.close()):
                    yield closing
                _merge_tool_calls(calls, tool_calls)
        message = "Chat Completions stream ended before [DONE]"
        raise RuntimeError(message)


def _chat_max_tokens_field(provider, endpoint):
    # These compatible endpoints retain the older Chat token-limit field.
    # OpenCode's protocol compatibility mapping is the reference.
    if provider in CHAT_MAX_TOKENS_PROVIDERS:
        return "max_tokens"
    host = urlsplit(endpoint).hostname or ""
    if any(
        host == domain or host.endswith(f".{domain}")
        for domain in CHAT_MAX_TOKENS_DOMAINS
    ):
        return "max_tokens"
    return "max_completion_tokens"


def _request_reasoning_effort(provider, model, effort):
    if provider != XAI_PROVIDER:
        return effort
    if model in XAI_REASONING_DISABLED_MODELS:
        return None
    allowed = XAI_REASONING_EFFORTS.get(model)
    if allowed is not None and effort not in allowed:
        message = f"{model} does not support reasoning effort {effort!r}"
        raise ValueError(message)
    return effort


def _prompt_cache_retention(config):
    try:
        retention = config["prompt_cache_retention"]
    except KeyError:
        return None
    if retention is None:
        return None
    if retention not in ("in_memory", "24h"):
        message = f"unsupported prompt_cache_retention {retention!r}"
        raise ValueError(message)
    return retention


def _prefix_cache_key(model, instructions, tools):
    material = json.dumps(
        {"model": model, "instructions": instructions, "tools": tools},
        sort_keys=True,
        separators=(",", ":"),
    )
    digest = hashlib.sha256(material.encode("utf-8")).hexdigest()
    return f"clive-meta-{digest[:32]}"


def _chat_messages(items, system_prompt):
    messages: list[dict] = []
    pending_images = []
    if system_prompt:
        messages.append({"role": "system", "content": system_prompt})
    for item in items:
        kind = item.get("type")
        if kind != "function_call_output" and pending_images:
            messages.append(_chat_tool_images(pending_images))
            pending_images = []
        if kind == "message" or (kind is None and "role" in item):
            role = item["role"]
            if role == "developer":
                role = "user"
            messages.append({
                "role": role,
                "content": _chat_content(item["content"]),
            })
        elif kind == "function_call":
            # One assistant message must declare the complete call group
            # before the following tool-result messages answer it.
            if not messages or messages[-1]["role"] != "assistant":
                messages.append({"role": "assistant"})
            call = {
                "id": item["call_id"],
                "type": "function",
                "function": {
                    "name": item["name"],
                    "arguments": item["arguments"],
                },
            }
            if "extra_content" in item:
                call["extra_content"] = item["extra_content"]
            messages[-1].setdefault("tool_calls", []).append(call)
        elif kind == "function_call_output":
            output = item["output"]
            if isinstance(output, list):
                # Chat tool messages carry text. Send images after all outputs
                # in this call group so parallel tool replies stay contiguous.
                texts = []
                for part in output:
                    if part["type"] == "input_text":
                        texts.append(part["text"])
                    elif part["type"] == "input_image":
                        pending_images.append(_chat_image(part))
                    else:
                        message = "unsupported tool-result content"
                        raise ValueError(message)
                output = "\n".join(texts) or "Image returned by tool."
            messages.append({
                "role": "tool",
                "tool_call_id": item["call_id"],
                "content": output,
            })
    if pending_images:
        messages.append(_chat_tool_images(pending_images))
    return messages


def _chat_tool_images(images):
    return {
        "role": "user",
        "content": [
            {"type": "text", "text": "Images from tool results:"},
            *images,
        ],
    }


def _chat_image(part):
    return {"type": "image_url", "image_url": {"url": image_data_url(part)}}


def _chat_content(parts):
    if all(part["type"] in {"input_text", "output_text"} for part in parts):
        return "".join(part["text"] for part in parts)
    content = []
    for part in parts:
        if part["type"] in {"input_text", "output_text"}:
            content.append({"type": "text", "text": part["text"]})
        elif part["type"] == "input_image":
            content.append(_chat_image(part))
        else:
            message = f"unsupported conversation content {part['type']!r}"
            raise ValueError(message)
    return content


def _chat_tool(tool):
    function = {
        "name": tool["name"],
        "description": tool.get("description", ""),
        "parameters": tool["parameters"],
    }
    if "strict" in tool:
        function["strict"] = tool["strict"]
    return {"type": "function", "function": function}


def _merge_tool_calls(calls, deltas):
    for delta in deltas:
        index = delta.get("index")
        if index is None:
            # Google's compatible endpoint emits complete calls without an
            # index. Require complete identity and arguments; never guess a
            # fragment's destination from its position in a chunk.
            function = delta.get("function", {})
            call_id = delta.get("id")
            if not (
                isinstance(call_id, str)
                and call_id
                and isinstance(function.get("name"), str)
                and function["name"]
                and isinstance(function.get("arguments"), str)
            ):
                message = "indexless tool call requires id, name and arguments"
                raise ValueError(message)
            arguments = json.loads(function["arguments"])
            if not isinstance(arguments, dict):
                message = "indexless tool call arguments must be a JSON object"
                raise ValueError(message)
            index = (1, call_id)
            if index in calls:
                message = f"duplicate indexless tool call ID: {call_id}"
                raise ValueError(message)
        else:
            if type(index) is not int or index < 0:
                message = "tool call index must be a nonnegative integer"
                raise ValueError(message)
            index = (0, index)
        call = calls.setdefault(
            index,
            {
                "type": "function_call",
                "call_id": "",
                "name": "",
                "arguments": "",
            },
        )
        call["call_id"] += delta.get("id", "")
        function = delta.get("function", {})
        call["name"] += function.get("name", "")
        call["arguments"] += function.get("arguments", "")
        if "extra_content" in delta:
            call["extra_content"] = delta["extra_content"]


def _chat_completed(text, calls, usage, finish_reason, refusals):
    output = []
    if text:
        output.append({
            "type": "message",
            "role": "assistant",
            "phase": "final",
            "content": [{"type": "output_text", "text": "".join(text)}],
        })
    ordered_calls = sorted(
        calls.items(), key=lambda item: item[0] if item[0][0] == 0 else (1, 0)
    )
    output.extend(call for _, call in ordered_calls)
    return {
        "output": output,
        "outcome": _chat_outcome(calls, finish_reason, refusals),
        "refusal": "".join(refusals) if refusals else None,
        "usage": _normalize_chat_usage(usage),
    }


def _chat_outcome(calls, finish_reason, refusals):
    if calls or finish_reason in {"tool_calls", "function_call"}:
        return "tool_calls"
    if refusals or finish_reason == "content_filter":
        return "refused"
    if finish_reason == "stop":
        return "completed"
    return "incomplete"


def _normalize_chat_usage(usage):
    if not isinstance(usage, dict) or not all(
        type(usage.get(field)) is int
        for field in ("prompt_tokens", "completion_tokens")
    ):
        return None
    details = usage.get("prompt_tokens_details")
    cached_tokens = 0
    if isinstance(details, dict):
        cached_tokens = details.get("cached_tokens", 0)
    return {
        "input_tokens": usage["prompt_tokens"],
        "output_tokens": usage["completion_tokens"],
        "input_tokens_details": {"cached_tokens": cached_tokens},
    }
