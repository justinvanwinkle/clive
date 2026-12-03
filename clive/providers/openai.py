import logging
import threading
from contextlib import contextmanager
from itertools import chain

from clive.constants import OPENAI_REASONING_DELTA_EVENTS
from clive.constants import OPENAI_REASONING_DONE_EVENTS
from clive.constants import OPENAI_RETRYABLE_ERROR_CODES
from clive.constants import OPENAI_RETRYABLE_ERROR_TYPES
from clive.constants import WEBSOCKET_RETRYABLE_CLOSE_CODES
from clive.providers.content import responses_input
from clive.providers.events import ContentEvents
from clive.providers.http import iter_server_sent_events
from clive.providers.http import RequestCancelled
from clive.providers.http import StreamingClient
from clive.providers.websocket import ProviderWebSocketError
from clive.providers.websocket import ResponsesWebSocketClient
from clive.providers.websocket import WebSocketUnavailable
from clive.providers.websocket_wire import ConnectionClosed

log = logging.getLogger(__name__)


class OpenAIResponseError(RuntimeError):
    def __init__(
        self, error, *, has_output_text, websocket=False, message=None
    ):
        super().__init__(
            f"response failed: {error}" if message is None else message
        )
        details = error if isinstance(error, dict) else {}
        self.code = details.get("code")
        self.error_type = details.get("type")
        self.has_output_text = has_output_text
        self.websocket = websocket

    @property
    def is_transient(self):
        return (
            self.code in OPENAI_RETRYABLE_ERROR_CODES
            or self.error_type in OPENAI_RETRYABLE_ERROR_TYPES
        )


# Reasoning summaries arrive under three names depending on the model,
# each framed by a part.added and a matching done event. Clive treats
# any of them as reasoning text.
class ResponsesClient(StreamingClient):
    def __init__(
        self,
        endpoint,
        headers,
        *,
        request_encoding="zstd",
        retry_delays_seconds,
        timeout_seconds,
        transport_options,
        websocket_supported=False,
        continuation_inherits_instructions=False,
        recorder=None,
    ):
        self._retry_delays_seconds = tuple(retry_delays_seconds)
        super().__init__(
            endpoint,
            headers,
            request_encoding=request_encoding,
            retry_delays_seconds=retry_delays_seconds,
            timeout_seconds=timeout_seconds,
            transport_options=transport_options,
            recorder=recorder,
        )
        self._transport_lock = threading.Lock()
        self._http_fallback = False
        self._transport_mode = transport_options["mode"]
        self._websocket = None
        if websocket_supported and self._transport_mode != "http":
            self._websocket = ResponsesWebSocketClient(
                endpoint,
                options=transport_options,
                recorder=recorder,
                continuation_inherits_instructions=(
                    continuation_inherits_instructions
                ),
            )

    def close(self):
        if self._websocket is not None:
            self._websocket.close()
        super().close()

    @property
    def provider_limits(self):
        limits = super().provider_limits
        if self._websocket is not None:
            limits.update(self._websocket.provider_limits)
        return limits

    @contextmanager
    def _events(self, payload, headers, cancel):
        with self._transport_lock:
            use_websocket = (
                self._websocket is not None and not self._http_fallback
            )
        if use_websocket and self._websocket is not None:
            with self._websocket.request(
                payload, headers, self._timeout_seconds, cancel
            ) as (stream, accept):
                try:
                    first = next(stream)
                except WebSocketUnavailable:
                    if self._transport_mode != "auto":
                        raise
                    with self._transport_lock:
                        self._http_fallback = True
                    log.warning(
                        "WebSocket upgrade unsupported; "
                        "using HTTP for this client"
                    )
                else:
                    yield chain((first,), stream), accept
                    return
        with self._http.open(
            payload=payload,
            headers=headers,
            timeout=self._timeout_seconds,
            cancel=cancel,
        ) as response:
            yield iter_server_sent_events(response), None

    def stream_text(
        self,
        *,
        model,
        input_items,
        instructions,
        reasoning_effort,
        prompt_cache_key=None,
        prompt_cache_retention=None,
        tools=None,
        cancel,
        headers=None,
        response_format=None,
        max_tokens=None,
        service_tier=None,
    ):
        log.info(
            "OpenAI response starting model=%s input_items=%d tools=%d",
            model,
            len(input_items),
            0 if tools is None else len(tools),
        )
        payload = {
            "model": model,
            "input": responses_input(input_items),
            "store": False,
            "stream": True,
            "include": ["reasoning.encrypted_content"],
        }
        if reasoning_effort is not None:
            payload["reasoning"] = {
                "effort": reasoning_effort,
                "summary": "auto",
            }
        if service_tier is not None:
            payload["service_tier"] = service_tier
        if max_tokens is not None:
            payload["max_output_tokens"] = max_tokens
        if instructions:
            payload["instructions"] = instructions
        if prompt_cache_key:
            payload["prompt_cache_key"] = prompt_cache_key
        if prompt_cache_retention:
            payload["prompt_cache_retention"] = prompt_cache_retention
        if tools:
            payload["tools"] = tools
            payload["parallel_tool_calls"] = True
        if response_format is not None:
            payload["text"] = {"format": dict(response_format)}
        request_headers = {**self._headers, **(headers or {})}
        retry_index = 0
        while True:
            content = ContentEvents()
            try:
                return (
                    yield from content.enclose(
                        self._stream_once(
                            payload, request_headers, cancel, content
                        )
                    )
                )
            except (ConnectionClosed, OpenAIResponseError) as error:
                if retry_index >= len(self._retry_delays_seconds):
                    raise
                if isinstance(error, ConnectionClosed):
                    if error.close_code not in WEBSOCKET_RETRYABLE_CLOSE_CODES:
                        raise
                    reason = error.close_code
                    discard_output = True
                else:
                    if not error.is_transient or error.has_output_text:
                        raise
                    reason = error.code or error.error_type
                    discard_output = False
                delay = self._retry_delays_seconds[retry_index]
                retry_index += 1
                log.warning(
                    "Provider response interrupted; retrying attempt=%d "
                    "delay_seconds=%s code=%s",
                    retry_index,
                    delay,
                    reason,
                )
                # Only this generation restarts. Its input already contains
                # completed tool results; unfinished output never executes.
                if discard_output:
                    yield {
                        "type": "notice",
                        "text": (
                            "Provider response interrupted. Discarding "
                            "unfinished response and reconnecting in "
                            f"{delay:g}s (retry {retry_index}/"
                            f"{len(self._retry_delays_seconds)})."
                        ),
                    }
                if cancel.wait(delay):
                    raise RequestCancelled from error

    def _stream_once(self, payload, request_headers, cancel, content):
        output_items = []
        has_output_text = False
        try:
            with self._events(payload, request_headers, cancel) as (
                events,
                accept,
            ):
                for event in events:
                    event_type = event["type"]
                    if "text" in payload and event_type in {
                        "response.refusal.delta",
                        "response.refusal.done",
                    }:
                        message = (
                            "structured response did not complete: "
                            f"{event_type}"
                        )
                        raise RuntimeError(message)
                    if event_type in OPENAI_REASONING_DELTA_EVENTS:
                        if chunk := content.reasoning(event["delta"]):
                            yield chunk
                    elif event_type in OPENAI_REASONING_DONE_EVENTS:
                        if closing := content.close():
                            yield closing
                    elif event_type == "response.output_text.delta":
                        delta = event["delta"]
                        has_output_text = True
                        if chunk := content.text(delta):
                            yield chunk
                    elif event_type in {"error", "response.failed"}:
                        failed_response = event.get("response", {})
                        if event_type == "error":
                            error = event.get("error", event)
                        else:
                            error = failed_response.get("error")
                        failure = OpenAIResponseError(
                            error,
                            has_output_text=has_output_text,
                            websocket=accept is not None,
                        )
                        log.error(
                            "OpenAI response failed code=%s response_id=%s",
                            failure.code,
                            failed_response.get("id"),
                        )
                        raise failure
                    elif event_type == "response.output_item.done":
                        if closing := content.close():
                            yield closing
                        output_items.append(event["item"])
                    elif event_type in {
                        "response.completed",
                        "response.incomplete",
                    }:
                        completed = _normalize_usage(event["response"])
                        completed_output = completed["output"]
                        # Truncation can leave output items without done events.
                        # Its terminal response owns that unfinished output.
                        if (
                            event_type == "response.completed"
                            and completed_output
                            and not _outputs_match(
                                output_items, completed_output
                            )
                        ):
                            message = (
                                "terminal response output does not match stream"
                            )
                            raise RuntimeError(message)
                        if output_items and event_type == "response.completed":
                            completed = {**completed, "output": output_items}
                        structured = "text" in payload
                        completed["outcome"] = _response_outcome(
                            completed, event_type, structured=structured
                        )
                        if structured:
                            _validate_structured_completion(completed)
                        if (
                            accept is not None
                            and event_type == "response.completed"
                            and completed["outcome"]
                            in {"completed", "tool_calls", "refused"}
                        ):
                            accept()
                        log.info(
                            "OpenAI response finished id=%s output_items=%d",
                            completed.get("id"),
                            len(completed["output"]),
                        )
                        return completed
        except ProviderWebSocketError as error:
            raise OpenAIResponseError(
                error.error,
                has_output_text=has_output_text,
                websocket=True,
                message=str(error),
            ) from error
        message = "response stream ended before completion"
        raise RuntimeError(message)


def _outputs_match(streamed, completed):
    def comparable(item):
        if item.get("type") != "reasoning":
            return item
        return {
            key: value
            for key, value in item.items()
            if key != "encrypted_content"
        }

    return [comparable(item) for item in streamed] == [
        comparable(item) for item in completed
    ]


def _response_outcome(response, event_type, *, structured):
    status = response.get("status")
    if response.get("error") or status in {"failed", "cancelled"}:
        return "failed"
    if response.get("refusal"):
        return "refused"
    for item in response["output"]:
        for part in item.get("content", ()):
            if part.get("type") == "refusal":
                return "refused"
    if event_type == "response.incomplete" or (
        status != "completed" and (status is not None or structured)
    ):
        return "incomplete"
    for item in response["output"]:
        if item.get("status") not in (None, "completed"):
            return "incomplete"
    if any(
        item.get("type", "").endswith("_call") for item in response["output"]
    ):
        return "tool_calls"
    return "completed"


def _validate_structured_completion(response):
    outcome = response["outcome"]
    if outcome == "refused":
        message = "structured response was refused"
        raise RuntimeError(message)
    if outcome not in {"completed", "tool_calls"}:
        message = f"structured response did not complete: outcome={outcome!r}"
        raise RuntimeError(message)


def _normalize_usage(response):
    usage = response.get("usage")
    if not isinstance(usage, dict) or not all(
        type(usage.get(field)) is int
        for field in ("input_tokens", "output_tokens")
    ):
        return {**response, "usage": None}
    details = usage.get("input_tokens_details")
    if not isinstance(details, dict):
        details = {}
    normalized_details = {
        **{
            key: value
            for key, value in details.items()
            if key != "cache_write_tokens"
        },
        "cached_tokens": details.get("cached_tokens", 0),
    }
    return {
        **response,
        "usage": {**usage, "input_tokens_details": normalized_details},
    }
