"""Authenticated loopback connection to the TermGrid agent host."""
import json
import socket
import struct
import threading
import time

MAX_FRAME = 1024 * 1024

_SAFE_EXCEPTION_TYPES = (RuntimeError, ValueError, TypeError, TimeoutError, OSError, ConnectionError, BrokenPipeError)


def prompt_delivery_diagnostic(exc):
    # Keep exception messages out of the wrapper output.
    kind = type(exc)
    return 'injection', 'unknown', kind.__name__ if kind in _SAFE_EXCEPTION_TYPES else 'Exception'


def _recv_exact(sock, size, deadline=None):
    result = bytearray()
    while len(result) < size:
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError('bridge handshake timed out')
            sock.settimeout(remaining)
        data = sock.recv(size - len(result))
        if not data:
            raise ConnectionError('bridge connection closed')
        result.extend(data)
    return bytes(result)


def send_frame(sock, value):
    data = json.dumps(value, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    if len(data) > MAX_FRAME:
        raise ValueError('bridge frame exceeds limit')
    sock.sendall(struct.pack('!I', len(data)) + data)


def receive_frame(sock, *, deadline=None):
    length = struct.unpack('!I', _recv_exact(sock, 4, deadline))[0]
    if length > MAX_FRAME:
        raise ValueError('bridge frame exceeds limit')
    result = json.loads(_recv_exact(sock, length, deadline))
    if not isinstance(result, dict):
        raise ValueError('bridge frame must be an object')
    return result


class BridgeClient:
    def __init__(self, port, token):
        self.port, self.token = port, token
        self.lock = threading.Lock()
        self.socket = None
        self._connect(deadline=time.monotonic() + 5)

    def _connect(self, timeout=5, *, deadline=None):
        sock = socket.create_connection(('127.0.0.1', self.port), timeout=timeout)
        try:
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError('bridge handshake timed out')
                sock.settimeout(remaining)
            send_frame(sock, {'type': 'hello', 'token': self.token})
            if receive_frame(sock, deadline=deadline) != {'type': 'ready'}:
                raise ConnectionError('bridge authentication failed')
        except Exception:
            sock.close()
            raise
        self.socket = sock

    def close(self):
        if self.socket:
            self.socket.close()
            self.socket = None
