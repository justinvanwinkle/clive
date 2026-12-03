import time

from clive.auth import NotAuthenticated
from clive.constants import META_AUTH_FILENAME
from clive.constants import METERED_BILLING
from clive.constants import SUBSCRIPTION_BILLING
from clive.providers.http import HttpError
from clive.providers.http import request_json
from clive.providers.oauth import DeviceCodeAuth
from clive.providers.private_file import CredentialFile
from clive.providers.private_file import optional_string
from clive.providers.private_file import require_number
from clive.providers.private_file import require_string


class MetaCredentialStore(CredentialFile):
    filename = META_AUTH_FILENAME
    label = "Meta"

    def validate(self, credentials):
        require_string(credentials, "access_token", label="Meta")
        optional_string(credentials, "refresh_token", label="Meta")
        require_number(credentials, "expires_at", label="Meta", positive=False)
        optional_string(credentials, "api_key", label="Meta")
        optional_string(credentials, "base_url", label="Meta")
        if not isinstance(credentials.get("subs_active"), bool):
            message = "Meta subs_active must be a boolean"
            raise ValueError(message)


class MetaAuth(DeviceCodeAuth):
    label = "Meta"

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
        super().__init__(
            store,
            config,
            clock=clock,
            wall_clock=wall_clock,
            wait=wait,
            request=request,
        )
        self._minted = False
        self._billing_mode = SUBSCRIPTION_BILLING

    @property
    def billing_mode(self):
        return self._billing_mode

    def login(self, visit, read_line=None):
        with self._serialized():
            deadline = self._clock() + self._config["login_timeout_seconds"]
            response, deadline = self._authorize_device(
                visit, deadline=deadline
            )
            credentials = self._credentials(response)
            # A login the Models API would reject must fail here, where
            # the mint response can still name the required action.
            minted = self._mint(credentials["access_token"], deadline=deadline)
            credentials = self._apply_mint(credentials, minted)
            self._store.save(credentials)
            self._minted = True
            return credentials

    def logout(self):
        with self._serialized():
            self._store.delete()
            self._minted = False

    def valid_api_key(self):
        with self._serialized():
            credentials = self._load()
            if not self._minted or not credentials["api_key"]:
                credentials = self._refreshed(credentials)
                minted = self._mint(credentials["access_token"])
                credentials = self._apply_mint(credentials, minted)
                self._store.save(credentials)
                self._minted = True
            self._billing_mode = _billing(credentials)
            return credentials["api_key"]

    def account_snapshot(self):
        """Return a fresh mint response without its API key, for quotas."""
        with self._serialized():
            credentials = self._refreshed(self._load())
            minted = self._mint(credentials["access_token"])
            credentials = self._apply_mint(credentials, minted)
            self._store.save(credentials)
            self._minted = True
            self._billing_mode = _billing(credentials)
            return {
                key: value for key, value in minted.items() if key != "api_key"
            }

    def _load(self):
        credentials = self._store.load()
        if credentials is None:
            message = "Not signed in to Meta. Run '/login'."
            raise NotAuthenticated(message)
        self._billing_mode = _billing(credentials)
        return credentials

    def _refreshed(self, credentials):
        expires_at = credentials["expires_at"]
        refresh = credentials["refresh_token"]
        # Zero records unknown expiry; the mint endpoint decides validity.
        if not refresh or expires_at <= 0:
            return credentials
        if expires_at > (
            self._wall_clock() + self._config["refresh_margin_seconds"]
        ):
            return credentials
        response = self._post(
            self._config["token_url"],
            {"grant_type": "refresh_token", "refresh_token": refresh},
        )
        return self._credentials(response, refresh_token=refresh)

    def _apply_mint(self, credentials, minted):
        api_key = minted.get("api_key")
        if not isinstance(api_key, str) or not api_key:
            action = minted.get("action_url")
            if isinstance(action, str) and action:
                where = action
            else:
                where = "https://dev.meta.ai"
            message = (
                "Meta returned no Models API key for this account; "
                f"finish account setup at {where}, then run '/login'."
            )
            raise RuntimeError(message)
        base_url = minted.get("base_url")
        subs = minted.get("is_subs_active")
        return {
            **credentials,
            "api_key": api_key,
            "base_url": base_url if isinstance(base_url, str) else "",
            "subs_active": subs if isinstance(subs, bool) else False,
        }

    def _mint(self, access_token, *, deadline=None):
        timeout = self._request_timeout(deadline)
        try:
            return self._request(
                self._config["mint_url"],
                body=b"{}",
                headers={
                    "Authorization": f"Bearer {access_token}",
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                },
                timeout=timeout,
            )
        except HttpError as error:
            if error.status in {401, 403}:
                message = "Meta sign-in is no longer valid. Run '/login'."
                raise NotAuthenticated(message) from error
            raise

    def _credentials(self, response, *, refresh_token=""):
        access = require_string(response, "access_token", label="Meta")
        refresh = optional_string(
            response, "refresh_token", label="Meta", default=refresh_token
        )
        return {
            "access_token": access,
            "refresh_token": refresh,
            "expires_at": self._token_expiry(access, response),
            "api_key": "",
            "base_url": "",
            "subs_active": False,
        }


def _billing(credentials):
    if credentials.get("subs_active"):
        return SUBSCRIPTION_BILLING
    return METERED_BILLING
