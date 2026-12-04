import unittest
from html import unescape
from html.parser import HTMLParser
from urllib.parse import parse_qs, unquote, urlsplit

from dchatroom.mail.templates import render_confirmation, render_decision_email


class ChoiceLinks(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.links = []
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            self.links.append(dict(attrs)["href"])


class MailTemplateTests(unittest.TestCase):
    def setUp(self):
        self.request = {
            "ref": "D123",
            "token": "D123-abc123",
            "question": '<Is "A" & B better?>',
            "choices": ["<script>One</script>", "Deux & Café"],
            "channel": "dev&test",
            "job_id": 42,
            "job_uid": "internal-uid",
            "room_title": "Room & team\r\nRef: fake",
            "job_title": '<script>"Job"</script>\ndChatroom-Confirm: D0',
            "reply_to": "room+decision@example.test",
            "subject": "A & B",
        }

    def test_decision_parts_and_reply_links(self):
        subject, text, html = render_decision_email(self.request)
        self.assertEqual(subject, "[Decision Needed | D123] A & B")
        self.assertIn("#dev&test · Job #42", text)
        self.assertIn('Room & team Ref: fake · #dev&test · Job #42\n'
                      '<script>"Job"</script> dChatroom-Confirm: D0', text)
        self.assertIn('1. <script>One</script>\n2. Deux & Café', text)
        self.assertIn("Reply with a choice number, add a note if needed, or write your own answer.", text)
        self.assertTrue(text.endswith("Ref: D123-abc123"))
        self.assertIn(self.request["question"], unescape(html))
        self.assertNotIn(self.request["question"], html)
        self.assertNotIn("<script>", html)
        self.assertIn("<div>Ref: D123-abc123</div>\n<div>dChatroom Decision Mail</div>", html)
        self.assertNotIn("internal-uid", text + html)
        self.assertNotIn("Attached:", text + html)

        links = ChoiceLinks(html).links
        self.assertEqual(len(links), 2)
        for number, link in enumerate(links, start=1):
            self.assertIn(f"body={number}%0A%0ARef%3A%20D123-abc123", link)
            parsed = urlsplit(link)
            self.assertEqual(parsed.scheme, "mailto")
            self.assertEqual(unquote(parsed.path), self.request["reply_to"])
            self.assertEqual(parse_qs(parsed.query), {
                "subject": [f"Re: {subject}"],
                "body": [f"{number}\n\nRef: D123-abc123"],
            })

    def test_attachments_appear_above_choices_without_changing_links_or_reference(self):
        base_subject, _, base_html = render_decision_email(self.request)
        subject, text, html = render_decision_email({
            **self.request, "attachment_names": ["mockup.png", '<preview&"name">.png'],
        })
        self.assertEqual(subject, base_subject)
        self.assertIn('Attached: mockup.png, <preview&"name">.png\n\n1. ', text)
        self.assertIn("Attached: mockup.png, &lt;preview&amp;&quot;name&quot;&gt;.png", html)
        self.assertNotIn("<preview", html)
        self.assertLess(html.index("Attached:"), html.index("mailto:"))
        self.assertEqual(ChoiceLinks(html).links, ChoiceLinks(base_html).links)
        self.assertEqual(text.splitlines()[-1], "Ref: D123-abc123")
        self.assertIn("<div>Ref: D123-abc123</div>", html)

    def test_empty_attachments_match_existing_request_and_confirmations_omit_filenames(self):
        self.assertEqual(
            render_decision_email(self.request),
            render_decision_email({**self.request, "attachment_names": []}),
        )
        _, text, html = render_confirmation({
            **self.request, "attachment_names": ["mockup.png"], "outcome": "free_text",
        })
        self.assertNotIn("Attached:", text + html)
        self.assertNotIn("mockup.png", text + html)

    def test_existing_prefix_and_optional_job(self):
        subject, text, html = render_decision_email({
            **self.request, "job_id": None, "subject": "[Decision Needed | D123] Existing",
        })
        self.assertEqual(subject, "[Decision Needed | D123] Existing")
        self.assertNotIn("Job #", text + html)
        self.assertNotIn("dChatroom-Confirm: D0", text + html)

    def test_optional_desktop_link(self):
        url = "https://room.example.test/?job=42&channel=dev"
        _, _, html = render_decision_email({**self.request, "job_url": url})
        self.assertIn("Open on desktop", html)
        self.assertEqual(ChoiceLinks(html).links[0], url)
        _, _, html = render_decision_email({**self.request, "url": "javascript:alert(1)"})
        self.assertNotIn("Open on desktop", html)

    def test_confirmation_outcomes(self):
        expected = {
            "applied": 'Applied: Option 2 ("<B>") in #dev&test',
            "applied_with_note": 'Applied: Option 2 ("<B>") + posted your note in #dev&test',
            "free_text": "Posted your reply to #dev&test (decision left open for follow-up)",
            "already_resolved": "Already resolved in dChatroom — no changes made.",
            "expired": "Already resolved in dChatroom — no changes made.",
        }
        for outcome, message in expected.items():
            with self.subTest(outcome=outcome):
                subject, text, html = render_confirmation({
                    **self.request, "outcome": outcome, "choice_index": 2, "choice_text": "<B>",
                })
                self.assertEqual(subject, "Re: A & B")
                self.assertEqual(text.splitlines()[0], message)
                self.assertIn("Room & team Ref: fake · #dev&test · Job #42", text)
                self.assertIn(self.request["question"], text)
                self.assertIn(message, unescape(html))
                self.assertNotIn("<B>", html)

    def test_confirmation_preserves_existing_reply_prefix(self):
        subject, _, _ = render_confirmation({"subject": "Re: Existing", "outcome": "expired"})
        self.assertEqual(subject, "Re: Existing")

    def test_standalone_confirmation_keeps_question_lines_and_exact_markers(self):
        markers = ("dChatroom-Receipt: D123-digest", "dChatroom-Confirm: D123")
        subject, text, html = render_confirmation({
            **self.request, "job_id": None, "outcome": "free_text",
            "question": "First line\nSecond line & details", "markers": markers,
        })
        self.assertEqual(subject, "Re: A & B")
        self.assertIn("Decision: First line\nSecond line & details", text)
        self.assertIn("First line\nSecond line &amp; details", html)
        self.assertNotIn("Job #", text + html)
        self.assertEqual(tuple(text.splitlines()[-2:]), markers)
        self.assertIn("\n".join(f"<div>{line}</div>" for line in markers), html)
