from importlib.metadata import version
from uuid import uuid4

from clive.openai import ResponsesClient


class Codex:
    def __init__(self, auth, config, system_prompt):
        self.auth = auth
        self._config = config
        self._system_prompt = system_prompt

    def stream_response(self, prompt):
        credentials = self.auth.valid_credentials()
        client = ResponsesClient(
            self._config["endpoint"],
            {
                "Authorization": f"Bearer {credentials.access_token}",
                "ChatGPT-Account-ID": credentials.account_id,
                "OpenAI-Beta": "responses=v1",
                "originator": self._config["originator"],
                "session_id": str(uuid4()),
                "User-Agent": f"clive/{version('clive')}",
            },
        )
        yield from client.stream_text(
            model=self._config["model"],
            instructions=self._system_prompt,
            prompt=prompt,
        )
