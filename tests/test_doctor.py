import time

from clive.doctor import Doctor
from clive.worker_thread import Shutdown


class Client:
    supports_tools = True
    auth = None
    reasoning_effort = None

    def __init__(self, provider, model, *, error=None, wait=False):
        self.provider = provider
        self.model = model
        self._error = error
        self._wait = wait

    def model_names(self):
        return ()

    def __enter__(self):
        return self

    def __exit__(self, error_type, error, traceback):
        pass

    def stream_response(self, _items, cancel=None):
        def response():
            if self._error is not None:
                raise self._error
            assert cancel is not None
            while self._wait and not cancel.is_cancelled:
                time.sleep(0.001)
            yield "OK"
            return {"output": []}

        return response()


class Provider:
    def __init__(self, name, *, error=None, wait=False):
        self._name = name
        self._error = error
        self._wait = wait

    def client(self, *, model, system_prompt):
        assert system_prompt == ""
        return Client(self._name, model, error=self._error, wait=self._wait)


class McpConnection:
    def __init__(self):
        self.called = False

    def tools(self):
        self.called = True
        return ("one", "two")


class McpClient:
    def __init__(self, connection):
        self._connection = connection

    def mcp_health_targets(self):
        return (
            ("connected", "connected", self._connection),
            ("disabled", "disabled", None),
        )

    def wait_until_ready(self, timeout):
        pass


def test_doctor_probes_llms_and_mcp_independently():
    connection = McpConnection()
    bad_provider = Provider("bad", error=RuntimeError("broken"))
    shutdown = Shutdown()
    results = Doctor(
        (
            ("good/model", Provider("good"), "model"),
            ("bad/model", bad_provider, "model"),
        ),
        mcp_client=McpClient(connection),
        shutdown=shutdown,
        timeout_seconds=1,
        shutdown_timeout_seconds=1,
    ).check_all()
    statuses = {(result.kind, result.name): result.status for result in results}

    assert statuses == {
        ("llm", "bad/model"): "failed",
        ("llm", "good/model"): "ok",
        ("mcp", "connected"): "ok",
        ("mcp", "disabled"): "disabled",
    }
    assert connection.called


def test_doctor_cancels_timed_out_llm_probe():
    shutdown = Shutdown()
    results = Doctor(
        (("slow/model", Provider("slow", wait=True), "model"),),
        mcp_client=None,
        shutdown=shutdown,
        timeout_seconds=0.01,
        shutdown_timeout_seconds=1,
    ).check_all()

    assert len(results) == 1
    assert results[0].status == "timeout"
