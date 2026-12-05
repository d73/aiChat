"""Authorize a local Gmail account for dChatroom decision mail."""

import base64
import hashlib
import hmac
import secrets
import sys
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

# Support both python tools/gmail_auth.py and python -m tools.gmail_auth.
if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import httpx

from dchatroom.common.config_file_access import (
    credential_snapshot, installation_control_lock, replace_credential,
)
from dchatroom.common.config_loader import GMAIL_CREDENTIALS, uses_new_config_layout
from dchatroom.mail.gmail import (
    CREDENTIAL_KEYS, GMAIL_API, GMAIL_SCOPE, TOKEN_URL, credential_path, parse_credentials,
)

from dchatroom.paths import INSTALL_ROOT

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
CALLBACK_PATH = "/oauth2callback"


def _authorization_code(client_id: str, verifier: str) -> tuple[str, str]:
    state = secrets.token_urlsafe(32)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest())
    result: dict[str, str] = {}

    class Callback(BaseHTTPRequestHandler):
        def log_message(self, *args):
            # The query string contains the authorization code.
            pass

        def do_GET(self):
            parsed = urlsplit(self.path)
            if parsed.path != CALLBACK_PATH or self.headers.get("Host") != host:
                self.send_error(404)
                return
            params = parse_qs(parsed.query)
            received_state = params.get("state", [""])[0]
            if not hmac.compare_digest(received_state.encode("utf-8"), state.encode("ascii")):
                self.send_error(400, "Invalid authorization state")
                return
            code = params.get("code", [""])[0]
            result["code"] = code if "error" not in params else ""
            body = b"Authorization received. You can close this tab."
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    class LoopbackServer(HTTPServer):
        def get_request(self):
            connection, address = super().get_request()
            connection.settimeout(2)
            return connection, address

    with LoopbackServer(("127.0.0.1", 0), Callback) as server:
        server.timeout = 1
        host = f"127.0.0.1:{server.server_port}"
        redirect = f"http://{host}{CALLBACK_PATH}"
        url = AUTH_URL + "?" + urlencode({
            "client_id": client_id,
            "redirect_uri": redirect,
            "response_type": "code",
            "scope": GMAIL_SCOPE,
            "access_type": "offline",
            "prompt": "consent",
            "state": state,
            "code_challenge": challenge.rstrip(b"=").decode("ascii"),
            "code_challenge_method": "S256",
        })
        if not webbrowser.open(url):
            raise RuntimeError("Could not open the Google authorization page.")
        deadline = time.monotonic() + 180
        while "code" not in result and time.monotonic() < deadline:
            server.handle_request()
    if not result.get("code"):
        raise RuntimeError("Gmail authorization was denied or timed out.")
    return result["code"], redirect


def _exchange(client, values, code, redirect, verifier) -> str:
    try:
        response = client.post(TOKEN_URL, data={
            "grant_type": "authorization_code",
            "code": code,
            "client_id": values["GMAIL_CLIENT_ID"],
            "client_secret": values["GMAIL_CLIENT_SECRET"],
            "redirect_uri": redirect,
            "code_verifier": verifier,
        })
        if response.is_error:
            raise RuntimeError("Google rejected the OAuth token exchange.")
        token = response.json()
        if set(token.get("scope", "").split()) != {GMAIL_SCOPE}:
            raise RuntimeError("Google did not grant exactly the Gmail modify scope.")
        if not token.get("refresh_token"):
            raise RuntimeError("Google did not return a refresh token.")
        profile = client.get(GMAIL_API + "/profile", headers={"Authorization": f"Bearer {token['access_token']}"})
        if profile.is_error or profile.json().get("emailAddress", "").casefold() != values["GMAIL_ADDRESS"].casefold():
            raise RuntimeError("The authorized Gmail account differs from GMAIL_ADDRESS.")
        refresh = token["refresh_token"]
        if not isinstance(refresh, str) or "\r" in refresh or "\n" in refresh:
            raise RuntimeError("Google returned an invalid refresh token.")
        return refresh
    except (httpx.HTTPError, KeyError, TypeError, ValueError):
        raise RuntimeError("Gmail authorization failed. Check the OAuth client settings and try again.") from None


def _authorization_path(root: Path) -> Path:
    active = credential_path(root)
    current = root / "config" / GMAIL_CREDENTIALS
    legacy = root / GMAIL_CREDENTIALS
    if (not uses_new_config_layout(root) and active == current
            and current.is_file() and legacy.is_file()):
        raise ValueError(f"Both Gmail credential files exist: {current} and {legacy}. "
                         "Choose one location or complete cutover before authorizing.")
    return active


def main(root: Path = INSTALL_ROOT) -> int:
    try:
        with installation_control_lock(root):
            path = _authorization_path(root)
            version, data = credential_snapshot(path)
            try:
                values = parse_credentials(data)
            except UnicodeError:
                raise ValueError(f"Gmail credential file is not UTF-8: {path}") from None
        if any(not values.get(key) for key in CREDENTIAL_KEYS[:-1]):
            raise RuntimeError("Fill in the Gmail address and OAuth desktop client credentials first.")
        verifier = secrets.token_urlsafe(64)
        code, redirect = _authorization_code(values["GMAIL_CLIENT_ID"], verifier)
        with httpx.Client(timeout=15, trust_env=False) as client:
            values["GMAIL_REFRESH_TOKEN"] = _exchange(client, values, code, redirect, verifier)
    except (OSError, ValueError) as exc:
        print(f"Could not start Gmail authorization: {exc}", file=sys.stderr)
        return 1
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    try:
        with installation_control_lock(root):
            if _authorization_path(root) != path:
                raise ValueError(f"The active Gmail credential location changed from {path}")
            replace_credential(path, "".join(f"{key}={values[key]}\n" for key in CREDENTIAL_KEYS), version)
    except (OSError, ValueError) as exc:
        print(f"Gmail authorization was not saved. Retry authorization. {exc}", file=sys.stderr)
        return 1
    print(f"Gmail authorization saved to {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
