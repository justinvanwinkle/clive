import base64
import json
import os
import secrets
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from clive.http import HttpError
from clive.http import request_json

ISSUER = "https://auth.openai.com"
CLIENT_ID = "app_EMoamEEZ73f0CkXaXp7hrann"
DEVICE_VERIFICATION_URL = f"{ISSUER}/codex/device"


@dataclass(frozen=True)
class Credentials:
    access_token: str
    refresh_token: str
    account_id: str
    expires_at: float


@dataclass(frozen=True)
class DeviceAuthorization:
    device_auth_id: str
    user_code: str
    interval_seconds: int


class NotAuthenticated(RuntimeError):
    pass


class CredentialStore:
    def __init__(self, path: Path) -> None:
        self._path = path

    @classmethod
    def default(cls) -> "CredentialStore":
        data_home = os.environ.get("XDG_DATA_HOME")
        root = (
            Path(data_home) if data_home else Path.home() / ".local" / "share"
        )
        return cls(root / "clive" / "auth.json")

    def load(self) -> Credentials | None:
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

    def save(self, credentials: Credentials) -> None:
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

    def delete(self) -> None:
        self._path.unlink(missing_ok=True)


class CodexAuth:
    def __init__(
        self,
        store: CredentialStore,
        *,
        issuer: str = ISSUER,
        client_id: str = CLIENT_ID,
    ) -> None:
        self._store = store
        self._issuer = issuer
        self._client_id = client_id

    @property
    def is_authenticated(self) -> bool:
        return self._store.load() is not None

    def begin_device_authorization(self) -> DeviceAuthorization:
        payload = json.dumps({"client_id": self._client_id}).encode("utf-8")
        response = request_json(
            f"{self._issuer}/api/accounts/deviceauth/usercode",
            body=payload,
            headers={"Content-Type": "application/json", "User-Agent": "clive"},
        )
        interval = int(_required_string(response, "interval"))
        return DeviceAuthorization(
            device_auth_id=_required_string(response, "device_auth_id"),
            user_code=_required_string(response, "user_code"),
            interval_seconds=max(interval, 1),
        )

    def complete_device_authorization(
        self, device: DeviceAuthorization
    ) -> Credentials:
        deadline = time.monotonic() + 15 * 60
        while time.monotonic() < deadline:
            try:
                response = self._poll_device_authorization(device)
            except HttpError as error:
                if error.status not in (403, 404):
                    raise
                time.sleep(device.interval_seconds + 3)
                continue

            credentials = self._exchange_authorization_code(
                authorization_code=_required_string(
                    response, "authorization_code"
                ),
                code_verifier=_required_string(response, "code_verifier"),
            )
            self._store.save(credentials)
            return credentials

        message = "Codex login timed out"
        raise TimeoutError(message)

    def valid_credentials(self) -> Credentials:
        credentials = self._store.load()
        if credentials is None:
            message = "Not signed in. Run 'login'."
            raise NotAuthenticated(message)
        if credentials.expires_at >= time.time() + 60:
            return credentials

        refreshed = self._refresh(credentials)
        self._store.save(refreshed)
        return refreshed

    def logout(self) -> None:
        self._store.delete()

    def _poll_device_authorization(
        self, device: DeviceAuthorization
    ) -> dict[str, Any]:
        payload = json.dumps({
            "device_auth_id": device.device_auth_id,
            "user_code": device.user_code,
        }).encode("utf-8")
        return request_json(
            f"{self._issuer}/api/accounts/deviceauth/token",
            body=payload,
            headers={"Content-Type": "application/json", "User-Agent": "clive"},
        )

    def _exchange_authorization_code(
        self, *, authorization_code: str, code_verifier: str
    ) -> Credentials:
        response = self._request_token({
            "grant_type": "authorization_code",
            "code": authorization_code,
            "redirect_uri": f"{self._issuer}/deviceauth/callback",
            "client_id": self._client_id,
            "code_verifier": code_verifier,
        })
        return _credentials_from_token_response(response)

    def _refresh(self, credentials: Credentials) -> Credentials:
        response = self._request_token({
            "grant_type": "refresh_token",
            "refresh_token": credentials.refresh_token,
            "client_id": self._client_id,
        })
        return _credentials_from_token_response(
            response, fallback_account_id=credentials.account_id
        )

    def _request_token(self, fields: dict[str, str]) -> dict[str, Any]:
        return request_json(
            f"{self._issuer}/oauth/token",
            body=urlencode(fields).encode("ascii"),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )


def _credentials_from_token_response(
    response: dict[str, Any], *, fallback_account_id: str | None = None
) -> Credentials:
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


def _extract_account_id(token: object) -> str | None:
    if not isinstance(token, str):
        return None
    parts = token.split(".")
    if len(parts) != 3:
        return None
    try:
        payload = parts[1] + "=" * (-len(parts[1]) % 4)
        claims = json.loads(base64.urlsafe_b64decode(payload).decode("utf-8"))
    except (ValueError, UnicodeDecodeError, json.JSONDecodeError):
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


def _required_string(value: dict[str, Any], key: str) -> str:
    item = value[key]
    if not isinstance(item, str):
        message = f"{key} must be a string"
        raise TypeError(message)
    return item


def _required_number(value: dict[str, Any], key: str) -> float:
    item = value[key]
    if isinstance(item, bool) or not isinstance(item, int | float):
        message = f"{key} must be a number"
        raise TypeError(message)
    return float(item)
