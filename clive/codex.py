from collections.abc import Iterator
from importlib.metadata import version
from uuid import uuid4

from .codex_auth import CodexAuth
from .openai import ResponsesClient

CODEX_RESPONSES_ENDPOINT = "https://chatgpt.com/backend-api/codex/responses"
DEFAULT_MODEL = "gpt-5.4"


class Codex:
    def __init__(
        self,
        auth: CodexAuth,
        *,
        endpoint: str = CODEX_RESPONSES_ENDPOINT,
    ) -> None:
        self.auth = auth
        self._endpoint = endpoint

    def stream_response(self, prompt: str) -> Iterator[str]:
        credentials = self.auth.valid_credentials()
        client = ResponsesClient(
            self._endpoint,
            {
                "Authorization": f"Bearer {credentials.access_token}",
                "ChatGPT-Account-ID": credentials.account_id,
                "OpenAI-Beta": "responses=v1",
                "originator": "clive",
                "session_id": str(uuid4()),
                "User-Agent": f"clive/{version('clive')}",
            },
        )
        yield from client.stream_text(model=DEFAULT_MODEL, prompt=prompt)
