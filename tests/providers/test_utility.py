import queue
from concurrent.futures import ThreadPoolExecutor

import pytest

from clive.providers.http import Cancellation
from clive.providers.http import RequestCancelled
from clive.providers.utility import UtilityClient
from clive.providers.utility import UtilityRequest


class WaitingModel:
    def __init__(self):
        self.requests = queue.Queue()
        self.closed = False

    def __enter__(self):
        return self

    def __exit__(self, *_errors):
        self.closed = True

    def stream_response(self, _items, *, cancel, **_options):
        self.requests.put(cancel)
        if cancel.wait(2):
            raise RequestCancelled
        yield "unexpected completion"


@pytest.mark.parametrize("expire", [False, True])
def test_utility_cancellation_interrupts_stream_and_closes_client(expire):
    model = WaitingModel()
    parent = Cancellation()

    def consume():
        with UtilityClient(model, timeout_seconds=2) as client:
            return list(client.stream_response([], cancel=parent))

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(consume)
        request = model.requests.get(timeout=1)
        if expire:
            request.expire()
        else:
            parent.cancel()
        with pytest.raises(TimeoutError if expire else RequestCancelled):
            future.result(timeout=1)
    assert model.closed
    assert request.is_cancelled


def test_utility_request_timer_expires_without_provider_activity():
    with UtilityRequest(0.01) as request:
        assert request.wait(1)
        with pytest.raises(TimeoutError, match="timed out"):
            request.check()


class CompletingModel:
    def stream_response(self, items, *, tools, **_options):
        assert tools is None
        yield "response delta"
        return {"output": items}


def test_utility_preserves_stream_and_completion_response():
    client = UtilityClient(CompletingModel(), timeout_seconds=1)
    items = [{"role": "user", "content": "catalog"}]
    stream = client.stream_response(items, cancel=Cancellation())
    assert next(stream) == "response delta"
    with pytest.raises(StopIteration) as stopped:
        next(stream)
    assert stopped.value.value == {"output": items}


def test_utility_rejects_tools_before_contacting_model():
    client = UtilityClient(CompletingModel(), timeout_seconds=1)
    with pytest.raises(ValueError, match="cannot execute tools"):
        list(
            client.stream_response(
                [], cancel=Cancellation(), tools=[{"name": "mutate"}]
            )
        )
