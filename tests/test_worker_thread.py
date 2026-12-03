import logging
import threading
import weakref
from typing import override

import pytest

from clive.worker_thread import InterruptibleThread
from clive.worker_thread import Shutdown
from clive.worker_thread import shutdown_step
from clive.worker_thread import StreamReaderThread
from clive.worker_thread import WorkerThread
from clive.worker_thread import WorkScope


class BlockingWorker(WorkerThread):
    def __init__(self, name, shutdown, *, timeout=1):
        super().__init__(name, shutdown, shutdown_timeout_seconds=timeout)
        self.started = threading.Event()
        self.stopped = threading.Event()

    @override
    def work(self):
        self.started.set()
        if not self.stopped.wait(timeout=1):
            message = "worker was not stopped"
            raise TimeoutError(message)

    @override
    def wake_waiters(self):
        self.stopped.set()


class FailingWorker(WorkerThread):
    def __init__(self, shutdown, work_error, release_error):
        super().__init__("failing", shutdown, shutdown_timeout_seconds=1)
        self._work_error = work_error
        self._release_error = release_error
        self.release_entered = threading.Event()
        self.release_allowed = threading.Event()
        self.stop_calls = 0

    @override
    def work(self):
        raise self._work_error

    @override
    def released(self):
        self.release_entered.set()
        if not self.release_allowed.wait(timeout=1):
            message = "release was not allowed"
            raise TimeoutError(message)
        raise self._release_error

    @override
    def prepare_stop(self):
        self.stop_calls += 1


class LifecycleFailingWorker(WorkerThread):
    def __init__(self, shutdown, stop_error, close_error):
        super().__init__("lifecycle", shutdown, shutdown_timeout_seconds=1)
        self._stop_error = stop_error
        self._close_error = close_error
        self.release = threading.Event()
        self.wake_calls = 0

    @override
    def work(self):
        self.release.wait(timeout=1)

    @override
    def interrupt_work(self):
        raise self._stop_error

    @override
    def wake_waiters(self):
        self.wake_calls += 1

    @override
    def close(self):
        raise self._close_error


class RetryCloseWorker(WorkerThread):
    def __init__(self, shutdown):
        super().__init__("retry-close", shutdown, shutdown_timeout_seconds=0.1)
        self.started = threading.Event()
        self.release = threading.Event()

    @override
    def work(self):
        self.started.set()
        self.release.wait(timeout=1)


class DependentWorker(WorkerThread):
    def __init__(self, shutdown):
        super().__init__("dependent", shutdown, shutdown_timeout_seconds=1)
        self.finished = threading.Event()

    @override
    def work(self):
        if not self.finished.wait(timeout=1):
            message = "finish hook was not called"
            raise TimeoutError(message)

    @override
    def finish(self):
        self.finished.set()


class ScopedWorker(InterruptibleThread):
    def __init__(self, shutdown):
        super().__init__("scoped", shutdown, shutdown_timeout_seconds=1)
        self.interrupted = []

    @override
    def interrupt(self, resource):
        self.interrupted.append(resource)

    @override
    def work(self):
        pass


class SlowStopWorker(BlockingWorker):
    def __init__(self, shutdown, *, timeout=1):
        super().__init__("slow-stop", shutdown, timeout=timeout)
        self.in_stop = threading.Event()
        self.allow_stop = threading.Event()

    @override
    def prepare_stop(self):
        self.in_stop.set()
        assert self.allow_stop.wait(timeout=2)


class TemplateWorker(WorkerThread):
    def __init__(self, shutdown):
        super().__init__("template", shutdown, shutdown_timeout_seconds=1)
        self.hooks = []
        self.release = threading.Event()

    @override
    def work(self):
        self.release.wait(timeout=1)

    @override
    def prepare_stop(self):
        self.hooks.append("prepare")

    @override
    def interrupt_work(self):
        self.hooks.append("interrupt")

    @override
    def wake_waiters(self):
        self.hooks.append("wake")
        self.release.set()


def _fail_inside_shutdown(error, workers):
    with Shutdown() as shutdown:
        worker = BlockingWorker("context", shutdown)
        workers.append(worker)
        worker.start()
        assert worker.started.wait(timeout=1)
        raise error


def test_shutdown_signals_all_active_workers_before_waiting():
    shutdown = Shutdown()
    workers = [
        BlockingWorker("first", shutdown),
        BlockingWorker("second", shutdown),
    ]
    for worker in workers:
        worker.start()
        assert worker.started.wait(timeout=1)

    shutdown.close()
    shutdown.close()

    assert all(worker.stopped.is_set() for worker in workers)
    assert all(worker.wait_finished(timeout=0) for worker in workers)


def test_shutdown_stops_peers_while_a_stop_hook_is_blocked():
    shutdown = Shutdown()
    slow = SlowStopWorker(shutdown)
    peer = BlockingWorker("peer", shutdown)
    slow.start()
    peer.start()
    closer = threading.Thread(target=shutdown.close)
    closer.start()
    try:
        assert slow.in_stop.wait(timeout=1)
        assert peer.wait_finished(timeout=0.5)
        assert not slow.wait_finished(timeout=0)
    finally:
        slow.allow_stop.set()
        closer.join(timeout=2)
        assert not closer.is_alive()


def test_shutdown_deadline_does_not_claim_that_a_worker_exited(caplog):
    shutdown = Shutdown()
    worker = SlowStopWorker(shutdown, timeout=0.1)
    worker.start()
    returned = threading.Event()

    def close():
        shutdown.close()
        returned.set()

    closer = threading.Thread(target=close)
    closer.start()
    try:
        assert worker.in_stop.wait(timeout=1)
        assert returned.wait(timeout=0.75)
        assert not worker.wait_finished(timeout=0)
        assert "worker shutdown did not finish" in caplog.text
    finally:
        worker.allow_stop.set()
        assert worker.wait_finished(timeout=1)
        closer.join(timeout=1)


@pytest.mark.parametrize("fails", [False, True])
def test_shutdown_step_logs_entry_and_preserves_failures(caplog, fails):
    caplog.set_level(logging.INFO, logger="clive.worker_thread")
    resource = "example resource"
    failure = RuntimeError("cleanup failed")

    def clean_up():
        with shutdown_step(resource):
            assert any(
                record.__dict__.get("shutdown_resource") == resource
                and record.__dict__.get("shutdown_phase") == "starting"
                for record in caplog.records
            )
            if fails:
                raise failure

    if fails:
        with pytest.raises(RuntimeError) as caught:
            clean_up()
        assert caught.value is failure
    else:
        clean_up()

    records = [
        record.__dict__
        for record in caplog.records
        if record.__dict__.get("shutdown_resource") == resource
    ]
    assert [record["shutdown_phase"] for record in records] == [
        "starting",
        "failed" if fails else "finished",
    ]


def test_worker_stop_runs_ordered_hooks_once():
    shutdown = Shutdown()
    worker = TemplateWorker(shutdown)
    worker.start()

    worker.stop()
    worker.stop()
    worker.close()

    assert worker.hooks == ["prepare", "interrupt", "wake"]
    assert worker.is_stopping()


def test_is_stop_requested_reports_only_this_workers_stop():
    shutdown = Shutdown()
    worker = TemplateWorker(shutdown)

    shutdown.begin()

    assert worker.is_stopping()
    assert not worker.is_stop_requested()
    worker.stop()
    assert worker.is_stop_requested()


def test_worker_cannot_start_after_stop():
    worker = TemplateWorker(Shutdown())

    worker.stop()

    with pytest.raises(ValueError, match="worker thread template is stopping"):
        worker.start()


def test_shutdown_rejects_registration_after_beginning():
    shutdown = Shutdown()
    shutdown.begin()

    with pytest.raises(ValueError, match="shutdown has already begun"):
        BlockingWorker("late", shutdown).start()


def test_shutdown_context_closes_workers_when_its_body_fails():
    error = RuntimeError("body failed")
    workers = []

    with pytest.raises(RuntimeError) as caught:
        _fail_inside_shutdown(error, workers)

    assert caught.value is error
    worker = workers[0]
    assert worker.stopped.is_set()
    assert worker.wait_finished(timeout=0)


def test_completion_follows_release_and_archives_every_failure():
    shutdown = Shutdown()
    work_error = RuntimeError("work failed")
    release_error = RuntimeError("release failed")
    worker = FailingWorker(shutdown, work_error, release_error)
    worker.start()

    assert worker.release_entered.wait(timeout=1)
    assert not worker.wait_finished(timeout=0)
    worker.release_allowed.set()
    assert worker.wait_finished(timeout=1)

    assert shutdown.failures() == [
        ("failing", work_error),
        ("failing", release_error),
    ]
    shutdown.begin()
    assert worker.stop_calls == 0


def test_shutdown_archives_stop_and_close_failures():
    shutdown = Shutdown()
    stop_error = RuntimeError("stop failed")
    close_error = RuntimeError("close failed")
    worker = LifecycleFailingWorker(shutdown, stop_error, close_error)
    worker.start()

    shutdown.close()

    assert shutdown.failures() == [
        ("lifecycle", stop_error),
        ("lifecycle", close_error),
    ]
    assert worker.wake_calls == 1
    worker.release.set()
    assert worker.wait_finished(timeout=1)


def test_worker_close_can_retry_after_a_bounded_wait():
    shutdown = Shutdown()
    worker = RetryCloseWorker(shutdown)
    worker.start()
    assert worker.started.wait(timeout=1)

    worker.close()
    assert worker.is_alive()
    worker.release.set()
    worker.close()

    assert worker.wait_finished(timeout=0)
    shutdown.close()


def test_unstarted_worker_close_publishes_finished():
    worker = BlockingWorker("unstarted", Shutdown())

    worker.close()

    assert worker.finished_event.is_set()


def test_worker_close_waits_for_dependencies_before_finish_hook():
    shutdown = Shutdown()
    dependency = BlockingWorker("dependency", shutdown)
    worker = DependentWorker(shutdown)
    worker.wait_for(dependency)
    worker.start()
    dependency.start()
    assert dependency.started.wait(timeout=1)

    shutdown.close()

    assert dependency.wait_finished(timeout=0)
    assert worker.wait_finished(timeout=0)
    assert worker.finished.is_set()


def test_worker_cannot_wait_for_itself():
    worker = DependentWorker(Shutdown())

    with pytest.raises(ValueError, match="cannot wait for itself"):
        worker.wait_for(worker)


def test_work_scope_cancellation_is_idempotent_and_race_safe():
    interrupted = []
    scope = WorkScope(interrupted.append)
    first = object()

    with scope.blocking_on(first):
        scope.cancel()
        scope.cancel()
    assert interrupted == [first]

    second = object()
    with scope.blocking_on(second):
        assert interrupted == [first, second]


def test_cancelled_work_scope_releases_resource_when_interrupt_raises():
    def interrupt(resource):
        resource.set()
        message = "interrupt failed"
        raise OSError(message)

    scope = WorkScope(interrupt)
    scope.cancel()
    resource = threading.Event()
    reference = weakref.ref(resource)
    with (
        pytest.raises(OSError, match="interrupt failed"),
        scope.blocking_on(resource),
    ):
        resource.clear()

    assert resource.is_set()
    del resource
    assert reference() is None


def test_interruptible_worker_stop_ignores_completed_scope():
    worker = ScopedWorker(Shutdown())
    scope = worker.begin_work()
    resource = object()
    with scope.blocking_on(resource):
        pass
    worker.end_work(scope)

    worker.stop()

    assert worker.interrupted == []
    assert not hasattr(worker, "cancel")


def test_interruptible_worker_stop_interrupts_current_scope():
    worker = ScopedWorker(Shutdown())
    scope = worker.begin_work()
    resource = object()

    with scope.blocking_on(resource):
        worker.stop()

    assert worker.interrupted == [resource]


def test_interruptible_worker_rejects_overlapping_and_shutdown_work():
    shutdown = Shutdown()
    worker = ScopedWorker(shutdown)
    scope = worker.begin_work()

    with pytest.raises(RuntimeError, match="already has work"):
        worker.begin_work()

    worker.end_work(scope)
    shutdown.begin()
    with pytest.raises(ValueError, match="is stopping"):
        worker.begin_work()


class FakeStream:
    """A stream whose blocked read fails once another thread closes it."""

    def __init__(self):
        self.closed = threading.Event()

    def read_until_closed(self):
        if not self.closed.wait(timeout=1):
            message = "stream was not closed"
            raise TimeoutError(message)
        message = "read of closed file"
        raise ValueError(message)

    def close(self):
        self.closed.set()


class FakeStreamReader(StreamReaderThread):
    def __init__(self, shutdown, stream, read_error=None):
        super().__init__(
            "fake-reader", shutdown, stream, shutdown_timeout_seconds=1
        )
        self._read_error = read_error
        self.reading = threading.Event()
        self.release_calls = 0

    @override
    def read(self, stream):
        self.reading.set()
        if self._read_error is not None:
            raise self._read_error
        stream.read_until_closed()

    @override
    def released(self):
        self.release_calls += 1


def test_stream_reader_stop_closes_the_stream_and_ends_normally():
    shutdown = Shutdown()
    stream = FakeStream()
    reader = FakeStreamReader(shutdown, stream)
    reader.start()
    assert reader.reading.wait(timeout=1)

    shutdown.close()

    assert stream.closed.is_set()
    assert reader.wait_finished(timeout=0)
    assert reader.release_calls == 1
    assert shutdown.failures() == []


@pytest.mark.parametrize(
    "read_error", [OSError("device is gone"), ValueError("bad frame")]
)
def test_stream_reader_records_a_read_failure_that_stop_did_not_cause(
    read_error,
):
    shutdown = Shutdown()
    reader = FakeStreamReader(shutdown, FakeStream(), read_error)
    reader.start()

    assert reader.wait_finished(timeout=1)

    assert shutdown.failures() == [("fake-reader", read_error)]
    shutdown.close()
