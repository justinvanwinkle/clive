import logging
import threading
import time
from contextlib import contextmanager
from contextlib import suppress
from typing import final

log = logging.getLogger(__name__)


@contextmanager
def shutdown_step(resource):
    started = time.monotonic()
    log.info(
        "shutdown starting resource=%r",
        resource,
        extra={"shutdown_resource": resource, "shutdown_phase": "starting"},
    )
    try:
        yield
    except BaseException:
        log.exception(
            "shutdown failed resource=%r elapsed_ms=%d",
            resource,
            int((time.monotonic() - started) * 1000),
            extra={"shutdown_resource": resource, "shutdown_phase": "failed"},
        )
        raise
    else:
        log.info(
            "shutdown finished resource=%r elapsed_ms=%d",
            resource,
            int((time.monotonic() - started) * 1000),
            extra={"shutdown_resource": resource, "shutdown_phase": "finished"},
        )


class Shutdown:
    """The one signal every worker thread watches."""

    def __init__(self):
        self._lock = threading.Lock()
        self._event = threading.Event()
        self._workers = []
        self._failures = []
        self._began_at = None
        self._closing = []

    def _start_worker(self, worker):
        """Adopt and start one worker atomically, and return it."""
        with self._lock:
            if self._event.is_set():
                message = "shutdown has already begun"
                raise ValueError(message)
            if worker._has_started():
                return worker
            self._workers.append(worker)
            try:
                worker._start()
            except BaseException:
                self._workers.remove(worker)
                raise
        return worker

    def is_beginning(self):
        return self._event.is_set()

    def sleep(self, timeout):
        """Wait up to timeout, returning True once shutdown begins."""
        return self._event.wait(timeout)

    def begin(self):
        with self._lock:
            if self._event.is_set():
                return
            self._began_at = time.monotonic()
            self._event.set()
            for worker in self._workers:
                deadline = worker._exit_deadline(self._began_at)
                closer = threading.Thread(
                    name=f"close-{worker.name}",
                    target=self._stop_and_close,
                    args=(worker, deadline),
                    daemon=True,
                )
                closer.start()
                self._closing.append((worker.name, closer, deadline))

    def await_exit(self):
        """Wait for shutdown, or wait without stopping active workers."""
        with self._lock:
            workers = list(self._workers)
            if self._began_at is None:
                closing = None
            else:
                closing = tuple(self._closing)
        if closing is None:
            for worker in workers:
                self._close_worker(worker)
            return
        for name, closer, deadline in closing:
            closer.join(max(0, deadline - time.monotonic()))
            if closer.is_alive():
                log.warning("worker shutdown did not finish name=%s", name)

    def _stop_and_close(self, worker, deadline):
        worker.stop()
        if not worker._wait_for_stop_hooks(deadline):
            log.warning("worker stop hooks did not finish name=%s", worker.name)
            return
        self._close_worker(worker)

    def _close_worker(self, worker):
        try:
            with shutdown_step(f"close worker {worker.name}"):
                worker.close()
        except BaseException as error:
            self._record_failure(worker.name, error)
            log.exception("worker close failed name=%s", worker.name)

    def _shutdown_started_at(self):
        with self._lock:
            return self._began_at

    def close(self):
        """Signal every worker, then perform their bounded waits."""
        self.begin()
        self.await_exit()

    def __enter__(self):
        return self

    def __exit__(self, _error_type, _error, _traceback):
        self.close()
        return False

    def failures(self):
        with self._lock:
            collected = list(self._failures)
            workers = list(self._workers)
        for worker in workers:
            collected.extend(worker.failures())
        return collected

    def _worker_finished(self, worker):
        failures = worker.failures()
        with self._lock:
            with suppress(ValueError):
                self._workers.remove(worker)
            self._failures.extend(failures)

    def _record_failure(self, name, error):
        with self._lock:
            self._failures.append((name, error))


class WorkerThread(threading.Thread):
    """Own one worker thread's lifecycle, failure, and shutdown."""

    def __init__(self, name, shutdown, *, shutdown_timeout_seconds):
        super().__init__(name=name, daemon=True)
        self._shutdown = shutdown
        self._shutdown_timeout_seconds = shutdown_timeout_seconds
        self._lock = threading.Lock()
        self._failures = []
        self._dependencies = []
        self._finished = threading.Event()
        self._stop_event = threading.Event()
        self._stop_hooks_finished = threading.Event()
        self._is_started = False
        self._is_closed = False
        self._is_stop_requested = False

    def start(self):
        self._shutdown._start_worker(self)

    def _has_started(self):
        with self._lock:
            return self._is_started

    def _start(self):
        with self._lock:
            if self._is_closed:
                message = f"worker thread {self.name} is closed"
                raise ValueError(message)
            if self._is_stop_requested:
                message = f"worker thread {self.name} is stopping"
                raise ValueError(message)
            if self._is_started:
                return
            self._is_started = True
        super().start()
        log.debug("worker thread started name=%s", self.name)

    def run(self):
        try:
            self.work()
        except BaseException as error:
            self._record_failure(error)
            log.exception("worker thread failed name=%s", self.name)
        finally:
            try:
                self.released()
            except BaseException as error:
                self._record_failure(error)
                log.exception("worker thread release failed name=%s", self.name)
            finally:
                # Completion publishes failures and released results before
                # waking a waiter that may consume either immediately.
                self._shutdown._worker_finished(self)
                self._finished.set()
                log.info("worker thread exited name=%r", self.name)

    def work(self):
        """Primitive operation: the thread body, run once."""
        raise NotImplementedError

    @final
    def stop(self):
        """Run the ordered stop hooks once."""
        with self._lock:
            if self._is_stop_requested:
                return
            self._is_stop_requested = True
        self._stop_event.set()
        try:
            with shutdown_step(f"stop worker {self.name}"):
                self._run_stop_hook(self.prepare_stop)
                self._run_stop_hook(self.interrupt_work)
                self._run_stop_hook(self.wake_waiters)
        finally:
            self._stop_hooks_finished.set()

    def _wait_for_stop_hooks(self, deadline):
        return self._stop_hooks_finished.wait(
            max(0, deadline - time.monotonic())
        )

    def prepare_stop(self):
        """Hook: publish subclass stopping state before interruption."""

    def interrupt_work(self):
        """Hook: break resources preventing work() from returning."""

    def wake_waiters(self):
        """Hook: wake queues or callers waiting for worker results."""

    def _run_stop_hook(self, hook):
        try:
            hook()
        except BaseException as error:
            self._shutdown._record_failure(self.name, error)
            log.exception(
                "worker stop hook failed name=%s hook=%s",
                self.name,
                hook.__name__,
            )

    def released(self):
        """Hook: wake callers waiting on this thread's results."""

    def finish(self):
        """Hook: unblock work after every dependency has exited."""

    def is_stopping(self):
        return self._stop_event.is_set() or self._shutdown.is_beginning()

    def is_stop_requested(self):
        """Report whether stop() has run on this worker.

        Narrower than is_stopping(): process shutdown that has begun but
        not yet reached this worker does not count.
        """
        return self._stop_event.is_set()

    def sleep(self, timeout):
        """Wait up to timeout, returning True once stop is requested."""
        return self._stop_event.wait(timeout)

    def failure(self):
        with self._lock:
            if not self._failures:
                return None
            return self._failures[0]

    def failures(self):
        with self._lock:
            return [(self.name, failure) for failure in self._failures]

    def _record_failure(self, error):
        with self._lock:
            self._failures.append(error)

    def raise_if_failed(self):
        failure = self.failure()
        if failure is not None:
            raise failure

    def wait_finished(self, timeout):
        """Block until this worker exits. How another worker waits on it."""
        return self._finished.wait(timeout)

    @property
    def finished_event(self):
        return self._finished

    def wait_for(self, worker):
        """Require worker to finish before this worker is closed."""
        if worker is self:
            message = f"worker thread {self.name} cannot wait for itself"
            raise ValueError(message)
        with self._lock:
            if self._is_closed:
                message = f"worker thread {self.name} is closed"
                raise ValueError(message)
            if worker not in self._dependencies:
                self._dependencies.append(worker)

    def close(self):
        """Wait for this worker to exit.

        Override to return without waiting: a worker nothing depends on
        need not hold up shutdown, and every worker is a daemon.
        """
        with shutdown_step(f"wait for worker {self.name}"):
            self._wait_for_exit()

    def _wait_for_exit(self):
        began_at = self._shutdown._shutdown_started_at()
        if began_at is None:
            began_at = time.monotonic()
        deadline = self._exit_deadline(began_at)
        with self._lock:
            self._is_closed = True
            is_started = self._is_started
            dependencies = list(self._dependencies)
        for dependency in dependencies:
            remaining = max(0, deadline - time.monotonic())
            if dependency.wait_finished(remaining):
                continue
            log.warning(
                "worker dependency did not exit name=%s dependency=%s "
                "timeout=%s",
                self.name,
                dependency.name,
                self._shutdown_timeout_seconds,
            )
            return
        self.finish()
        if not is_started:
            self._finished.set()
            return
        if not self.is_alive():
            return
        self.join(max(0, deadline - time.monotonic()))
        if self.is_alive():
            log.warning(
                "worker thread did not exit name=%s timeout=%s",
                self.name,
                self._shutdown_timeout_seconds,
            )

    def _exit_deadline(self, began_at):
        return began_at + self._shutdown_timeout_seconds

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, _error_type, _error, _traceback):
        self.close()
        return False


class WorkScope:
    """One unit of work that can be abandoned while it blocks.

    A cancel is never cleared. The worker replaces the whole scope for
    its next piece of work, so a cancel that arrives too late lands on a
    scope already finished rather than on work the user never asked to
    abandon.
    """

    def __init__(self, interrupt):
        self._interrupt = interrupt
        self._lock = threading.Lock()
        self._blocking_on = []
        self._is_cancelled = False

    def is_cancelled(self):
        with self._lock:
            return self._is_cancelled

    def cancel(self):
        with self._lock:
            if self._is_cancelled:
                return
            self._is_cancelled = True
            resources = list(self._blocking_on)
        for resource in resources:
            self._interrupt(resource)

    @contextmanager
    def blocking_on(self, resource):
        """Publish what the worker is about to block on.

        A cancel that arrived before the resource existed still reaches
        it, because the resource is broken here on the way in.
        """
        with self._lock:
            self._blocking_on.append(resource)
            is_cancelled = self._is_cancelled
        try:
            if is_cancelled:
                self._interrupt(resource)
            yield resource
        finally:
            with self._lock:
                for index, held in enumerate(self._blocking_on):
                    if held is resource:
                        del self._blocking_on[index]
                        break


class InterruptibleThread(WorkerThread):
    """A worker that breaks its own resource to escape a blocking wait.

    A thread inside a socket read cannot see a flag, so it publishes what
    it is about to block on and another thread breaks that. Stopping the
    worker abandons its scope in flight.
    """

    def __init__(self, name, shutdown, *, shutdown_timeout_seconds):
        super().__init__(
            name, shutdown, shutdown_timeout_seconds=shutdown_timeout_seconds
        )
        self._scope_lock = threading.Lock()
        self._scope = None

    def interrupt(self, resource):
        """Primitive operation: break resource so a blocked wait fails."""
        raise NotImplementedError

    def begin_work(self):
        """Install a fresh scope for the next piece of work, and return it."""
        scope = WorkScope(self.interrupt)
        with self._scope_lock:
            if self.is_stopping():
                message = f"worker thread {self.name} is stopping"
                raise ValueError(message)
            if self._scope is not None:
                message = f"worker thread {self.name} already has work"
                raise RuntimeError(message)
            self._scope = scope
        return scope

    def end_work(self, scope):
        """Clear scope if it is still the current unit of work."""
        with self._scope_lock:
            if self._scope is scope:
                self._scope = None

    def interrupt_work(self):
        with self._scope_lock:
            scope = self._scope
        if scope is None:
            return
        log.info("worker interruption requested name=%s", self.name)
        scope.cancel()


class StreamReaderThread(WorkerThread):
    """Read a stream until it ends; stop() closes it to unblock the read."""

    def __init__(self, name, shutdown, stream, *, shutdown_timeout_seconds):
        super().__init__(
            name, shutdown, shutdown_timeout_seconds=shutdown_timeout_seconds
        )
        self._stream = stream

    def interrupt_work(self):
        # A thread blocked in a read cannot see the stop signal, so closing
        # the stream is what reaches it.
        try:
            self._stream.close()
        except OSError:
            log.debug("stream already closed name=%s", self.name)

    def work(self):
        try:
            self.read(self._stream)
        except ValueError, OSError:
            # A read failing against the stream stop() just closed is this
            # thread finishing, not the stream faulting.
            if not self.is_stop_requested():
                raise
            log.debug("stream reader stopped name=%s", self.name)

    def read(self, stream):
        """Primitive operation: consume stream until it reaches its end."""
        raise NotImplementedError
