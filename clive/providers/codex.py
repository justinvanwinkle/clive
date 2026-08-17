from importlib.metadata import version

from clive.constants import CODEX_PROVIDER
from clive.providers.openai import ResponsesClient


class Codex:
    supports_tools = True

    def __init__(self, auth, config, system_prompt, session_id):
        self.auth = auth
        self.provider = CODEX_PROVIDER
        self.model = config["model"]
        self._config = config
        self._system_prompt = system_prompt
        self._session_id = session_id

    def __enter__(self):
        return self

    def __exit__(self, error_type, error, traceback):
        pass

    def stream_response(self, input_items, tools=None, cancel=None):
        credentials = self.auth.valid_credentials()
        client = ResponsesClient(
            self._config["endpoint"],
            {
                "Authorization": f"Bearer {credentials.access_token}",
                "ChatGPT-Account-ID": credentials.account_id,
                "OpenAI-Beta": "responses=v1",
                "originator": self._config["originator"],
                "session_id": self._session_id,
                "User-Agent": f"clive/{version('clive')}",
            },
        )
        return client.stream_text(
            model=self._config["model"],
            input_items=input_items,
            instructions=self._system_prompt,
            prompt_cache_key=self._session_id,
            reasoning_effort=self._config["reasoning_effort"],
            tools=tools,
            cancel=cancel,
        )
