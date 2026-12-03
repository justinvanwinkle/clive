import json
import math
import signal
import sys
import threading
from contextlib import contextmanager

from clive.providers.stream import consume_stream
from clive.providers.utility import UtilityRequest


class CallDeadlineExpired(BaseException):
    """Escape transport retry handlers before converting to TimeoutError."""


class CallDeadline:
    """Own a main-thread POSIX timer across provider preparation and I/O."""

    def __init__(self, timeout_seconds):
        _validate_timeout(timeout_seconds)
        self._timeout_seconds = timeout_seconds
        self._previous_handler = None
        self._active = False
        self._expired = False

    def __enter__(self):
        if threading.current_thread() is not threading.main_thread():
            message = "call deadline requires the main thread"
            raise RuntimeError(message)
        if self._active or any(signal.getitimer(signal.ITIMER_REAL)):
            message = "call deadline cannot replace an existing alarm timer"
            raise RuntimeError(message)
        blocked = signal.pthread_sigmask(signal.SIG_BLOCK, ())
        if signal.SIGALRM in blocked:
            message = "call deadline requires unblocked SIGALRM"
            raise RuntimeError(message)
        self._previous_handler = signal.signal(signal.SIGALRM, self._expire)
        self._active = True
        self._expired = False
        try:
            signal.setitimer(signal.ITIMER_REAL, self._timeout_seconds)
            return self
        except BaseException:
            self._restore()
            if self._expired:
                message = "call timed out"
                raise TimeoutError(message) from None
            raise

    def __exit__(self, _error_type, _error, _traceback):
        self._restore()
        if self._expired:
            message = "call timed out"
            raise TimeoutError(message) from None
        return False

    def _expire(self, _signum, _frame):
        self._expired = True
        # TimeoutError is an OSError. HTTP retry handlers would catch it and
        # continue after the one-shot timer already expired.
        raise CallDeadlineExpired

    def _restore(self):
        if not self._active:
            return
        try:
            signal.setitimer(signal.ITIMER_REAL, 0)
        finally:
            previous = self._previous_handler
            assert previous is not None
            signal.signal(signal.SIGALRM, previous)
            self._active = False


class CallRequest:
    """Caller-owned messages and options for one session-free generation."""

    def __init__(self, input_items, instructions, max_tokens):
        self.input_items = input_items
        self.instructions = instructions
        self.max_tokens = max_tokens


def read_request(prompt, input_format, stdin, *, max_tokens=None):
    if input_format not in {"text", "json"}:
        message = f"unsupported call input format: {input_format}"
        raise ValueError(message)
    piped = "" if stdin.isatty() else stdin.read()
    if prompt is not None and piped:
        message = "call received both a positional prompt and stdin input"
        raise ValueError(message)
    text = piped if prompt is None else prompt
    if not isinstance(text, str) or not text.strip():
        message = "call requires a nonempty prompt or stdin input"
        raise ValueError(message)
    _validate_max_tokens(max_tokens)
    if input_format == "text":
        return CallRequest([_message("user", text)], None, max_tokens)
    document = json.loads(
        text, object_pairs_hook=_unique_fields, parse_constant=_invalid_constant
    )
    if not isinstance(document, dict):
        message = "call JSON input must be an object"
        raise ValueError(message)
    unknown = set(document) - {"messages", "system", "max_tokens"}
    if unknown:
        message = f"unknown call input field: {min(unknown)}"
        raise ValueError(message)
    messages = document.get("messages")
    if not isinstance(messages, list) or not messages:
        message = "call input requires a nonempty messages array"
        raise ValueError(message)
    items = []
    for index, item in enumerate(messages):
        if not isinstance(item, dict) or set(item) != {"role", "content"}:
            message = f"messages[{index}] requires only role and content"
            raise ValueError(message)
        role = item["role"]
        content = item["content"]
        if role not in ("user", "assistant"):
            message = f"messages[{index}].role must be user or assistant"
            raise ValueError(message)
        if not isinstance(content, str):
            message = f"messages[{index}].content must be a string"
            raise ValueError(message)
        items.append(_message(role, content))
    if not any(item["content"][0]["text"].strip() for item in items):
        message = "call messages require nonempty text input"
        raise ValueError(message)
    instructions = document.get("system")
    if "system" in document and not isinstance(instructions, str):
        message = "call input system must be a string"
        raise ValueError(message)
    if "max_tokens" in document:
        if max_tokens is not None:
            message = "max_tokens appears in both JSON input and --max-tokens"
            raise ValueError(message)
        max_tokens = document["max_tokens"]
        _validate_max_tokens(max_tokens)
        if max_tokens is None:
            message = "max_tokens must be a positive integer"
            raise ValueError(message)
    return CallRequest(items, instructions, max_tokens)


def _message(role, content):
    return {
        "role": role,
        "content": [
            {
                "type": "input_text" if role == "user" else "output_text",
                "text": content,
            }
        ],
    }


def _validate_max_tokens(value):
    if value is not None and (type(value) is not int or value <= 0):
        message = "max_tokens must be a positive integer"
        raise ValueError(message)


def _validate_timeout(value):
    if (
        not isinstance(value, int | float)
        or isinstance(value, bool)
        or not math.isfinite(value)
        or value <= 0
    ):
        message = "call timeout must be finite and positive"
        raise ValueError(message)


def _unique_fields(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            message = f"duplicate call JSON field: {key}"
            raise ValueError(message)
        result[key] = value
    return result


def _invalid_constant(value):
    message = f"invalid JSON numeric constant: {value}"
    raise ValueError(message)


class CallOutput:
    def __init__(self, output, output_format):
        self._output = output
        self.text = [] if output_format == "json" else None
        self._streamed = False

    def accept(self, event):
        kind = event["type"]
        if kind == "notice":
            if self._streamed:
                message = (
                    "Provider response interrupted after streaming stdout; "
                    "cannot replace text already consumed by a pipe"
                )
                raise RuntimeError(message)
            if self.text is not None:
                self.text.clear()
            print(event["text"], file=sys.stderr, flush=True)
        elif kind == "text":
            delta = event["text"]
            if self.text is None:
                self._output.write(delta)
                self._output.flush()
                self._streamed = self._streamed or bool(delta)
            else:
                self.text.append(delta)
        elif kind not in {"reasoning", "content_end"}:
            message = f"unexpected provider event in clean call: {kind}"
            raise ValueError(message)


@contextmanager
def _cancel_failed_call(deadline):
    try:
        yield
    except BaseException:
        deadline.check()
        deadline.cancel()
        raise


def run_call(
    client,
    request,
    *,
    output,
    output_format,
    timeout_seconds,
    requested_effort,
    effective_effort,
    response_format=None,
):
    if output_format not in {"text", "json"}:
        message = f"unsupported call output format: {output_format}"
        raise ValueError(message)
    _validate_timeout(timeout_seconds)
    presentation = CallOutput(output, output_format)
    with UtilityRequest(timeout_seconds) as deadline:
        deadline.check()
        stream = client.stream_response(
            request.input_items,
            tools=None,
            cancel=deadline,
            instructions=request.instructions,
            max_tokens=request.max_tokens,
            response_format=response_format,
        )
        response = consume_stream(
            stream,
            accept=presentation.accept,
            check=deadline.check,
            scope=_cancel_failed_call(deadline),
        )
    status = response["outcome"]
    if status == "tool_calls":
        message = "provider requested an unexpected tool in a clean call"
        raise ValueError(message)
    if status == "failed":
        message = "provider failed the clean call"
        raise ValueError(message)
    if presentation.text is not None:
        envelope = {
            "model": f"{client.provider}/{client.model}",
            "effort": {
                "requested": requested_effort,
                "effective": effective_effort,
            },
            "text": "".join(presentation.text),
            "status": status,
            "usage": response.get("usage"),
        }
        output.write(json.dumps(envelope, ensure_ascii=False) + "\n")
    output.flush()
    return 0 if status == "completed" else 1
