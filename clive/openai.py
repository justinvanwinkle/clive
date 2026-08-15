from collections.abc import Iterator, Mapping

from .http import iter_server_sent_events, open_json_stream


class ResponsesClient:
    def __init__(self, endpoint: str, headers: Mapping[str, str]) -> None:
        self._endpoint = endpoint
        self._headers = dict(headers)

    def stream_text(self, *, model: str, prompt: str) -> Iterator[str]:
        payload = {
            "model": model,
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
            self._endpoint,
            payload=payload,
            headers=self._headers,
        ) as response:
            for event in iter_server_sent_events(response):
                event_type = event["type"]
                if event_type == "response.output_text.delta":
                    delta = event["delta"]
                    if not isinstance(delta, str):
                        raise ValueError("response text delta must be a string")
                    yield delta
                elif event_type == "response.failed":
                    raise RuntimeError(f"response failed: {event['response']['error']}")
