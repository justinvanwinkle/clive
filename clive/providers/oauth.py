import base64
import hashlib
import json
import secrets
import threading
import time
from contextlib import contextmanager
from urllib.parse import parse_qsl
from urllib.parse import urlencode
from urllib.parse import urlsplit
from urllib.parse import urlunsplit

from clive.constants import OAUTH_DEVICE_CODE_GRANT_TYPE
from clive.constants import OAUTH_DEVICE_SLOW_DOWN_SECONDS
from clive.providers.http import HttpError
from clive.providers.http import request_json
from clive.providers.private_file import require_number
from clive.providers.private_file import require_string


class DeviceCodeAuth:
    label = "provider"

    def __init__(
        self,
        store,
        config,
        *,
        clock=time.monotonic,
        wall_clock=time.time,
        wait=time.sleep,
        request=request_json,
    ):
        self._store = store
        self._config = config
        self._clock = clock
        self._wall_clock = wall_clock
        self._wait = wait
        self._request = request
        self._lock = threading.Lock()

    @contextmanager
    def _serialized(self):
        timeout = self._config["login_timeout_seconds"]
        deadline = self._clock() + timeout
        if not self._lock.acquire(timeout=timeout):
            message = f"Timed out waiting for {self.label} authentication"
            raise TimeoutError(message)
        try:
            with self._store.locked(
                deadline,
                self._clock,
                self._wait,
                self._config["poll_interval_seconds"],
            ):
                yield
        finally:
            self._lock.release()

    @property
    def is_authenticated(self):
        with self._serialized():
            return self._store.load() is not None

    def logout(self):
        with self._serialized():
            self._store.delete()

    def _authorize_device(self, visit, *, deadline):
        label = self.label
        fields = (
            {"scope": self._config["scope"]} if "scope" in self._config else {}
        )
        device = self._post(
            self._config["device_authorization_url"], fields, deadline=deadline
        )
        device_code = require_string(device, "device_code", label=label)
        user_code = require_string(device, "user_code", label=label)
        uri = require_string(device, "verification_uri", label=label)
        expires_in = require_number(device, "expires_in", label=label)
        deadline = min(deadline, self._clock() + expires_in)
        interval = self._config["poll_interval_seconds"]
        if "interval" in device:
            device_interval = require_number(device, "interval", label=label)
            interval = max(interval, device_interval)
        if device.get("verification_uri_complete"):
            uri = require_string(
                device, "verification_uri_complete", label=label
            )
        else:
            parts = urlsplit(uri)
            query = dict(parse_qsl(parts.query))
            query["user_code"] = user_code
            uri = urlunsplit(parts._replace(query=urlencode(query)))
        visit(uri)
        while True:
            remaining = deadline - self._clock()
            if remaining <= 0:
                message = f"{label} device authorization timed out"
                raise TimeoutError(message)
            self._wait(min(interval, remaining))
            try:
                response = self._post(
                    self._config["token_url"],
                    {
                        "grant_type": OAUTH_DEVICE_CODE_GRANT_TYPE,
                        "device_code": device_code,
                    },
                    deadline=deadline,
                )
            except HttpError as error:
                try:
                    body = json.loads(error.body)
                except ValueError:
                    raise error from None
                code = body.get("error") if isinstance(body, dict) else None
                if code == "authorization_pending":
                    continue
                if code == "slow_down":
                    interval += OAUTH_DEVICE_SLOW_DOWN_SECONDS
                    continue
                if code in {"access_denied", "authorization_denied"}:
                    message = f"{label} device authorization was denied"
                    raise RuntimeError(message) from error
                if code == "expired_token":
                    message = f"{label} device code expired; run '/login'"
                    raise TimeoutError(message) from error
                raise
            return response, deadline

    def _request_timeout(self, deadline=None):
        timeout = self._config["request_timeout_seconds"]
        if deadline is not None:
            timeout = min(timeout, deadline - self._clock())
            if timeout <= 0:
                message = f"{self.label} device authorization timed out"
                raise TimeoutError(message)
        return timeout

    def _post(self, url, fields, *, deadline=None):
        return self._request(
            url,
            body=urlencode({
                "client_id": self._config["client_id"],
                **fields,
            }).encode("ascii"),
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "Accept": "application/json",
            },
            timeout=self._request_timeout(deadline),
        )

    def _token_expiry(self, access, response):
        # Unknown expiry stays zero so the next request refreshes or rechecks.
        # JWT claims schedule refresh attempts, never authentication.
        expires_at = jwt_expiry(access)
        if "expires_in" in response:
            expires_in = require_number(
                response, "expires_in", label=self.label
            )
            expires = self._wall_clock() + expires_in
            expires_at = (
                expires if expires_at is None else min(expires, expires_at)
            )
        return 0 if expires_at is None else expires_at


def pkce_pair(size):
    """Return a PKCE verifier of size random bytes and its S256 challenge."""
    verifier = _base64_url(secrets.token_bytes(size))
    challenge = _base64_url(hashlib.sha256(verifier.encode()).digest())
    return verifier, challenge


def jwt_claims(token):
    """Decode a JWT payload without verifying it; None unless an object."""
    parts = token.split(".")
    if len(parts) != 3:
        return None
    try:
        payload = parts[1] + "=" * (-len(parts[1]) % 4)
        claims = json.loads(base64.urlsafe_b64decode(payload).decode("utf-8"))
    except ValueError, UnicodeDecodeError:
        return None
    return claims if isinstance(claims, dict) else None


def jwt_expiry(token):
    claims = jwt_claims(token)
    if claims is None or "exp" not in claims:
        return None
    try:
        return require_number(claims, "exp")
    except ValueError:
        return None


def _base64_url(value):
    return base64.urlsafe_b64encode(value).decode("ascii").rstrip("=")
