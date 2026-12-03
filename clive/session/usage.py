import json
import re
import threading
from decimal import Decimal

from clive.constants import CODEX_PROVIDER
from clive.constants import METERED_BILLING
from clive.constants import OPENAI_CATALOG_PROVIDER
from clive.constants import SUBSCRIPTION_BILLING
from clive.providers.codex_model import split_codex_model
from clive.session.history import message_item
from clive.session.history import write_jsonl
from clive.session.rendering import usage_meta_message

_TOKEN_FIELDS = (
    "input_tokens",
    "cached_tokens",
    "cache_write_tokens",
    "output_tokens",
)


class UsageLedger:
    def __init__(self, path, stream, pricing_catalog=None):
        self._stream = stream
        self._pricing_catalog = pricing_catalog
        self._events = []
        self._lock = threading.Lock()
        self._load(path)

    def record(
        self, ai_name, model_client, usage, *, provider=None, model=None
    ):
        if provider is None:
            resolved_provider = model_client.provider
        else:
            resolved_provider = provider
        event = {
            "ai": ai_name,
            "provider": resolved_provider,
            "model": model_client.model if model is None else model,
            "billing": _billing_mode(model_client, provider),
            "input_tokens": usage.get("input_tokens", 0),
            "output_tokens": usage.get("output_tokens", 0),
            "cached_tokens": usage.get("input_tokens_details", {}).get(
                "cached_tokens", 0
            ),
            "cache_write_tokens": usage.get("input_tokens_details", {}).get(
                "cache_write_tokens", 0
            ),
        }
        record = message_item("developer", usage_meta_message(usage))
        record["usage_event"] = event
        with self._lock:
            self._events.append(event)
            write_jsonl(self._stream, record)

    def toml(self):
        with self._lock:
            events = list(self._events)
        if not events:
            return 'status = "no usage recorded for this session"\n'
        sections = [self._toml_section(("session",), events)]
        providers = sorted({event["provider"] for event in events})
        for provider in providers:
            provider_events = [
                event for event in events if event["provider"] == provider
            ]
            sections.append(
                self._toml_section(("providers", provider), provider_events)
            )
            models = sorted({event["model"] for event in provider_events})
            for model in models:
                model_events = [
                    event
                    for event in provider_events
                    if event["model"] == model
                ]
                sections.append(
                    self._toml_section(
                        ("providers", provider, "models"),
                        model_events,
                        array=True,
                        name=model,
                    )
                )
        return "\n\n".join(sections) + "\n"

    def totals(self, ai_name):
        with self._lock:
            if ai_name is None:
                events = list(self._events)
            else:
                events = [
                    event
                    for event in self._events
                    if event.get("ai") == ai_name
                ]
        return {
            name: sum(event.get(name, 0) for event in events)
            for name in _TOKEN_FIELDS
        }

    def ai_names(self):
        with self._lock:
            return tuple(sorted({event["ai"] for event in self._events}))

    def _load(self, path):
        try:
            with path.open(encoding="utf-8") as records:
                for line in records:
                    try:
                        event = json.loads(line).get("usage_event")
                    except ValueError, AttributeError:
                        continue
                    if isinstance(event, dict):
                        self._events.append(event)
        except FileNotFoundError:
            pass

    def _toml_section(self, path, events, *, array=False, name=None):
        totals = {
            name: sum(event[name] for event in events) for name in _TOKEN_FIELDS
        }
        heading = ".".join(_toml_key(part) for part in path)
        billing = {event["billing"] for event in events}
        billing_value = next(iter(billing)) if len(billing) == 1 else "mixed"
        brackets = ("[[", "]]") if array else ("[", "]")
        lines = [f"{brackets[0]}{heading}{brackets[1]}"]
        if name is not None:
            lines.append(f"name = {_toml_string(name)}")
        lines.extend([
            f"billing = {_toml_string(billing_value)}",
            f"input_tokens = {totals['input_tokens']}",
            f"cache_read_tokens = {totals['cached_tokens']}",
            f"cache_write_tokens = {totals['cache_write_tokens']}",
            f"output_tokens = {totals['output_tokens']}",
        ])
        if billing == {SUBSCRIPTION_BILLING}:
            lines.append('cost_status = "included in subscription"')
            return "\n".join(lines)
        costs = [self._event_cost(event) for event in events]
        if any(cost is None for cost in costs):
            lines.append('cost_status = "unavailable"')
        else:
            total = sum(costs, Decimal())
            if SUBSCRIPTION_BILLING in billing:
                status = "estimated metered usage; subscription included"
            else:
                status = "estimated"
            lines.append(f"cost_status = {_toml_string(status)}")
            lines.append(f"estimated_cost_usd = {total:.4f}")
        return "\n".join(lines)

    def _event_cost(self, event):
        if event["billing"] == SUBSCRIPTION_BILLING:
            return Decimal()
        if self._pricing_catalog is None:
            return None
        provider = event["provider"]
        model = event["model"]
        if provider == CODEX_PROVIDER:
            provider = OPENAI_CATALOG_PROVIDER
            model, _ = split_codex_model(model)
        try:
            metadata = self._pricing_catalog.model(provider, model)
            cost = _applicable_cost(metadata["cost"], event["input_tokens"])
            return _calculate_cost(event, cost)
        except AttributeError, KeyError, TypeError, ValueError, OSError:
            return None


def _billing_mode(model_client, fallback_provider):
    auth = model_client.auth
    if auth is not None and auth.billing_mode is not None:
        return auth.billing_mode
    if model_client.provider is not None:
        provider = model_client.provider
    else:
        provider = fallback_provider
    if provider == CODEX_PROVIDER:
        return SUBSCRIPTION_BILLING
    return METERED_BILLING


def _applicable_cost(cost, input_tokens):
    applicable = cost
    highest_size = -1
    for tier in cost.get("tiers", ()):
        metadata = tier.get("tier", {})
        size = metadata.get("size", input_tokens)
        if (
            metadata.get("type") == "context"
            and input_tokens > size > highest_size
        ):
            applicable = tier
            highest_size = size
    if highest_size < 0 and input_tokens > 200_000:
        return cost.get("context_over_200k", cost)
    return applicable


def _calculate_cost(event, cost):
    cached = event["cached_tokens"]
    cache_write = event["cache_write_tokens"]
    uncached = max(event["input_tokens"] - cached - cache_write, 0)
    million = Decimal(1_000_000)
    return (
        Decimal(uncached) * Decimal(str(cost.get("input", 0)))
        + Decimal(event["output_tokens"]) * Decimal(str(cost.get("output", 0)))
        + Decimal(cached) * Decimal(str(cost.get("cache_read", 0)))
        + Decimal(cache_write) * Decimal(str(cost.get("cache_write", 0)))
    ) / million


def _toml_string(value):
    return json.dumps(value, ensure_ascii=False)


def _toml_key(value):
    if re.fullmatch(r"[A-Za-z0-9_-]+", value):
        return value
    return _toml_string(value)
