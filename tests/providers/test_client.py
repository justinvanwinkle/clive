import pytest

from clive.providers.client import LLMClient
from clive.providers.client import Provider
from clive.providers.http import Cancellation
from clive.providers.http import ProviderLimits
from tests.providers.http_support import unused_fork


class ConfigurableImplementation:
    provider = "test"
    supports_tools = True
    supports_ephemeral_tail = False
    supports_cache_upgrade = False
    auth = object()

    def __init__(self):
        self.model = "first"
        self.reasoning_effort = "medium"
        self.limits = ProviderLimits()
        self.closed = False

    @property
    def provider_limits(self):
        return self.limits.snapshot()

    def set_model(self, model):
        self.model = model

    def set_reasoning_effort(self, effort):
        self.reasoning_effort = effort

    def stream_response(self, input_items, tools=None, *, cancel):
        assert not self.closed
        return iter(input_items)

    def close(self):
        assert not self.closed
        self.closed = True


def test_provider_registers_client_for_explicit_cleanup():
    class Owner:
        def add(self, resource):
            self.resource = resource

    implementations = []

    def build(_model, _prompt, _cache_key):
        implementation = ConfigurableImplementation()
        implementations.append(implementation)
        return implementation

    owner = Owner()
    provider = Provider(
        build,
        lambda: ("first",),
        context_window=lambda _provider, _model: 4096,
        effort_options=lambda _model: ("medium",),
    )
    client = provider.client(system_prompt="prefix", owner=owner)
    compaction = client.compaction_client()
    assert tuple(
        compaction.stream_response(["summary input"], cancel=Cancellation())
    ) == ("summary input",)

    assert owner.resource is client
    owner.resource.close()
    client.close()

    parent, child = implementations
    assert parent.closed
    assert child.closed


def test_client_closes_transport_on_context_exit():
    implementation = ConfigurableImplementation()
    with LLMClient(
        implementation,
        lambda: ("first",),
        fork=unused_fork,
        context_window=lambda _provider, _model: 4096,
        effort_options=lambda _model: ("medium",),
    ) as client:
        assert not implementation.closed
        assert client.model == "first"

    assert implementation.closed


def test_client_closes_transport_when_owner_rejects_it():
    class ClosedOwner:
        def add(self, _resource):
            message = "owner closed"
            raise RuntimeError(message)

    implementation = ConfigurableImplementation()
    with pytest.raises(RuntimeError, match="owner closed"):
        LLMClient(
            implementation,
            lambda: ("first",),
            owner=ClosedOwner(),
            fork=unused_fork,
            context_window=lambda _provider, _model: 4096,
            effort_options=lambda _model: ("medium",),
        )

    assert implementation.closed


def test_client_exposes_runtime_model_and_effort_changes():
    client = LLMClient(
        ConfigurableImplementation(),
        lambda: ("first", "second"),
        fork=unused_fork,
        context_window=lambda _provider, _model: 4096,
        effort_options=lambda _model: ("medium",),
    )

    client.set_model("second")
    client.set_reasoning_effort("high")

    assert client.model == "second"
    assert client.reasoning_effort == "high"
    assert client.model_names() == ("first", "second")


def test_fork_preserves_instructions_with_independent_model_settings():
    created = []

    def build(model, prompt, _cache_key):
        implementation = ConfigurableImplementation()
        implementation.model = model
        created.append((implementation, prompt))
        return implementation

    provider = Provider(
        build,
        lambda: ("first", "second"),
        context_window=lambda _provider, _model: 4096,
        effort_options=lambda _model: ("medium",),
    )
    parent = provider.client(model="first", system_prompt="exact prefix")
    child = parent.fork(model="second", reasoning_effort="high")
    child.set_model("third")

    assert parent.model == "first"
    assert parent.reasoning_effort == "medium"
    assert child.model == "third"
    assert child.reasoning_effort == "high"
    assert created[0][0] is not created[1][0]
    assert created[0][1] == created[1][1] == "exact prefix"


def test_client_exposes_fresh_provider_limit_snapshots():
    implementation = ConfigurableImplementation()
    client = LLMClient(
        implementation,
        lambda: ("first",),
        fork=unused_fork,
        context_window=lambda _provider, _model: 4096,
        effort_options=lambda _model: ("medium",),
    )
    assert client.provider_limits == {}

    implementation.limits.capture({"X-RateLimit-Remaining-Tokens": "750"})
    snapshot = client.provider_limits
    assert snapshot == {"x-ratelimit-remaining-tokens": "750"}
    snapshot["x-ratelimit-remaining-tokens"] = "changed"
    assert client.provider_limits == {"x-ratelimit-remaining-tokens": "750"}

    implementation.limits.capture({"X-RateLimit-Remaining-Tokens": "500"})
    assert client.provider_limits == {"x-ratelimit-remaining-tokens": "500"}


def test_fork_has_independent_provider_limit_snapshots():
    implementations = []

    def build(_model, _prompt, _cache_key):
        implementation = ConfigurableImplementation()
        implementations.append(implementation)
        return implementation

    provider = Provider(
        build,
        lambda: ("first", "second"),
        context_window=lambda _provider, _model: 4096,
        effort_options=lambda _model: ("medium",),
    )
    parent = provider.client(system_prompt="prefix")
    implementations[0].limits.capture({"X-RateLimit-Remaining-Tokens": "750"})
    child = parent.fork(model="second", reasoning_effort=None)
    assert child.provider_limits == {}
    implementations[1].limits.capture({"X-RateLimit-Remaining-Tokens": "100"})
    assert child.provider_limits == {"x-ratelimit-remaining-tokens": "100"}
    assert parent.provider_limits == {"x-ratelimit-remaining-tokens": "750"}
