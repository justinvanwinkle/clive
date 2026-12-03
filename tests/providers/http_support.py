import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler
from http.server import ThreadingHTTPServer


def unused_fork(_model, _cache_key):
    message = "unexpected fork in single-client protocol test"
    raise AssertionError(message)


def http_transport():
    return {
        "mode": "http",
        "http_compression": True,
        "http_compression_level": 3,
    }


class LoopbackServer(ThreadingHTTPServer):
    def __init__(self, handler):
        super().__init__(("127.0.0.1", 0), handler)
        self.workers = []

    def process_request(self, request, client_address):
        # Only the serving thread appends; cleanup reads after it has joined.
        worker = threading.Thread(
            target=self.process_request_thread,
            args=(request, client_address),
            daemon=True,
        )
        self.workers.append(worker)
        worker.start()


class QuietHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def read_body(self):
        return self.rfile.read(int(self.headers["Content-Length"]))

    def send_body(self, body, *, status=200, content_type=None, headers=()):
        self.send_response(status)
        if content_type is not None:
            self.send_header("Content-Type", content_type)
        for name, value in headers:
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@contextmanager
def running_server(handler, *, timeout):
    server = LoopbackServer(handler)
    server.timeout = 0.01
    stopped = threading.Event()

    def serve():
        while not stopped.is_set():
            server.handle_request()

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        stopped.set()
        thread.join(timeout=timeout)
        server.server_close()
        assert not thread.is_alive(), "HTTP serving thread did not stop"
        deadline = time.monotonic() + timeout
        for worker in server.workers:
            worker.join(timeout=max(0, deadline - time.monotonic()))
        assert not any(worker.is_alive() for worker in server.workers), (
            "HTTP handlers did not stop; release stalls and close clients"
        )


@contextmanager
def serving_events(body, *, timeout):
    """Answer every POST with one fixed, uncompressed event stream."""

    class Handler(QuietHandler):
        def do_POST(self):
            self.read_body()
            self.send_body(body, content_type="text/event-stream")

    with running_server(Handler, timeout=timeout) as url:
        yield url
