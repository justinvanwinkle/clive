import socket
import struct
import time
import zlib
from contextlib import contextmanager
from email.message import Message

import pytest

from clive.providers.websocket_wire import _read_headers
from clive.providers.websocket_wire import ConnectionClosed
from clive.providers.websocket_wire import WebSocketConnection
from clive.providers.websocket_wire import WebSocketProtocolError


@contextmanager
def connection_pair(*, parameters=None, limit=65536):
    client_socket, peer = socket.socketpair()
    client_socket.settimeout(0)
    peer.settimeout(2)
    client = WebSocketConnection(
        client_socket,
        Message(),
        b"",
        close_timeout=0.2,
        max_message_bytes=limit,
        parameters=parameters,
        compression_level=4,
    )
    try:
        yield client, peer
    finally:
        client.close()
        peer.close()


def frame(first, data):
    if len(data) < 126:
        return bytes((first, len(data))) + data
    return bytes((first, 126)) + struct.pack("!H", len(data)) + data


def read_exact(peer, size):
    result = bytearray()
    while len(result) < size:
        part = peer.recv(size - len(result))
        assert part
        result.extend(part)
    return bytes(result)


def client_frame(peer):
    first, second = read_exact(peer, 2)
    assert second & 0x80
    size = second & 127
    if size == 126:
        size = struct.unpack("!H", read_exact(peer, 2))[0]
    elif size == 127:
        size = struct.unpack("!Q", read_exact(peer, 8))[0]
    mask = read_exact(peer, 4)
    encoded = read_exact(peer, size)
    return first, bytes(
        value ^ mask[index % 4] for index, value in enumerate(encoded)
    )


def test_fragmented_utf8_and_ping_are_processed_independently():
    data = "hello 🌲".encode()
    with connection_pair() as (client, peer):
        peer.sendall(frame(0x01, data[:-2]) + frame(0x89, b"ping"))
        opcode, pong = client_frame(peer)
        assert opcode == 0x8A
        assert pong == b"ping"
        peer.sendall(frame(0x80, data[-2:]))
        assert client.recv(timeout=2) == "hello 🌲"


def test_peer_close_preserves_status_and_reason():
    with connection_pair() as (client, peer):
        peer.sendall(frame(0x88, struct.pack("!H", 1012) + b"service restart"))
        with pytest.raises(ConnectionClosed) as caught:
            client.recv(timeout=2)
        assert "1012" in str(caught.value)
        assert "service restart" in str(caught.value)
        assert caught.value.close_code == 1012
        assert caught.value.close_reason == "service restart"
        assert caught.value.close_received


def test_tcp_eof_is_distinct_from_a_websocket_close_frame():
    with connection_pair() as (client, peer):
        peer.shutdown(socket.SHUT_WR)
        with pytest.raises(ConnectionClosed) as caught:
            client.recv(timeout=2)
        assert "without a Close frame" in str(caught.value)
        assert caught.value.close_code is None
        assert not caught.value.close_received


def test_context_takeover_reuses_incoming_and_outgoing_history():
    compressor = zlib.compressobj(wbits=-15)
    decompressor = zlib.decompressobj(wbits=-15)
    data = "repeated content " * 100
    with connection_pair(parameters={}) as (client, peer):
        for _ in range(2):
            compressed = compressor.compress(data.encode()) + compressor.flush(
                zlib.Z_SYNC_FLUSH
            )
            peer.sendall(frame(0xC1, compressed[:-4]))
            assert client.recv(timeout=2) == data
            client.send(data, timeout=2)
            flags, encoded = client_frame(peer)
            assert flags == 0xC1
            assert (
                decompressor.decompress(encoded + b"\x00\x00\xff\xff").decode()
                == data
            )


@pytest.mark.parametrize(
    "encoded",
    [
        b"\x81\x80",  # A server must not mask frames.
        b"\x83\x00",  # Reserved data opcode.
        b"\x41\x00",  # Compression was not negotiated.
        b"\x09\x00",  # A control frame must not be fragmented.
        b"\x81\x01\xff",  # Text must be valid UTF-8.
        b"\x88\x02\x03\xed",  # Close code 1005 must not appear on wire.
        b"\x80\x00",  # No fragmented message is active.
    ],
)
def test_invalid_server_frames_fail_without_delivering_content(encoded):
    with connection_pair() as (client, peer):
        peer.sendall(encoded)
        with pytest.raises(WebSocketProtocolError):
            client.recv(timeout=2)


def test_compressed_payload_cannot_exceed_decoded_limit():
    compressor = zlib.compressobj(wbits=-15)
    compressed = compressor.compress(b"x" * 10000) + compressor.flush(
        zlib.Z_SYNC_FLUSH
    )
    with connection_pair(parameters={}, limit=100) as (client, peer):
        peer.sendall(frame(0xC1, compressed[:-4]))
        with pytest.raises(WebSocketProtocolError, match="size"):
            client.recv(timeout=2)


@pytest.mark.parametrize("version", [b"HTTP/1.0", b"HTTP/1.1"])
def test_proxy_connect_accepts_a_headerless_success(version):
    client, peer = socket.socketpair()
    with client, peer:
        peer.settimeout(2)
        peer.sendall(version + b" 200 Connection established\r\n\r\n")
        status, headers, tail = _read_headers(
            client, time.monotonic() + 2, allow_http10=True
        )
        assert status == 200
        assert not list(headers.items())
        assert tail == b""


def test_handshake_preserves_a_large_coalesced_frame():
    client, peer = socket.socketpair()
    first_frame = b"\x82\x7f" + struct.pack("!Q", 70000) + b"x" * 70000
    with client, peer:
        peer.settimeout(2)
        peer.sendall(
            b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n\r\n"
            + first_frame
        )
        status, headers, tail = _read_headers(client, time.monotonic() + 2)
        assert status == 101
        assert headers["Upgrade"] == "websocket"
        assert (
            tail + read_exact(client, len(first_frame) - len(tail))
            == first_frame
        )
