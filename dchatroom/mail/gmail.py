"""Gmail REST transport for decision mail."""

import base64
import json
import logging
import re
import time
from dataclasses import dataclass, field
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from email.utils import parseaddr
from math import ceil
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import quote

import httpx

from dchatroom.common.config_loader import GMAIL_CREDENTIALS, config_file
from dchatroom.common.email_client import build_email
from dchatroom.paths import INSTALL_ROOT

if TYPE_CHECKING:
    from .transport import InboundMessage, SentRef

log = logging.getLogger(__name__)
GMAIL_SCOPE = "https://www.googleapis.com/auth/gmail.modify"
TOKEN_URL = "https://oauth2.googleapis.com/token"
GMAIL_API = "https://gmail.googleapis.com/gmail/v1/users/me"
CREDENTIAL_KEYS = ("GMAIL_ADDRESS", "GMAIL_CLIENT_ID", "GMAIL_CLIENT_SECRET", "GMAIL_REFRESH_TOKEN")
DECISION_PENDING = "dChatroom/Decision-Pending"
DECISION_RESOLVED = "dChatroom/Decision-Resolved"
_OWNER_HEADER = "X-dChatroom-Decision-Mail"
_TOKEN_HEADER = "X-dChatroom-Decision-Ref"
_REF = re.compile(r"(?im)^\s*Ref:[ \t]*(D[0-9]+-[a-zA-Z0-9_-]+)[ \t]*$")
_MESSAGE_ID = re.compile(r"<[^<>\s]+>")


class GmailError(RuntimeError):
    """Gmail operation failed. Error text omits provider response content."""

    def __init__(self, operation: str, status: int | None = None):
        self.status = status
        detail = f"HTTP {status}" if status is not None else "transport or response error"
        super().__init__(f"Gmail {operation} failed ({detail})")


@dataclass(frozen=True)
class GmailCredentials:
    address: str = field(repr=False)
    client_id: str = field(repr=False)
    client_secret: str = field(repr=False)
    refresh_token: str = field(repr=False)


def credential_path(root: Path = INSTALL_ROOT) -> Path:
    return config_file(root, GMAIL_CREDENTIALS)


def read_credentials_file(path: Path) -> dict[str, str]:
    """Read only recognized KEY=VALUE settings from the specified file."""
    return parse_credentials(path.read_bytes())


def parse_credentials(data: bytes) -> dict[str, str]:
    """Parse the recognized settings from a credential snapshot."""
    values = {}
    for line in data.decode("utf-8-sig").splitlines():
        key, sep, value = line.strip().partition("=")
        if sep and key in CREDENTIAL_KEYS:
            if key in values:
                raise ValueError("Duplicate Gmail credential setting")
            values[key] = value.strip()
    return values


def load_credentials(path: Path | None = None) -> GmailCredentials | None:
    path = credential_path() if path is None else Path(path)
    try:
        values = read_credentials_file(path)
    except (OSError, ValueError):
        log.warning("Decision email disabled. Gmail credentials could not be read from %s", path)
        return None
    if any(not values.get(key) for key in CREDENTIAL_KEYS):
        log.warning("Decision email disabled. Gmail credentials are incomplete in %s", path)
        return None
    address = values["GMAIL_ADDRESS"]
    if parseaddr(address)[1] != address or "@" not in address:
        log.warning("Decision email disabled. Gmail address is invalid in %s", path)
        return None
    return GmailCredentials(*(values[key] for key in CREDENTIAL_KEYS))


class GmailTransport:
    """Synchronous adapter intended for the coordinator's background worker."""

    def __init__(
        self, credentials: GmailCredentials, *, client: httpx.Client | None = None, clock=time.time,
    ):
        self.credentials = credentials
        self.address = credentials.address
        self._client = client if client is not None else httpx.Client(timeout=15, trust_env=False)
        self._owns_client = client is None
        self._clock = clock
        self._access_token = ""
        self._access_until = 0.0

    @classmethod
    def from_file(cls, path: Path | None = None, **kwargs):
        credentials = load_credentials(path)
        return cls(credentials, **kwargs) if credentials is not None else None

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def _refresh(self) -> None:
        now = self._clock()
        if self._access_token and now < self._access_until:
            return
        try:
            response = self._client.post(TOKEN_URL, data={
                "grant_type": "refresh_token",
                "client_id": self.credentials.client_id,
                "client_secret": self.credentials.client_secret,
                "refresh_token": self.credentials.refresh_token,
            })
            if response.is_error:
                raise GmailError("authorization", response.status_code)
            token = response.json()
            access_token = token["access_token"]
            if not isinstance(access_token, str) or not access_token:
                raise GmailError("authorization")
            profile = self._client.get(
                GMAIL_API + "/profile", headers={"Authorization": f"Bearer {access_token}"},
            )
            if profile.is_error:
                raise GmailError("account verification", profile.status_code)
            if profile.json().get("emailAddress", "").casefold() != self.address.casefold():
                raise GmailError("account verification")
            self._access_until = now + max(0, int(token.get("expires_in", 3600)) - 60)
            self._access_token = access_token
        except (httpx.HTTPError, KeyError, TypeError, ValueError):
            raise GmailError("authorization") from None

    def _request(self, method: str, path: str, *, sending=False, **kwargs) -> dict:
        try:
            self._refresh()
        except GmailError as exc:
            if sending:
                from .transport import SendNotAttempted

                raise SendNotAttempted(str(exc)) from None
            raise
        try:
            response = self._client.request(
                method, GMAIL_API + path, headers={"Authorization": f"Bearer {self._access_token}"}, **kwargs,
            )
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
            if sending:
                from .transport import SendNotAttempted

                raise SendNotAttempted("Gmail connection unavailable before send") from None
            raise GmailError("request") from None
        except httpx.HTTPError:
            raise GmailError("request") from None
        if response.status_code == 401:
            self._access_until = 0.0
        if response.is_error:
            if sending and response.status_code in (400, 401, 403, 404):
                from .transport import SendNotAttempted

                raise SendNotAttempted(f"Gmail rejected the send (HTTP {response.status_code})")
            raise GmailError("request", response.status_code)
        try:
            return response.json()
        except ValueError:
            raise GmailError("response") from None

    def _pages(self, path: str, params: dict):
        while True:
            page = self._request("GET", path, params=params)
            yield page
            next_page = page.get("nextPageToken")
            if not next_page:
                return
            params = {**params, "pageToken": next_page}

    def _get_message(self, message_id: str) -> dict | None:
        try:
            return self._request("GET", f"/messages/{quote(message_id, safe='')}", params={"format": "raw"})
        except GmailError as exc:
            if exc.status == 404:
                return None
            raise

    @staticmethod
    def _mime(raw: dict) -> EmailMessage:
        data = raw.get("raw", "")
        try:
            return BytesParser(policy=policy.default).parsebytes(base64.urlsafe_b64decode(data + "=" * (-len(data) % 4)))
        except (ValueError, TypeError):
            raise GmailError("MIME decode") from None

    @staticmethod
    def _body(message: EmailMessage, subtype: str) -> str:
        part = message.get_body(preferencelist=(subtype,))
        if part is None:
            return ""
        try:
            content = part.get_content()
        except (LookupError, ValueError):
            return ""
        return content if isinstance(content, str) else ""

    def _account_sent(self, raw: dict, message: EmailMessage) -> bool:
        sender = parseaddr(str(message.get("From", "")))[1]
        return "SENT" in raw.get("labelIds", ()) and sender.casefold() == self.address.casefold()

    def send(self, to, subject, text, html, thread_id=None, in_reply_to=None, *, attachments=()) -> "SentRef":
        from .transport import SendNotAttempted, SentRef

        try:
            headers = {_OWNER_HEADER: "reply" if thread_id else "request"}
            if thread_id:
                parent_id = in_reply_to or ""
                if not _MESSAGE_ID.fullmatch(parent_id) and parent_id:
                    parent = self._get_message(parent_id)
                    parent_id = str(self._mime(parent).get("Message-ID", "")) if parent else ""
                if not _MESSAGE_ID.fullmatch(parent_id):
                    raise SendNotAttempted("Gmail reply requires a valid parent Message-ID")
                headers.update({"In-Reply-To": parent_id, "References": parent_id})
            else:
                refs = _REF.findall(text)
                if refs:
                    headers[_TOKEN_HEADER] = refs[-1]
            message = build_email(self.address, to, subject, text, html, attachments=attachments, headers=headers)
            raw = base64.urlsafe_b64encode(message.as_bytes()).decode("ascii")
        except (GmailError, TypeError, ValueError):
            raise SendNotAttempted("Gmail message could not be prepared") from None
        payload = {"raw": raw}
        if thread_id:
            payload["threadId"] = thread_id
        result = self._request("POST", "/messages/send", json=payload, sending=True)
        try:
            return SentRef(result["id"], result["threadId"])
        except KeyError:
            raise GmailError("send result") from None

    def _list_sent(self, query: str):
        for page in self._pages("/messages", {"labelIds": "SENT", "q": query}):
            yield from (record["id"] for record in page.get("messages", ()))

    def _profile_history(self) -> str:
        profile = self._request("GET", "/profile")
        if profile.get("emailAddress", "").casefold() != self.address.casefold():
            raise GmailError("account verification")
        return profile["historyId"]

    def fetch_since(self, cursor: str | None) -> "tuple[list[InboundMessage], str]":
        from .transport import InboundMessage

        started_at = self._clock()
        if cursor is None:
            return [], json.dumps([self._profile_history(), started_at])

        history_id, since = json.loads(cursor)
        ids = []
        latest_id = history_id
        try:
            for page in self._pages("/history", {
                "startHistoryId": history_id, "labelId": "SENT", "historyTypes": "messageAdded",
            }):
                latest_id = page["historyId"]
                for event in page.get("history", ()):
                    ids.extend(item["message"]["id"] for item in event.get("messagesAdded", ()))
        except GmailError as exc:
            if exc.status != 404:
                raise
            # Checkpoint before listing. Changes during recovery can be replayed safely.
            latest_id = self._profile_history()
            after = max(0, int(since) - 1, int(started_at) - 7 * 86400)
            days = max(1, ceil((started_at - after) / 86400) + 1)
            ids = list(self._list_sent(f"newer_than:{days}d after:{after}"))

        messages = []
        for message_id in dict.fromkeys(ids):
            raw = self._get_message(message_id)
            if raw is None or "SENT" not in raw.get("labelIds", ()):
                continue
            mime = self._mime(raw)
            if mime.get(_OWNER_HEADER) or not self._account_sent(raw, mime):
                continue
            message = InboundMessage(
                message_id, raw["threadId"], parseaddr(str(mime.get("From", "")))[1],
                str(mime.get("Subject", "")), self._body(mime, "plain"),
                str(mime["Message-ID"]) if mime.get("Message-ID") else None,
                self._body(mime, "html") or None,
            )
            messages.append((int(raw.get("internalDate", 0)), message))
        messages.sort(key=lambda item: item[0])
        return [message for _, message in messages], json.dumps([latest_id, started_at])

    def find_sent(self, token: str) -> "SentRef | None":
        from .transport import SentRef

        if not re.fullmatch(r"D[0-9]+-[a-zA-Z0-9_-]+", token):
            raise ValueError("Invalid decision mail reference")
        # Use the public decision ID in the search URL. Verify the private
        # reference against the original request header instead of logging it.
        ref = token.split("-", 1)[0]
        for message_id in self._list_sent(f"subject:{ref}"):
            raw = self._get_message(message_id)
            if raw is None:
                continue
            mime = self._mime(raw)
            if (self._account_sent(raw, mime) and mime.get(_OWNER_HEADER) == "request"
                    and mime.get(_TOKEN_HEADER) == token):
                return SentRef(message_id, raw["threadId"])
        return None

    def _labels(self) -> dict[str, str]:
        result = self._request("GET", "/labels")
        return {label["name"]: label["id"] for label in result.get("labels", ())}

    def set_labels(self, thread_id: str, add: list[str], remove: list[str]) -> None:
        labels = self._labels()
        for name in dict.fromkeys(add):
            if name in labels:
                continue
            try:
                labels[name] = self._request("POST", "/labels", json={"name": name})["id"]
            except GmailError as exc:
                if exc.status != 409:
                    raise
                labels = self._labels()
                if name not in labels:
                    raise
        self._request(
            "POST", f"/threads/{quote(thread_id, safe='')}/modify",
            json={"addLabelIds": [labels[name] for name in add],
                  "removeLabelIds": [labels[name] for name in remove if name in labels]},
        )

    def archive_message(self, message_id: str) -> None:
        """Mark the caller's verified message read and remove it from Inbox."""
        self._request("POST", f"/messages/{quote(message_id, safe='')}/modify",
                      json={"removeLabelIds": ["INBOX", "UNREAD"]})

    def trash_message(self, message_id: str) -> None:
        """Move the caller's verified message to Trash without modifying its thread."""
        self._request("POST", f"/messages/{quote(message_id, safe='')}/trash")
