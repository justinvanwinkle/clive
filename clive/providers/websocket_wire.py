import base64
import hashlib
import io
import logging
import os
import select
import socket
import ssl
import struct
import threading
import time
import zlib
from collections import deque
from contextlib import suppress
from http.client import parse_headers
from urllib.parse import quote
from urllib.parse import unquote
from urllib.parse import urlsplit
from urllib.request import getproxies
from urllib.request import proxy_bypass

from clive.constants import LOOPBACK_HOSTS
from clive.constants import WEBSOCKET_ACCEPT_GUID
from clive.constants import WEBSOCKET_CLOSE_CODES
from clive.constants import WEBSOCKET_DEFLATE_TRAILER
from clive.constants import WEBSOCKET_MAX_HEADER_BYTES
from clive.worker_thread import shutdown_step

log = logging.getLogger(__name__)


class ConnectionClosed(RuntimeError):
    def __init__(
        self,
        message,
        *,
        close_code=None,
        close_reason=None,
        close_received=False,
    ):
        self.close_code = close_code
        self.close_reason = close_reason
        self.close_received = close_received
        if close_received:
            if close_code is not None:
                message += (
                    f" (close_code={close_code}, reason={close_reason!r})"
                )
            else:
                message += " (empty Close frame)"
        super().__init__(message)


class WebSocketUpgradeError(RuntimeError):
    def __init__(self, status, headers):
        super().__init__(f"WebSocket upgrade rejected: HTTP {status}")
        self.status = status
        self.headers = headers


class WebSocketProtocolError(RuntimeError):
    def __init__(self, message, code=1002):
        super().__init__(message)
        self.code = code


def _remaining(deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        message = "WebSocket operation timed out"
        raise TimeoutError(message)
    return remaining


def _authority(host, port):
    return f"[{host}]:{port}" if ":" in host else f"{host}:{port}"


def _is_invalid_header_name_byte(byte):
    return byte <= 32 or byte >= 127 or chr(byte) in '()<>@,;:\\"/[]?={}'


def _is_invalid_header_value_byte(byte):
    return (byte < 32 and byte != 9) or byte == 127


def _read_headers(peer, deadline, *, allow_http10=False):
    data = bytearray()
    limit = WEBSOCKET_MAX_HEADER_BYTES
    while b"\r\n\r\n" not in data:
        peer.settimeout(_remaining(deadline))
        part = peer.recv(limit - len(data) + 1)
        if not part:
            message = "Connection closed during WebSocket handshake"
            raise ConnectionClosed(message)
        data.extend(part)
        header_end = data.find(b"\r\n\r\n")
        if (header_end < 0 and len(data) > limit) or header_end > limit:
            message = "WebSocket handshake headers are too large"
            raise WebSocketProtocolError(message)
    head, tail = bytes(data).split(b"\r\n\r\n", 1)
    status_line, separator, fields = head.partition(b"\r\n")
    if any(b"\n" in line or b"\r" in line for line in head.split(b"\r\n")):
        message = "Invalid WebSocket handshake line endings"
        raise WebSocketProtocolError(message)
    if separator:
        for line in fields.split(b"\r\n"):
            name, colon, value = line.partition(b":")
            if (
                not colon
                or not name
                or any(_is_invalid_header_name_byte(byte) for byte in name)
                or any(_is_invalid_header_value_byte(byte) for byte in value)
            ):
                message = "Invalid WebSocket handshake header syntax"
                raise WebSocketProtocolError(message)
    parts = status_line.split(b" ", 2)
    versions = {b"HTTP/1.1", b"HTTP/1.0"} if allow_http10 else {b"HTTP/1.1"}
    if len(parts) != 3 or parts[0] not in versions:
        message = "Invalid HTTP response during WebSocket handshake"
        raise WebSocketProtocolError(message)
    try:
        status = int(parts[1])
    except ValueError as error:
        message = "Invalid HTTP status during WebSocket handshake"
        raise WebSocketProtocolError(message) from error
    if len(parts[1]) != 3 or not parts[1].isdigit() or not 100 <= status <= 599:
        message = "Invalid HTTP status during WebSocket handshake"
        raise WebSocketProtocolError(message)
    headers = parse_headers(io.BytesIO(fields + b"\r\n\r\n"))
    return status, headers, tail


def _single_header(headers, name):
    values = headers.get_all(name, [])
    if len(values) != 1:
        message = f"WebSocket handshake requires one {name} header"
        raise WebSocketProtocolError(message)
    return values[0].strip()


def _deflate_parameters(headers, offered):
    values = headers.get_all("Sec-WebSocket-Extensions", [])
    if not values:
        return None
    if not offered or len(values) != 1 or "," in values[0]:
        message = "Server selected an unoffered WebSocket extension"
        raise WebSocketProtocolError(message)
    parts = [part.strip() for part in values[0].split(";")]
    if parts[0].lower() != "permessage-deflate":
        message = "Server selected an unsupported WebSocket extension"
        raise WebSocketProtocolError(message)
    parameters = {}
    for part in parts[1:]:
        name, equals, value = part.partition("=")
        name = name.strip().lower()
        if name in parameters:
            message = "Duplicate permessage-deflate parameter"
            raise WebSocketProtocolError(message)
        if name in {"server_no_context_takeover", "client_no_context_takeover"}:
            if equals:
                message = "Context takeover flags cannot have values"
                raise WebSocketProtocolError(message)
            parameters[name] = True
        elif name == "server_max_window_bits":
            value = value.strip().strip('"')
            if not equals or value not in {str(bits) for bits in range(8, 16)}:
                message = "Invalid server deflate window size"
                raise WebSocketProtocolError(message)
            parameters[name] = int(value)
        else:
            message = f"Unoffered deflate parameter: {name}"
            raise WebSocketProtocolError(message)
    return parameters


def _open_socket(parts, timeout, on_socket):
    deadline = time.monotonic() + timeout
    host = parts.hostname
    if host is None or parts.username is not None or parts.fragment:
        message = "WebSocket URL requires a host and no credentials or fragment"
        raise ValueError(message)
    secure = parts.scheme == "wss"
    if parts.scheme not in {"ws", "wss"} or (
        not secure and host not in LOOPBACK_HOSTS
    ):
        message = "WebSocket endpoint requires TLS or a loopback address"
        raise ValueError(message)
    port = parts.port or (443 if secure else 80)
    proxies = getproxies()
    proxy_url = None
    if not proxy_bypass(host):
        proxy_url = (
            proxies.get(parts.scheme)
            or proxies.get("https" if secure else "http")
            or proxies.get("all")
        )
    proxy = urlsplit(proxy_url) if proxy_url else None
    if proxy is not None and proxy.scheme != "http":
        message = (
            "WebSocket transport currently supports HTTP CONNECT proxies only"
        )
        raise ValueError(message)
    destination = (proxy.hostname, proxy.port or 80) if proxy else (host, port)
    peer = socket.create_connection(destination, timeout=_remaining(deadline))
    try:
        if on_socket is not None:
            on_socket(peer)
        if proxy is not None:
            authority = _authority(host, port)
            fields = [f"CONNECT {authority} HTTP/1.1", f"Host: {authority}"]
            if proxy.username is not None:
                credentials = (
                    f"{unquote(proxy.username)}:{unquote(proxy.password or '')}"
                )
                token = base64.b64encode(credentials.encode()).decode("ascii")
                fields.append(f"Proxy-Authorization: Basic {token}")
            peer.settimeout(_remaining(deadline))
            peer.sendall(("\r\n".join(fields) + "\r\n\r\n").encode("ascii"))
            status, headers, tail = _read_headers(
                peer, deadline, allow_http10=True
            )
            if status != 200:
                raise WebSocketUpgradeError(status, headers)
            if tail:
                message = "Proxy sent unexpected bytes after CONNECT"
                raise WebSocketProtocolError(message)
        if secure:
            peer.settimeout(_remaining(deadline))
            peer = ssl.create_default_context().wrap_socket(
                peer, server_hostname=host, do_handshake_on_connect=False
            )
            if on_socket is not None:
                on_socket(peer)
            peer.settimeout(_remaining(deadline))
            peer.do_handshake()
        return peer, deadline, host, port
    except BaseException:
        peer.close()
        raise


def connect_websocket(
    url,
    headers,
    *,
    timeout,
    close_timeout,
    max_message_bytes,
    compression,
    compression_level,
    on_socket=None,
):
    parts = urlsplit(url)
    peer, deadline, host, port = _open_socket(parts, timeout, on_socket)
    try:
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        path = quote(parts.path or "/", safe="/%:@!$&'()*+,;=-._~")
        if parts.query:
            path += "?" + quote(parts.query, safe="/%?:@!$&'()*+,;=-._~")
        fields = [
            f"GET {path} HTTP/1.1",
            f"Host: {_authority(host, port)}",
            "Connection: Upgrade",
            "Upgrade: websocket",
            "Sec-WebSocket-Version: 13",
            f"Sec-WebSocket-Key: {key}",
        ]
        if compression:
            fields.append("Sec-WebSocket-Extensions: permessage-deflate")
        reserved = {"host", "connection", "upgrade", "proxy-authorization"}
        for name, value in headers.items():
            if name.lower() in reserved or name.lower().startswith(
                "sec-websocket-"
            ):
                message = f"Reserved WebSocket handshake header: {name}"
                raise ValueError(message)
            if (
                not name
                or any(character in name for character in "\r\n: ")
                or any(character in value for character in "\r\n")
            ):
                message = "Invalid WebSocket handshake header"
                raise ValueError(message)
            fields.append(f"{name}: {value}")
        peer.settimeout(_remaining(deadline))
        peer.sendall(("\r\n".join(fields) + "\r\n\r\n").encode("latin-1"))
        status, response_headers, tail = _read_headers(peer, deadline)
        if status != 101:
            raise WebSocketUpgradeError(status, response_headers)
        if _single_header(response_headers, "Upgrade").lower() != "websocket":
            message = "Invalid WebSocket Upgrade header"
            raise WebSocketProtocolError(message)
        connection_tokens = ",".join(
            response_headers.get_all("Connection", [])
        ).lower()
        if "upgrade" not in {
            value.strip() for value in connection_tokens.split(",")
        }:
            message = "WebSocket upgrade response lacks Connection: Upgrade"
            raise WebSocketProtocolError(message)
        expected = base64.b64encode(
            hashlib.sha1(
                (key + WEBSOCKET_ACCEPT_GUID).encode("ascii"),
                usedforsecurity=False,
            ).digest()
        ).decode("ascii")
        if _single_header(response_headers, "Sec-WebSocket-Accept") != expected:
            message = "Invalid WebSocket accept key"
            raise WebSocketProtocolError(message)
        if response_headers.get_all("Sec-WebSocket-Protocol", []):
            message = "Server selected an unoffered WebSocket subprotocol"
            raise WebSocketProtocolError(message)
        parameters = _deflate_parameters(response_headers, compression)
        peer.settimeout(0)
        return WebSocketConnection(
            peer,
            response_headers,
            tail,
            close_timeout=close_timeout,
            max_message_bytes=max_message_bytes,
            parameters=parameters,
            compression_level=compression_level,
        )
    except BaseException:
        peer.close()
        raise


class WebSocketConnection:
    def __init__(
        self,
        peer,
        headers,
        buffered,
        *,
        close_timeout,
        max_message_bytes,
        parameters,
        compression_level,
    ):
        self.headers = headers
        self.negotiated_extensions = (
            ", ".join(headers.get_all("Sec-WebSocket-Extensions", [])) or "none"
        )
        self._socket = peer
        self._buffer = bytearray(buffered)
        self._close_timeout = close_timeout
        self._max_bytes = max_message_bytes
        self._parameters = parameters
        self._compression_level = compression_level
        self._compressor = None
        self._decompressor = None
        self._send_lock = threading.Lock()
        self._io_lock = threading.Lock()
        self._condition = threading.Condition()
        self._messages = deque()
        self._open = True
        self._error = None
        self._reader = threading.Thread(
            target=self._receive_messages,
            name=f"websocket-reader-{peer.fileno()}",
            daemon=True,
        )
        self._reader.start()

    @property
    def is_open(self):
        with self._condition:
            return self._open

    def abort(self):
        with self._condition:
            self._open = False
            self._condition.notify_all()
        with suppress(OSError):
            self._socket.shutdown(socket.SHUT_RDWR)
        self._socket.close()

    def close(self):
        with shutdown_step(self._reader.name):
            if self.is_open:
                with suppress(OSError, RuntimeError):
                    self._send_frame(
                        8,
                        struct.pack("!H", 1000),
                        compressed=False,
                        deadline=time.monotonic() + self._close_timeout,
                    )
            self.abort()
            if threading.current_thread() is not self._reader:
                self._reader.join(timeout=self._close_timeout)
                if self._reader.is_alive():
                    log.warning(
                        "WebSocket reader did not exit name=%r timeout=%s",
                        self._reader.name,
                        self._close_timeout,
                    )

    def send(self, text, *, timeout):
        data = text.encode("utf-8")
        deadline = time.monotonic() + timeout
        if not self._send_lock.acquire(timeout=_remaining(deadline)):
            message = "Timed out waiting to send a WebSocket message"
            raise TimeoutError(message)
        try:
            compressed = self._parameters is not None
            if compressed:
                if self._compressor is None:
                    self._compressor = zlib.compressobj(
                        self._compression_level, zlib.DEFLATED, -15
                    )
                data = self._compressor.compress(data) + self._compressor.flush(
                    zlib.Z_SYNC_FLUSH
                )
                if not data.endswith(WEBSOCKET_DEFLATE_TRAILER):
                    message = "Invalid local deflate flush"
                    raise WebSocketProtocolError(message)
                data = data[:-4]
                if self._parameters.get("client_no_context_takeover"):
                    self._compressor = None
            self._write_frame(1, data, compressed, deadline)
        except BaseException:
            self.abort()
            raise
        finally:
            self._send_lock.release()

    def recv(self, *, timeout):
        deadline = time.monotonic() + timeout
        with self._condition:
            while not self._messages:
                if not self._open:
                    if self._error is not None:
                        raise self._error
                    message = "WebSocket connection is closed"
                    raise ConnectionClosed(message)
                self._condition.wait(timeout=_remaining(deadline))
            data = self._messages.popleft()
            self._condition.notify_all()
            return data

    def _wait(self, reading, deadline):
        while True:
            if not self.is_open:
                message = "WebSocket connection is closed"
                raise ConnectionClosed(message)
            if deadline is not None:
                remaining = _remaining(deadline)
            else:
                remaining = self._close_timeout
            readable, writable, exceptional = select.select(
                [self._socket] if reading else [],
                [] if reading else [self._socket],
                [self._socket],
                remaining,
            )
            if exceptional:
                message = "WebSocket socket failed"
                raise ConnectionClosed(message)
            if readable or writable:
                return

    def _read_exact(self, size):
        while len(self._buffer) < size:
            try:
                with self._io_lock:
                    part = self._socket.recv(
                        min(65536, size - len(self._buffer))
                    )
            except ssl.SSLWantWriteError:
                self._wait(reading=False, deadline=None)
                continue
            except BlockingIOError, ssl.SSLWantReadError:
                self._wait(reading=True, deadline=None)
                continue
            if not part:
                message = (
                    "WebSocket peer closed the connection without a Close frame"
                )
                raise ConnectionClosed(message)
            self._buffer.extend(part)
        result = bytes(self._buffer[:size])
        del self._buffer[:size]
        return result

    def _write(self, data, deadline):
        view = memoryview(data)
        while view:
            try:
                with self._io_lock:
                    size = self._socket.send(view)
            except ssl.SSLWantReadError:
                self._wait(reading=True, deadline=deadline)
                continue
            except BlockingIOError, ssl.SSLWantWriteError:
                self._wait(reading=False, deadline=deadline)
                continue
            if not size:
                message = "WebSocket peer closed during send"
                raise ConnectionClosed(message)
            view = view[size:]

    def _write_frame(self, opcode, data, compressed, deadline):
        first = 0x80 | opcode | (0x40 if compressed else 0)
        size = len(data)
        if size < 126:
            head = bytes((first, 0x80 | size))
        elif size < 65536:
            head = bytes((first, 0x80 | 126)) + struct.pack("!H", size)
        else:
            head = bytes((first, 0x80 | 127)) + struct.pack("!Q", size)
        mask = os.urandom(4)
        masked = bytes(
            value ^ mask[index % 4] for index, value in enumerate(data)
        )
        self._write(head + mask + masked, deadline)

    def _send_frame(self, opcode, data, compressed, deadline):
        if not self._send_lock.acquire(timeout=_remaining(deadline)):
            message = "Timed out waiting for WebSocket control write"
            raise TimeoutError(message)
        try:
            self._write_frame(opcode, data, compressed, deadline)
        finally:
            self._send_lock.release()

    def _frame(self):
        first, second = self._read_exact(2)
        opcode = first & 15
        final = bool(first & 0x80)
        compressed = bool(first & 0x40)
        if first & 0x30 or second & 0x80 or opcode not in {0, 1, 2, 8, 9, 10}:
            message = "Invalid server WebSocket frame flags"
            raise WebSocketProtocolError(message)
        size = second & 127
        if size == 126:
            size = struct.unpack("!H", self._read_exact(2))[0]
            if size < 126:
                message = "Non-minimal WebSocket frame length"
                raise WebSocketProtocolError(message)
        elif size == 127:
            size = struct.unpack("!Q", self._read_exact(8))[0]
            if size < 65536 or size >= 2**63:
                message = "Invalid WebSocket frame length"
                raise WebSocketProtocolError(message)
        if opcode >= 8 and (not final or compressed or size > 125):
            message = "Invalid WebSocket control frame"
            raise WebSocketProtocolError(message)
        if size > self._max_bytes:
            message = "WebSocket frame exceeds configured message size"
            raise WebSocketProtocolError(message, 1009)
        return opcode, final, compressed, self._read_exact(size)

    def _inflate(self, data, remaining):
        decompressor = self._decompressor
        if decompressor is None:
            message = "WebSocket deflate state is not initialized"
            raise WebSocketProtocolError(message)
        decoded = decompressor.decompress(data, remaining + 1)
        if len(decoded) > remaining or decompressor.unconsumed_tail:
            message = "Decompressed WebSocket message exceeds configured size"
            raise WebSocketProtocolError(message, 1009)
        if decompressor.unused_data or decompressor.eof:
            message = "Unexpected end of WebSocket deflate stream"
            raise WebSocketProtocolError(message)
        return decoded

    def _receive_messages(self):
        try:
            self._receive_loop()
        except BaseException as error:
            with self._condition:
                self._error = error
            if isinstance(error, WebSocketProtocolError):
                with suppress(OSError, RuntimeError):
                    self._send_frame(
                        8,
                        struct.pack("!H", error.code),
                        compressed=False,
                        deadline=time.monotonic() + self._close_timeout,
                    )
        finally:
            self.abort()
            log.info("WebSocket reader exited name=%r", self._reader.name)

    def _receive_loop(self):
        message_opcode = None
        compressed_message = False
        encoded_size = 0
        message = bytearray()
        while self.is_open:
            opcode, final, compressed, data = self._frame()
            if opcode == 8:
                code, reason = _parse_close(data)
                text = "WebSocket peer closed the connection"
                closed = ConnectionClosed(
                    text,
                    close_code=code,
                    close_reason=reason,
                    close_received=True,
                )
                # Echo failures must not replace the peer's close diagnostics.
                with suppress(OSError, ConnectionClosed):
                    self._send_frame(
                        8,
                        data,
                        compressed=False,
                        deadline=time.monotonic() + self._close_timeout,
                    )
                raise closed
            if opcode == 9:
                self._send_frame(
                    10,
                    data,
                    compressed=False,
                    deadline=time.monotonic() + self._close_timeout,
                )
                continue
            if opcode == 10:
                continue
            if opcode == 0:
                if message_opcode is None or compressed:
                    text = "Invalid continuation WebSocket frame"
                    raise WebSocketProtocolError(text)
            else:
                if message_opcode is not None or (
                    compressed and self._parameters is None
                ):
                    text = "Invalid initial WebSocket message frame"
                    raise WebSocketProtocolError(text)
                message_opcode = opcode
                compressed_message = compressed
                if compressed and self._decompressor is None:
                    self._decompressor = zlib.decompressobj(
                        -self._parameters.get("server_max_window_bits", 15)
                    )
            encoded_size += len(data)
            if encoded_size > self._max_bytes:
                text = "Compressed WebSocket message exceeds configured size"
                raise WebSocketProtocolError(text, 1009)
            if compressed_message:
                message.extend(
                    self._inflate(data, self._max_bytes - len(message))
                )
                if final:
                    message.extend(
                        self._inflate(
                            WEBSOCKET_DEFLATE_TRAILER,
                            self._max_bytes - len(message),
                        )
                    )
            else:
                message.extend(data)
            if not final:
                continue
            if message_opcode == 1:
                try:
                    value = message.decode("utf-8")
                except UnicodeDecodeError as error:
                    text = "WebSocket text contains invalid UTF-8"
                    raise WebSocketProtocolError(text, 1007) from error
            else:
                value = bytes(message)
            with self._condition:
                while self._open and self._messages:
                    self._condition.wait(timeout=self._close_timeout)
                if not self._open:
                    return
                self._messages.append(value)
                self._condition.notify_all()
            if compressed_message and self._parameters.get(
                "server_no_context_takeover"
            ):
                self._decompressor = None
            message_opcode = None
            compressed_message = False
            encoded_size = 0
            message.clear()


def _parse_close(data):
    if len(data) == 1:
        message = "Invalid WebSocket close payload"
        raise WebSocketProtocolError(message)
    if not data:
        return None, None
    code = struct.unpack("!H", data[:2])[0]
    if code not in WEBSOCKET_CLOSE_CODES and not 3000 <= code <= 4999:
        message = "Invalid WebSocket close code"
        raise WebSocketProtocolError(message)
    try:
        reason = data[2:].decode("utf-8")
    except UnicodeDecodeError as error:
        message = "Invalid WebSocket close reason UTF-8"
        raise WebSocketProtocolError(message, 1007) from error
    return code, reason
