import os

import pytest

from tests.terminal.test_input import _assert_frame
from tests.terminal.test_input import _read_event
from tests.terminal.test_input import PtyProcess

_DISCARD_SUBMISSION_PROGRAM = """
from clive.terminal.input import TerminalSubmission
from tests.terminal.fixtures import renderer_for
import sys
from clive.worker_thread import Shutdown

with Shutdown() as shutdown:
    with renderer_for(sys.stdout, shutdown, 2) as out:
        out.start_editing("")
        first = TerminalSubmission("identical")
        discarded = TerminalSubmission("identical")
        out.submit(first)
        out.submit(discarded)
        out.render("draft", 5)
        out.discard_submission(discarded)
        out.commit_submission(first)
        out.flush()
        input()
"""


def test_discard_by_identity_preserves_same_text_and_active_draft():
    terminal = PtyProcess(_DISCARD_SUBMISSION_PROGRAM, rows=5, columns=20)
    try:
        terminal.read_until_screen(
            lambda: terminal.visible_lines()[:2] == ["identical", "draft"]
        )
        assert terminal.visible_lines()[2:] == ["", "", ""]
        terminal.write(b"\n")
        assert terminal.wait() == 0
    finally:
        terminal.close()


@pytest.mark.parametrize("worker_first", [False, True])
def test_airc_submission_commits_without_consuming_queued_worker_input(
    worker_first,
):
    release_read, release_write = os.pipe()
    ready_read, ready_write = os.pipe()
    program = f"""
import os

from tests.terminal.fixtures import renderer_for
import sys
from clive.terminal.input import TerminalSubmission
from clive.worker_thread import Shutdown

import select


def release():
    assert select.select([{release_read}], [], [], 10)[0]
    assert os.read({release_read}, 1) == b"r"


with Shutdown() as shutdown:
    renderer = renderer_for(sys.stdout, shutdown, 3)
    try:
        renderer.start_editing("\\x1b[48;2;24;24;24m")
        ordinary = TerminalSubmission("ordinary follow-up")
        interrupt = TerminalSubmission("/interrupt @child explain")
        for submission in (ordinary, interrupt):
            renderer.submit(submission)
        renderer.render("draft", 5)
        if {worker_first!r}:
            renderer.commit_submission(ordinary)
            renderer.write("worker-result\\n")
        else:
            renderer.commit_submission(interrupt)
            renderer.write("channel-result\\n")
        renderer.flush()
        os.write({ready_write}, b"1")
        release()
        if {worker_first!r}:
            renderer.commit_submission(interrupt)
        else:
            renderer.commit_submission(ordinary)
        renderer.write("all-committed\\n")
        renderer.flush()
        os.write({ready_write}, b"2")
        release()
    finally:
        renderer.close()
"""
    terminal = PtyProcess(
        program, rows=8, columns=50, pass_fds=(release_read, ready_write)
    )
    try:
        _read_event(ready_read, b"1")
        ordinary = "ordinary follow-up"
        interrupt = "/interrupt @child explain"
        first, second = (
            (ordinary, interrupt) if worker_first else (interrupt, ordinary)
        )
        marker = "worker-result" if worker_first else "channel-result"
        _assert_frame(
            terminal,
            [first, marker, second, "draft"],
            dark_rows={3},
            user_rows={0, 2},
            cursor=(5, 3),
        )
        os.write(release_write, b"r")
        _read_event(ready_read, b"2")
        _assert_frame(
            terminal,
            [first, marker, second, "all-committed", "draft"],
            dark_rows={4},
            user_rows={0, 2},
            cursor=(5, 4),
        )
        os.write(release_write, b"r")
        assert terminal.wait() == 0
    finally:
        terminal.close()
        for descriptor in (
            release_read,
            release_write,
            ready_read,
            ready_write,
        ):
            os.close(descriptor)
