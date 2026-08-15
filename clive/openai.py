from clive.http import iter_server_sent_events
from clive.http import open_json_stream


class ResponsesClient:
    def __init__(self, endpoint, headers):
        self._endpoint = endpoint
        self._headers = dict(headers)

    def stream_text(
        self, *, model, instructions, prompt, prompt_cache_key, reasoning_effort
    ):
        payload = {
            "model": model,
            "instructions": instructions,
            "prompt_cache_key": prompt_cache_key,
            "reasoning": {"effort": reasoning_effort},
            "input": [
                {
                    "role": "user",
                    "content": [{"type": "input_text", "text": prompt}],
                }
            ],
            "store": False,
            "stream": True,
        }
        with open_json_stream(
            self._endpoint, payload=payload, headers=self._headers
        ) as response:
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
                elif event_type == "response.completed":
                    return event["response"]["usage"]
        message = "response stream ended before completion"
        raise RuntimeError(message)
