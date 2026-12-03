import json
import logging
import re
import subprocess
import threading
import time
from urllib.parse import urlencode

from clive.auth import AuthenticationUnavailable
from clive.auth import NotAuthenticated
from clive.constants import CLAUDE_AUTH_FILENAME
from clive.constants import CLAUDE_OAUTH_BILLING_TEMPLATE
from clive.constants import CLAUDE_OAUTH_SYSTEM_PREFIX
from clive.constants import CLAUDE_OAUTH_USER_AGENT_TEMPLATE
from clive.constants import SUBSCRIPTION_BILLING
from clive.providers.http import request_json
from clive.providers.oauth import pkce_pair
from clive.providers.private_file import CredentialFile
from clive.providers.private_file import require_number
from clive.providers.private_file import require_string

log = logging.getLogger(__name__)

CODE_PROMPT = "Paste the authorization code shown in the browser: "
_VERSION_PATTERN = re.compile(r"\d+\.\d+\.\d+")


class ClaudeCredentialStore(CredentialFile):
    filename = CLAUDE_AUTH_FILENAME
    label = "Claude"

    def validate(self, credentials):
        require_string(credentials, "access_token", label="Claude token")
        require_string(credentials, "refresh_token", label="Claude token")
        require_number(
            credentials, "expires_at", label="Claude", positive=False
        )


class ClaudeSubscriptionAuth:
    billing_mode = SUBSCRIPTION_BILLING

    def __init__(
        self, store, config, *, wall_clock=time.time, request=request_json
    ):
        self._store = store
        self._config = config
        self._wall_clock = wall_clock
        self._request = request
        self._lock = threading.Lock()
        # Resolved on first use: spawning the CLI costs real time, and a
        # missing CLI should fail the request that needs it, not startup.
        # Its own lock, because token refresh asks for it under `_lock`.
        self._version_lock = threading.Lock()
        self._claude_version = None

    @property
    def is_authenticated(self):
        with self._lock:
            return self._store.load() is not None

    def login(self, visit, read_line):
        if read_line is None:
            message = (
                "Claude login needs an interactive terminal to paste the "
                "authorization code."
            )
            raise AuthenticationUnavailable(message)
        log.info("Claude login starting")
        verifier, challenge = pkce_pair(32)
        # Anthropic's console callback displays "<code>#<state>" for the user
        # to copy. The verifier doubles as the state, as Claude Code's own
        # flow does; the token endpoint receives both fields.
        query = urlencode({
            "code": "true",
            "client_id": self._config["client_id"],
            "response_type": "code",
            "redirect_uri": self._config["redirect_uri"],
            "scope": self._config["scope"],
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "state": verifier,
        })
        visit(f"{self._config['authorize_url']}?{query}")
        pasted = read_line(CODE_PROMPT).strip()
        if not pasted:
            message = "No authorization code was entered."
            raise RuntimeError(message)
        code, _separator, state = pasted.partition("#")
        if state and state != verifier:
            message = "The authorization code belongs to a different login."
            raise RuntimeError(message)
        response = self._post({
            "code": code,
            "state": verifier,
            "grant_type": "authorization_code",
            "client_id": self._config["client_id"],
            "redirect_uri": self._config["redirect_uri"],
            "code_verifier": verifier,
        })
        credentials = self._credentials(response)
        with self._lock:
            self._store.save(credentials)
        log.info("Claude login completed")
        return credentials

    def logout(self):
        with self._lock:
            self._store.delete()
        log.info("Claude credentials deleted")

    def access_token(self):
        with self._lock:
            credentials = self._store.load()
            if credentials is None:
                message = "Not signed in. Run '/login'."
                raise NotAuthenticated(message)
            refresh_at = (
                self._wall_clock() + self._config["refresh_margin_seconds"]
            )
            if credentials["expires_at"] > refresh_at:
                return credentials["access_token"]
            log.info("refreshing Claude credentials")
            response = self._post({
                "grant_type": "refresh_token",
                "refresh_token": credentials["refresh_token"],
                "client_id": self._config["client_id"],
            })
            credentials = self._credentials(
                response, refresh_token=credentials["refresh_token"]
            )
            self._store.save(credentials)
            log.info("Claude credentials refreshed")
            return credentials["access_token"]

    def request_headers(self):
        return {
            "Authorization": f"Bearer {self.access_token()}",
            "User-Agent": self.user_agent(),
        }

    def system_prefix_texts(self):
        """System blocks that precede the caller's prompt, in order."""
        version = self.claude_version()
        return [
            CLAUDE_OAUTH_BILLING_TEMPLATE.format(version=version),
            CLAUDE_OAUTH_SYSTEM_PREFIX,
        ]

    def user_agent(self):
        return CLAUDE_OAUTH_USER_AGENT_TEMPLATE.format(
            version=self.claude_version()
        )

    def claude_version(self):
        with self._version_lock:
            if self._claude_version is None:
                self._claude_version = _installed_claude_version(
                    self._config["claude_command"],
                    self._config["request_timeout_seconds"],
                )
            return self._claude_version

    def _post(self, fields):
        return self._request(
            self._config["token_url"],
            body=json.dumps(fields).encode("utf-8"),
            # Cloudflare in front of the token endpoint rejects urllib's
            # default user agent (error 1010), so identify as the CLI here too.
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json",
                "User-Agent": self.user_agent(),
            },
            timeout=self._config["request_timeout_seconds"],
        )

    def _credentials(self, response, *, refresh_token=None):
        refresh = require_string(
            response,
            "refresh_token",
            label="Claude token",
            default=refresh_token,
        )
        expires_in = require_number(
            response, "expires_in", label="Claude", positive=False
        )
        return {
            "access_token": require_string(
                response, "access_token", label="Claude token"
            ),
            "refresh_token": refresh,
            "expires_at": self._wall_clock() + expires_in,
        }


def _installed_claude_version(command, timeout_seconds):
    try:
        result = subprocess.run(
            [*command, "--version"],
            check=True,
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
        )
    except FileNotFoundError as error:
        message = (
            f"Claude Code command {command[0]!r} was not found; Clive "
            "presents its version to the subscription endpoint."
        )
        raise RuntimeError(message) from error
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as error:
        message = f"{command[0]} --version failed: {error}"
        raise RuntimeError(message) from error
    match = _VERSION_PATTERN.search(result.stdout)
    if match is None:
        message = (
            f"{command[0]} --version printed no version: {result.stdout!r}"
        )
        raise RuntimeError(message)
    return match.group()
