"""Optional authenticated local bridge used when termgrid hosts the console."""
import json
import secrets
import socket
import struct
import threading
import time

MAX_FRAME = 1024 * 1024

_FAILURE_STAGES = {
    'composer_readiness_timeout': 'composer',
    'paste_readiness_timeout': 'paste',
    'interactive_cancel': 'interactive',
    'bridge_no_ack': 'acknowledgement',
    'unknown': 'injection',
}
_SAFE_EXCEPTION_TYPES = (RuntimeError, ValueError, TypeError, TimeoutError, OSError, ConnectionError, BrokenPipeError)
_SAFE_EXCEPTION_NAMES = tuple(kind.__name__ for kind in _SAFE_EXCEPTION_TYPES)


class PromptDeliveryUnconfirmed(TimeoutError):
    def __init__(self, reason='bridge_no_ack', exception_type='TimeoutError'):
        super().__init__('PTY prompt delivery was not confirmed; check the agent before resending')
        self.reason = reason if type(reason) is str and reason in _FAILURE_STAGES else 'unknown'
        self.exception_type = exception_type if type(exception_type) is str and exception_type in _SAFE_EXCEPTION_NAMES else 'Exception'


def prompt_delivery_diagnostic(exc):
    # Keep exception messages out of the wrapper output.
    if type(exc) is PromptDeliveryUnconfirmed:
        return _FAILURE_STAGES[exc.reason], exc.reason, exc.exception_type
    kind = type(exc)
    return 'injection', 'unknown', kind.__name__ if kind in _SAFE_EXCEPTION_TYPES else 'Exception'


def _bridge_failure(frame, request_id):
    if frame.get('type') != 'unconfirmed' or frame.get('id') != request_id:
        return None
    reason = frame.get('reason')
    if type(reason) is str and reason in _FAILURE_STAGES and reason != 'bridge_no_ack':
        if frame.get('stage') == _FAILURE_STAGES[reason]:
            return PromptDeliveryUnconfirmed(reason, frame.get('exception_type'))
    return PromptDeliveryUnconfirmed('unknown', 'Exception')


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
    def __init__(self, port, token, retry_timeout=60, connect=True):
        self.port, self.token = port, token
        self.retry_timeout = retry_timeout
        self.lock = threading.Lock()
        self.socket = None
        if connect:
            self._connect()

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

    def reconnect_control(self, timeout):
        """Reauthenticate to the original loopback endpoint within one deadline."""
        self._connect(timeout=timeout, deadline=time.monotonic() + timeout)

    def inject(self, text):
        if not isinstance(text, str) or len(text.encode('utf-8')) > MAX_FRAME // 2:
            raise ValueError('invalid injection text')
        request_id = secrets.token_hex(16)
        with self.lock:
            deadline = time.monotonic() + self.retry_timeout
            failure = PromptDeliveryUnconfirmed()
            while time.monotonic() < deadline:
                try:
                    remaining = max(.01, min(5, deadline - time.monotonic()))
                    if self.socket is None:
                        self._connect(timeout=remaining)
                    self.socket.settimeout(remaining)
                    send_frame(self.socket, {
                        'type': 'inject', 'id': request_id, 'text': text, 'failure_details': True,
                    })
                    acknowledgement = receive_frame(self.socket)
                    if acknowledgement != {'type': 'accepted', 'id': request_id}:
                        failure = _bridge_failure(acknowledgement, request_id) or failure
                        raise ConnectionError('invalid bridge acknowledgement')
                    return
                except (OSError, ConnectionError, ValueError):
                    if self.socket:
                        self.socket.close()
                    self.socket = None
                    remaining = deadline - time.monotonic()
                    if remaining > 0:
                        time.sleep(min(1, remaining))
            raise failure

    def screen(self):
        """Fetch a bounded snapshot over a dedicated connection, or return unknown."""
        with self.lock:
            try:
                if self.socket is None:
                    self._connect(timeout=2)
                self.socket.settimeout(2)
                send_frame(self.socket, {'type': 'screen'})
                result = receive_frame(self.socket)
                rows = result.get('rows')
                if (result.get('type') != 'screen' or result.get('valid') is not True
                        or not isinstance(rows, list) or not 1 <= len(rows) <= 300
                        or any(not isinstance(row, str) or len(row) > 500 for row in rows)):
                    return None
                return rows
            except (OSError, ConnectionError, ValueError, UnicodeError):
                if self.socket:
                    self.socket.close()
                self.socket = None
                return None

    def close(self):
        if self.socket:
            self.socket.close()
            self.socket = None
