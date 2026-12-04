import base64
import json
import tempfile
import unittest
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from importlib.util import find_spec
from pathlib import Path

import httpx

from dchatroom.common.email_client import MailAttachment
from dchatroom.mail.gmail import (
    DECISION_PENDING, DECISION_RESOLVED, GMAIL_SCOPE,
    GmailCredentials, GmailError, GmailTransport,
)
from tools.gmail_auth import _exchange


HAS_CONTRACT = find_spec("dchatroom.mail.transport") is not None
ACCOUNT = "owner@example.test"
TOKEN = "D21-ZXCVBN"


def encoded_message(sender=ACCOUNT, *, marker=None, reference=None):
    msg = EmailMessage()
    msg["From"] = sender
    msg["Subject"] = "Re: Decision Needed D21"
    msg["Message-ID"] = "<parent@example.test>"
    if marker:
        msg["X-dChatroom-Decision-Mail"] = marker
    if reference:
        msg["X-dChatroom-Decision-Ref"] = reference
    msg.set_content("1")
    msg.add_alternative("<p>1</p>", subtype="html")
    return base64.urlsafe_b64encode(msg.as_bytes()).decode()


@unittest.skipUnless(HAS_CONTRACT, "Job #37 transport contract is required")
class GmailTransportTests(unittest.TestCase):
    def setUp(self):
        self.responses = []
        self.requests = []
        client = httpx.Client(transport=httpx.MockTransport(self.respond))
        self.addCleanup(client.close)
        self.transport = GmailTransport(
            GmailCredentials(ACCOUNT, "client", "secret", "refresh"),
            client=client, clock=lambda: 123456,
        )
        self.responses.extend([
            {"access_token": "fixture-access", "expires_in": 3600},
            {"emailAddress": ACCOUNT, "historyId": "start"},
        ])

    def respond(self, request):
        self.requests.append(request)
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        if callable(response):
            return response(request)
        if isinstance(response, int):
            return httpx.Response(response, json={"error": "provider body omitted"})
        return httpx.Response(200, json=response)

    def test_png_mime_and_message_level_cleanup(self):
        self.responses.extend([{"id": "sent", "threadId": "thread"}, {}, {}])
        png = MailAttachment("Preview.png", b"fixture bytes", "image/png")
        sent = self.transport.send(ACCOUNT, "Decision", f"Ref: {TOKEN}", None, attachments=(png,))
        body = json.loads(self.requests[2].content)
        mime = BytesParser(policy=policy.default).parsebytes(base64.urlsafe_b64decode(body["raw"]))
        attachment, = mime.iter_attachments()
        self.assertEqual(attachment.get_content(), png.content)
        self.assertEqual(attachment.get_content_disposition(), "attachment")
        self.transport.archive_message(sent.message_id)
        self.assertTrue(self.requests[-1].url.path.endswith("/messages/sent/modify"))
        self.assertEqual(json.loads(self.requests[-1].content), {"removeLabelIds": ["INBOX", "UNREAD"]})
        self.transport.trash_message(sent.message_id)
        self.assertTrue(self.requests[-1].url.path.endswith("/messages/sent/trash"))
        self.assertEqual(self.requests[-1].content, b"")

    def test_send_reconciles_exact_tagged_reference_and_threads_confirmation(self):
        from dchatroom.mail.transport import SentRef

        self.responses.extend([
            {"id": "sent", "threadId": "tracked"},
            {"messages": [{"id": "different"}, {"id": "sent"}]},
            {"labelIds": ["SENT"], "raw": encoded_message(marker="request", reference="D21-WRONG1")},
            {"threadId": "tracked", "labelIds": ["SENT"], "raw": encoded_message(marker="request", reference=TOKEN)},
            {"id": "reply", "threadId": "tracked"},
        ])
        sent = self.transport.send(
            ACCOUNT, "Decision Needed D21", f"Ref: D21-OTHER1\n\nRef: {TOKEN}", "<p>Choose</p>",
        )
        self.assertEqual(sent, SentRef("sent", "tracked"))
        self.assertEqual(self.transport.find_sent(TOKEN), sent)
        self.transport.send(ACCOUNT, "Re: Decision Needed D21", "Applied", None, "tracked", "<parent@example.test>")
        payload = json.loads(self.requests[2].content)
        mime = BytesParser(policy=policy.default).parsebytes(base64.urlsafe_b64decode(payload["raw"]))
        self.assertEqual(mime["X-dChatroom-Decision-Ref"], TOKEN)
        self.assertEqual(mime.get_body(preferencelist=("html",)).get_content().strip(), "<p>Choose</p>")
        self.assertNotIn(TOKEN, str(self.requests[3].url))
        payload = json.loads(self.requests[-1].content)
        mime = BytesParser(policy=policy.default).parsebytes(base64.urlsafe_b64decode(payload["raw"]))
        self.assertEqual(payload["threadId"], "tracked")
        self.assertEqual(mime["References"], "<parent@example.test>")
        self.assertEqual(mime["In-Reply-To"], "<parent@example.test>")

    def test_history_paginates_and_accepts_only_sent_mail_from_configured_account(self):
        self.responses.extend([
            {"emailAddress": ACCOUNT, "historyId": "start"},
            {"historyId": "next", "nextPageToken": "page", "history": [{
                "messagesAdded": [{"message": {"id": mid}} for mid in ("self", "external", "inbox")],
            }]},
            {"historyId": "next", "history": [{
                "messagesAdded": [{"message": {"id": mid}} for mid in ("reply", "reply")],
            }]},
            {"labelIds": ["SENT"], "raw": encoded_message(marker="reply")},
            {"labelIds": ["SENT"], "raw": encoded_message("other@example.test")},
            {"labelIds": ["INBOX"], "raw": encoded_message()},
            {"labelIds": ["SENT"], "raw": encoded_message(), "threadId": "thread"},
        ])
        messages, cursor = self.transport.fetch_since(None)
        self.assertEqual(messages, [])
        messages, cursor = self.transport.fetch_since(cursor)
        self.assertEqual([msg.message_id for msg in messages], ["reply"])
        self.assertEqual(messages[0].rfc_message_id, "<parent@example.test>")
        self.assertEqual(messages[0].text.strip(), "1")
        self.assertEqual(messages[0].html.strip(), "<p>1</p>")
        self.assertEqual(json.loads(cursor), ["next", 123456])
        self.assertEqual(self.requests[3].url.params["labelId"], "SENT")
        self.assertEqual(self.requests[4].url.params["pageToken"], "page")
        self.assertEqual(self.responses, [])

    def test_expired_history_uses_checkpoint_and_bounded_sent_search(self):
        self.responses.extend([
            404, {"emailAddress": ACCOUNT, "historyId": "recovered"},
            {"messages": [{"id": "old"}, {"id": "new"}]},
            404,
            {"labelIds": ["SENT"], "raw": encoded_message(), "threadId": "thread"},
        ])
        messages, cursor = self.transport.fetch_since(json.dumps(["expired", 123450]))
        self.assertEqual([msg.message_id for msg in messages], ["new"])
        self.assertEqual(json.loads(cursor), ["recovered", 123456])
        self.assertEqual(self.requests[4].url.params["labelIds"], "SENT")
        self.assertEqual(self.requests[4].url.params["q"], "newer_than:2d after:123449")

    def test_creates_new_label_and_updates_thread_ids(self):
        self.responses.extend([
            {"labels": [{"name": DECISION_PENDING, "id": "pending"}]},
            {"id": "resolved"},
            {"id": "thread"},
        ])
        self.transport.set_labels("thread", [DECISION_RESOLVED], [DECISION_PENDING])
        self.assertEqual(json.loads(self.requests[-2].content), {"name": DECISION_RESOLVED})
        self.assertEqual(json.loads(self.requests[-1].content), {
            "addLabelIds": ["resolved"], "removeLabelIds": ["pending"],
        })

    def test_definitive_rejection_and_uncertain_response_are_distinct(self):
        from dchatroom.mail.transport import SendNotAttempted

        self.responses.extend([400, httpx.ReadTimeout("provider response was lost")])
        with self.assertRaises(SendNotAttempted):
            self.transport.send(ACCOUNT, "Decision Needed D21", "Choose", None)
        with self.assertRaises(GmailError):
            self.transport.send(ACCOUNT, "Decision Needed D21", "Choose", None)

    def test_account_mismatch_stops_before_sending(self):
        from dchatroom.mail.transport import SendNotAttempted

        self.responses[1]["emailAddress"] = "other@example.test"
        with self.assertRaises(SendNotAttempted):
            self.transport.send(ACCOUNT, "Decision Needed D21", "Choose", None)
        self.assertEqual(len(self.requests), 2)


class GmailConfigurationTests(unittest.TestCase):
    def test_missing_credentials_disable_feature_and_log_only_path(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "gmail.env"
            with self.assertLogs("dchatroom.mail.gmail", "WARNING") as logs:
                self.assertIsNone(GmailTransport.from_file(path))
            self.assertIn("Decision email disabled", logs.output[0])
            self.assertIn(str(path), logs.output[0])

    def test_oauth_exchange_checks_scope_and_account_without_network(self):
        values = {"GMAIL_CLIENT_ID": "id", "GMAIL_CLIENT_SECRET": "secret", "GMAIL_ADDRESS": ACCOUNT}
        requests = []

        def respond(request):
            requests.append(request)
            if request.url.path == "/token":
                return httpx.Response(200, json={
                    "scope": GMAIL_SCOPE, "access_token": "access", "refresh_token": "refresh",
                })
            return httpx.Response(200, json={"emailAddress": ACCOUNT})

        with httpx.Client(transport=httpx.MockTransport(respond)) as client:
            token = _exchange(client, values, "code", "http://127.0.0.1:12345/oauth2callback", "verifier")
        self.assertEqual(token, "refresh")
        self.assertIn(b"code_verifier=verifier", requests[0].content)
        self.assertEqual(requests[1].headers["Authorization"], "Bearer access")
