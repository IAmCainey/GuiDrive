"""Google OAuth 2.0 for installed apps (loopback redirect + PKCE) and token storage.

The refresh token is kept in the desktop keyring (Secret Service via libsecret)
when one is available, otherwise in a 0600 file in the config directory.
"""

from __future__ import annotations

import base64
import hashlib
import html
import json
import logging
import os
import secrets
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, HTTPServer

import requests

from .config import APP_NAME, CONFIG_DIR, KEYRING_ID

log = logging.getLogger(__name__)

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
REVOKE_URL = "https://oauth2.googleapis.com/revoke"
SCOPES = ("https://www.googleapis.com/auth/drive",)


class AuthError(Exception):
    pass


class NetworkError(Exception):
    """Google could not be reached (offline, DNS failure, timeout)."""


class Credentials:
    """An OAuth refresh token plus a short-lived access token, refreshed on demand."""

    def __init__(self, client_id: str, client_secret: str, refresh_token: str,
                 email: str = "", name: str = ""):
        self.client_id = client_id
        self.client_secret = client_secret
        self.refresh_token = refresh_token
        self.email = email
        self.name = name
        self._access_token: str | None = None
        self._expiry = 0.0
        self._lock = threading.Lock()

    def token(self) -> str:
        with self._lock:
            if not self._access_token or time.time() > self._expiry - 60:
                self._refresh()
            return self._access_token  # type: ignore[return-value]

    def invalidate(self) -> None:
        with self._lock:
            self._expiry = 0.0

    def _refresh(self) -> None:
        data = {
            "client_id": self.client_id,
            "refresh_token": self.refresh_token,
            "grant_type": "refresh_token",
        }
        if self.client_secret:
            data["client_secret"] = self.client_secret
        try:
            r = requests.post(TOKEN_URL, data=data, timeout=30)
        except requests.RequestException as e:
            raise NetworkError(f"Could not reach Google: {e}") from e
        if r.status_code != 200:
            err = _error_text(r)
            if "invalid_grant" in err:
                raise AuthError("Your Google session has expired or was revoked. Sign in again.")
            raise AuthError(f"Token refresh failed: {err}")
        body = r.json()
        self._access_token = body["access_token"]
        self._expiry = time.time() + float(body.get("expires_in", 3600))

    def revoke(self) -> None:
        try:
            requests.post(REVOKE_URL, data={"token": self.refresh_token}, timeout=15)
        except requests.RequestException:
            pass

    def to_json(self) -> str:
        return json.dumps({
            "client_id": self.client_id,
            "client_secret": self.client_secret,
            "refresh_token": self.refresh_token,
            "email": self.email,
            "name": self.name,
        })

    @classmethod
    def from_json(cls, text: str) -> "Credentials":
        d = json.loads(text)
        return cls(d["client_id"], d.get("client_secret", ""), d["refresh_token"],
                   d.get("email", ""), d.get("name", ""))


def _error_text(r: requests.Response) -> str:
    try:
        body = r.json()
        return f"{body.get('error', r.status_code)}: {body.get('error_description', '')}".strip(": ")
    except ValueError:
        return f"HTTP {r.status_code}"


_PAGE = """<!DOCTYPE html><html><head><meta charset="utf-8"><title>{app}</title>
<style>body{{font-family:system-ui,sans-serif;display:grid;place-items:center;height:90vh;
background:#fafafa;color:#222}}div{{text-align:center}}h1{{font-weight:600}}</style></head>
<body><div><h1>{title}</h1><p>{message}</p></div></body></html>"""


class LoopbackFlow:
    """One sign-in attempt: a local HTTP server receives Google's redirect."""

    def __init__(self, client_id: str, client_secret: str = ""):
        if not client_id:
            raise AuthError("No Google OAuth client ID is configured.")
        self.client_id = client_id
        self.client_secret = client_secret
        self._verifier = secrets.token_urlsafe(64)
        self._state = secrets.token_urlsafe(24)
        self._done = threading.Event()
        self._code: str | None = None
        self._error: str | None = None

        flow = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                url = urllib.parse.urlparse(self.path)
                query = urllib.parse.parse_qs(url.query)
                if url.path != "/" or query.get("state", [None])[0] != flow._state:
                    self._reply(400, "Invalid request", "This sign-in link is not valid.")
                    return
                if "error" in query:
                    flow._finish(error=query["error"][0])
                    self._reply(200, "Sign-in cancelled", "You can close this tab.")
                elif "code" in query:
                    flow._finish(code=query["code"][0])
                    self._reply(200, "You're signed in",
                                f"You can close this tab and return to {APP_NAME}.")
                else:
                    self._reply(400, "Invalid request", "Missing authorization code.")

            def _reply(self, status, title, message):
                body = _PAGE.format(app=APP_NAME, title=html.escape(title),
                                    message=html.escape(message)).encode()
                self.send_response(status)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        self._server = HTTPServer(("127.0.0.1", 0), Handler)
        self.redirect_uri = f"http://127.0.0.1:{self._server.server_port}/"
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def _finish(self, code: str | None = None, error: str | None = None) -> None:
        if not self._done.is_set():
            self._code, self._error = code, error
            self._done.set()

    def authorization_url(self) -> str:
        challenge = base64.urlsafe_b64encode(
            hashlib.sha256(self._verifier.encode()).digest()).rstrip(b"=").decode()
        params = {
            "client_id": self.client_id,
            "redirect_uri": self.redirect_uri,
            "response_type": "code",
            "scope": " ".join(SCOPES),
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "state": self._state,
            "access_type": "offline",
            "prompt": "consent",
        }
        return f"{AUTH_URL}?{urllib.parse.urlencode(params)}"

    def cancel(self) -> None:
        self._finish(error="cancelled")

    def wait(self, timeout: float | None = 600) -> Credentials:
        """Block until the browser redirect arrives; exchange the code for tokens."""
        try:
            if not self._done.wait(timeout):
                raise AuthError("Sign-in timed out.")
        finally:
            threading.Thread(target=self._server.shutdown, daemon=True).start()
        if self._error == "cancelled":
            raise AuthError("Sign-in cancelled.")
        if self._error:
            raise AuthError("Access was not granted." if self._error == "access_denied"
                            else f"Sign-in failed: {self._error}")

        data = {
            "client_id": self.client_id,
            "code": self._code,
            "code_verifier": self._verifier,
            "grant_type": "authorization_code",
            "redirect_uri": self.redirect_uri,
        }
        if self.client_secret:
            data["client_secret"] = self.client_secret
        try:
            r = requests.post(TOKEN_URL, data=data, timeout=30)
        except requests.RequestException as e:
            raise AuthError(f"Could not reach Google: {e}") from e
        if r.status_code != 200:
            raise AuthError(f"Sign-in failed: {_error_text(r)}")
        body = r.json()
        if "refresh_token" not in body:
            raise AuthError("Google did not return a refresh token.")
        granted = set(body.get("scope", "").split())
        if not set(SCOPES) <= granted:
            raise AuthError("Drive access was not granted. Tick the Google Drive "
                            "permission on the consent screen and try again.")
        creds = Credentials(self.client_id, self.client_secret, body["refresh_token"])
        creds._access_token = body["access_token"]
        creds._expiry = time.time() + float(body.get("expires_in", 3600))
        return creds


class TokenStore:
    """Persist Credentials in the Secret Service keyring, or a private file as fallback."""

    _ATTRS = {"app": KEYRING_ID, "kind": "oauth-token"}
    _FILE = CONFIG_DIR / "token.json"

    def __init__(self):
        self._secret = None
        self._schema = None
        try:
            import gi
            gi.require_version("Secret", "1")
            from gi.repository import Secret
            self._secret = Secret
            self._schema = Secret.Schema.new(
                KEYRING_ID, Secret.SchemaFlags.NONE,
                {"app": Secret.SchemaAttributeType.STRING,
                 "kind": Secret.SchemaAttributeType.STRING})
        except (ImportError, ValueError) as e:
            log.info("libsecret unavailable (%s); using file token storage", e)

    def load(self) -> Credentials | None:
        text = None
        if self._secret:
            try:
                text = self._secret.password_lookup_sync(self._schema, self._ATTRS, None)
            except Exception as e:  # GLib.Error: no keyring daemon, locked, ...
                log.warning("Keyring lookup failed: %s", e)
        if not text:
            try:
                text = self._FILE.read_text()
            except OSError:
                return None
        try:
            return Credentials.from_json(text)
        except (ValueError, KeyError):
            return None

    def save(self, creds: Credentials) -> None:
        text = creds.to_json()
        if self._secret:
            try:
                self._secret.password_store_sync(
                    self._schema, self._ATTRS, self._secret.COLLECTION_DEFAULT,
                    f"{APP_NAME} Google Drive token", text, None)
                self._FILE.unlink(missing_ok=True)
                return
            except Exception as e:
                log.warning("Keyring store failed (%s); using file storage", e)
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        fd = os.open(self._FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(text)

    def clear(self) -> None:
        if self._secret:
            try:
                self._secret.password_clear_sync(self._schema, self._ATTRS, None)
            except Exception as e:
                log.warning("Keyring clear failed: %s", e)
        self._FILE.unlink(missing_ok=True)
