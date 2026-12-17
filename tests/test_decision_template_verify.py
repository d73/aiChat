import os
import re
from contextlib import ExitStack

from test_readiness import LocalServerTestCase, base_url, reserve_ports

from aichat.mail.templates import check_decision_template, render_decision_email, validate_decision_html


FRAGMENT = "<h1>{{question}}</h1>{{choices}}{{reference}}"
FULL_DOCUMENT = (
    "<!doctype html><html><head><style>@media (min-width: 1px) {p {color: red}}</style></head>"
    f"<body>{FRAGMENT}</body></html>"
)
INVALID = "<h1>{{question}}</h1>\n<div>{{choices}}</p>{{reference}}"
VERIFY = "/api/settings/decision-email-template/verify"
NON_BODY_REFERENCES = (
    "{{question}}{{choices}}<!-- {{reference}} -->",
    FULL_DOCUMENT.replace("{{reference}}", "").replace(
        "</style>", 'p::after {content: "{{reference}}"}</style>',
    ),
    '{{question}}{{choices}}<span title="{{reference}}">Reply reference</span>',
    "{{question}}{{choices}}<span hidden>{{reference}}</span>",
)


class DecisionTemplateVerifyTests(LocalServerTestCase):
    def start_room(self):
        with ExitStack() as stack:
            web, mcp = (socket.getsockname()[1] for socket in reserve_ports(stack, 2))
        server = self.start_server("room", web, mcp)
        self.wait_for_readiness(web, server, 200)
        base = base_url(web)
        page = self.client.get(base + "/")
        token = re.search(r'window\.__SESSION_TOKEN__="([^"]+)"', page.text)[1]
        return server, base + VERIFY, {"X-Session-Token": token}

    def test_verify_protects_local_paths_and_reads_fresh_edits(self):
        server, url, headers = self.start_room()
        path = self.temp / "room" / "config" / "decision_email.html"
        for forbidden_headers in ({}, {**headers, "X-Agent-Token": "fixture"}, {
            **headers, "Origin": "https://example.invalid",
        }):
            with self.subTest(headers=forbidden_headers.keys()):
                denial = self.client.get(url, headers=forbidden_headers)
                self.assertEqual(denial.status_code, 403)
                self.assertNotIn(str(path.name), denial.text)

        default = self.client.get(url, headers=headers)
        self.assertEqual(default.status_code, 200)
        self.assertEqual(default.headers["Cache-Control"], "no-store")
        self.assertEqual(default.json(), {
            "state": "default", "path": str(path.resolve()), "checked_at": default.json()["checked_at"],
            "saved_at": None, "diagnostics": [],
        })
        path.write_text(FULL_DOCUMENT, encoding="utf-8-sig")
        custom = self.client.get(url, headers=headers).json()
        self.assertEqual(custom["state"], "custom")
        self.assertTrue(custom["saved_at"].endswith("+00:00"))
        self.assertEqual(custom["diagnostics"], [])

        for source in NON_BODY_REFERENCES[:2]:
            path.write_text(source, encoding="utf-8")
            result = self.client.get(url, headers=headers).json()
            self.assertEqual(result["state"], "invalid")
            self.assertIn("{{reference}}", result["diagnostics"][0]["message"])

        path.write_text(INVALID, encoding="utf-8")
        self.stop_server(server[0])
        server, url, headers = self.start_room()
        self.assertIn("Using the packaged template", server[1].read_text(encoding="utf-8"))
        invalid = self.client.get(url, headers=headers).json()
        self.assertEqual(invalid["state"], "invalid")
        self.assertEqual(invalid["diagnostics"][0]["line"], 2)
        self.assertNotIn("source", invalid)
        self.assertEqual(path.read_text(encoding="utf-8"), INVALID)

        context = {"question": "Choose <one>", "choices": ["One"], "token": "D123-ABC123"}
        self.assertEqual(render_decision_email(context, template_path=path), render_decision_email(context))
        path.unlink()
        self.assertEqual(self.client.get(url, headers=headers).json()["state"], "default")

    def test_shared_validator_accepts_document_and_legacy_fragment(self):
        self.assertEqual(validate_decision_html(FULL_DOCUMENT), FULL_DOCUMENT)
        self.assertEqual(validate_decision_html(FRAGMENT), FRAGMENT)
        self.assertEqual(validate_decision_html(FRAGMENT + " &"), FRAGMENT + " &")
        with self.assertRaisesRegex(ValueError, "closing tag"):
            validate_decision_html(INVALID)
        with self.assertRaisesRegex(ValueError, "Unclosed"):
            validate_decision_html(FRAGMENT + "<div>")

    def test_invalid_overrides_use_bounded_diagnostics(self):
        path = self.temp / "decision_email.html"
        path.write_text(FRAGMENT + "\n{{private_placeholder}}", encoding="utf-8")
        unknown = check_decision_template(path)
        self.assertEqual((unknown.state, unknown.line), ("invalid", 2))
        self.assertNotIn("private_placeholder", unknown.message)

        path.write_bytes(b"\xff")
        self.assertIn("UTF-8", check_decision_template(path).message)
        path.write_bytes(b" " * (256 * 1024 + 1))
        self.assertIn("256 KiB", check_decision_template(path).message)

        path.unlink()
        other = self.temp / "other.html"
        other.write_text(FRAGMENT, encoding="utf-8")
        os.link(other, path)
        linked = check_decision_template(path)
        self.assertEqual(linked.state, "invalid")
        self.assertIsNone(linked.source)

    def test_required_placeholders_must_appear_in_body_text(self):
        path = self.temp / "decision_email.html"
        context = {"question": "Choose one", "choices": ["One"], "token": "D123-ABC123"}
        shipped = render_decision_email(context)
        for source in NON_BODY_REFERENCES:
            with self.subTest(source=source):
                with self.assertRaisesRegex(ValueError, r"missing from the email body: \{\{reference\}\}"):
                    validate_decision_html(source)
                path.write_text(source, encoding="utf-8")
                self.assertEqual(render_decision_email(context, template_path=path), shipped)
