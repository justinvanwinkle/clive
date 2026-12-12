from importlib.metadata import version

from clive.constants import CODEX_PROVIDER
from clive.constants import CODEX_SESSION_HEADER
from clive.providers.client import SwitchableProvider
from clive.providers.codex_model import split_codex_model
from clive.providers.openai import ResponsesClient


class Codex(SwitchableProvider):
    def __init__(
        self,
        auth,
        config,
        system_prompt,
        prompt_cache_key,
        *,
        retry_delays_seconds,
        timeout_seconds,
        recorder=None,
        transport_options,
    ):
        affinity_headers = (
            {CODEX_SESSION_HEADER: prompt_cache_key} if prompt_cache_key else {}
        )
        client = ResponsesClient(
            config["endpoint"],
            {
                "OpenAI-Beta": config["responses_beta"],
                "originator": config["originator"],
                "User-Agent": f"clive/{version('clive')}",
                **affinity_headers,
            },
            retry_delays_seconds=retry_delays_seconds,
            timeout_seconds=timeout_seconds,
            recorder=recorder,
            transport_options=transport_options,
            websocket_supported=True,
        )
        super().__init__(auth, CODEX_PROVIDER, config, client)
        self._system_prompt = system_prompt
        self._prompt_cache_key = prompt_cache_key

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
        if max_tokens is not None:
            message = "Codex subscription adapter does not support max_tokens"
            raise ValueError(message)
        self.validate_response_format(response_format)
        credentials = self.auth.valid_credentials()
        with self._settings_lock:
            model = self._model
            reasoning_effort = self._reasoning_effort
        model, service_tier = split_codex_model(model)
        system = "\n\n".join(filter(None, (self._system_prompt, instructions)))
        return self._client.stream_text(
            model=model,
            service_tier=service_tier,
            input_items=input_items,
            instructions=system,
            reasoning_effort=reasoning_effort,
            prompt_cache_key=self._prompt_cache_key,
            tools=tools,
            cancel=cancel,
            response_format=response_format,
            headers={
                "Authorization": f"Bearer {credentials.access_token}",
                "ChatGPT-Account-ID": credentials.account_id,
            },
        )
