from clive.auth import NotAuthenticated
from clive.constants import SUBSCRIPTION_BILLING
from clive.constants import XAI_AUTH_FILENAME
from clive.providers.oauth import DeviceCodeAuth
from clive.providers.private_file import CredentialFile
from clive.providers.private_file import require_number
from clive.providers.private_file import require_string


class XaiCredentialStore(CredentialFile):
    filename = XAI_AUTH_FILENAME
    label = "xAI"

    def validate(self, credentials):
        require_string(credentials, "access_token", label="xAI")
        require_string(credentials, "refresh_token", label="xAI")
        require_number(credentials, "expires_at", label="xAI", positive=False)


class XaiAuth(DeviceCodeAuth):
    billing_mode = SUBSCRIPTION_BILLING
    label = "xAI"

    def login(self, visit, read_line=None):
        with self._serialized():
            deadline = self._clock() + self._config["login_timeout_seconds"]
            response, _deadline = self._authorize_device(
                visit, deadline=deadline
            )
            credentials = self._credentials(response)
            self._store.save(credentials)
            return credentials

    def valid_api_key(self):
        with self._serialized():
            credentials = self._store.load()
            if credentials is None:
                message = "Not signed in to xAI. Run '/login'."
                raise NotAuthenticated(message)
            if credentials["expires_at"] <= (
                self._wall_clock() + self._config["refresh_margin_seconds"]
            ):
                response = self._post(
                    self._config["token_url"],
                    {
                        "grant_type": "refresh_token",
                        "refresh_token": credentials["refresh_token"],
                    },
                )
                credentials = self._credentials(
                    response, refresh_token=credentials["refresh_token"]
                )
                self._store.save(credentials)
            return credentials["access_token"]

    def _credentials(self, response, *, refresh_token=None):
        access = require_string(response, "access_token", label="xAI")
        refresh = require_string(
            response, "refresh_token", label="xAI", default=refresh_token
        )
        return {
            "access_token": access,
            "refresh_token": refresh,
            "expires_at": self._token_expiry(access, response),
        }
