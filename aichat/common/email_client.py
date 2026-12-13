"""Transport-neutral MIME construction and authenticated SMTP delivery."""

from dataclasses import dataclass
from email import policy
from email.message import EmailMessage
import smtplib
import ssl


@dataclass(frozen=True)
class MailAttachment:
    filename: str
    content: bytes
    media_type: str


def build_email(sender, recipient, subject, text, html=None, *, attachments=(), headers=None):
    """Make a plain-text or multipart email with regular file attachments."""
    message = EmailMessage(policy=policy.SMTP)
    message["From"] = sender
    message["To"] = recipient
    message["Subject"] = subject
    for name, value in (headers or {}).items():
        message[name] = value
    message.set_content(text)
    if html:
        message.add_alternative(html, subtype="html")
    for attachment in attachments:
        if not attachment.filename or any(char in attachment.filename for char in "\r\n/\\"):
            raise ValueError("An attachment needs a safe filename")
        main, sub = attachment.media_type.split("/", 1)
        message.add_attachment(attachment.content, maintype=main, subtype=sub, filename=attachment.filename)
    return message


class SmtpClient:
    """Send a MIME message through implicit TLS or mandatory STARTTLS."""

    def __init__(self, host, port, *, implicit_tls=False, timeout=15):
        self.host = host
        self.port = port
        self.implicit_tls = implicit_tls
        self.timeout = timeout

    def send(self, message: EmailMessage, *, credentials: tuple[str, str] | None = None):
        context = ssl.create_default_context()
        if self.implicit_tls:
            connection = smtplib.SMTP_SSL(self.host, self.port, timeout=self.timeout, context=context)
        else:
            connection = smtplib.SMTP(self.host, self.port, timeout=self.timeout)
        with connection as smtp:
            if not self.implicit_tls:
                smtp.starttls(context=context)
            if credentials is not None:
                smtp.login(*credentials)
            return smtp.send_message(message)
