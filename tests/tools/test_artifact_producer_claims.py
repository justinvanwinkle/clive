import json
import os
import select
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from clive.constants import RIPGREP_FILTER_FIELD
from clive.editing.undo import UndoManager
from clive.modes.base_text import BaseTextMode
from clive.output_artifacts import read_output_metadata
from clive.providers.http import Cancellation
from clive.tools.json_query import JsonQueryExecutor
from clive.tools.result import ToolResult
from clive.tools.result_filter import ToolResultFilter


@pytest.mark.parametrize("producer", ["filter", "query"])
def test_active_subprocess_output_refuses_edits_and_keeps_bytes(
    tmp_path, producer
):
    ready = tmp_path / "ready.fifo"
    proceed = tmp_path / "proceed.fifo"
    os.mkfifo(ready)
    os.mkfifo(proceed)
    ready_fd = os.open(ready, os.O_RDWR | os.O_NONBLOCK)
    proceed_fd = os.open(proceed, os.O_RDWR | os.O_NONBLOCK)
    program = tmp_path / "producer.py"
    program.write_text(
        "print('before', flush=True)\n"
        f"with open({str(ready)!r}, 'w') as ready: ready.write('ready')\n"
        f"with open({str(proceed)!r}, 'r') as proceed: proceed.read(1)\n"
        "print('after', flush=True)\n"
    )

    def command():
        return [sys.executable, str(program)]

    mode = BaseTextMode(
        tmp_path,
        UndoManager(tmp_path / "undo"),
        tmp_path,
        (),
        max_read_bytes=10000,
    )

    filter_tool = ToolResultFilter(
        tmp_path,
        tmp_path,
        json_query_command=command,
        json_query_timeout_seconds=5,
        max_json_query_output_bytes=10000,
        ripgrep_command=command,
        ripgrep_timeout_seconds=5,
        max_ripgrep_output_bytes=10000,
    )
    query_tool = JsonQueryExecutor(
        tmp_path, tmp_path, command, timeout_seconds=5
    )

    def operation():
        if producer == "filter":
            return json.loads(
                filter_tool.apply(
                    ToolResult("source"),
                    RIPGREP_FILTER_FIELD,
                    "match",
                    Cancellation(),
                ).text
            )
        return query_tool.execute(".", "input.json", Cancellation())

    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(operation)
            try:
                readable, _, _ = select.select([ready_fd], [], [], 5)
                assert readable
                assert os.read(ready_fd, 20) == b"ready"
                candidates = [
                    path
                    for path in (tmp_path / "command_outputs").iterdir()
                    if not path.name.startswith(".")
                    and read_output_metadata(path)["output_kind"] == "binary"
                ]
                assert len(candidates) == 1
                path = candidates[0]
                patch = (
                    "*** Begin Patch\n"
                    f"*** Update File: {path}\n"
                    "@@\n-before\n+edited\n"
                    "*** End Patch\n"
                )
                edited = mode.patch("edit", patch, [])
                assert edited["status"] == "failed"
                assert "busy" in edited["files"][0]["reason"].lower()
                assert path.read_bytes() == b"before\n"
            finally:
                os.write(proceed_fd, b"x")
            result = future.result(timeout=5)
    finally:
        os.close(ready_fd)
        os.close(proceed_fd)

    assert result["status"] == "ok"
    assert Path(result["output_path"]).read_bytes() == b"before\nafter\n"
    assert read_output_metadata(path)["output_kind"] == "text"
