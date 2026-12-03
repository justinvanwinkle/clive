import threading

from clive.providers.http import Cancellation
from clive.providers.http import RequestCancelled


class UtilityClientFactory:
    """Share provider authentication while each request owns its transport."""

    def __init__(self, provider, *, model, reasoning_effort, timeout_seconds):
        self._provider = provider
        self._model = model
        self._effort = reasoning_effort
        self._timeout = timeout_seconds

    def __call__(self):
        client = self._provider.client(model=self._model, system_prompt="")
        client.set_reasoning_effort(self._effort)
        return UtilityClient(client, timeout_seconds=self._timeout)


class UtilityClient:
    """Bound a tool-free utility request, including streaming and retries."""

    def __init__(self, client, *, timeout_seconds):
        self._client = client
        self._timeout = timeout_seconds

    @property
    def provider(self):
        return self._client.provider

    @property
    def model(self):
        return self._client.model

    @property
    def reasoning_effort(self):
        return self._client.reasoning_effort

    def __enter__(self):
        self._client.__enter__()
        return self

    def __exit__(self, error_type, error, traceback):
        return self._client.__exit__(error_type, error, traceback)

    def stream_response(
        self,
        input_items,
        tools=None,
        *,
        cancel,
        instructions=None,
        response_format=None,
    ):
        if tools:
            message = "utility requests cannot execute tools"
            raise ValueError(message)
        request = UtilityRequest(self._timeout)
        with request, cancel.blocking_on(request):
            request.check()
            try:
                response = yield from self._client.stream_response(
                    input_items,
                    tools=None,
                    cancel=request,
                    instructions=instructions,
                    response_format=response_format,
                )
            except Exception:
                request.check()
                raise
            request.check()
            return response


class UtilityRequest(Cancellation):
    def __init__(self, timeout_seconds):
        super().__init__()
        self._timeout = timeout_seconds
        self._expired = threading.Event()
        self._timer = threading.Timer(timeout_seconds, self.expire)
        self._timer.daemon = True

    def __enter__(self):
        self._timer.start()
        return self

    def __exit__(self, _error_type, _error, _traceback):
        self._timer.cancel()
        self._timer.join(self._timeout)
        self.detach()
        return False

    def expire(self):
        self._expired.set()
        self.cancel()

    def check(self):
        if self._expired.is_set():
            message = "utility model request timed out"
            raise TimeoutError(message)
        if self.is_cancelled:
            raise RequestCancelled
