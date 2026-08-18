import logging
from xml.sax.saxutils import escape

from clive.providers.http import iter_server_sent_events
from clive.providers.http import open_json_stream

# Bounds a whole streamed answer, including a long reasoning pause
# before the first token.
STREAM_TIMEOUT_SECONDS = 300

# Reasoning summaries arrive under three names depending on the model,
# each framed by a part.added and a matching done event. Clive treats
# any of them as summary text for the same open element.
REASONING_DELTA_EVENTS = frozenset({
    "response.reasoning_summary_text.delta",
    "response.reasoning_summary.delta",
    "response.reasoning_text.delta",
})
REASONING_DONE_EVENTS = frozenset({
    "response.reasoning_summary_text.done",
    "response.reasoning_summary.done",
    "response.reasoning_text.done",
    "response.reasoning_summary_part.done",
})


class ResponsesClient:
    def __init__(self, endpoint, headers):
        self._endpoint = endpoint
        self._headers = dict(headers)

    def stream_text(
        self,
        *,
        model,
        input_items,
        instructions,
        prompt_cache_key,
        reasoning_effort,
        tools=None,
        cancel=None,
    ):
        logger = logging.getLogger(__name__)
        logger.info(
            "OpenAI response starting model=%s input_items=%d tools=%d",
            model,
            len(input_items),
            0 if tools is None else len(tools),
        )
        payload = {
            "model": model,
            "include": ["reasoning.encrypted_content"],
            "instructions": instructions,
            "prompt_cache_key": prompt_cache_key,
            "reasoning": {"effort": reasoning_effort, "summary": "auto"},
            "input": input_items,
            "store": False,
            "stream": True,
        }
        if tools:
            payload["tools"] = tools
        with open_json_stream(
            self._endpoint,
            payload=payload,
            headers=self._headers,
            timeout=STREAM_TIMEOUT_SECONDS,
            cancel=cancel,
        ) as response:
            output_items = []
            reasoning_open = False
            for event in iter_server_sent_events(response):
                event_type = event["type"]
                if event_type in REASONING_DELTA_EVENTS:
                    delta = event["delta"]
                    if not isinstance(delta, str):
                        message = "reasoning delta must be text"
                        raise TypeError(message)
                    if not reasoning_open:
                        reasoning_open = True
                        yield "<reasoning>"
                    yield escape(delta)
                elif event_type in REASONING_DONE_EVENTS:
                    if reasoning_open:
                        reasoning_open = False
                        yield "</reasoning>\n"
                elif event_type == "response.output_text.delta":
                    delta = event["delta"]
                    if not isinstance(delta, str):
                        message = "response delta must be text"
                        raise TypeError(message)
                    if reasoning_open:
                        reasoning_open = False
                        yield "</reasoning>\n"
                    yield delta
                elif event_type == "response.failed":
                    logger.error("OpenAI response failed")
                    message = f"response failed: {event['response']['error']}"
                    raise RuntimeError(message)
                elif event_type == "response.output_item.done":
                    if reasoning_open:
                        reasoning_open = False
                        yield "</reasoning>\n"
                    output_items.append(event["item"])
                elif event_type == "response.completed":
                    completed = event["response"]
                    completed_output = completed["output"]
                    if completed_output and output_items != completed_output:
                        message = (
                            "completed response output does not match stream"
                        )
                        raise RuntimeError(message)
                    if not completed_output:
                        completed = {**completed, "output": output_items}
                    logger.info(
                        "OpenAI response completed id=%s output_items=%d",
                        completed.get("id"),
                        len(completed["output"]),
                    )
                    return completed
        message = "response stream ended before completion"
        raise RuntimeError(message)
