import base64
import hashlib
import socket
import struct
import threading
import time
import zlib
from contextlib import suppress
from email.message import Message
from email.parser import BytesParser
from http import HTTPStatus
from queue import Empty
from queue import Queue
from socketserver import BaseRequestHandler
from socketserver import ThreadingTCPServer

from clive.providers.websocket_wire import ConnectionClosed


class ServerCompression:
    def __init__(self, parameters):
        self.local_no_context_takeover = (
            "server_no_context_takeover" in parameters
        )
        self.remote_no_context_takeover = (
            "client_no_context_takeover" in parameters
        )
        self.local_window_bits = int(
            parameters.get("server_max_window_bits") or 15
        )
        self.remote_window_bits = int(
            parameters.get("client_max_window_bits") or 15
        )


class UpgradeResponse:
    def __init__(self, status, body=b""):
        self.status = status
        self.body = body.encode() if isinstance(body, str) else body
        self.headers = Message()


class ServerConnection:
    def __init__(self, peer, timeout):
        self.socket = peer
        self.timeout = timeout
        self.request_headers = Message()
        self.request_path = None
        self.compression = None
        self._buffer = bytearray()
        self._compressor = None
        self._decompressor = None
        self._send_lock = threading.Lock()
        self._closed = False

    def read_request(self):
        self.socket.settimeout(self.timeout)
        while b"\r\n\r\n" not in self._buffer:
            self._receive()
            if len(self._buffer) > 65536:
                message = "Oversized client handshake"
                raise AssertionError(message)
        head, body = self._buffer.split(b"\r\n\r\n", 1)
        self._buffer = bytearray(body)
        first, headers = head.split(b"\r\n", 1)
        method, target, version = first.decode("ascii").split(" ")
        assert method == "GET" and version == "HTTP/1.1"
        self.request_path = target
        self.request_headers = BytesParser().parsebytes(headers + b"\r\n\r\n")

    def respond(self, status, body):
        return UpgradeResponse(status, body)

    def upgrade(self, compression):
        response = UpgradeResponse(101)
        key = self.request_headers["Sec-WebSocket-Key"]
        assert len(base64.b64decode(key, validate=True)) == 16
        digest = hashlib.sha1(
            (key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode(),
            usedforsecurity=False,
        ).digest()
        response.headers["Upgrade"] = "websocket"
        response.headers["Connection"] = "Upgrade"
        response.headers["Sec-WebSocket-Accept"] = base64.b64encode(
            digest
        ).decode()
        if compression:
            self._negotiate_compression(response)
        return response

    def _negotiate_compression(self, response):
        offered = ",".join(
            self.request_headers.get_all("Sec-WebSocket-Extensions", [])
        )
        for extension in offered.split(","):
            fields = [field.strip() for field in extension.split(";")]
            if fields[0] != "permessage-deflate":
                continue
            parameters = {}
            for field in fields[1:]:
                name, separator, value = field.partition("=")
                parameters[name] = value if separator else None
            self.compression = ServerCompression(parameters)
            accepted = ["permessage-deflate"]
            for flag in (
                "server_no_context_takeover",
                "client_no_context_takeover",
            ):
                if flag in parameters:
                    accepted.append(flag)
            for field in ("server_max_window_bits", "client_max_window_bits"):
                if parameters.get(field) is not None:
                    accepted.append(f"{field}={parameters[field]}")
            response.headers["Sec-WebSocket-Extensions"] = "; ".join(accepted)
            return

    def write_response(self, response):
        status = HTTPStatus(response.status)
        headers = response.headers
        if response.status != 101:
            headers["Content-Length"] = str(len(response.body))
            headers["Connection"] = "close"
        head = f"HTTP/1.1 {status.value} {status.phrase}\r\n"
        head += "".join(
            f"{name}: {value}\r\n" for name, value in headers.items()
        )
        try:
            self.socket.sendall(head.encode("ascii") + b"\r\n" + response.body)
        except OSError as error:
            message = "Test peer disconnected during the handshake response"
            raise ConnectionClosed(message) from error

    def send(self, text):
        data = text.encode("utf-8") if isinstance(text, str) else text
        with self._send_lock:
            if self.compression is not None:
                if (
                    self._compressor is None
                    or self.compression.local_no_context_takeover
                ):
                    self._compressor = zlib.compressobj(
                        wbits=-self.compression.local_window_bits
                    )
                data = self._compressor.compress(data) + self._compressor.flush(
                    zlib.Z_SYNC_FLUSH
                )
                assert data.endswith(b"\x00\x00\xff\xff")
                data = data[:-4]
            self._write_frame(
                1 if isinstance(text, str) else 2,
                data,
                compressed=self.compression is not None,
            )

    def _write_frame(self, opcode, data, *, compressed=False):
        first = 0x80 | (0x40 if compressed else 0) | opcode
        length = len(data)
        if length < 126:
            header = bytes((first, length))
        elif length < 65536:
            header = bytes((first, 126)) + struct.pack("!H", length)
        else:
            header = bytes((first, 127)) + struct.pack("!Q", length)
        try:
            self.socket.sendall(header + data)
        except OSError as error:
            message = "Test peer disconnected during send"
            raise ConnectionClosed(message) from error

    def recv(self, *, timeout):
        try:
            self.socket.settimeout(timeout)
        except OSError as error:
            message = "Test peer disconnected before receive"
            raise ConnectionClosed(message) from error
        fragments = []
        message_opcode = None
        compressed = False
        while True:
            first, second = self._read_exact(2)
            final = bool(first & 0x80)
            opcode = first & 15
            assert not first & 0x30, "Unexpected reserved frame bits"
            assert second & 0x80, "Client frames must be masked"
            length = second & 127
            if length == 126:
                length = struct.unpack("!H", self._read_exact(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._read_exact(8))[0]
            assert length <= 67108864, "Oversized client frame"
            mask = self._read_exact(4)
            encoded = self._read_exact(length)
            data = bytes(
                value ^ mask[index % 4] for index, value in enumerate(encoded)
            )
            if opcode >= 8:
                assert final and length <= 125 and not first & 0x40
                if opcode == 8:
                    with suppress(ConnectionClosed):
                        self._write_frame(8, data)
                    self.abort()
                    message = "Client closed the test connection"
                    raise ConnectionClosed(message)
                if opcode == 9:
                    self._write_frame(10, data)
                else:
                    assert opcode == 10, "Unexpected control opcode"
                continue
            if message_opcode is None:
                assert opcode in (1, 2), (
                    "Initial message frame must declare its type"
                )
                message_opcode = opcode
                compressed = bool(first & 0x40)
            else:
                assert opcode == 0 and not first & 0x40, (
                    "Invalid continuation frame"
                )
            fragments.append(data)
            if final:
                message = b"".join(fragments)
                if compressed:
                    assert self.compression is not None
                    if (
                        self._decompressor is None
                        or self.compression.remote_no_context_takeover
                    ):
                        self._decompressor = zlib.decompressobj(
                            -self.compression.remote_window_bits
                        )
                    message = self._decompressor.decompress(
                        message + b"\x00\x00\xff\xff"
                    )
                return (
                    message.decode("utf-8") if message_opcode == 1 else message
                )

    def _receive(self):
        try:
            data = self.socket.recv(65536)
        except OSError as error:
            if isinstance(error, TimeoutError):
                raise
            message = "Test peer disconnected during receive"
            raise ConnectionClosed(message) from error
        if not data:
            message = "Test peer disconnected"
            raise ConnectionClosed(message)
        self._buffer.extend(data)

    def _read_exact(self, length):
        while len(self._buffer) < length:
            self._receive()
        result = self._buffer[:length]
        del self._buffer[:length]
        return result

    def close(self):
        if not self._closed:
            with suppress(OSError, ConnectionClosed):
                self.socket.settimeout(self.timeout)
                self._write_frame(8, struct.pack("!H", 1000))
            self.abort()

    def abort(self):
        self._closed = True
        with suppress(OSError):
            self.socket.shutdown(socket.SHUT_RDWR)
        self.socket.close()


class ServerHandler(BaseRequestHandler):
    def handle(self):
        server = self.server
        assert isinstance(server, WebSocketTestServer)
        server.handle_connection(self.request)


class WebSocketTestServer(ThreadingTCPServer):
    daemon_threads = True
    block_on_close = False

    def __init__(
        self,
        handler,
        host,
        port,
        *,
        open_timeout,
        close_timeout,
        process_request=None,
        process_response=None,
        compression=True,
    ):
        super().__init__((host, port), ServerHandler)
        self._handler = handler
        self._open_timeout = open_timeout
        self._close_timeout = close_timeout
        self._process_request = process_request
        self._process_response = process_response
        self._compression = compression
        self._lock = threading.Lock()
        self._connections = []
        self._workers = []
        self._errors = Queue()
        self._started = threading.Event()

    def serve_forever(self, poll_interval=0.01):
        self._started.set()
        super().serve_forever(poll_interval=poll_interval)

    def handle_connection(self, peer):
        connection = ServerConnection(peer, self._open_timeout)
        with self._lock:
            self._connections.append(connection)
            self._workers.append(threading.current_thread())
        try:
            connection.read_request()
            response = None
            if self._process_request is not None:
                response = self._process_request(
                    connection, connection.request_headers
                )
            if response is None:
                response = connection.upgrade(self._compression)
            if self._process_response is not None:
                replacement = self._process_response(
                    connection, connection.request_headers, response
                )
                if replacement is not None:
                    response = replacement
            connection.write_response(response)
            if response.status == 101:
                self._handler(connection)
        except ConnectionClosed:
            pass
        except BaseException as error:
            self._errors.put(error)
        finally:
            connection.abort()

    def __exit__(self, exc_type, exc_val, exc_tb):
        if self._started.is_set():
            self.shutdown()
        with self._lock:
            connections = list(self._connections)
            workers = list(self._workers)
        for connection in connections:
            connection.abort()
        deadline = time.monotonic() + self._close_timeout
        for worker in workers:
            worker.join(timeout=max(0, deadline - time.monotonic()))
        self.server_close()
        assert not any(worker.is_alive() for worker in workers), (
            "Test server handler did not stop"
        )
        if exc_type is None:
            try:
                failure = self._errors.get_nowait()
            except Empty:
                return
            message = "WebSocket test server failed"
            raise AssertionError(message) from failure


def serve(handler, host, port, **options):
    return WebSocketTestServer(handler, host, port, **options)
