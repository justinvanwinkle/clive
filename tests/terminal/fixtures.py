import sys
from contextlib import closing
from contextlib import contextmanager

from clive.completion import default_engine
from clive.input_history import InputHistory
from clive.session.ownership import ResourceOwner
from clive.terminal.input import raw_terminal_input
from clive.terminal.input import TerminalEditor
from clive.terminal.input import TerminalRenderer
from clive.terminal.screen import TerminalScreen
from clive.worker_thread import Shutdown


def renderer_for(stream, shutdown, timeout, **options):
    return TerminalRenderer(
        stream=stream,
        terminal_screen=TerminalScreen(stream),
        shutdown=shutdown,
        operation_timeout_seconds=timeout,
        **options,
    )


@contextmanager
def interactive_owners(root, config):
    with Shutdown() as shutdown, closing(ResourceOwner()) as owner:
        yield (
            owner,
            {
                "shutdown": shutdown,
                "input_history": InputHistory(),
                "completion_config": config.completion,
                "git_root": root,
                "activity_frame_seconds": config.display.activity_frame_seconds,
                "terminal_screen": TerminalScreen(sys.stdout),
            },
        )


@contextmanager
def editing_terminal(prompt, history=(), **paste):
    with Shutdown() as shutdown, raw_terminal_input() as raw:
        with renderer_for(sys.stdout, shutdown, 1) as renderer:
            renderer.start()
            yield (
                TerminalEditor(
                    prompt,
                    renderer,
                    input_history=InputHistory(history),
                    completion_engine=default_engine(),
                    terminal_input=raw,
                    stop=None,
                    input_poll_seconds=0.01,
                    escape_sequence_seconds=0.01,
                    **paste,
                ),
                renderer,
            )
