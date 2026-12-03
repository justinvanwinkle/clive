import json
import stat
import threading
import traceback
from concurrent.futures import ThreadPoolExecutor

import pytest

from clive.providers.content import responses_input
from clive.providers.http import Cancellation
from clive.providers.utility import UtilityClient
from clive.tools.mcp import McpConnectionCatalog
from clive.tools.mcp_cache import McpCatalogCache
from clive.tools.mcp_cache import McpCatalogSummarizer


class Clock:
    def __init__(self):
        self.now = 100

    def __call__(self):
        return self.now


class Summarizer:
    def summarize(self, tools, cancel):
        return {
            tool["name"]: "Read the requested project details."
            for tool in tools
        }


class FailingSummarizer:
    def summarize(self, tools, cancel):
        message = "utility model unavailable"
        raise RuntimeError(message)


def tool(name="read", description="Read project details"):
    return {
        "name": name,
        "description": description,
        "inputSchema": {"type": "object", "properties": {}},
    }


def cache_at(path, summarizer=None, clock=None, identity=None):
    return McpCatalogCache(
        path,
        {"url": "https://example.com"} if identity is None else identity,
        Summarizer() if summarizer is None else summarizer,
        freshness_seconds=10,
        wait_poll_seconds=0.01,
        clock=Clock() if clock is None else clock,
    )


def publish(cache, tools, cancel):
    generation = McpConnectionCatalog(None, tools)
    return cache.refresh(
        generation.definitions, cancel, generation=generation, timeout_seconds=1
    )


def test_cache_persists_complete_private_snapshot_without_credentials(tmp_path):
    path = tmp_path / "cache" / "catalog.json"
    identity = {"url": "https://example.com", "token": "private-credential"}
    cache = cache_at(path, identity=identity)
    result = publish(cache, [tool()], Cancellation())

    assert cache_at(path, identity=identity).load() == result
    assert result["tools"] == [tool()]
    assert result["summaries"] == {
        "read": "Read the requested project details."
    }
    assert result["fetched_at"] == 100
    assert "private-credential" not in path.read_text()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    result["tools"].clear()
    assert cache.load()["tools"] == [tool()]
    assert cache_at(path, identity={"url": "https://other.com"}).load() is None


def test_unchanged_catalog_order_never_requires_utility_model(tmp_path):
    path = tmp_path / "catalog.json"
    clock = Clock()
    original = publish(
        cache_at(path, clock=clock), [tool("write"), tool()], Cancellation()
    )
    cache = cache_at(path, FailingSummarizer(), clock)
    clock.now = 111
    reordered = [
        dict(reversed(list(item.items()))) for item in original["tools"]
    ]
    result = publish(cache, reordered, Cancellation())
    assert result["revision"] == original["revision"]
    assert result["summaries"] == original["summaries"]
    assert result["fetched_at"] == 111


def test_freshness_boundary_controls_fetching(tmp_path):
    clock = Clock()
    cache = cache_at(tmp_path / "catalog.json", clock=clock)
    original = publish(cache, [tool()], Cancellation())
    assert cache.is_fresh(original)
    clock.now = 109
    assert cache.is_fresh(original)
    clock.now = 110
    assert not cache.is_fresh(original)
    result = publish(cache, [], Cancellation())
    assert result["tools"] == []
    assert result["summaries"] == {}


def test_changed_catalog_replaces_definitions_and_summaries(tmp_path):
    cache = cache_at(tmp_path / "catalog.json")
    original = publish(cache, [tool()], Cancellation())
    result = publish(cache, [tool("write")], Cancellation())
    assert result["revision"] != original["revision"]
    assert result["tools"] == [tool("write")]
    assert result["summaries"] == {
        "write": "Read the requested project details."
    }


def test_failed_summarization_preserves_prior_complete_pair(tmp_path):
    path = tmp_path / "catalog.json"
    original = publish(cache_at(path), [tool()], Cancellation())
    cache = cache_at(path, FailingSummarizer())
    with pytest.raises(RuntimeError, match="utility model unavailable"):
        publish(cache, [tool(description="Changed")], Cancellation())
    assert cache.load() == original
    assert cache_at(path).load() == original


@pytest.mark.parametrize("tools", [[tool(), tool()], [{"name": "broken"}]])
def test_invalid_catalog_preserves_previous_snapshot(tmp_path, tools):
    cache = cache_at(tmp_path / "catalog.json")
    generation = McpConnectionCatalog(None, [tool()])
    original = publish(cache, [tool()], Cancellation())
    with pytest.raises(ValueError):
        cache.refresh(
            lambda cancel: tools,
            Cancellation(),
            generation=generation,
            timeout_seconds=1,
        )
    assert cache.load() == original


class WaitObserver:
    def __init__(self):
        self.waiting = threading.Event()

    @property
    def is_cancelled(self):
        self.waiting.set()
        return False


class FakeCancellation:
    def __init__(self):
        self.cancelled = threading.Event()

    @property
    def is_cancelled(self):
        return self.cancelled.is_set()


def test_cancelled_refresh_preserves_previous_pair(tmp_path):
    path = tmp_path / "catalog.json"
    cache = cache_at(path)
    original = publish(cache, [tool()], Cancellation())
    generation = McpConnectionCatalog(None, [tool("write")])
    cancellation = FakeCancellation()

    def fetch(cancel):
        cancel.cancelled.set()
        return [tool("write")]

    with pytest.raises(RuntimeError, match="interrupted"):
        cache.refresh(
            fetch, cancellation, generation=generation, timeout_seconds=1
        )
    assert cache.load() == original
    assert cache_at(path).load() == original


def test_failed_atomic_replace_preserves_in_memory_pair(tmp_path):
    path = tmp_path / "catalog.json"
    cache = cache_at(path)
    original = publish(cache, [tool()], Cancellation())
    backup = tmp_path / "previous.json"
    path.rename(backup)
    path.mkdir()
    with pytest.raises(OSError):
        publish(cache, [tool("write")], Cancellation())
    assert cache.load() == original
    assert cache_at(backup).load() == original
    assert not list(tmp_path.glob(".catalog.json.*"))


def test_invalid_persisted_cache_is_reported_and_rebuilt(tmp_path, caplog):
    path = tmp_path / "catalog.json"
    path.write_text("{")
    cache = cache_at(path)
    assert cache.load() is None
    assert "Cannot load MCP catalog cache" in caplog.text
    result = publish(cache, [tool()], Cancellation())
    assert cache_at(path).load() == result


def test_concurrent_refreshes_share_one_completed_snapshot(tmp_path):
    cache = cache_at(tmp_path / "catalog.json")
    generation = McpConnectionCatalog(None, [tool()])
    fetching = threading.Event()
    finish = threading.Event()
    observer = WaitObserver()

    def fetch(_cancel):
        fetching.set()
        assert finish.wait(2)
        return [tool()]

    def unexpected_fetch(_cancel):
        message = "joined refresh must not fetch its own catalog"
        raise AssertionError(message)

    with ThreadPoolExecutor(max_workers=2) as pool:
        leader = pool.submit(
            cache.refresh,
            fetch,
            Cancellation(),
            generation=generation,
            timeout_seconds=2,
        )
        assert fetching.wait(2)
        follower = pool.submit(
            cache.refresh,
            unexpected_fetch,
            observer,
            generation=generation,
            timeout_seconds=2,
        )
        assert observer.waiting.wait(2)
        finish.set()
        assert leader.result(2) == follower.result(2)


def test_refresh_wait_timeout_leaves_leader_running(tmp_path):
    cache = cache_at(tmp_path / "catalog.json")
    generation = McpConnectionCatalog(None, [tool()])
    fetching = threading.Event()
    finish = threading.Event()

    def fetch(_cancel):
        fetching.set()
        assert finish.wait(2)
        return [tool()]

    with ThreadPoolExecutor(max_workers=1) as pool:
        leader = pool.submit(
            cache.refresh,
            fetch,
            Cancellation(),
            generation=generation,
            timeout_seconds=2,
        )
        assert fetching.wait(2)
        try:
            with pytest.raises(TimeoutError, match="refresh timed out"):
                cache.refresh(
                    fetch,
                    Cancellation(),
                    generation=generation,
                    timeout_seconds=0.01,
                )
        finally:
            finish.set()
        assert leader.result(2)["tools"] == [tool()]


class FakeUtilityClient:
    def __init__(self, response):
        self.response = response
        self.closed = False

    def __enter__(self):
        return self

    def __exit__(self, *error):
        self.closed = True

    def stream_response(
        self, items, *, tools, cancel, instructions, response_format
    ):
        wire_items = responses_input(items)
        assert json.loads(wire_items[0]["content"][0]["text"]) == [tool()]
        assert tools is None
        assert response_format["schema"]["required"] == ["read"]
        yield ""
        return {
            "output": [
                {
                    "type": "message",
                    "content": [{"type": "output_text", "text": self.response}],
                }
            ]
        }


def test_summarizer_reads_structured_response_and_closes_client():
    client = FakeUtilityClient('{"read":"Read the requested project details."}')
    summary = McpCatalogSummarizer(lambda: client).summarize(
        [tool()], Cancellation()
    )
    assert summary == {"read": "Read the requested project details."}
    assert client.closed


class InterruptedSummaryModel:
    def __init__(self, parent, failure):
        self.parent = parent
        self.failure = failure
        self.request = None
        self.stream_closed = False
        self.stream_closed_at_client_exit = False
        self.deadline_alive_at_client_exit = True

    def __enter__(self):
        return self

    def __exit__(self, *_errors):
        assert self.request is not None
        self.stream_closed_at_client_exit = self.stream_closed
        self.deadline_alive_at_client_exit = self.request._timer.is_alive()

    def stream_response(self, _items, *, cancel, **_options):
        self.request = cancel
        try:
            if self.failure == "cancel":
                self.parent.cancel()
            yield "response delta"
            message = "response transport closed"
            raise BrokenPipeError(message)
        finally:
            self.stream_closed = True


@pytest.mark.parametrize("failure", ["cancel", "transport"])
def test_interrupted_summary_closes_stream_before_client_exit(failure):
    parent = Cancellation()
    model = InterruptedSummaryModel(parent, failure)
    summarizer = McpCatalogSummarizer(
        lambda: UtilityClient(model, timeout_seconds=5)
    )
    expected = RuntimeError if failure == "cancel" else BrokenPipeError

    with pytest.raises(expected) as raised:
        summarizer.summarize([tool()], parent)

    try:
        assert model.stream_closed_at_client_exit
        assert not model.deadline_alive_at_client_exit
        if failure == "cancel":
            assert model.request is not None
            assert model.request.is_cancelled
    finally:
        # A retained failure must not keep a suspended request alive.
        traceback.clear_frames(raised.value.__traceback__)


def test_summarizer_rejects_missing_tools():
    client = FakeUtilityClient("{}")
    with pytest.raises(ValueError, match="cover exactly"):
        McpCatalogSummarizer(lambda: client).summarize([tool()], Cancellation())
    assert client.closed


@pytest.mark.parametrize("brief", ["x" * 81, "first\rsecond", "first\tsecond"])
def test_summarizer_rejects_unbounded_or_control_character_help(brief):
    client = FakeUtilityClient(json.dumps({"read": brief}))
    with pytest.raises(ValueError, match="brief printable"):
        McpCatalogSummarizer(lambda: client).summarize([tool()], Cancellation())
    assert client.closed
