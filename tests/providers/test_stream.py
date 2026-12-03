import pytest

from clive.providers.http import Cancellation
from clive.providers.http import RequestCancelled
from clive.providers.stream import check_cancelled
from clive.providers.stream import consume_stream


def test_stream_closes_when_event_consumer_fails():
    cancel = Cancellation()
    closed = []

    def events():
        try:
            yield {"type": "text", "text": "first"}
            pytest.fail("stream advanced after its consumer failed")
        finally:
            closed.append(True)

    def fail(_event):
        message = "output closed"
        raise BrokenPipeError(message)

    with pytest.raises(BrokenPipeError, match="output closed"):
        consume_stream(
            events(), check=lambda: check_cancelled(cancel), accept=fail
        )

    assert closed == [True]


def test_stream_does_not_return_result_completed_after_cancellation():
    cancel = Cancellation()

    def events():
        yield {"type": "content_end"}
        cancel.cancel()
        return {"outcome": "completed"}

    with pytest.raises(RequestCancelled):
        consume_stream(events(), check=lambda: check_cancelled(cancel))
