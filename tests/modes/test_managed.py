import fcntl
import queue
import threading
import time
from pathlib import Path

import pytest

from clive.modes.managed import ManagedToolEnvironment
from clive.modes.managed import remaining_seconds
from clive.paths import managed_cache_root


@pytest.mark.parametrize("configured", [None, "", "relative", "absolute"])
def test_managed_cache_root_policy(tmp_path, monkeypatch, configured):
    if configured is None:
        monkeypatch.delenv("XDG_CACHE_HOME", raising=False)
    else:
        value = str(tmp_path) if configured == "absolute" else configured
        monkeypatch.setenv("XDG_CACHE_HOME", value)
    expected = tmp_path if configured == "absolute" else Path.home() / ".cache"
    assert managed_cache_root() == expected


def test_managed_cache_root_reads_current_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    assert managed_cache_root() == tmp_path

    monkeypatch.setenv("XDG_CACHE_HOME", "relative")
    assert managed_cache_root() == Path.home() / ".cache"


class PublishingEnvironment(ManagedToolEnvironment):
    def __init__(self, executable, started, release, checked):
        super().__init__(executable, "test tool", 2, 0.001)
        self._started = started
        self._release = release
        self._checked = checked

    def _is_ready(self):
        self._checked.set()
        return super()._is_ready()

    def _install(self, deadline):
        self._started.set()
        assert self._release.wait(remaining_seconds(deadline, "test tool"))
        self._executable.write_text("installed")


def test_install_rechecks_readiness_after_another_owner_publishes(tmp_path):
    executable = tmp_path / "tools" / "program"
    first_started = threading.Event()
    second_started = threading.Event()
    first_checked = threading.Event()
    second_checked = threading.Event()
    release = threading.Event()
    first = PublishingEnvironment(
        executable, first_started, release, first_checked
    )
    second = PublishingEnvironment(
        executable, second_started, release, second_checked
    )
    results = queue.Queue()

    def install(environment):
        results.put(environment.command())

    threads = [
        threading.Thread(target=install, args=(first,)),
        threading.Thread(target=install, args=(second,)),
    ]
    threads[0].start()
    try:
        assert first_started.wait(1)
        threads[1].start()
        assert second_checked.wait(1)
        assert not second_started.is_set()
    finally:
        release.set()
        for thread in threads:
            if thread.ident is not None:
                thread.join(timeout=3)
    assert all(not thread.is_alive() for thread in threads)
    assert not second_started.is_set()
    assert results.get_nowait() == results.get_nowait() == [str(executable)]
    assert executable.read_text() == "installed"


def test_ready_installation_does_not_wait_on_install_lock(tmp_path):
    executable = tmp_path / "program"
    executable.write_text("ready")
    started = threading.Event()
    environment = PublishingEnvironment(
        executable, started, threading.Event(), threading.Event()
    )
    with (tmp_path / "install.lock").open("a+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert environment.command() == [str(executable)]
    assert not started.is_set()


def test_installation_receives_the_configured_deadline(tmp_path):
    class DeadlineEnvironment(ManagedToolEnvironment):
        def _install(self, deadline):
            remaining = remaining_seconds(deadline, "test tool")
            assert 0 < remaining <= 2
            self._executable.write_text(str(deadline))

    executable = tmp_path / "program"
    before = time.monotonic()
    environment = DeadlineEnvironment(executable, "test tool", 2, 0.001)
    environment.install()
    assert before + 2 <= float(executable.read_text()) <= time.monotonic() + 2
