import json
from urllib.parse import parse_qs
from urllib.parse import urlsplit

import pytest

from clive.auth import NotAuthenticated
from clive.providers.http import HttpError
from clive.providers.meta_auth import MetaAuth
from clive.providers.meta_auth import MetaCredentialStore


class Clock:
    def __init__(self):
        self.now = 1000
        self.waits = []

    def time(self):
        return self.now

    def wait(self, seconds):
        self.waits.append(seconds)
        self.now += seconds


class Issuer:
    """Device authorization, token, and mint endpoints in one fake."""

    def __init__(self, outcomes, *, mint_outcomes=()):
        self.outcomes = list(outcomes)
        self.mint_outcomes = list(mint_outcomes)
        self.mint_calls = 0

    def request(self, url, *, body, headers, timeout):
        assert timeout > 0
        if url.endswith("/key"):
            return self._mint(body, headers)
        assert headers["Content-Type"] == ("application/x-www-form-urlencoded")
        fields = parse_qs(body.decode())
        assert fields["client_id"] == ["test-client"]
        if url.endswith("/device"):
            assert set(fields) == {"client_id"}
            return {
                "device_code": "secret-device",
                "user_code": "ABCD-EFGH",
                "verification_uri": "https://example.test/verify?existing=1",
                "interval": 2,
                "expires_in": 100,
            }
        if fields["grant_type"] == ["refresh_token"]:
            assert fields["refresh_token"] == ["refresh-old"]
        else:
            assert fields["device_code"] == ["secret-device"]
            assert fields["grant_type"] == [
                "urn:ietf:params:oauth:grant-type:device_code"
            ]
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, str):
            status = 401 if outcome == "unauthorized" else 400
            raise HttpError(status, json.dumps({"error": outcome}))
        return outcome

    def _mint(self, body, headers):
        self.mint_calls += 1
        assert headers["Content-Type"] == "application/json"
        assert json.loads(body) == {}
        outcome = self.mint_outcomes.pop(0)
        if isinstance(outcome, int):
            raise HttpError(outcome, '{"title":"Authentication Error"}')
        expected = outcome.pop("bearer", "account-token")
        assert headers["Authorization"] == f"Bearer {expected}"
        return outcome


@pytest.fixture
def config():
    return {
        "device_authorization_url": "https://example.test/device",
        "token_url": "https://example.test/token",
        "mint_url": "https://example.test/key",
        "client_id": "test-client",
        "login_timeout_seconds": 30,
        "request_timeout_seconds": 5,
        "refresh_margin_seconds": 10,
        "poll_interval_seconds": 1,
    }


def make_auth(tmp_path, config, outcomes, mint_outcomes=()):
    store = MetaCredentialStore(tmp_path / "auth.json")
    clock = Clock()
    issuer = Issuer(outcomes, mint_outcomes=mint_outcomes)
    auth = MetaAuth(
        store,
        config,
        clock=clock.time,
        wall_clock=clock.time,
        wait=clock.wait,
        request=issuer.request,
    )
    return auth, store, clock, issuer


def minted(**changes):
    outcome = {
        "api_key": "minted-key",
        "base_url": "https://api.meta.ai/v1",
        "require_payment": False,
        "has_payment_method": True,
        "is_subs_active": True,
        "subs_tier_name": "Test Tier",
        "subs_usage": {
            "window": {
                "used_percent": 6,
                "window_duration_mins": 300,
                "resets_at": 1791864241,
            },
            "weekly": {"used_percent": 2, "resets_at": 1792368000},
        },
    }
    outcome.update(changes)
    return outcome


def grant(**changes):
    outcome = {"access_token": "account-token", "expires_in": 3600}
    outcome.update(changes)
    return outcome


def test_login_mints_key_and_saves_private_credentials(tmp_path, config):
    auth, store, clock, issuer = make_auth(
        tmp_path,
        config,
        ["authorization_pending", "slow_down", grant()],
        mint_outcomes=[minted()],
    )
    visited = []
    credentials = auth.login(visited.append)
    assert clock.waits == [2, 2, 7]
    query = parse_qs(urlsplit(visited[0]).query)
    assert query == {"existing": ["1"], "user_code": ["ABCD-EFGH"]}
    assert store.load() == credentials
    assert credentials["api_key"] == "minted-key"
    assert (tmp_path / "auth.json").stat().st_mode & 0o777 == 0o600
    assert auth.valid_api_key() == "minted-key"
    assert auth.valid_api_key() == "minted-key"
    assert issuer.mint_calls == 1
    assert auth.billing_mode == "subscription"
    assert auth.is_authenticated
    auth.logout()
    assert not auth.is_authenticated
    with pytest.raises(NotAuthenticated):
        auth.valid_api_key()


def test_valid_api_key_mints_once_per_process(tmp_path, config):
    auth, store, _, issuer = make_auth(
        tmp_path, config, [], mint_outcomes=[minted(api_key="fresh-key")]
    )
    store.save({
        "access_token": "account-token",
        "refresh_token": "",
        "expires_at": 5000,
        "api_key": "stale-key",
        "base_url": "https://api.meta.ai/v1",
        "subs_active": True,
    })
    assert auth.valid_api_key() == "fresh-key"
    assert auth.valid_api_key() == "fresh-key"
    assert issuer.mint_calls == 1
    assert store.load()["api_key"] == "fresh-key"


def test_login_without_usable_minted_key_saves_nothing(tmp_path, config):
    unpaid = minted(
        api_key=None,
        require_payment=True,
        has_payment_method=False,
        is_subs_active=False,
        action_url="https://example.test/pay",
    )
    auth, store, _, _ = make_auth(
        tmp_path, config, [grant()], mint_outcomes=[unpaid]
    )
    with pytest.raises(RuntimeError, match=r"example\.test/pay"):
        auth.login(lambda url: None)
    assert store.load() is None


@pytest.mark.parametrize(
    ("error", "exception"),
    [
        ("access_denied", RuntimeError),
        ("expired_token", TimeoutError),
        ("invalid_client", HttpError),
    ],
)
def test_login_failure_preserves_existing_credentials(
    tmp_path, config, error, exception
):
    auth, store, _, _ = make_auth(tmp_path, config, [error])
    old = {
        "access_token": "old",
        "refresh_token": "",
        "expires_at": 5000,
        "api_key": "old-key",
        "base_url": "",
        "subs_active": False,
    }
    store.save(old)
    with pytest.raises(exception):
        auth.login(lambda url: None)
    assert store.load() == old


def test_mint_rejection_reports_signed_out(tmp_path, config):
    auth, store, _, _ = make_auth(tmp_path, config, [], mint_outcomes=[401])
    store.save({
        "access_token": "stale-account-token",
        "refresh_token": "",
        "expires_at": 0,
        "api_key": "old-key",
        "base_url": "",
        "subs_active": True,
    })
    with pytest.raises(NotAuthenticated):
        auth.valid_api_key()


def test_expired_account_token_refreshes_before_mint(tmp_path, config):
    refreshed = grant(
        access_token="refreshed-token", refresh_token="refresh-new"
    )
    auth, store, _, _ = make_auth(
        tmp_path,
        config,
        [refreshed],
        mint_outcomes=[minted(bearer="refreshed-token")],
    )
    store.save({
        "access_token": "account-token",
        "refresh_token": "refresh-old",
        "expires_at": 999,
        "api_key": "old-key",
        "base_url": "",
        "subs_active": True,
    })
    assert auth.valid_api_key() == "minted-key"
    saved = store.load()
    assert saved["access_token"] == "refreshed-token"
    assert saved["refresh_token"] == "refresh-new"


def test_pay_as_you_go_account_bills_as_metered(tmp_path, config):
    auth, store, _, _ = make_auth(
        tmp_path, config, [], mint_outcomes=[minted(is_subs_active=False)]
    )
    store.save({
        "access_token": "account-token",
        "refresh_token": "",
        "expires_at": 5000,
        "api_key": "old-key",
        "base_url": "",
        "subs_active": False,
    })
    assert auth.valid_api_key() == "minted-key"
    assert auth.billing_mode == "metered"


def test_account_snapshot_mints_fresh_usage(tmp_path, config):
    auth, store, _, issuer = make_auth(
        tmp_path, config, [], mint_outcomes=[minted(), minted()]
    )
    store.save({
        "access_token": "account-token",
        "refresh_token": "",
        "expires_at": 5000,
        "api_key": "minted-key",
        "base_url": "https://api.meta.ai/v1",
        "subs_active": True,
    })
    snapshot = auth.account_snapshot()
    assert snapshot["subs_tier_name"] == "Test Tier"
    assert snapshot["subs_usage"]["weekly"]["used_percent"] == 2
    assert "api_key" not in snapshot
    assert issuer.mint_calls == 1
