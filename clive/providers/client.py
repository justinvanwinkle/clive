import threading

from clive.worker_thread import shutdown_step


class CompactionClient:
    """Lazily fork an independent client so compaction cannot block turns."""

    def __init__(self, parent):
        self._parent = parent
        self._lock = threading.Lock()
        self._client = None
        self._closed = False

    @property
    def context_window(self):
        return self._parent.context_window

    @property
    def output_token_limit(self):
        return self._parent.output_token_limit

    def stream_response(self, input_items, *, cancel):
        client = self._acquire()
        return client.stream_response(input_items, cancel=cancel)

    def close(self):
        with self._lock:
            self._closed = True
            client = self._client
            self._client = None
        if client is not None:
            client.close()

    def _acquire(self):
        with self._lock:
            if self._closed:
                message = "compaction client is closed"
                raise RuntimeError(message)
            client = self._client
            if client is None:
                key = self._parent.prompt_cache_key
                compaction_key = None if key is None else f"{key}-compaction"
                client = self._parent.fork(
                    model=self._parent.model,
                    reasoning_effort=self._parent.reasoning_effort,
                    prompt_cache_key=compaction_key,
                )
                self._client = client
            else:
                client.set_model(self._parent.model)
                client.set_reasoning_effort(self._parent.reasoning_effort)
            return client


class LLMClient:
    """A transport-owning client for self-contained LLM requests."""

    def __init__(
        self,
        implementation,
        model_names,
        fork,
        context_window,
        effort_options,
        *,
        prompt_cache_key=None,
        owner=None,
    ):
        self._implementation = implementation
        self._fork = fork
        self._model_names = model_names
        self._context_window = context_window
        self._effort_options = effort_options
        self.prompt_cache_key = prompt_cache_key
        self._compaction_lock = threading.Lock()
        self._compaction_clients = []
        self._closed = False
        self.provider = implementation.provider
        self.supports_tools = implementation.supports_tools
        self.supports_ephemeral_tail = implementation.supports_ephemeral_tail
        self.supports_cache_upgrade = implementation.supports_cache_upgrade
        self.auth = implementation.auth
        if owner is not None:
            try:
                owner.add(self)
            except BaseException:
                self.close()
                raise

    @property
    def model(self):
        return self._implementation.model

    @property
    def reasoning_effort(self):
        return self._implementation.reasoning_effort

    @property
    def context_window(self):
        value = self._context_window(self.provider, self.model)
        if type(value) is int and value > 0:
            return value
        message = (
            f"context window for {self.provider}/{self.model} must be a "
            "positive integer"
        )
        raise ValueError(message)

    @property
    def output_token_limit(self):
        return self._implementation.output_token_limit

    @property
    def provider_limits(self):
        return self._implementation.provider_limits

    def set_model(self, model):
        self._implementation.set_model(model)

    def set_reasoning_effort(self, effort):
        self._implementation.set_reasoning_effort(effort)

    def supported_efforts(self):
        return self._effort_options(self.model)

    def model_names(self):
        return self._model_names()

    def fork(self, *, model, reasoning_effort, prompt_cache_key=None):
        child = self._fork(model, prompt_cache_key)
        if reasoning_effort is not None:
            child.set_reasoning_effort(reasoning_effort)
        return child

    def compaction_client(self):
        with self._compaction_lock:
            if self._closed:
                message = "LLM client is closed"
                raise RuntimeError(message)
            client = CompactionClient(self)
            self._compaction_clients.append(client)
        return client

    def close(self):
        with self._compaction_lock:
            if self._closed:
                return
            self._closed = True
            clients = tuple(self._compaction_clients)
            self._compaction_clients.clear()
        failures = []
        for client in (*clients, self._implementation):
            try:
                client.close()
            except BaseException as error:
                failures.append(error)
        if len(failures) == 1:
            raise failures[0]
        if failures:
            message = f"failed to close {self.provider} clients"
            raise BaseExceptionGroup(message, failures)

    def __enter__(self):
        return self

    def __exit__(self, _error_type, _error, _traceback):
        self.close()

    def validate_response_format(self, response_format):
        if response_format is None:
            return
        self._implementation.validate_response_format(response_format)

    def stream_response(
        self,
        input_items,
        tools=None,
        *,
        cancel,
        instructions=None,
        response_format=None,
        max_tokens=None,
        cache_ttl=None,
        ephemeral_tail=0,
    ):
        options = {}
        if instructions is not None:
            options["instructions"] = instructions
        if response_format is not None:
            options["response_format"] = response_format
        if max_tokens is not None:
            options["max_tokens"] = max_tokens
        if cache_ttl is not None:
            if not self.supports_cache_upgrade:
                message = f"{self.provider} does not support cache upgrades"
                raise ValueError(message)
            options["cache_ttl"] = cache_ttl
        if ephemeral_tail and self.supports_ephemeral_tail:
            options["ephemeral_tail"] = ephemeral_tail
        return self._implementation.stream_response(
            input_items, tools=tools, cancel=cancel, **options
        )


class Provider:
    """Build independent LLM clients from one provider configuration."""

    def __init__(
        self,
        build,
        list_models,
        *,
        prompt_cache_key=None,
        context_window,
        effort_options,
    ):
        self._build = build
        self._list_models = list_models
        self._prompt_cache_key = prompt_cache_key
        self._context_window = context_window
        self._effort_options = effort_options

    def client(
        self, *, model=None, system_prompt, prompt_cache_key=None, owner=None
    ):
        # Independent conversations need independent provider cache
        # identities. Clients sharing one key are routed to the same cache
        # slot, where each conversation's prefix displaces its siblings'.
        if prompt_cache_key is None:
            key = self._prompt_cache_key
        else:
            key = prompt_cache_key
        return LLMClient(
            self._build(model, system_prompt, key),
            self._list_models,
            lambda target, child_key: self.client(
                model=target,
                system_prompt=system_prompt,
                prompt_cache_key=child_key,
            ),
            self._context_window,
            self._effort_options,
            prompt_cache_key=key,
            owner=owner,
        )

    def model_names(self):
        return self._list_models()


class SwitchableProvider:
    """Model and reasoning settings that can change between requests."""

    supports_tools = True
    supports_ephemeral_tail = False
    supports_cache_upgrade = False

    def __init__(
        self, auth, provider, config, client, *, uses_config_effort=True
    ):
        self.auth = auth
        self.provider = provider
        self._settings_lock = threading.Lock()
        self._model = config["model"]
        self._reasoning_effort = (
            config["reasoning_effort"] if uses_config_effort else None
        )
        self._config = config
        self._client = client

    def __enter__(self):
        return self

    def __exit__(self, _error_type, _error, _traceback):
        self.close()

    def close(self):
        if self._client is not None:
            with shutdown_step(f"provider {self.provider}"):
                self._client.close()

    @property
    def provider_limits(self):
        if self._client is None:
            return {}
        return self._client.provider_limits

    @property
    def model(self):
        with self._settings_lock:
            return self._model

    @property
    def reasoning_effort(self):
        with self._settings_lock:
            return self._reasoning_effort

    @property
    def output_token_limit(self):
        return None

    def set_model(self, model):
        with self._settings_lock:
            self._model = model

    def set_reasoning_effort(self, effort):
        with self._settings_lock:
            self._reasoning_effort = effort

    def validate_response_format(self, response_format):
        validate_response_format(response_format)


def validate_response_format(response_format):
    """Validate Clive's wire-neutral format, not a provider's schema subset."""
    if response_format is None:
        return
    if not isinstance(response_format, dict):
        message = "response format must be an object"
        raise ValueError(message)
    kind = response_format.get("type")
    if kind == "json_object" and set(response_format) == {"type"}:
        return
    if (
        kind == "json_schema"
        and isinstance(response_format.get("schema"), dict)
        and isinstance(response_format.get("name"), str)
        and response_format["name"]
        and response_format.get("strict") is True
        and set(response_format) == {"type", "schema", "name", "strict"}
    ):
        return
    message = "response format needs json_object or a named strict JSON schema"
    raise ValueError(message)
