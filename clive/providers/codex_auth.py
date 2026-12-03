import logging
import secrets
import time
from http.server import BaseHTTPRequestHandler
from http.server import HTTPServer
from urllib.parse import parse_qs
from urllib.parse import urlencode
from urllib.parse import urlsplit

from clive.auth import NotAuthenticated
from clive.constants import SUBSCRIPTION_BILLING
from clive.providers.http import request_json
from clive.providers.oauth import jwt_claims
from clive.providers.oauth import pkce_pair
from clive.providers.private_file import CredentialFile
from clive.providers.private_file import require_number
from clive.providers.private_file import require_string

log = logging.getLogger(__name__)

# An OAuth exchange is a short interactive round trip; a stalled one
# should surface as a login failure rather than a hang.
TOKEN_TIMEOUT_SECONDS = 30


class Credentials:
    def __init__(self, access_token, refresh_token, account_id, expires_at):
        self.access_token = access_token
        self.refresh_token = refresh_token
        self.account_id = account_id
        self.expires_at = expires_at

    def __eq__(self, other):
        if not isinstance(other, Credentials):
            return NotImplemented
        return (
            self.access_token == other.access_token
            and self.refresh_token == other.refresh_token
            and self.account_id == other.account_id
            and self.expires_at == other.expires_at
        )


class CredentialStore(CredentialFile):
    filename = "auth.json"
    label = "Codex"

    def load(self):
        credentials = super().load()
        if credentials is None:
            return None
        return Credentials(
            access_token=credentials["access_token"],
            refresh_token=credentials["refresh_token"],
            account_id=credentials["account_id"],
            expires_at=float(credentials["expires_at"]),
        )

    def validate(self, credentials):
        require_string(credentials, "access_token", label="Codex")
        require_string(credentials, "refresh_token", label="Codex")
        require_string(credentials, "account_id", label="Codex")
        require_number(credentials, "expires_at", label="Codex", positive=False)

    def save(self, credentials):
        super().save({
            "access_token": credentials.access_token,
            "refresh_token": credentials.refresh_token,
            "account_id": credentials.account_id,
            "expires_at": credentials.expires_at,
        })


class CodexAuth:
    billing_mode = SUBSCRIPTION_BILLING

    def __init__(self, store, config, *, lock_poll_seconds):
        self._store = store
        self._config = config
        self._lock_poll_seconds = lock_poll_seconds

    def _locked(self):
        return self._store.locked(
            time.monotonic() + TOKEN_TIMEOUT_SECONDS,
            time.monotonic,
            time.sleep,
            self._lock_poll_seconds,
        )

    @property
    def is_authenticated(self):
        return self._store.load() is not None

    def matches_account(self, account_id):
        credentials = self._store.load()
        return credentials is not None and credentials.account_id == account_id

    def login(self, visit, read_line=None):
        log.info("Codex login starting")
        verifier, challenge = pkce_pair(64)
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
        with self._locked():
            self._store.save(credentials)
        log.info("Codex login completed")
        return credentials

    def valid_credentials(self):
        with self._locked():
            return self._valid_credentials()

    def _valid_credentials(self):
        credentials = self._store.load()
        if credentials is None:
            message = "Not signed in. Run '/login'."
            raise NotAuthenticated(message)
        if (
            credentials.expires_at
            >= time.time() + self._config["refresh_margin_seconds"]
        ):
            log.debug("using current Codex credentials")
            return credentials

        log.info("refreshing Codex credentials")
        refreshed = self._refresh(credentials)
        self._store.save(refreshed)
        log.info("Codex credentials refreshed")
        return refreshed

    def logout(self):
        with self._locked():
            self._store.delete()
        log.info("Codex credentials deleted")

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
    access_token = require_string(response, "access_token", label="OpenAI")
    account_id = _extract_account_id(response.get("id_token"))
    if account_id is None:
        account_id = _extract_account_id(access_token)
    if account_id is None:
        account_id = fallback_account_id
    if account_id is None:
        message = "OpenAI response has no account ID"
        raise ValueError(message)
    refresh_token = require_string(response, "refresh_token", label="OpenAI")
    expires_in = require_number(
        response, "expires_in", label="OpenAI", positive=False
    )
    return Credentials(
        access_token=access_token,
        refresh_token=refresh_token,
        account_id=account_id,
        expires_at=time.time() + float(expires_in),
    )


def _extract_account_id(token):
    if not isinstance(token, str):
        return None
    claims = jwt_claims(token)
    if claims is None:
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
