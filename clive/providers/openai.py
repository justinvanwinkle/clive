from clive.providers.http import iter_server_sent_events
from clive.providers.http import open_json_stream

# Bounds a whole streamed answer, including a long reasoning pause
# before the first token.
STREAM_TIMEOUT_SECONDS = 300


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
            for event in iter_server_sent_events(response):
                event_type = event["type"]
                if event_type == "response.output_text.delta":
                    delta = event["delta"]
                    if not isinstance(delta, str):
                        message = "response delta must be text"
                        raise TypeError(message)
                    yield delta
                elif event_type == "response.failed":
                    message = f"response failed: {event['response']['error']}"
                    raise RuntimeError(message)
                elif event_type == "response.output_item.done":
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
                    return completed
        message = "response stream ended before completion"
        raise RuntimeError(message)
