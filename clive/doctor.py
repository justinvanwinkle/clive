import queue
import time
from contextlib import suppress
from typing import override

from clive.providers.http import Cancellation
from clive.providers.stream import check_cancelled
from clive.providers.stream import consume_stream
from clive.session.history import message_item
from clive.worker_thread import WorkerThread


class DoctorResult:
    def __init__(self, kind, name, status, elapsed_ms, detail):
        self.kind = kind
        self.name = name
        self.status = status
        self.elapsed_ms = elapsed_ms
        self.detail = detail


class McpUnavailable(Exception):
    def __init__(self, status):
        super().__init__(f"MCP is {status}")
        self.status = status


class DoctorProbe(WorkerThread):
    """Run one diagnostic check and report its own failure as a status.

    A target Clive cannot reach is what the diagnostic exists to find, so
    it becomes this check's status rather than a worker failure archived
    with `Shutdown`.
    """

    def __init__(
        self,
        kind,
        name,
        probe,
        cancel,
        results,
        shutdown,
        *,
        shutdown_timeout_seconds,
    ):
        super().__init__(
            f"doctor-{kind}-{name}",
            shutdown,
            shutdown_timeout_seconds=shutdown_timeout_seconds,
        )
        self._kind = kind
        self._target = name
        self._probe = probe
        self._cancel = cancel
        self._results = results

    @override
    def work(self):
        started = time.monotonic_ns()
        try:
            detail = self._probe()
            status = "ok"
        except McpUnavailable as error:
            status = error.status
            detail = str(error)
        except Exception as error:
            status = "failed"
            detail = str(error) or type(error).__name__
        elapsed_ms = (time.monotonic_ns() - started) // 1_000_000
        self._results.put(
            DoctorResult(self._kind, self._target, status, elapsed_ms, detail)
        )

    @override
    def interrupt_work(self):
        # A probe blocked in a provider request cannot see the shutdown
        # signal, so cancelling that request is what reaches it.
        if self._cancel is not None:
            self._cancel()


class Doctor:
    def __init__(
        self,
        llm_targets,
        *,
        mcp_client,
        shutdown,
        timeout_seconds,
        shutdown_timeout_seconds,
    ):
        self._llm_targets = tuple(llm_targets)
        self._mcp_client = mcp_client
        self._shutdown = shutdown
        self._timeout_seconds = timeout_seconds
        self._shutdown_timeout_seconds = shutdown_timeout_seconds

    def check_all(self):
        deadline = time.monotonic() + self._timeout_seconds
        checks = [*self._llm_checks(), *self._mcp_checks(deadline)]
        return self._run(checks, deadline=deadline)

    def _llm_checks(self):
        checks = []
        for name, provider, model in self._llm_targets:
            cancellation = Cancellation()

            def probe(
                provider=provider, model=model, cancellation=cancellation
            ):
                client = provider.client(model=model, system_prompt="")
                with client:
                    stream = client.stream_response(
                        [message_item("user", "Reply with exactly OK.")],
                        cancel=cancellation,
                    )
                    consume_stream(
                        stream, check=lambda: check_cancelled(cancellation)
                    )
                return "response received"

            checks.append(("llm", name, probe, cancellation.cancel))
        return checks

    def _mcp_checks(self, deadline):
        if self._mcp_client is None:
            return []
        with suppress(TimeoutError):
            remaining = max(0, deadline - time.monotonic())
            self._mcp_client.wait_until_ready(remaining)

        checks = []
        for name, status, connection in self._mcp_client.mcp_health_targets():
            if connection is None:

                def unavailable(status=status):
                    raise McpUnavailable(status)

                checks.append(("mcp", name, unavailable, None))
                continue

            def probe(connection=connection):
                tools = connection.tools()
                return f"{len(tools)} tools"

            checks.append(("mcp", name, probe, None))
        return checks

    def _run(self, checks, *, deadline):
        results = queue.Queue()
        pending = {}
        for kind, name, probe, cancel in checks:
            worker = DoctorProbe(
                kind,
                name,
                probe,
                cancel,
                results,
                self._shutdown,
                shutdown_timeout_seconds=self._shutdown_timeout_seconds,
            )
            pending[(kind, name)] = worker
            worker.start()
        completed = []
        while pending:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                result = results.get(timeout=remaining)
            except queue.Empty:
                break
            pending.pop((result.kind, result.name), None)
            completed.append(result)
        for (kind, name), worker in pending.items():
            worker.stop()
            completed.append(
                DoctorResult(
                    kind,
                    name,
                    "timeout",
                    int(self._timeout_seconds * 1000),
                    "deadline exceeded",
                )
            )
        return tuple(sorted(completed, key=lambda item: (item.kind, item.name)))
