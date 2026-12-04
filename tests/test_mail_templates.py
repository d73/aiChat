import unittest
from html import unescape
from html.parser import HTMLParser

from dchatroom.mail.templates import render_confirmation, render_decision_email, validate_decision_html


class EmailLinks(HTMLParser):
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
            "subject": "#dev&test job 42 - A & B",
        }

    def test_decision_parts_and_numbered_reference_rows(self):
        subject, text, html = render_decision_email(self.request)
        self.assertEqual(subject, self.request["subject"])
        line = 'Room & team Ref: fake · #dev&test job 42 - <script>"Job"</script> dChatroom-Confirm: D0'
        self.assertEqual(text.splitlines()[0], line)
        self.assertIn(f">{line}</div>", unescape(html))
        self.assertIn('1. <script>One</script>\n2. Deux & Café', text)
        prompt = (
            "Tap Gmail’s Reply button and type the choice number (e.g. 1). "
            "Add a note below it if needed, or write your own answer."
        )
        self.assertIn(prompt, text)
        self.assertIn(prompt, html)
        self.assertTrue(text.endswith("Ref: D123-abc123"))
        self.assertIn(self.request["question"], unescape(html))
        self.assertNotIn(self.request["question"], html)
        self.assertNotIn("<script>", html)
        self.assertIn("<div>Ref: D123-abc123</div>\n<div>dChatroom Decision Mail</div>", html)
        self.assertNotIn("internal-uid", text + html)
        self.assertNotIn("Attached:", text + html)

        self.assertEqual(EmailLinks(html).links, [])
        self.assertNotIn("mailto:", html)
        self.assertIn("Reference list (reply with number)", html)
        self.assertIn(">1</span>", html)
        self.assertIn(">2</span>", html)
        self.assertIn("&lt;script&gt;One&lt;/script&gt;", html)
        self.assertIn("Deux &amp; Café", html)

    def test_default_and_confirmation_share_one_head_stylesheet(self):
        _, _, decision = render_decision_email(self.request)
        _, _, confirmation = render_confirmation({**self.request, "outcome": "free_text"})
        for html in (decision, confirmation):
            head, _, body = html.partition("</head>")
            self.assertEqual(head.count("<style>"), 1)
            self.assertIn(".dc-card", head)
            self.assertNotIn("<style", body)
            self.assertNotRegex(html, r"\sstyle\s*=")
        self.assertIn('class="dc-confirmation"', confirmation)
        self.assertIn('class="dc-recap"', confirmation)

    def test_full_document_preserves_its_head_and_nested_css_braces(self):
        source = (
            '<!DOCTYPE html><HTML lang="en"><HEAD><title>Custom email</title>'
            '<style>@media (max-width: 480px) {.custom {color: navy;}}</style></HEAD>'
            '<body><h1 class="custom">{{question}}</h1>{{choices}}{{reference}}</body></HTML>'
        )
        self.assertEqual(validate_decision_html(source), source)
        _, _, html = render_decision_email(self.request, template_source=source)
        self.assertEqual(html.lower().count("<html"), 1)
        self.assertIn("<title>Custom email</title>", html)
        self.assertIn(".custom {color: navy;}}", html)
        self.assertNotIn(".dc-card {", html)
        self.assertIn("&lt;script&gt;One&lt;/script&gt;", html)
        for invalid in (source.replace("{{question}}", "{{unknown}}"), source + "}}"):
            with self.assertRaises(ValueError):
                validate_decision_html(invalid)

    def test_legacy_fragment_including_a_doc_comment_keeps_shared_styles(self):
        source = "<!-- A fragment, with no <html> root --><h1>{{question}}</h1>{{choices}}{{reference}}"
        _, _, html = render_decision_email(self.request, template_source=source)
        self.assertTrue(html.startswith("<!doctype html>"))
        self.assertIn(".dc-choice {", html.partition("</head>")[0])
        self.assertIn('<div class="dc-shell"><div class="dc-card">', html)
        self.assertIn("&lt;script&gt;One&lt;/script&gt;", html)

    def test_long_choice_is_escaped_and_retained_in_both_formats(self):
        choice = "Review <draft> & confirm " + "a" * 180
        _, text, html = render_decision_email({**self.request, "choices": [choice]})
        self.assertIn(f"1. {choice}", text)
        self.assertIn(choice, unescape(html))
        self.assertNotIn("<draft>", html)

    def test_attachments_appear_above_choices_without_changing_reference(self):
        base_subject, _, _ = render_decision_email(self.request)
        subject, text, html = render_decision_email({
            **self.request, "attachment_names": ["mockup.png", '<preview&"name">.png'],
        })
        self.assertEqual(subject, base_subject)
        self.assertIn('Attached: mockup.png, <preview&"name">.png\n\n1. ', text)
        self.assertIn("Attached: mockup.png, &lt;preview&amp;&quot;name&quot;&gt;.png", html)
        self.assertNotIn("<preview", html)
        self.assertLess(html.index("Attached:"), html.index("CHOICES"))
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
        self.assertIn("Room & team Ref: fake · #dev&test", text)
        self.assertNotIn("job 42", text + html)
        self.assertNotIn("dChatroom-Confirm: D0", text + html)

    def test_optional_desktop_link(self):
        url = "https://room.example.test/?job=42&channel=dev"
        for renderer in (render_decision_email, render_confirmation):
            with self.subTest(renderer=renderer.__name__):
                _, _, html = renderer({
                    **self.request, "job_url": url, "job_title": "Example title", "outcome": "free_text",
                })
                self.assertIn('job 42 - Example title</div><div class="dc-context-link-row"><a', html)
                self.assertIn("Open on desktop", html)
                self.assertEqual(EmailLinks(html).links, [url])
        _, _, html = render_decision_email({**self.request, "url": "javascript:alert(1)"})
        self.assertNotIn("Open on desktop", html)

    def test_long_job_title_stays_on_one_logical_line_in_both_alternatives(self):
        title = "A very long <title> & one unbroken part " + "long" * 45
        ctx = {**self.request, "job_title": title, "outcome": "free_text"}
        heading = f"Room & team Ref: fake · #dev&test job 42 - {title}"
        for renderer in (render_decision_email, render_confirmation):
            with self.subTest(renderer=renderer.__name__):
                _, text, html = renderer(ctx)
                self.assertIn(heading, text.splitlines())
                self.assertIn(f">{heading}</div>", unescape(html))
                self.assertIn("overflow-wrap: anywhere", html)
                self.assertNotIn("long <title>", html)

    def test_legacy_context_without_room_or_job_title(self):
        ctx = {
            "subject": "[Decision Needed | D123] Existing", "channel": "ops",
            "job_id": 42, "token": "D123-abc123", "question": "Choose?", "choices": ["Yes", "No"],
        }
        subject, text, _ = render_decision_email(ctx)
        self.assertEqual(subject, ctx["subject"])
        self.assertEqual(text.splitlines()[0], "dChatroom · #ops job 42")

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
                self.assertEqual(subject, f"Re: {self.request['subject']}")
                self.assertEqual(text.splitlines()[0], message)
                self.assertIn("Room & team Ref: fake · #dev&test job 42 - ", text)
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
        self.assertEqual(subject, f"Re: {self.request['subject']}")
        self.assertIn("Decision: First line\nSecond line & details", text)
        self.assertIn("First line\nSecond line &amp; details", html)
        self.assertNotIn("job 42", text + html)
        self.assertEqual(tuple(text.splitlines()[-2:]), markers)
        self.assertIn("\n".join(f"<div>{line}</div>" for line in markers), html)
