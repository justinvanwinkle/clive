import io
import json
import queue
import signal
import threading

import pytest

from clive.call import CallDeadline
from clive.call import read_request
from clive.call import run_call
from clive.providers.http import RequestCancelled
from clive.providers.openai import _response_outcome


class TerminalInput(io.StringIO):
    def isatty(self):
        return True


class ModelClient:
    provider = "example"
    model = "model"

    def __init__(self, events=(), response=None, error=None):
        self.events = events
        self.response = (
            {"outcome": "completed", "output": [], "usage": None}
            if response is None
            else response
        )
        self.error = error
        self.closed = False
        self.request = None

    def stream_response(self, input_items, **options):
        if options.get("response_format") == {"type": "unsupported"}:
            message = "unsupported response format"
            raise ValueError(message)
        self.request = (input_items, options)
        try:
            yield from self.events
            if self.error is not None:
                raise self.error
            return self.response
        finally:
            self.closed = True


def execute(client, output=None, **options):
    output = io.StringIO() if output is None else output
    request = read_request("hello", "text", TerminalInput())
    code = run_call(
        client,
        request,
        output=output,
        output_format=options.pop("output_format", "text"),
        timeout_seconds=1,
        requested_effort="medium",
        effective_effort="low",
        **options,
    )
    return code, output.getvalue()


def test_text_input_preserves_exact_prompt_and_stdin():
    text = " \n<response>&\x01 text\n"
    positional = read_request(text, "text", TerminalInput())
    piped = read_request(None, "text", io.StringIO(text))

    assert positional.input_items == piped.input_items
    assert piped.input_items == [
        {"role": "user", "content": [{"type": "input_text", "text": text}]}
    ]
    assert piped.instructions is None


def test_positional_prompt_accepts_empty_redirected_stdin():
    request = read_request("hello", "text", io.StringIO())
    assert request.input_items[0]["content"][0]["text"] == "hello"


@pytest.mark.parametrize(
    ("prompt", "stdin"),
    [
        (None, TerminalInput()),
        (None, io.StringIO(" \n")),
        ("", TerminalInput()),
    ],
)
def test_empty_input_fails(prompt, stdin):
    with pytest.raises(ValueError, match=r"input|prompt"):
        read_request(prompt, "text", stdin)


def test_positional_and_piped_input_conflict():
    with pytest.raises(ValueError, match="both"):
        read_request("hello", "text", io.StringIO("another input"))


def test_json_input_maps_only_explicit_messages_and_instructions():
    value = {
        "system": "Only my instructions.",
        "messages": [
            {"role": "user", "content": "first"},
            {"role": "assistant", "content": "answer"},
            {"role": "user", "content": "next"},
        ],
        "max_tokens": 42,
    }
    request = read_request(None, "json", io.StringIO(json.dumps(value)))

    assert request.instructions == value["system"]
    assert request.max_tokens == 42
    assert [item["role"] for item in request.input_items] == [
        "user",
        "assistant",
        "user",
    ]
    assert request.input_items[1]["content"] == [
        {"type": "output_text", "text": "answer"}
    ]


@pytest.mark.parametrize(
    "value",
    [
        {},
        [],
        {"messages": []},
        {"messages": [{"role": "system", "content": "hidden"}]},
        {"messages": [{"role": "developer", "content": "hidden"}]},
        {"messages": [{"role": "user", "content": []}]},
        {"messages": [{"role": "user", "content": "hello", "extra": True}]},
        {"messages": [{"role": "user"}]},
        {"messages": [{"role": "user", "content": " "}]},
        {"messages": [{"role": "user", "content": "hello"}], "tools": []},
        {"messages": [{"role": "user", "content": "hello"}], "system": None},
        {"messages": [{"role": "user", "content": "hello"}], "max_tokens": 0},
        {
            "messages": [{"role": "user", "content": "hello"}],
            "max_tokens": True,
        },
    ],
)
def test_invalid_json_request_fails(value):
    with pytest.raises(ValueError):
        read_request(None, "json", io.StringIO(json.dumps(value)))


def test_duplicate_json_fields_fail():
    value = '{"messages": [], "messages": [{"role":"user","content":"x"}]}'
    with pytest.raises(ValueError, match="duplicate"):
        read_request(None, "json", io.StringIO(value))


def test_conflicting_max_tokens_fail():
    value = {
        "messages": [{"role": "user", "content": "hello"}],
        "max_tokens": 10,
    }
    with pytest.raises(ValueError, match="max_tokens"):
        read_request(
            None, "json", io.StringIO(json.dumps(value)), max_tokens=20
        )


def test_text_output_preserves_model_characters_and_omits_reasoning():
    text = "\n<response>&\x01 raw\n"
    client = ModelClient([
        {"type": "reasoning", "text": "private reasoning"},
        {"type": "content_end"},
        {"type": "text", "text": text},
        {"type": "content_end"},
    ])

    code, output = execute(client)

    assert code == 0
    assert output == text
    assert client.closed
    assert client.request is not None
    assert client.request[1]["tools"] is None
    assert client.request[1]["instructions"] is None


def test_json_output_contains_one_result_and_unknown_usage_is_null():
    client = ModelClient([
        {"type": "text", "text": "first"},
        {"type": "reasoning", "text": "not output"},
        {"type": "text", "text": " second"},
    ])

    code, output = execute(client, output_format="json")

    assert code == 0
    assert json.loads(output) == {
        "model": "example/model",
        "effort": {"requested": "medium", "effective": "low"},
        "text": "first second",
        "status": "completed",
        "usage": None,
    }


def test_known_usage_is_preserved():
    usage = {"input_tokens": 0, "output_tokens": 3}
    client = ModelClient(
        response={"outcome": "completed", "output": [], "usage": usage}
    )
    _, output = execute(client, output_format="json")
    assert json.loads(output)["usage"] == usage


@pytest.mark.parametrize("output_format", ["text", "json"])
def test_retry_notice_reports_status_without_polluting_result(
    output_format, capsys
):
    client = ModelClient([
        {"type": "text", "text": "partial" if output_format == "json" else ""},
        {"type": "content_end"},
        {"type": "notice", "text": "Provider response interrupted; retrying."},
        {"type": "text", "text": "complete"},
    ])
    code, output = execute(client, output_format=output_format)
    assert code == 0
    if output_format == "json":
        assert json.loads(output)["text"] == "complete"
    else:
        assert output == "complete"
    assert "interrupted" in capsys.readouterr().err


def test_retry_after_streaming_stdout_fails_without_appending_replacement():
    client = ModelClient([
        {"type": "text", "text": "partial"},
        {"type": "notice", "text": "Provider response interrupted; retrying."},
        {"type": "text", "text": "replacement"},
    ])
    output = io.StringIO()
    with pytest.raises(RuntimeError, match="after streaming stdout"):
        execute(client, output=output)
    assert output.getvalue() == "partial"
    assert client.closed


@pytest.mark.parametrize("output_format", ["text", "json"])
def test_transport_failure_closes_stream_without_publishing_partial_json(
    output_format,
):
    client = ModelClient(
        [{"type": "text", "text": "partial"}], error=OSError("disconnected")
    )
    output = io.StringIO()
    with pytest.raises(OSError, match="disconnected"):
        execute(client, output=output, output_format=output_format)

    assert output.getvalue() == ("partial" if output_format == "text" else "")
    assert client.closed


@pytest.mark.parametrize(
    ("response", "status"),
    [
        ({"outcome": "incomplete"}, "incomplete"),
        ({"outcome": "refused"}, "refused"),
    ],
)
def test_noncompleted_response_has_visible_status_and_failure_exit(
    response, status
):
    client = ModelClient(response={"output": [], **response})
    code, output = execute(client, output_format="json")
    assert code == 1
    assert json.loads(output)["status"] == status


@pytest.mark.parametrize(
    "kind", ["function_call", "custom_tool_call", "mcp_call"]
)
def test_unexpected_tool_call_fails_without_json_publication(kind):
    response = {"status": "completed", "output": [{"type": kind}]}
    outcome = _response_outcome(
        response, "response.completed", structured=False
    )
    client = ModelClient(response={**response, "outcome": outcome})
    output = io.StringIO()
    with pytest.raises(ValueError, match="tool"):
        execute(client, output=output, output_format="json")
    assert output.getvalue() == ""


def test_tool_finish_fails_even_without_tool_output():
    client = ModelClient(response={"output": [], "outcome": "tool_calls"})
    with pytest.raises(ValueError, match="tool"):
        execute(client)


class WaitingClient(ModelClient):
    def stream_response(self, input_items, **options):
        self.request = (input_items, options)
        cancel = options["cancel"]
        try:
            yield from ()
            cancel.wait(1)
            if cancel.is_cancelled:
                raise RequestCancelled
            message = "request deadline did not cancel the wait"
            raise AssertionError(message)
        finally:
            self.closed = True


def test_total_deadline_cancels_wait_and_reports_timeout():
    client = WaitingClient()
    request = read_request("hello", "text", TerminalInput())
    with pytest.raises(TimeoutError):
        run_call(
            client,
            request,
            output=io.StringIO(),
            output_format="text",
            timeout_seconds=0.01,
            requested_effort="none",
            effective_effort="low",
        )
    assert client.closed


class BrokenOutput(io.StringIO):
    def write(self, _text):
        message = "stdout closed"
        raise BrokenPipeError(message)


def test_output_failure_closes_provider_stream():
    client = ModelClient([{"type": "text", "text": "hello"}])
    with pytest.raises(BrokenPipeError):
        execute(client, output=BrokenOutput())
    assert client.closed


def test_interruption_closes_provider_stream():
    client = ModelClient(error=KeyboardInterrupt())
    with pytest.raises(KeyboardInterrupt):
        execute(client)
    assert client.closed


def test_native_response_format_is_forwarded_without_prompt_injection():
    client = ModelClient()
    api_format = {"type": "json_object"}
    execute(client, response_format=api_format)
    assert client.request is not None
    assert client.request[1]["response_format"] == api_format
    assert client.request[1]["instructions"] is None


def test_unsupported_native_format_fails_before_inference():
    client = ModelClient()
    with pytest.raises(ValueError, match="unsupported response format"):
        execute(client, response_format={"type": "unsupported"})
    assert client.request is None


def test_call_deadline_interrupts_synchronous_wait_and_restores_alarm():
    previous = signal.getsignal(signal.SIGALRM)
    with pytest.raises(TimeoutError, match="call timed out"):
        with CallDeadline(0.01):
            threading.Event().wait(1)

    assert signal.getsignal(signal.SIGALRM) is previous
    assert signal.getitimer(signal.ITIMER_REAL) == (0, 0)


def test_call_deadline_restores_handler_and_cancels_timer_after_success():
    previous = signal.getsignal(signal.SIGALRM)
    with CallDeadline(1):
        assert signal.getsignal(signal.SIGALRM) is not previous
        assert signal.getitimer(signal.ITIMER_REAL)[0] > 0

    assert signal.getsignal(signal.SIGALRM) is previous
    assert signal.getitimer(signal.ITIMER_REAL) == (0, 0)


def test_call_deadline_restores_alarm_after_an_unrelated_exception():
    previous = signal.getsignal(signal.SIGALRM)
    message = "failed before timeout"
    with pytest.raises(ValueError, match="failed before timeout"):
        with CallDeadline(1):
            raise ValueError(message)

    assert signal.getsignal(signal.SIGALRM) is previous
    assert signal.getitimer(signal.ITIMER_REAL) == (0, 0)


def test_call_deadline_rejects_existing_timer_without_modifying_it():
    previous = signal.getsignal(signal.SIGALRM)
    signal.setitimer(signal.ITIMER_REAL, 60, 60)
    try:
        with pytest.raises(RuntimeError, match=r"existing.*timer"):
            with CallDeadline(1):
                pass
        remaining, interval = signal.getitimer(signal.ITIMER_REAL)
        assert 0 < remaining <= 60
        assert interval == 60
        assert signal.getsignal(signal.SIGALRM) is previous
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)


def test_call_deadline_cannot_be_swallowed_as_a_retryable_exception():
    retried = threading.Event()

    def wait_with_retry():
        try:
            threading.Event().wait(1)
        except Exception:
            retried.set()

    with pytest.raises(TimeoutError, match="call timed out"):
        with CallDeadline(0.01):
            wait_with_retry()
    assert not retried.is_set()


def test_call_deadline_interrupts_generation_and_closes_its_stream():
    class SynchronousClient(ModelClient):
        def stream_response(self, input_items, **options):
            self.request = (input_items, options)
            try:
                yield from ()
                threading.Event().wait(1)
            finally:
                self.closed = True

    client = SynchronousClient()
    output = io.StringIO()
    with pytest.raises(TimeoutError, match="call timed out"):
        with CallDeadline(0.01):
            execute(client, output=output, output_format="json")
    assert client.closed
    assert output.getvalue() == ""
    assert client.request is not None
    assert client.request[1]["cancel"].is_cancelled


def test_call_deadline_requires_main_thread_without_changing_alarm():
    errors = queue.Queue()

    def enter_from_worker():
        try:
            with CallDeadline(1):
                pass
        except RuntimeError as error:
            errors.put(str(error))

    previous = signal.getsignal(signal.SIGALRM)
    worker = threading.Thread(target=enter_from_worker)
    worker.start()
    worker.join(timeout=1)

    assert not worker.is_alive()
    assert "main thread" in errors.get(timeout=1)
    assert signal.getsignal(signal.SIGALRM) is previous
    assert signal.getitimer(signal.ITIMER_REAL) == (0, 0)


def test_call_deadline_rejects_blocked_alarm_without_changing_mask():
    previous = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGALRM})
    try:
        with pytest.raises(RuntimeError, match="unblocked SIGALRM"):
            with CallDeadline(1):
                pass
        assert signal.SIGALRM in signal.pthread_sigmask(signal.SIG_BLOCK, ())
        assert signal.getitimer(signal.ITIMER_REAL) == (0, 0)
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, previous)


@pytest.mark.parametrize("timeout", [0, -1, True, float("inf"), float("nan")])
def test_call_deadline_rejects_invalid_timeouts_without_changing_alarm(timeout):
    previous = signal.getsignal(signal.SIGALRM)
    with pytest.raises(ValueError, match="finite and positive"):
        with CallDeadline(timeout):
            pass
    assert signal.getsignal(signal.SIGALRM) is previous
    assert signal.getitimer(signal.ITIMER_REAL) == (0, 0)
