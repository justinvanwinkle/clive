import io
import json
import tomllib

from clive.session.usage import UsageLedger


class Auth:
    billing_mode = "metered"


class Client:
    auth = Auth()
    provider = "anthropic"
    model = "claude-test"


class Catalog:
    def model(self, provider, model):
        assert (provider, model) == ("anthropic", "claude-test")
        return {
            "cost": {
                "input": 3,
                "output": 15,
                "cache_read": 0.3,
                "cache_write": 3.75,
            }
        }


def test_usage_ledger_persists_and_rolls_up(tmp_path):
    path = tmp_path / "meta.jsonl"
    stream = path.open("a", encoding="utf-8")
    ledger = UsageLedger(path, stream, Catalog())
    ledger.record(
        "primary",
        Client(),
        {
            "input_tokens": 1_000_000,
            "output_tokens": 100_000,
            "input_tokens_details": {
                "cached_tokens": 200_000,
                "cache_write_tokens": 100_000,
            },
        },
    )
    stream.close()

    document = ledger.toml()
    usage = tomllib.loads(document)
    assert "[session]" in document
    assert "[providers.anthropic]" in document
    assert "[[providers.anthropic.models]]" in document
    assert 'name = "claude-test"' in document
    assert usage["session"]["estimated_cost_usd"] == 4.035
    provider = usage["providers"]["anthropic"]
    assert provider["input_tokens"] == 1_000_000
    assert provider["models"][0]["name"] == "claude-test"
    assert provider["models"][0]["output_tokens"] == 100_000
    assert ledger.totals("primary") == {
        "input_tokens": 1_000_000,
        "cached_tokens": 200_000,
        "cache_write_tokens": 100_000,
        "output_tokens": 100_000,
    }
    assert ledger.totals("reviewer") == {
        "input_tokens": 0,
        "cached_tokens": 0,
        "cache_write_tokens": 0,
        "output_tokens": 0,
    }

    record = json.loads(path.read_text().strip())
    assert record["usage_event"]["ai"] == "primary"
    restored = UsageLedger(path, io.StringIO(), Catalog())
    assert restored.toml() == document


def test_subscription_usage_has_no_dollar_estimate(tmp_path):
    class SubscriptionAuth:
        billing_mode = "subscription"

    class SubscriptionClient:
        auth = SubscriptionAuth()
        provider = "codex"
        model = "gpt-test"

    ledger = UsageLedger(tmp_path / "missing", io.StringIO())
    ledger.record(
        "primary",
        SubscriptionClient(),
        {
            "input_tokens": 10,
            "output_tokens": 2,
            "input_tokens_details": {
                "cached_tokens": 0,
                "cache_write_tokens": 0,
            },
        },
    )

    usage = tomllib.loads(ledger.toml())
    assert usage["session"]["cost_status"] == "included in subscription"
    assert "[[providers.codex.models]]" in ledger.toml()


def test_usage_ledger_uses_largest_matching_context_tier(tmp_path):
    class TieredCatalog:
        def model(self, provider, model):
            return {
                "cost": {
                    "input": 1,
                    "output": 1,
                    "tiers": [
                        {
                            "tier": {"type": "context", "size": 100},
                            "input": 2,
                            "output": 3,
                        },
                        {
                            "tier": {"type": "context", "size": 200},
                            "input": 4,
                            "output": 5,
                        },
                    ],
                }
            }

    ledger = UsageLedger(tmp_path / "missing", io.StringIO(), TieredCatalog())
    ledger.record(
        "primary",
        Client(),
        {
            "input_tokens": 201,
            "output_tokens": 1,
            "input_tokens_details": {
                "cached_tokens": 0,
                "cache_write_tokens": 0,
            },
        },
    )

    usage = tomllib.loads(ledger.toml())
    assert usage["session"]["estimated_cost_usd"] == 0.0008


def test_empty_usage_is_valid_toml(tmp_path):
    ledger = UsageLedger(tmp_path / "missing", io.StringIO())

    assert tomllib.loads(ledger.toml()) == {
        "status": "no usage recorded for this session"
    }
