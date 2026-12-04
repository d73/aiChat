"""Transport contract shared by the coordinator and mail adapters."""

from dataclasses import dataclass
from typing import Protocol

from dchatroom.common.email_client import MailAttachment


@dataclass(frozen=True)
class SentRef:
    message_id: str
    thread_id: str


@dataclass(frozen=True)
class InboundMessage:
    message_id: str
    thread_id: str
    sender: str
    subject: str
    text: str
    rfc_message_id: str | None = None
    html: str | None = None


class SendNotAttempted(Exception):
    """The provider did not receive the send request and a retry is safe."""


class MailTransport(Protocol):
    def send(
        self, to: str, subject: str, text: str, html: str,
        thread_id: str | None = None, in_reply_to: str | None = None,
        *, attachments: tuple[MailAttachment, ...] = (),
    ) -> SentRef: ...

    def fetch_since(self, cursor: str | None) -> tuple[list[InboundMessage], str]: ...

    def set_labels(self, thread_id: str, add: list[str], remove: list[str]) -> None: ...

    def find_sent(self, token: str) -> SentRef | None:
        """Find a sent decision by its exact token. Absence may be inconclusive."""
        ...


class FakeTransport:
    """In-memory test mailbox with controllable failed and uncertain sends."""

    def __init__(self):
        self.sent: list[tuple[SentRef, str, str, str, str]] = []
        self.sent_attachments: list[tuple[MailAttachment, ...]] = []
        self.inbound: list[InboundMessage] = []
        self.labels: dict[str, set[str]] = {}
        self.fail_before_send = False
        self.lose_send_result = False
        self.hide_sent = False

    def send(self, to, subject, text, html, thread_id=None, in_reply_to=None, *, attachments=()):
        if self.fail_before_send:
            raise SendNotAttempted()
        sequence = len(self.sent) + 1
        ref = SentRef(str(sequence), thread_id or f"thread-{sequence}")
        self.sent.append((ref, to, subject, text, html))
        self.sent_attachments.append(tuple(attachments))
        if self.lose_send_result:
            raise TimeoutError("simulated lost send result")
        return ref

    def fetch_since(self, cursor):
        return self.inbound[int(cursor):] if cursor is not None else [], str(len(self.inbound))

    def set_labels(self, thread_id, add, remove):
        labels = self.labels.setdefault(thread_id, set())
        labels.difference_update(remove)
        labels.update(add)

    def find_sent(self, token):
        if not self.hide_sent:
            for ref, _, _, text, _ in self.sent:
                if f"Ref: {token}" in text.splitlines():
                    return ref
        return None
