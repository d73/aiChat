import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from dchatroom.common.email_client import MailAttachment, SmtpClient, build_email
from dchatroom.mail.attachments import PNG_SIGNATURE
from dchatroom.mail.templates import render_decision_email, validate_decision_html


class EmailClientTests(unittest.TestCase):
    def test_editable_html_bolds_question_but_not_context(self):
        context = {
            "question": "Which layout should the sample dashboard use?\n\nFirst context paragraph.",
            "details": "Second <context> paragraph.", "choices": ["Stacked", "Current <b> & simple"],
            "token": "D123-ABC123", "attachment_names": ["Preview & layout.png"],
        }
        _, text, html = render_decision_email(context)
        self.assertRegex(html, r'\.dc-question\s*\{[^}]*font-weight:\s*bold')
        self.assertRegex(html, r'\.dc-details\s*\{[^}]*font-weight:\s*normal')
        self.assertIn('<p class="dc-question">Which layout should the sample dashboard use?</p>', html)
        self.assertIn('<p class="dc-details">First context paragraph.</p>', html)
        self.assertIn('<p class="dc-details">Second &lt;context&gt; paragraph.</p>', html)
        self.assertIn("First context paragraph.\n\nSecond <context> paragraph.", text)
        self.assertIn("Current &lt;b&gt; &amp; simple", html)
        self.assertIn("Preview &amp; layout.png", html)
        sample = "<h2>Sample only: {{question}}</h2>{{choices}}{{reference}}"
        self.assertIn("<h2>Sample only: Which layout", render_decision_email(context, template_source=sample)[2])
        with TemporaryDirectory() as folder:
            path = Path(folder) / "decision_email.html"
            self.assertEqual(render_decision_email(context, template_path=path)[2], html)
            path.write_text("<h2>{{question}}</h2>{{choices}}{{reference}}", encoding="utf-8")
            _, _, custom = render_decision_email(context, template_path=path)
            self.assertIn("<h2>Which layout should the sample dashboard use?</h2>", custom)
            path.write_text("{{question}}", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "placeholders"):
                validate_decision_html("{{question}}")
            with self.assertRaisesRegex(ValueError, "placeholders"):
                validate_decision_html("{{question}}{{choices}}{{reference}}{{refrence}}")
            with self.assertLogs("dchatroom.mail.templates", "WARNING"):
                self.assertEqual(render_decision_email(context, template_path=path)[2], html)
            from dchatroom.mail.templates import _open_override

            def unreadable(target, flags):
                if target == path:
                    raise PermissionError("fixture")
                return _open_override(target, flags)

            with patch("dchatroom.mail.templates._open_override", unreadable):
                self.assertEqual(render_decision_email(context, template_path=path)[2], html)

    def test_agent_template_and_exact_attachment_over_smtp(self):
        subject, text, html = render_decision_email({
            "channel": "dashboard", "username": "Derek", "job_id": 83, "job_title": "Dashboard layout",
            "question": "@Derek Review `Preview.png` and choose the layout.",
            "choices": ["Use the stacked layout", "Keep the current layout"],
            "token": "D123-ABC123", "attachment_names": ["Preview.png"],
        })
        self.assertEqual(subject, "#dashboard job 83 - Review Preview.png and choose the layout.")
        self.assertIn("1. Use the stacked layout\n2. Keep the current layout", text)
        self.assertIn("Ref: D123-ABC123", text)
        self.assertIn("Attached: Preview.png", html)
        content = PNG_SIGNATURE + b"fixture"
        message = build_email("sender@example.test", "owner@example.test", subject, text, html,
                              attachments=[MailAttachment("Preview.png", content, "image/png")])
        attachment, = message.iter_attachments()
        self.assertEqual(attachment.get_filename(), "Preview.png")
        self.assertEqual(attachment.get_content_disposition(), "attachment")
        self.assertEqual(attachment.get_content(), content)
        smtp = Mock()
        with patch("dchatroom.common.email_client.smtplib.SMTP") as connect:
            connect.return_value.__enter__.return_value = smtp
            SmtpClient("mail.example.test", 587).send(message, credentials=("user", "fixture"))
        self.assertEqual([call[0] for call in smtp.method_calls], ["starttls", "login", "send_message"])
        smtp.send_message.assert_called_once_with(message)
