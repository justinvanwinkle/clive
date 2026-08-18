import base64
import hashlib
import json
import logging
import os
import secrets
import threading
import time
from http.server import BaseHTTPRequestHandler
from http.server import HTTPServer
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs
from urllib.parse import urlencode
from urllib.parse import urlsplit

from clive.auth import NotAuthenticated
from clive.providers.http import request_json

# An OAuth exchange is a short interactive round trip; a stalled one
# should surface as a login failure rather than a hang.
TOKEN_TIMEOUT_SECONDS = 30


class Credentials(SimpleNamespace):
    def __init__(self, access_token, refresh_token, account_id, expires_at):
        super().__init__(
            access_token=access_token,
            refresh_token=refresh_token,
            account_id=account_id,
            expires_at=expires_at,
        )


class CredentialStore:
    def __init__(self, path):
        self._path = path

    @classmethod
    def default(cls):
        data_home = os.environ.get("XDG_DATA_HOME")
        root = (
            Path(data_home) if data_home else Path.home() / ".local" / "share"
        )
        return cls(root / "clive" / "auth.json")

    def load(self):
        if not self._path.exists():
            return None
        value = json.loads(self._path.read_text(encoding="utf-8"))
        if not isinstance(value, dict):
            message = f"expected JSON object in {self._path}"
            raise TypeError(message)
        return Credentials(
            access_token=_required_string(value, "access_token"),
            refresh_token=_required_string(value, "refresh_token"),
            account_id=_required_string(value, "account_id"),
            expires_at=_required_number(value, "expires_at"),
        )

    def save(self, credentials):
        self._path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(self._path.parent, 0o700)
        temporary_path = self._path.with_name(
            f".{self._path.name}.{secrets.token_hex(8)}"
        )
        descriptor = os.open(
            temporary_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600
        )
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as file:
                json.dump(
                    {
                        "access_token": credentials.access_token,
                        "refresh_token": credentials.refresh_token,
                        "account_id": credentials.account_id,
                        "expires_at": credentials.expires_at,
                    },
                    file,
                )
                file.write("\n")
                file.flush()
                os.fsync(file.fileno())
            os.replace(temporary_path, self._path)
        finally:
            temporary_path.unlink(missing_ok=True)

    def delete(self):
        self._path.unlink(missing_ok=True)


class CodexAuth:
    def __init__(self, store, config):
        self._store = store
        self._config = config
        self._refresh_lock = threading.Lock()

    @property
    def is_authenticated(self):
        return self._store.load() is not None

    def login(self, visit):
        logger = logging.getLogger(__name__)
        logger.info("Codex login starting")
        verifier = secrets.token_urlsafe(64)
        challenge = _base64_url(hashlib.sha256(verifier.encode()).digest())
        state = secrets.token_urlsafe(32)
        callback = {}

        class CallbackHandler(BaseHTTPRequestHandler):
            def do_GET(self):
                request_url = urlsplit(self.path)
                if request_url.path != "/auth/callback":
                    self.send_error(404)
                    return
                parameters = parse_qs(request_url.query)
                if parameters.get("state") != [state]:
                    callback["error"] = "Invalid OAuth state"
                    self._respond(400, b"Invalid OAuth state. Return to Clive.")
                    return
                if "error" in parameters:
                    callback["error"] = parameters.get(
                        "error_description", parameters["error"]
                    )[0]
                    self._respond(
                        400, b"Authorization failed. Return to Clive."
                    )
                    return
                codes = parameters.get("code")
                if not codes:
                    callback["error"] = "Missing authorization code"
                    self._respond(400, b"Missing authorization code.")
                    return
                callback["code"] = codes[0]
                self._respond(200, b"Authorization complete. Return to Clive.")

            def _respond(self, status, body):
                self.send_response(status)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format, *args):
                pass

        server = HTTPServer(
            ("localhost", self._config["callback_port"]), CallbackHandler
        )
        redirect_uri = f"http://localhost:{server.server_port}/auth/callback"
        authorization_url = self._authorization_url(
            redirect_uri, challenge, state
        )
        deadline = time.monotonic() + self._config["login_timeout_seconds"]
        try:
            visit(authorization_url)
            while not callback and time.monotonic() < deadline:
                server.timeout = min(1, deadline - time.monotonic())
                server.handle_request()
        finally:
            server.server_close()

        if "error" in callback:
            raise RuntimeError(callback["error"])
        if "code" not in callback:
            message = "Codex login timed out"
            raise TimeoutError(message)
        credentials = self._exchange_authorization_code(
            authorization_code=callback["code"],
            code_verifier=verifier,
            redirect_uri=redirect_uri,
        )
        self._store.save(credentials)
        logger.info("Codex login completed")
        return credentials

    def valid_credentials(self):
        with self._refresh_lock:
            return self._valid_credentials()

    def _valid_credentials(self):
        credentials = self._store.load()
        if credentials is None:
            message = "Not signed in. Run 'login'."
            raise NotAuthenticated(message)
        if (
            credentials.expires_at
            >= time.time() + self._config["refresh_margin_seconds"]
        ):
            logging.getLogger(__name__).debug("using current Codex credentials")
            return credentials

        logging.getLogger(__name__).info("refreshing Codex credentials")
        refreshed = self._refresh(credentials)
        self._store.save(refreshed)
        logging.getLogger(__name__).info("Codex credentials refreshed")
        return refreshed

    def logout(self):
        self._store.delete()
        logging.getLogger(__name__).info("Codex credentials deleted")

    def _exchange_authorization_code(
        self, *, authorization_code, code_verifier, redirect_uri
    ):
        response = self._request_token({
            "grant_type": "authorization_code",
            "code": authorization_code,
            "redirect_uri": redirect_uri,
            "client_id": self._config["client_id"],
            "code_verifier": code_verifier,
        })
        return _credentials_from_token_response(response)

    def _authorization_url(self, redirect_uri, challenge, state):
        query = urlencode({
            "response_type": "code",
            "client_id": self._config["client_id"],
            "redirect_uri": redirect_uri,
            "scope": self._config["scope"],
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "id_token_add_organizations": "true",
            "codex_cli_simplified_flow": "true",
            "state": state,
            "originator": self._config["originator"],
        })
        return f"{self._config['issuer']}/oauth/authorize?{query}"

    def _refresh(self, credentials):
        response = self._request_token({
            "grant_type": "refresh_token",
            "refresh_token": credentials.refresh_token,
            "client_id": self._config["client_id"],
        })
        return _credentials_from_token_response(
            response, fallback_account_id=credentials.account_id
        )

    def _request_token(self, fields):
        return request_json(
            f"{self._config['issuer']}/oauth/token",
            body=urlencode(fields).encode("ascii"),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            timeout=TOKEN_TIMEOUT_SECONDS,
        )


def _credentials_from_token_response(response, *, fallback_account_id=None):
    access_token = _required_string(response, "access_token")
    account_id = _extract_account_id(response.get("id_token"))
    if account_id is None:
        account_id = _extract_account_id(access_token)
    if account_id is None:
        account_id = fallback_account_id
    if account_id is None:
        message = "OpenAI response has no account ID"
        raise ValueError(message)
    return Credentials(
        access_token=access_token,
        refresh_token=_required_string(response, "refresh_token"),
        account_id=account_id,
        expires_at=time.time() + _required_number(response, "expires_in"),
    )


def _extract_account_id(token):
    if not isinstance(token, str):
        return None
    parts = token.split(".")
    if len(parts) != 3:
        return None
    try:
        payload = parts[1] + "=" * (-len(parts[1]) % 4)
        claims = json.loads(base64.urlsafe_b64decode(payload).decode("utf-8"))
    except ValueError, UnicodeDecodeError, json.JSONDecodeError:
        return None
    if not isinstance(claims, dict):
        return None

    account_id = claims.get("chatgpt_account_id")
    if isinstance(account_id, str):
        return account_id
    auth_claims = claims.get("https://api.openai.com/auth")
    if isinstance(auth_claims, dict):
        account_id = auth_claims.get("chatgpt_account_id")
        if isinstance(account_id, str):
            return account_id
    organizations = claims.get("organizations")
    if isinstance(organizations, list) and organizations:
        organization = organizations[0]
        if isinstance(organization, dict) and isinstance(
            organization.get("id"), str
        ):
            return organization["id"]
    return None


def _required_string(value, key):
    item = value[key]
    if not isinstance(item, str):
        message = f"{key} must be a string"
        raise TypeError(message)
    return item


def _required_number(value, key):
    item = value[key]
    if isinstance(item, bool) or not isinstance(item, int | float):
        message = f"{key} must be a number"
        raise TypeError(message)
    return float(item)


def _base64_url(value):
    return base64.urlsafe_b64encode(value).decode("ascii").rstrip("=")
