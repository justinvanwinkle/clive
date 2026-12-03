import queue
import threading
from contextlib import nullcontext
from http.server import BaseHTTPRequestHandler
from urllib.request import urlopen

import pytest

from tests.providers.http_support import running_server


@pytest.mark.parametrize("fail_body", [False, True])
def test_server_joins_handlers_even_when_context_body_fails(fail_body):
    workers = queue.Queue()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            workers.put(threading.current_thread())
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"served")

        def log_message(self, format, *args):
            pass

    expected = (
        pytest.raises(ValueError, match="body failed")
        if fail_body
        else nullcontext()
    )
    with expected:
        with running_server(Handler, timeout=1) as url:
            with urlopen(url, timeout=1) as response:
                assert response.read() == b"served"
            if fail_body:
                message = "body failed"
                raise ValueError(message)

    assert not workers.get(timeout=1).is_alive()


def test_contexts_can_own_two_independent_servers():
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(str(self.connection.getsockname()[1]).encode())

        def log_message(self, format, *args):
            pass

    with (
        running_server(Handler, timeout=1) as first,
        running_server(Handler, timeout=1) as second,
    ):
        assert first != second
        for url in (first, second):
            with urlopen(url, timeout=1) as response:
                assert response.read().decode() == url.rsplit(":", 1)[1]
