import json
import logging
import subprocess
from importlib.metadata import version

from clive.auth import AuthenticationUnavailable
from clive.auth import NotAuthenticated
from clive.constants import ANTHROPIC_PROVIDER
from clive.providers.http import iter_server_sent_events
from clive.providers.http import open_json_stream

# Bounds a whole streamed answer, including a long reasoning pause
# before the first token.
STREAM_TIMEOUT_SECONDS = 300


class AnthropicAuth:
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

    def login(self, visit):
        message = (
            "Anthropic uses ANTHROPIC_API_KEY; browser login is unavailable."
        )
        raise AuthenticationUnavailable(message)

    def logout(self):
        message = "Anthropic uses ANTHROPIC_API_KEY; Clive cannot remove it."
        raise AuthenticationUnavailable(message)


class ClaudeSubscriptionAuth:
    def __init__(self, command):
        self._command = list(command)

    @property
    def is_authenticated(self):
        try:
            result = subprocess.run(
                [*self._command, "auth", "status"],
                check=True,
                capture_output=True,
                text=True,
            )
            status = json.loads(result.stdout)
        except FileNotFoundError, subprocess.CalledProcessError, ValueError:
            return False
        return isinstance(status, dict) and status.get("loggedIn") is True

    def request_headers(self):
        if not self.is_authenticated:
            message = "Not signed in. Run 'login'."
            raise NotAuthenticated(message)
        return {"x-api-key": "unused"}

    def login(self, visit):
        subprocess.run([*self._command, "auth", "login"], check=True)

    def logout(self):
        subprocess.run([*self._command, "auth", "logout"], check=True)


class Anthropic:
    supports_tools = False

    def __init__(
        self, auth, config, system_prompt, *, session_id=None, gateway=None
    ):
        self.auth = auth
        self.provider = ANTHROPIC_PROVIDER
        self.model = config["model"]
        self._config = config
        self._system_prompt = system_prompt
        self._session_id = session_id
        self._gateway = gateway

    def __enter__(self):
        return self

    def __exit__(self, error_type, error, traceback):
        if self._gateway is not None:
            self._gateway.close()

    def stream_response(self, input_items, tools=None, cancel=None):
        if tools:
            message = "the anthropic provider does not support tools"
            raise ValueError(message)
        endpoint = self._config["endpoint"]
        headers = self.auth.request_headers()
        if self._gateway is not None:
            endpoint = self._gateway.ensure()
            headers["x-session-affinity"] = self._session_id
        client = MessagesClient(
            endpoint,
            {
                **headers,
                "anthropic-version": "2023-06-01",
                "User-Agent": f"clive/{version('clive')}",
            },
        )
        return client.stream_text(
            model=self._config["model"],
            messages=_messages(input_items),
            system_prompt=self._system_prompt,
            max_tokens=self._config["max_tokens"],
            cancel=cancel,
        )


class MessagesClient:
    def __init__(self, endpoint, headers):
        self._endpoint = endpoint
        self._headers = dict(headers)

    def stream_text(
        self, *, model, messages, system_prompt, max_tokens, cancel=None
    ):
        logger = logging.getLogger(__name__)
        logger.info(
            "Anthropic response starting model=%s messages=%d",
            model,
            len(messages),
        )
        payload = {
            "model": model,
            "system": [
                {
                    "type": "text",
                    "text": system_prompt,
                    "cache_control": {"type": "ephemeral"},
                }
            ],
            "messages": messages,
            "max_tokens": max_tokens,
            "stream": True,
        }
        with open_json_stream(
            self._endpoint,
            payload=payload,
            headers=self._headers,
            request_encoding="identity",
            timeout=STREAM_TIMEOUT_SECONDS,
            cancel=cancel,
        ) as response:
            message_id = None
            text_parts = []
            usage = {}
            for event in iter_server_sent_events(response):
                event_type = event["type"]
                if event_type == "message_start":
                    message = event["message"]
                    message_id = message["id"]
                    usage.update(message["usage"])
                elif event_type == "content_block_start":
                    block = event["content_block"]
                    if block["type"] == "text" and block["text"]:
                        text = block["text"]
                        text_parts.append(text)
                        yield text
                elif event_type == "content_block_delta":
                    delta = event["delta"]
                    if delta["type"] == "text_delta":
                        text = delta["text"]
                        text_parts.append(text)
                        yield text
                elif event_type == "message_delta":
                    usage.update(event["usage"])
                elif event_type == "error":
                    logger.error("Anthropic response error event")
                    error = event["error"]
                    message = f"{error['type']}: {error['message']}"
                    raise RuntimeError(message)
                elif event_type == "message_stop":
                    if message_id is None:
                        message = (
                            "Anthropic stream stopped before message start"
                        )
                        raise RuntimeError(message)
                    completed = _completed_message(
                        message_id, "".join(text_parts), usage
                    )
                    logger.info(
                        "Anthropic response completed id=%s input_tokens=%d "
                        "output_tokens=%d",
                        message_id,
                        completed["usage"]["input_tokens"],
                        completed["usage"]["output_tokens"],
                    )
                    return completed
        message = "Anthropic stream ended before message stop"
        raise RuntimeError(message)


def _messages(input_items):
    messages = []
    for item in input_items:
        role = item["role"]
        if role not in {"assistant", "developer", "user"}:
            message = f"unsupported conversation role {role!r}"
            raise ValueError(message)
        anthropic_role = "assistant" if role == "assistant" else "user"
        content = []
        for part in item["content"]:
            if part["type"] not in {"input_text", "output_text"}:
                message = f"unsupported conversation content {part['type']!r}"
                raise ValueError(message)
            text = part["text"]
            if not isinstance(text, str):
                message = "conversation content must be text"
                raise TypeError(message)
            content.append({"type": "text", "text": text})
        messages.append({"role": anthropic_role, "content": content})
    return messages


def _completed_message(message_id, text, usage):
    non_cached_tokens = usage["input_tokens"]
    cached_tokens = usage.get("cache_read_input_tokens", 0)
    cache_write_tokens = usage.get("cache_creation_input_tokens", 0)
    return {
        "output": [
            {
                "id": message_id,
                "type": "message",
                "role": "assistant",
                "phase": "final",
                "content": [{"type": "output_text", "text": text}],
            }
        ],
        "usage": {
            "input_tokens": (
                non_cached_tokens + cached_tokens + cache_write_tokens
            ),
            "output_tokens": usage["output_tokens"],
            "input_tokens_details": {
                "cached_tokens": cached_tokens,
                "cache_write_tokens": cache_write_tokens,
            },
        },
    }
