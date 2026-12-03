from contextlib import closing
from contextlib import nullcontext

from clive.providers.http import RequestCancelled


def check_cancelled(cancel):
    if cancel.is_cancelled:
        raise RequestCancelled


def consume_stream(stream, *, check, accept=None, scope=None):
    """Deliver events, return the final response, and close the stream."""
    with closing(stream), nullcontext() if scope is None else scope:
        while True:
            check()
            try:
                event = next(stream)
            except StopIteration as stopped:
                check()
                return stopped.value
            check()
            if accept is not None:
                accept(event)


def response_text_parts(response):
    for item in response["output"]:
        if item.get("type") == "message":
            for part in item.get("content", ()):
                if part.get("type") == "output_text":
                    yield part["text"]
