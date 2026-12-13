"""Private, room-bound TermGrid startup rules interface."""

import asyncio
from dataclasses import dataclass, field
import hashlib
import hmac
import logging
import os
from pathlib import Path
import re
import socket
import ssl
import sys
import time
import uuid

from dchatroom.server.rules_text import RuleTextError, StaleRulePreview
from dchatroom.server.system_event_producers import record_system_event

MAX_RULE_BYTES = 256 * 1024
TIMEOUT = 8
PROTOCOL = b"dchatroom-startup-rules/1 "
_OK = b"K"
_REJECTED = b"A"
_INVALID = b"I"
_STALE = b"S"
_WRITE_FAILED = b"W"
_AUDIT_FAILED = b"J"
log = logging.getLogger(__name__)

_DIAGNOSTICS = {
    _REJECTED: "Startup rules import authorization was rejected.",
    _INVALID: "Startup rules text or the existing rules list is invalid.",
    _STALE: "Active rules changed during startup import. Retry with the same input.",
    _WRITE_FAILED: "Startup rules could not be saved.",
    _AUDIT_FAILED: "Rules were accepted, but the room system event could not be saved.",
}


@dataclass(frozen=True)
class Binding:
    port: int
    fingerprint: str
    token: bytes = field(repr=False)


def room_binding(install: Path, data_dir: Path) -> tuple[Path, str]:
    target = "\0".join(os.path.normcase(str(path.resolve(strict=True))) for path in (install, data_dir))
    room = hashlib.sha256(target.encode("utf-8")).hexdigest()
    return install / "config" / "secrets" / "startup-rules" / room, room


def read_binding(folder: Path) -> Binding:
    with (folder / ".env").open("rb") as stream:
        contents = stream.read(1025)
    if len(contents) > 1024:
        raise ValueError("Invalid startup rules binding")
    fields = {}
    for line in contents.decode("ascii").splitlines():
        if not line or line.startswith("#"):
            continue
        key, sep, value = line.partition("=")
        if not sep or key in fields:
            raise ValueError("Invalid startup rules binding")
        fields[key] = value
    if fields.keys() != {"PORT", "CERT_SHA256", "IMPORT_TOKEN"}:
        raise ValueError("Invalid startup rules binding")
    port, fingerprint, token = (fields[key] for key in ("PORT", "CERT_SHA256", "IMPORT_TOKEN"))
    if (not re.fullmatch(r"[0-9]{1,5}", port) or not 1 <= int(port) <= 65535
            or not re.fullmatch(r"[0-9a-fA-F]{64}", fingerprint)
            or not re.fullmatch(r"[0-9a-f]{64}", token)):
        raise ValueError("Invalid startup rules binding")
    return Binding(int(port), fingerprint.lower(), token.encode("ascii"))


def apply_import(rule_store, message_store, text):
    try:
        preview = rule_store.preview_text(text)
        result = rule_store.apply_text(text, preview["epoch"], "TermGrid startup")
    except RuleTextError:
        return _INVALID
    except StaleRulePreview:
        return _STALE
    except OSError:
        return _WRITE_FAILED

    # The epoch check makes the preview counts match the accepted replacement.
    summary = preview["summary"]
    recorded = record_system_event(
        message_store, f"startup-rules:{uuid.uuid4()}", category="rules",
        action="startup_imported", actor="operator",
        rules_import=dict(epoch=result["epoch"], added=summary["added"],
                          removed=summary["archived"], changed=summary["changed"]),
    )
    return _OK if recorded else _AUDIT_FAILED


async def _serve_import(reader, writer, *, folder, room, initial, apply, ready):
    try:
        if not ready():
            return
        async with asyncio.timeout(TIMEOUT):
            writer.write(PROTOCOL + room.encode("ascii"))
            await writer.drain()
            token = await reader.readexactly(64)
            size = int.from_bytes(await reader.readexactly(4), "big")
            if not 0 < size <= MAX_RULE_BYTES:
                result = _INVALID
            else:
                payload = await reader.readexactly(size)
                try:
                    current = read_binding(folder)
                except (OSError, ValueError):
                    result = _REJECTED
                else:
                    if (current.port != initial.port or current.fingerprint != initial.fingerprint
                            or not hmac.compare_digest(token, current.token)):
                        result = _REJECTED
                    else:
                        try:
                            text = payload.decode("utf-8")
                        except UnicodeError:
                            result = _INVALID
                        else:
                            result = await asyncio.to_thread(apply, text)
            writer.write(result)
            await writer.drain()
    except (OSError, asyncio.IncompleteReadError):
        pass
    finally:
        writer.close()


async def start_listener(install: Path, data_dir: Path, apply, *, ready):
    try:
        folder, room = room_binding(install, data_dir)
        initial = read_binding(folder)
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        log.warning("Startup rules import disabled because its room binding is invalid.")
        return None

    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    try:
        tls.load_cert_chain(folder / "server.pem", folder / "server-key.pem", password=b"")
        return await asyncio.start_server(
            lambda reader, writer: _serve_import(
                reader, writer, folder=folder, room=room, initial=initial, apply=apply, ready=ready,
            ),
            "127.0.0.1", initial.port, ssl=tls,
            ssl_handshake_timeout=TIMEOUT, ssl_shutdown_timeout=TIMEOUT,
        )
    except (OSError, ValueError):
        log.warning("Startup rules import disabled because its local TLS listener could not start.")
        return None


def _read_exactly(connection, size, deadline):
    data = bytearray()
    while len(data) < size:
        connection.settimeout(max(0.001, deadline - time.monotonic()))
        chunk = connection.recv(size - len(data))
        if not chunk:
            raise ConnectionError("Incomplete startup rules response")
        data.extend(chunk)
    return bytes(data)


def send_import(binding: Binding, room: str, payload: bytes) -> bytes:
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    # The operator provisions an exact certificate pin for this room.
    tls.check_hostname = False
    tls.verify_mode = ssl.CERT_NONE
    deadline = time.monotonic() + TIMEOUT
    with socket.create_connection(("127.0.0.1", binding.port), timeout=TIMEOUT) as transport:
        transport.settimeout(max(0.001, deadline - time.monotonic()))
        with tls.wrap_socket(transport, server_hostname="localhost") as connection:
            fingerprint = hashlib.sha256(connection.getpeercert(binary_form=True)).hexdigest()
            if not hmac.compare_digest(fingerprint, binding.fingerprint):
                return _REJECTED
            greeting = PROTOCOL + room.encode("ascii")
            if _read_exactly(connection, len(greeting), deadline) != greeting:
                return _REJECTED
            connection.settimeout(max(0.001, deadline - time.monotonic()))
            connection.sendall(binding.token + len(payload).to_bytes(4, "big") + payload)
            return _read_exactly(connection, 1, deadline)


def import_cli(install: Path, data_dir: str | None, source) -> int:
    path = Path(data_dir) if data_dir else None
    if path is None or not path.is_absolute() or not path.is_dir():
        print("Startup rules import requires an absolute, existing --data-dir.", file=sys.stderr)
        return 1
    try:
        folder, room = room_binding(install, path)
    except (OSError, ValueError):
        print("Startup rules import could not resolve the room binding.", file=sys.stderr)
        return 1
    try:
        binding = read_binding(folder)
    except (OSError, ValueError):
        print(f"Startup rules room binding is missing or invalid at {folder / '.env'}.", file=sys.stderr)
        return 1
    try:
        payload = source.read(MAX_RULE_BYTES + 1)
    except OSError:
        print("Startup rules import could not read stdin.", file=sys.stderr)
        return 1
    if not 0 < len(payload) <= MAX_RULE_BYTES:
        print("Startup rules input is empty or exceeds the byte limit.", file=sys.stderr)
        return 1
    try:
        result = send_import(binding, room, payload)
    except (OSError, ValueError):
        print("No confirmed startup rules result from the target room. The outcome may be unknown.",
              file=sys.stderr)
        return 1
    if result == _OK:
        return 0
    print(_DIAGNOSTICS.get(result, "Unknown startup rules response from the target room."), file=sys.stderr)
    return 2 if result == _AUDIT_FAILED else 1
