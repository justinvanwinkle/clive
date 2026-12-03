import queue
import threading
import tomllib
from pathlib import Path
from socketserver import BaseRequestHandler
from socketserver import ThreadingTCPServer

from clive.providers.http import Cancellation
from clive.providers.http import RequestCancelled
from clive.providers.websocket import ResponsesWebSocketClient
from clive.providers.websocket_wire import ConnectionClosed
from tests.providers.websocket_server import serve


def test_cancellation_interrupts_a_stalled_opening_handshake():
    opening = threading.Event()
    release = threading.Event()
    outcome = queue.Queue()
    defaults = Path(__file__).parents[2] / "clive/default.toml"
    options = tomllib.loads(defaults.read_text())["transport"]

    def stall(_connection, _request):
        opening.set()
        assert release.wait(timeout=5)

    def reject_generation(connection):
        try:
            connection.recv(timeout=2)
        except ConnectionClosed:
            return
        message = "Cancelled handshake must not send a generation request"
        raise AssertionError(message)

    with serve(
        reject_generation,
        "127.0.0.1",
        0,
        open_timeout=5,
        close_timeout=3,
        process_request=stall,
    ) as server:
        serving = threading.Thread(target=server.serve_forever, daemon=True)
        serving.start()
        endpoint = (
            f"http://127.0.0.1:{server.socket.getsockname()[1]}/responses"
        )
        client = ResponsesWebSocketClient(endpoint, options=options)
        cancel = Cancellation()

        def consume():
            try:
                with client.request({"input": []}, {}, 30, cancel) as (
                    stream,
                    _accept,
                ):
                    outcome.put(list(stream))
            except Exception as error:
                outcome.put(error)

        worker = threading.Thread(target=consume, daemon=True)
        worker.start()
        try:
            assert opening.wait(timeout=2)
            cancel.cancel()
            assert isinstance(outcome.get(timeout=2), RequestCancelled)
        finally:
            release.set()
            client.close()
            worker.join(timeout=3)
            server.shutdown()
            serving.join(timeout=3)
            assert not worker.is_alive()
            assert not serving.is_alive()


def test_cancellation_interrupts_a_stalled_tls_handshake():
    started = threading.Event()
    release = threading.Event()
    result = queue.Queue()
    defaults = Path(__file__).parents[2] / "clive/default.toml"
    options = tomllib.loads(defaults.read_text())["transport"]

    class Handler(BaseRequestHandler):
        def handle(self):
            self.request.settimeout(3)
            assert self.request.recv(4096)
            started.set()
            assert release.wait(timeout=5)

    with ThreadingTCPServer(("127.0.0.1", 0), Handler) as server:
        serving = threading.Thread(
            target=server.serve_forever,
            kwargs={"poll_interval": 0.01},
            daemon=True,
        )
        serving.start()
        client = ResponsesWebSocketClient(
            f"https://127.0.0.1:{server.server_address[1]}/responses",
            options=options,
        )
        cancel = Cancellation()

        def consume():
            try:
                with client.request({"input": []}, {}, 30, cancel) as (
                    stream,
                    _accept,
                ):
                    result.put(list(stream))
            except Exception as error:
                result.put(error)

        worker = threading.Thread(target=consume, daemon=True)
        worker.start()
        try:
            assert started.wait(timeout=2)
            cancel.cancel()
            assert isinstance(result.get(timeout=2), RequestCancelled)
        finally:
            release.set()
            client.close()
            worker.join(timeout=3)
            server.shutdown()
            serving.join(timeout=3)
            assert not worker.is_alive()
            assert not serving.is_alive()
