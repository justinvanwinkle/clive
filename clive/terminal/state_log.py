import json
import logging
import os
from contextlib import nullcontext
from datetime import datetime
from datetime import UTC

from clive.worker_thread import shutdown_step

log = logging.getLogger(__name__)


class TerminalStateLog:
    def __init__(self, path, terminal_screen):
        self._path = path
        self._terminal_screen = terminal_screen

    def capture(self, event):
        if event == "startup":
            step = nullcontext()
        else:
            step = shutdown_step(f"terminal state snapshot {event}")
        try:
            with step:
                record = {
                    "timestamp": datetime.now(UTC).isoformat(),
                    "event": event,
                    "state": self._terminal_screen.info(),
                }
                line = json.dumps(record, sort_keys=True)
                with self._path.open("a", encoding="utf-8") as stream:
                    stream.write(line + "\n")
                    stream.flush()
                    os.fsync(stream.fileno())
        except BaseException:
            log.exception("failed to record terminal state event=%s", event)
