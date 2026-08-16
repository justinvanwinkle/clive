import io
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
from contextlib import redirect_stdout
from pathlib import Path

import pytest

from clive.auth import NotAuthenticated
from clive.editing.undo import UndoManager
from clive.providers.http import HttpError
from clive.session.loop import _display_xml
from clive.session.loop import _load_conversation
from clive.session.loop import _print_header
from clive.session.loop import _render_jsonl_records
from clive.session.loop import _render_meta_fragments
from clive.session.loop import _run_session
from clive.session.loop import _tool_call_message
from clive.session.loop import _XmlTerminalFilter
from clive.session.loop import create_session_directory
from clive.session.loop import execute_line
from clive.session.loop import HELP
from clive.session.loop import load_config
from clive.session.loop import main
from clive.session.loop import RestartRequested
from clive.session.loop import run_shell_command
from clive.terminal.diff import render_unified_diff
from clive.terminal.table import display_width
from clive.tools.server import BuiltinToolServer
from clive.tools.server import ToolClient


class TerminalOutput(io.StringIO):
    def isatty(self):
        return True


class FakeAuth:
    is_authenticated = True


class SignedOutAuth:
    is_authenticated = False


class FakeCodex:
    auth = FakeAuth()

    def __init__(self, *responses, usage=None):
        self._responses = iter(responses)
        self.inputs = []
        self._usage = usage

    def stream_response(self, input_items):
        self.inputs.append(json.loads(json.dumps(input_items)))
        deltas = next(self._responses)

        def stream():
            yield from deltas
            return {
                "output": [
                    {
                        "id": f"msg_{len(self.inputs)}",
                        "type": "message",
                        "role": "assistant",
                        "phase": "final",
                        "content": [
                            {"type": "output_text", "text": "".join(deltas)}
                        ],
                    }
                ],
                "usage": self._usage,
            }

        return stream()


ADD_FILE_DOCUMENT = (
    "*** Begin Patch\n*** Add File: made.txt\n+hello\n*** End Patch\n"
)


class FakeToolCodex:
    auth = FakeAuth()

    def __init__(self):
        self.inputs = []
        self.tools = []

    def stream_response(self, input_items, tools=None):
        self.inputs.append(json.loads(json.dumps(input_items)))
        self.tools.append(tools)
        if len(self.inputs) == 1:
            return self._tool_call_turn()
        return self._final_turn()

    def _tool_call_turn(self):
        yield from ()
        arguments = json.dumps({
            "ops": [{"key": "a1", "op": "patch", "document": ADD_FILE_DOCUMENT}]
        })
        return {
            "output": [
                {
                    "id": "fc_1",
                    "type": "function_call",
                    "call_id": "call_1",
                    "name": "fs",
                    "arguments": arguments,
                }
            ],
            "usage": None,
        }

    def _final_turn(self):
        text = "<response>done</response>"
        yield text
        return {
            "output": [
                {
                    "type": "message",
                    "role": "assistant",
                    "phase": "final",
                    "content": [{"type": "output_text", "text": text}],
                }
            ],
            "usage": None,
        }


class FakeShellToolCodex(FakeToolCodex):
    def _tool_call_turn(self):
        yield from ()
        arguments = json.dumps({
            "ops": [
                {
                    "key": "shell-result",
                    "op": "shell",
                    "command": "printf 'visible output\\n'",
                }
            ]
        })
        return {
            "output": [
                {
                    "type": "function_call",
                    "call_id": "call_shell",
                    "name": "fs",
                    "arguments": arguments,
                }
            ],
            "usage": None,
        }


class FlakyCodex(FakeCodex):
    """Fails the first stream mid-response, then behaves normally."""

    def __init__(self, *responses, usage=None):
        super().__init__(*responses, usage=usage)
        self._failed = False

    def stream_response(self, input_items):
        if self._failed:
            return super().stream_response(input_items)
        self._failed = True
        self.inputs.append(json.loads(json.dumps(input_items)))

        def failing_stream():
            yield "<response>par"
            raise HttpError(500, "server exploded")

        return failing_stream()


class ToolRoundFailingCodex(FakeToolCodex):
    """Refuses the follow-up request after a successful tool round."""

    def stream_response(self, input_items, tools=None):
        if len(self.inputs) == 1:
            message = "Not signed in. Run 'login'."
            raise NotAuthenticated(message)
        return super().stream_response(input_items, tools)


@pytest.fixture
def session_runner(monkeypatch, tmp_path):
    def run(terminal_input, codex, *, color, verbosity=0, tool_client=None):
        terminal_output = TerminalOutput() if color else io.StringIO()
        meta_log = io.StringIO()
        conversation_log = io.StringIO()
        monkeypatch.setattr(sys, "stdin", io.StringIO(terminal_input))
        prefix_path = tmp_path / "prefix.log"
        with prefix_path.open("w+b") as prefix_log:
            with redirect_stdout(terminal_output):
                _run_session(
                    io.StringIO(),
                    prefix_log,
                    meta_log,
                    conversation_log,
                    codex,
                    tmp_path,
                    "codex",
                    "test-model",
                    quiet=True,
                    color=color,
                    verbosity=verbosity,
                    tool_client=tool_client,
                )
        return (
            terminal_output.getvalue(),
            prefix_path.read_bytes(),
            meta_log.getvalue(),
            conversation_log.getvalue(),
        )

    return run


def test_tool_calls_run_and_feed_results_back(session_runner, tmp_path):
    codex = FakeToolCodex()
    undo_manager = UndoManager(tmp_path / "session" / "undo")
    tool_client = ToolClient(BuiltinToolServer(tmp_path, undo_manager))

    output, prefix_bytes, _, conversation_jsonl = session_runner(
        "make it\nexit\n", codex, color=True, tool_client=tool_client
    )

    assert (tmp_path / "made.txt").read_text() == "hello\n"
    assert codex.tools[0] == tool_client.responses_tools()
    second_request = codex.inputs[1]
    kinds = [item.get("type") for item in second_request]
    assert "function_call" in kinds
    call_item = second_request[kinds.index("function_call")]
    assert "id" not in call_item
    output_item = second_request[kinds.index("function_call_output")]
    assert output_item["call_id"] == "call_1"
    assert '"applied"' in output_item["output"]
    plain_output = re.sub(r"\x1b\[[0-9;]*m", "", output)
    assert "Created made.txt" in plain_output
    assert "+1 -0" in plain_output
    assert b"<clive><diff>--- /dev/null\n+++ made.txt\n" in prefix_bytes
    assert b"\x1b[" not in prefix_bytes
    conversation = [
        json.loads(record) for record in conversation_jsonl.splitlines()
    ]
    assert conversation[-1]["content"][0]["text"] == (
        "<response>done</response>"
    )


def test_shell_tool_result_is_visible_and_preserved_in_every_history(
    session_runner, tmp_path
):
    codex = FakeShellToolCodex()
    undo_manager = UndoManager(tmp_path / "session" / "undo")
    tool_client = ToolClient(BuiltinToolServer(tmp_path, undo_manager))

    output, prefix_bytes, _, conversation_jsonl = session_runner(
        "show it\nexit\n", codex, color=False, tool_client=tool_client
    )

    visible_result = "fs: shell-result ok\nvisible output\n"
    assert visible_result in output
    assert visible_result.encode() in prefix_bytes
    conversation = [
        json.loads(line) for line in conversation_jsonl.splitlines()
    ]
    tool_result = next(
        item
        for item in conversation
        if item.get("type") == "function_call_output"
    )
    assert "visible output\\n" in tool_result["output"]
    second_request_result = next(
        item
        for item in codex.inputs[1]
        if item.get("type") == "function_call_output"
    )
    assert second_request_result == tool_result


def test_stream_failure_returns_to_prompt_and_session_continues(session_runner):
    codex = FlakyCodex(["<response>recovered</response>"])

    output, _, _, conversation_jsonl = session_runner(
        "first\nsecond\nexit\n", codex, color=False
    )

    assert "request failed" in output
    assert "HTTP 500" in output
    assert "recovered" in output
    conversation = [
        json.loads(record) for record in conversation_jsonl.splitlines()
    ]
    texts = [item["content"][0]["text"] for item in conversation]
    assert texts == [
        "<user>first</user>",
        "<user>second</user>",
        "<response>recovered</response>",
    ]


def test_tool_round_failure_returns_to_prompt_with_history_intact(
    session_runner, tmp_path
):
    codex = ToolRoundFailingCodex()
    undo_manager = UndoManager(tmp_path / "session" / "undo")
    tool_client = ToolClient(BuiltinToolServer(tmp_path, undo_manager))

    output, _, _, conversation_jsonl = session_runner(
        "make it\nexit\n", codex, color=False, tool_client=tool_client
    )

    assert "Not signed in. Run 'login'." in output
    assert (tmp_path / "made.txt").read_text() == "hello\n"
    conversation = [
        json.loads(record) for record in conversation_jsonl.splitlines()
    ]
    kinds = [item.get("type") for item in conversation]
    assert "function_call" in kinds
    call_item = conversation[kinds.index("function_call")]
    output_item = conversation[kinds.index("function_call_output")]
    assert output_item["call_id"] == call_item["call_id"]


def test_tool_call_message_displays_shell_output_as_escaped_text():
    output = json.dumps({
        "results": [
            {"key": "list", "status": "ok", "output": "one\n<two> & three\n"}
        ]
    })

    assert _tool_call_message("fs", output) == (
        "<clive>fs: list ok\none\n&lt;two&gt; &amp; three\n</clive>"
    )


def test_tool_call_message_labels_multiple_result_payloads():
    output = json.dumps({
        "results": [
            {"key": "first", "status": "ok", "content": "alpha"},
            {"key": "second", "status": "failed", "reason": "bad input"},
        ]
    })

    assert _tool_call_message("fs", output) == (
        "<clive>fs: first ok; second failed\n"
        "[first]\nalpha\n[second]\nbad input</clive>"
    )


def test_tool_call_message_logs_a_semantic_raw_diff():
    diff = (
        "--- file.py\n"
        "+++ file.py\n"
        "@@ -1,2 +1,2 @@\n"
        " alpha\n"
        "-before < value\n"
        "+after > value\n"
    )
    output = json.dumps({
        "results": [{"key": "patch", "status": "applied", "diff": diff}]
    })

    assert _tool_call_message("fs", output) == (
        "<clive><diff>--- file.py\n"
        "+++ file.py\n"
        "@@ -1,2 +1,2 @@\n"
        " alpha\n"
        "-before &lt; value\n"
        "+after &gt; value\n"
        "</diff></clive>"
    )


def test_tool_call_message_keeps_partial_patch_failures_after_diff():
    output = json.dumps({
        "results": [
            {
                "key": "patch",
                "status": "partial",
                "diff": "--- a\n+++ a\n",
                "files": [
                    {
                        "path": "missing.py",
                        "status": "failed",
                        "reason": "file is missing",
                    }
                ],
            }
        ]
    })

    assert _tool_call_message("fs", output) == (
        "<clive><diff>--- a\n+++ a\n</diff>\n"
        "missing.py: file is missing</clive>"
    )


def test_diff_element_renders_file_summary_and_line_numbers(capsys):
    fragment = (
        "<clive><diff>--- file.py\n"
        "+++ file.py\n"
        "@@ -1,2 +1,2 @@\n"
        " alpha\n"
        "-before\n"
        "+after\n"
        "</diff></clive>"
    )

    _display_xml(fragment, color=True)

    output = re.sub(r"\x1b\[[0-9;]*m", "", capsys.readouterr().out)
    assert "Patched file.py  +1 -1" in output
    assert "1 1   alpha" in output
    assert "2   - before" in output
    assert "  2 + after" in output


@pytest.mark.parametrize(
    ("diff", "title"),
    [
        ("--- /dev/null\n+++ new.py\n", "Created new.py  +0 -0"),
        ("--- old.py\n+++ /dev/null\n", "Deleted old.py  +0 -0"),
        ("--- old.py\n+++ new.py\n", "Moved old.py -> new.py  +0 -0"),
    ],
)
def test_diff_renderer_labels_file_operations(diff, title):
    assert render_unified_diff(diff, max_width=80, color=False) == title


def test_diff_renderer_wraps_content_inside_terminal_width():
    diff = (
        "--- file.py\n"
        "+++ file.py\n"
        "@@ -1 +1 @@\n"
        "-abcdefghijklmnop\n"
        "+qrstuvwxyzabcdef\n"
    )

    rendered = render_unified_diff(diff, max_width=12, color=False)
    body = rendered.splitlines()[2:]

    assert len(body) > 2
    assert all(display_width(line) <= 12 for line in body)


def strip_ansi(text):
    return re.sub(r"\x1b\[[0-9;]*m", "", text)


def test_malformed_model_xml_degrades_to_raw_output():
    output = io.StringIO()
    with redirect_stdout(output):
        with _XmlTerminalFilter(color=True) as terminal_filter:
            terminal_filter.feed("<response>ok ")
            terminal_filter.feed("& broken</wrong>")
            terminal_filter.feed(" tail")

    plain = strip_ansi(output.getvalue())
    assert "ok " in plain
    assert "& broken</wrong>" in plain
    assert " tail" in plain


def test_invalid_or_missing_span_color_renders_with_parent_style():
    output = io.StringIO()
    with redirect_stdout(output):
        with _XmlTerminalFilter(color=True) as terminal_filter:
            terminal_filter.feed(
                '<response><span color="nope">first</span>'
                "<span>second</span></response>"
            )

    plain = strip_ansi(output.getvalue())
    assert "first" in plain
    assert "second" in plain


def test_response_markdown_is_styled_for_display(capsys):
    with _XmlTerminalFilter(color=True) as terminal_filter:
        terminal_filter.feed("<response># Plan\nuse **bo")
        terminal_filter.feed("ld** and `code`\n</response>")

    output = capsys.readouterr().out
    assert strip_ansi(output) == "Plan\nuse bold and code\n"
    assert "\x1b[0;1;38;2;220;220;220mPlan\n" in output
    assert "\x1b[0;1;38;2;160;160;160mbold" in output


def test_markdown_pending_text_survives_degradation(capsys):
    with _XmlTerminalFilter(color=True) as terminal_filter:
        terminal_filter.feed("<response>keep **this")
        terminal_filter.feed("</wrong>")

    assert "keep **this" in strip_ansi(capsys.readouterr().out)


def test_clive_and_ref_text_is_not_markdown_styled(capsys):
    with _XmlTerminalFilter(color=True) as terminal_filter:
        terminal_filter.feed("<clive>fs: **2 ops**</clive>")
        terminal_filter.feed(
            '<response><ref type="file" path="a">**a**</ref></response>'
        )

    plain = strip_ansi(capsys.readouterr().out)
    assert "fs: **2 ops**" in plain
    assert "**a**" in plain


def test_invalid_table_jsonl_degrades_without_losing_text(capsys):
    with _XmlTerminalFilter(color=True) as terminal_filter:
        terminal_filter.feed("<response><table>\n")
        terminal_filter.feed("not json at all\n")
        terminal_filter.feed("</table>after</response>")

    plain = strip_ansi(capsys.readouterr().out)
    assert "not json at all" in plain
    assert "after" in plain


def test_no_color_output_passes_malformed_xml_through(capsys):
    with _XmlTerminalFilter(color=False) as terminal_filter:
        terminal_filter.feed("plain & <broken\n")

    assert "plain & <broken" in capsys.readouterr().out


def test_table_element_rerenders_as_jsonl_lines_arrive():
    class DynamicOutput(io.StringIO):
        def __init__(self):
            super().__init__()
            self.tables = []

        def replace_output(self, previous, current):
            self.tables.append((previous, current))

    output = DynamicOutput()
    with (
        redirect_stdout(output),
        _XmlTerminalFilter(color=True) as terminal_filter,
    ):
        terminal_filter.feed("<response><table>\n")
        terminal_filter.feed('{"Name":"alpha","Count":2}\n')
        terminal_filter.feed('{"Name":"beta","Count":3}\n')
        terminal_filter.feed("</table></response>")

    assert len(output.tables) == 2
    assert output.tables[0][0] == ""
    assert "| alpha |     2 |" in output.tables[0][1]
    assert output.tables[1][0] == output.tables[0][1]
    assert "| beta  |     3 |" in output.tables[1][1]


def test_restart_command_emits_no_output(monkeypatch, tmp_path):
    terminal_output = io.StringIO()
    monkeypatch.setattr(sys, "stdin", io.StringIO("/restart\n"))

    with (
        (tmp_path / "prefix.log").open("w+b") as prefix_log,
        redirect_stdout(terminal_output),
        pytest.raises(RestartRequested),
    ):
        _run_session(
            io.StringIO(),
            prefix_log,
            io.StringIO(),
            io.StringIO(),
            FakeCodex(),
            tmp_path,
            "codex",
            "test-model",
            quiet=True,
            color=False,
            verbosity=0,
        )

    assert terminal_output.getvalue() == ""


def test_restart_process_reexecutes_original_command(tmp_path):
    script = tmp_path / "restart-check"
    script.write_text(
        f"#!{sys.executable}\n"
        "import os\n"
        "from clive.session.loop import _restart_process\n"
        "if os.environ.pop('_CLIVE_RESTARTED', None):\n"
        "    print('restarted')\n"
        "else:\n"
        "    _restart_process()\n"
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR)

    completed = subprocess.run(
        [str(script)], capture_output=True, text=True, check=False
    )

    assert completed.returncode == 0
    assert completed.stdout == "restarted\n"
    assert completed.stderr == ""


def test_load_conversation_restores_logged_items(tmp_path):
    conversation_path = tmp_path / "conversation.jsonl"
    items = [
        {"role": "user", "content": [{"type": "input_text", "text": "one"}]},
        {
            "type": "message",
            "role": "assistant",
            "content": [{"type": "output_text", "text": "two"}],
        },
    ]
    conversation_path.write_text(
        "".join(f"{json.dumps(item)}\n" for item in items)
    )

    assert _load_conversation(conversation_path) == items


def test_restored_conversation_is_sent_with_next_prompt(tmp_path, monkeypatch):
    codex = FakeCodex(("<response>continued</response>",))
    previous = {
        "role": "user",
        "content": [{"type": "input_text", "text": "<user>before</user>"}],
    }
    terminal_output = io.StringIO()
    prefix_path = tmp_path / "restored-prefix.log"
    monkeypatch.setattr(sys, "stdin", io.StringIO("after\nexit\n"))
    with (
        prefix_path.open("w+b") as prefix_log,
        redirect_stdout(terminal_output),
    ):
        _run_session(
            io.StringIO(),
            prefix_log,
            io.StringIO(),
            io.StringIO(),
            codex,
            tmp_path,
            "codex",
            "test-model",
            quiet=True,
            color=False,
            verbosity=0,
            initial_conversation=[previous],
        )

    assert codex.inputs[0][0] == previous
    assert codex.inputs[0][1]["content"][0]["text"] == "<user>after</user>"


def test_prompt_is_left_for_model_handling():
    should_continue, output_lines = execute_line("hello")

    assert should_continue
    assert output_lines == ()


def test_help_displays_commands():
    should_continue, output_lines = execute_line("help")

    assert should_continue
    assert output_lines == HELP


def test_clear_removes_transcript():
    should_continue, output_lines = execute_line("clear")

    assert should_continue
    assert output_lines == ("\x1b[2J\x1b[H",)


def test_exit_ends_session():
    should_continue, output_lines = execute_line("exit")

    assert not should_continue
    assert output_lines == ()


def test_missing_config_uses_xdg_runtime_or_system_temporary_directory(
    tmp_path, monkeypatch
):
    expected_root = Path(
        os.environ.get("XDG_RUNTIME_DIR", tempfile.gettempdir())
    )
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))

    config = load_config(None)

    assert config.session_root == expected_root


def test_default_config_loads_from_xdg_config_home(tmp_path, monkeypatch):
    config_home = tmp_path / "config"
    config_path = config_home / "clive" / "clive.toml"
    config_path.parent.mkdir(parents=True)
    config_path.write_text('[codex]\nmodel = "xdg-model"\n')
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config_home))

    config = load_config(None)

    assert config.codex["model"] == "xdg-model"


def test_default_config_falls_back_to_dot_config(tmp_path, monkeypatch):
    config_path = tmp_path / ".config" / "clive" / "clive.toml"
    config_path.parent.mkdir(parents=True)
    config_path.write_text('[codex]\nmodel = "home-model"\n')
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))

    config = load_config(None)

    assert config.codex["model"] == "home-model"


def test_relative_session_root_is_relative_to_config_file(tmp_path):
    config_path = tmp_path / "config" / "clive.toml"
    config_path.parent.mkdir()
    config_path.write_text('session_root = "../sessions"\n')

    config = load_config(config_path)

    assert config.session_root == tmp_path / "sessions"


def test_home_relative_session_root_expands_home_directory(tmp_path):
    config_path = tmp_path / "clive.toml"
    config_path.write_text('session_root = "~/clive-sessions"\n')

    config = load_config(config_path)

    assert config.session_root == Path.home() / "clive-sessions"


def test_absolute_session_root_remains_absolute(tmp_path):
    session_root = tmp_path / "sessions"
    config_path = tmp_path / "clive.toml"
    config_path.write_text(f'session_root = "{session_root}"\n')

    config = load_config(config_path)

    assert config.session_root == session_root


def test_user_config_recursively_overrides_defaults(tmp_path):
    config_path = tmp_path / "clive.toml"
    config_path.write_text(
        "[display]\ncolor = false\n"
        '[codex]\nmodel = "test-model"\n'
        "[codex.oauth]\ncallback_port = 9876\n"
    )

    config = load_config(config_path)

    assert config.provider == "codex"
    assert config.codex["model"] == "test-model"
    assert config.codex["endpoint"] == (
        "https://chatgpt.com/backend-api/codex/responses"
    )
    assert config.codex["reasoning_effort"] == "medium"
    assert config.codex["oauth"]["callback_port"] == 9876
    assert not config.display["color"]
    assert config.undo["max_bytes"] == 10 * 1024 * 1024
    assert config.codex["oauth"]["issuer"] == "https://auth.openai.com"
    assert config.anthropic == {
        "authentication": "api_key",
        "endpoint": "https://api.anthropic.com/v1/messages",
        "model": "claude-sonnet-4-6",
        "max_tokens": 64_000,
        "subscription": {
            "endpoint": "http://127.0.0.1:3456/v1/messages",
            "command": ["meridian"],
            "claude_command": ["claude"],
            "startup_timeout_seconds": 10,
        },
    }


def test_user_config_selects_anthropic_provider(tmp_path):
    config_path = tmp_path / "clive.toml"
    config_path.write_text(
        'provider = "anthropic"\n'
        '[anthropic]\nmodel = "claude-opus-4-7"\nmax_tokens = 32000\n'
    )

    config = load_config(config_path)

    assert config.provider == "anthropic"
    assert config.anthropic["model"] == "claude-opus-4-7"
    assert config.anthropic["max_tokens"] == 32_000
    assert config.anthropic["endpoint"] == (
        "https://api.anthropic.com/v1/messages"
    )


def test_user_config_loads_relative_system_prompt(tmp_path):
    (tmp_path / "custom-prompt.md").write_text("Custom prompt.\n")
    config_path = tmp_path / "clive.toml"
    config_path.write_text('system_prompt_file = "custom-prompt.md"\n')

    config = load_config(config_path, workspace=tmp_path)

    assert config.system_prompt == "Custom prompt.\n"
    assert [Path(item["path"]).name for item in config.startup_files] == [
        "default.toml",
        "clive.toml",
        "custom-prompt.md",
    ]
    assert [item["instructions"] for item in config.startup_files] == [
        False,
        False,
        True,
    ]


def test_config_appends_agents_instructions(tmp_path):
    (tmp_path / "AGENTS.md").write_text("Use the smallest change.\n")
    (tmp_path / "CLAUDE.md").write_text("This must not be loaded.\n")

    config = load_config(None, workspace=tmp_path)

    assert config.system_prompt.endswith(
        "# Repository Instructions\n\n"
        "The following instructions were loaded from `AGENTS.md` in the "
        "workspace root. Follow them when working in this repository.\n\n"
        "Use the smallest change.\n"
    )
    assert "This must not be loaded." not in config.system_prompt
    assert config.startup_files[-1] == {
        "path": str(tmp_path / "AGENTS.md"),
        "instructions": True,
    }


def test_config_uses_claude_instructions_without_agents(tmp_path):
    (tmp_path / "CLAUDE.md").write_text("Use the fallback instructions.\n")

    config = load_config(None, workspace=tmp_path)

    assert config.system_prompt.endswith(
        "# Repository Instructions\n\n"
        "The following instructions were loaded from `CLAUDE.md` in the "
        "workspace root. Follow them when working in this repository.\n\n"
        "Use the fallback instructions.\n"
    )


def test_empty_agents_file_prevents_claude_fallback(tmp_path):
    (tmp_path / "AGENTS.md").write_text("")
    (tmp_path / "CLAUDE.md").write_text("This must not be loaded.\n")

    config = load_config(None, workspace=tmp_path)

    assert "loaded from `AGENTS.md`" in config.system_prompt
    assert "This must not be loaded." not in config.system_prompt


def test_session_directory_has_unambiguous_identifier(tmp_path):
    session_directory = create_session_directory(tmp_path)

    assert session_directory.is_dir()
    assert re.fullmatch(
        r"[ABCDEFGHJKMNPRSTUVWXYZ]{8}_session", session_directory.name
    )


def test_command_output_is_shown_and_written_to_session_log(tmp_path, capsys):
    log_path = tmp_path / "shell.log"
    with log_path.open("w") as shell_log:
        exit_code, output_path = run_shell_command(
            "printf 'out\\n'; printf 'err\\n' >&2", shell_log, tmp_path
        )

    assert exit_code == 0
    assert capsys.readouterr().out == "out\nerr\n"
    assert log_path.read_text() == "out\nerr\n"
    output_files = list(tmp_path.glob("*_output.log"))
    assert len(output_files) == 1
    assert re.fullmatch(
        r"[ABCDEFGHJKMNPRSTUVWXYZ]{8}_output\.log", output_files[0].name
    )
    assert output_files[0].read_text() == "out\nerr\n"
    assert output_path == output_files[0]


def test_command_output_uses_zsh(tmp_path, capsys):
    log_path = tmp_path / "shell.log"
    with log_path.open("w") as shell_log:
        exit_code, output_path = run_shell_command(
            "print -r -- $ZSH_VERSION", shell_log, tmp_path
        )

    assert exit_code == 0
    assert capsys.readouterr().out.strip()
    assert output_path.read_text().strip()


def test_main_uses_configured_session_root_for_shell_output(
    tmp_path, monkeypatch, capsys
):
    config_path = tmp_path / "clive.toml"
    config_path.write_text('session_root = "sessions"\n')
    monkeypatch.setattr(sys, "argv", ["clive", "--config", str(config_path)])
    monkeypatch.setattr(
        sys, "stdin", io.StringIO("!printf session-output\nexit\n")
    )

    main()

    terminal_output = capsys.readouterr().out
    session_directories = list((tmp_path / "sessions").glob("*_session"))
    assert len(session_directories) == 1
    session_directory = session_directories[0]
    assert (session_directory / "shell.log").read_text() == "session-output"
    output_files = list(session_directory.glob("*_output.log"))
    assert len(output_files) == 1
    clive_message = (
        "<clive>Command output written to "
        f'<ref type="file" path="{output_files[0]}">'
        f"{output_files[0]}</ref></clive>"
    )
    prefix = (session_directory / "prefix.log").read_text()
    assert prefix.startswith("<clive>Startup files read:\n")
    assert prefix.endswith(f"{clive_message}\n")
    conversation = [
        json.loads(line)
        for line in (session_directory / "conversation.jsonl")
        .read_text()
        .splitlines()
    ]
    assert conversation[-1]["content"][0]["text"] == clive_message
    assert clive_message in terminal_output
    assert "session-output" in terminal_output
    header = terminal_output.splitlines()[:4]
    assert header[0] == "CLIVE / 0.1.0"
    assert header[1] == "  model    codex / gpt-5.6-sol"
    assert header[2] in ("  auth     signed in", "  auth     signed out")
    assert header[3].startswith("  session  ")


def test_main_logs_startup_files_and_marks_instructions(
    tmp_path, monkeypatch, capsys
):
    config_path = tmp_path / "clive.toml"
    prompt_path = tmp_path / "prompt.md"
    instructions_path = tmp_path / "AGENTS.md"
    config_path.write_text(
        'session_root = "sessions"\nsystem_prompt_file = "prompt.md"\n'
    )
    prompt_path.write_text("System prompt.\n")
    instructions_path.write_text("Repository instructions.\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", ["clive", "--config", str(config_path)])
    monkeypatch.setattr(sys, "stdin", io.StringIO("exit\n"))

    main()

    terminal_output = capsys.readouterr().out
    session_directory = next((tmp_path / "sessions").iterdir())
    prefix = (session_directory / "prefix.log").read_text()
    assert "Startup files read:" in terminal_output
    assert "Startup files read:" in prefix
    assert str(config_path) in prefix
    assert f"{prompt_path} (included in model instructions)" in prefix
    assert f"{instructions_path} (included in model instructions)" in prefix


def test_startup_header_reports_signed_out_authentication(tmp_path, capsys):
    session_directory = tmp_path / "ABCDEFGH_session"

    _print_header(
        SignedOutAuth(), session_directory, "codex", "test-model", color=False
    )

    assert capsys.readouterr().out.splitlines() == [
        "CLIVE / 0.1.0",
        "  model    codex / test-model",
        "  auth     signed out",
        f"  session  {session_directory}",
    ]


def test_main_quiet_suppresses_startup_header(tmp_path, monkeypatch, capsys):
    config_path = tmp_path / "clive.toml"
    config_path.write_text('session_root = "sessions"\n')
    monkeypatch.setattr(
        sys, "argv", ["clive", "-q", "--config", str(config_path)]
    )
    monkeypatch.setattr(sys, "stdin", io.StringIO("exit\n"))

    main()

    terminal_output = capsys.readouterr().out
    assert "[clive]" not in terminal_output
    assert "provider" not in terminal_output


def test_main_reports_anthropic_subscription_authentication(
    tmp_path, monkeypatch, capsys
):
    claude_path = tmp_path / "claude"
    claude_path.write_text(
        '#!/bin/sh\nprintf \'{"loggedIn":true,"subscriptionType":"max"}\\n\'\n'
    )
    claude_path.chmod(claude_path.stat().st_mode | stat.S_IXUSR)
    config_path = tmp_path / "clive.toml"
    config_path.write_text(
        'session_root = "sessions"\nprovider = "anthropic"\n'
        '[anthropic]\nmodel = "test-claude"\nauthentication = "subscription"\n'
        f'[anthropic.subscription]\nclaude_command = ["{claude_path}"]\n'
    )
    monkeypatch.setattr(sys, "argv", ["clive", "--config", str(config_path)])
    monkeypatch.setattr(sys, "stdin", io.StringIO("status\nexit\n"))
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)

    main()

    terminal_output = capsys.readouterr().out
    header = [
        line
        for line in terminal_output.splitlines()
        if not line.startswith("tools disabled")
    ][:4]
    assert header[0] == "CLIVE / 0.1.0"
    assert header[1] == "  model    anthropic / test-claude"
    assert header[2] == "  auth     signed in"
    assert header[3].startswith("  session  ")
    assert "Authenticated." in terminal_output


def test_main_reports_tools_unsupported_for_anthropic(
    tmp_path, monkeypatch, capsys
):
    claude_path = tmp_path / "claude"
    claude_path.write_text(
        '#!/bin/sh\nprintf \'{"loggedIn":true,"subscriptionType":"max"}\\n\'\n'
    )
    claude_path.chmod(claude_path.stat().st_mode | stat.S_IXUSR)
    config_path = tmp_path / "clive.toml"
    config_path.write_text(
        'session_root = "sessions"\nprovider = "anthropic"\n'
        '[anthropic]\nmodel = "test-claude"\nauthentication = "subscription"\n'
        f'[anthropic.subscription]\nclaude_command = ["{claude_path}"]\n'
    )
    monkeypatch.setattr(sys, "argv", ["clive", "--config", str(config_path)])
    monkeypatch.setattr(sys, "stdin", io.StringIO("exit\n"))
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)

    main()

    terminal_output = capsys.readouterr().out
    assert (
        "tools disabled: the anthropic provider does not support them"
        in terminal_output
    )


def test_restart_into_a_different_provider_starts_a_new_conversation(
    tmp_path, monkeypatch, capsys
):
    claude_path = tmp_path / "claude"
    claude_path.write_text(
        '#!/bin/sh\nprintf \'{"loggedIn":true,"subscriptionType":"max"}\\n\'\n'
    )
    claude_path.chmod(claude_path.stat().st_mode | stat.S_IXUSR)
    config_path = tmp_path / "clive.toml"
    config_path.write_text(
        'session_root = "sessions"\nprovider = "anthropic"\n'
        '[anthropic]\nmodel = "test-claude"\nauthentication = "subscription"\n'
        f'[anthropic.subscription]\nclaude_command = ["{claude_path}"]\n'
    )
    session_directory = tmp_path / "sessions" / "ABCDEFGH_session"
    session_directory.mkdir(parents=True)
    codex_item = {"type": "reasoning", "encrypted_content": "opaque"}
    (session_directory / "conversation.jsonl").write_text(
        json.dumps(codex_item) + "\n"
    )
    (session_directory / ".restart-history.json").write_text(
        json.dumps({"history": ["earlier input"], "provider": "codex"})
    )
    monkeypatch.setenv("_CLIVE_RESTARTED", "1")
    monkeypatch.setenv("_CLIVE_RESTART_SESSION", str(session_directory))
    monkeypatch.setattr(sys, "argv", ["clive", "--config", str(config_path)])
    monkeypatch.setattr(sys, "stdin", io.StringIO("exit\n"))
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)

    main()

    terminal_output = capsys.readouterr().out
    assert "provider changed" in terminal_output
    assert "new conversation" in terminal_output


def test_main_colorizes_terminal_output(tmp_path, monkeypatch):
    config_path = tmp_path / "clive.toml"
    config_path.write_text('session_root = "sessions"\n')
    terminal_output = TerminalOutput()
    monkeypatch.setattr(sys, "argv", ["clive", "--config", str(config_path)])
    monkeypatch.setattr(sys, "stdin", io.StringIO("exit\n"))
    monkeypatch.delenv("NO_COLOR", raising=False)

    with redirect_stdout(terminal_output):
        main()

    output = terminal_output.getvalue()
    assert "\x1b[1;38;2;86;182;194mCLIVE\x1b[0m" in output
    assert "\x1b[38;2;120;200;140msigned in\x1b[0m" in output
    assert "\x01\x1b[48;2;24;24;24m\x02" in output


def test_model_output_is_colorized_without_a_label(session_runner):
    codex = FakeCodex((
        "<respon",
        'se><span color="#A0A0A0">hello',
        " world</span></response>",
    ))

    output, _, _, _ = session_runner("question\nexit\n", codex, color=True)

    response_style = "\x1b[0;38;2;160;160;160m"
    assert f"{response_style}hello" in output
    assert f"{response_style} world" in output
    assert output.endswith("\x1b[48;2;24;24;24m\x02")
    assert "<response>" not in output
    assert "Clive:" not in output


def test_no_color_displays_model_xml_unchanged(session_runner):
    response = "<response>hello &amp; goodbye</response>"
    codex = FakeCodex((response,))

    output, _, _, _ = session_runner("question\nexit\n", codex, color=False)

    assert response in output


def test_each_prompt_has_byte_exact_session_history_prefix(session_runner):
    codex = FakeCodex(
        ("<response>first ", "response\n</response>"),
        ("<response>second response</response>",),
    )

    _, prefix_bytes, _, conversation_jsonl = session_runner(
        "caf\u00e9\nnext\nexit\n", codex, color=False
    )

    first_user = {
        "role": "user",
        "content": [{"type": "input_text", "text": "<user>caf\u00e9</user>"}],
    }
    first_response = {
        "type": "message",
        "role": "assistant",
        "phase": "final",
        "content": [
            {
                "type": "output_text",
                "text": "<response>first response\n</response>",
            }
        ],
    }
    second_user = {
        "role": "user",
        "content": [{"type": "input_text", "text": "<user>next</user>"}],
    }
    assert codex.inputs == [
        [first_user],
        [first_user, first_response, second_user],
    ]
    assert (
        prefix_bytes
        == (
            "<user>caf\u00e9</user>\n"
            "<response>first response\n</response>\n"
            "<user>next</user>\n"
            "<response>second response</response>\n"
        ).encode()
    )
    conversation = [
        json.loads(line) for line in conversation_jsonl.splitlines()
    ]
    assert conversation[:3] == [first_user, first_response, second_user]
    assert all("id" not in item for item in conversation)


def test_double_verbose_writes_only_raw_usage_xml_to_meta_log(session_runner):
    usage = {
        "input_tokens": 2600,
        "output_tokens": 180,
        "input_tokens_details": {
            "cached_tokens": 2000,
            "cache_write_tokens": 400,
        },
    }
    codex = FakeCodex(("<response>answer</response>",), usage=usage)

    output, prefix_bytes, meta, _ = session_runner(
        "question\nexit\n", codex, color=False, verbosity=2
    )

    expected = (
        '<clive meta="true"><span color="#FF69B4">'
        "input 2600; cached 2000 (76.9%); cache write 400; output 180"
        "</span></clive>\n"
    )
    meta_item = json.loads(meta)
    assert meta_item["role"] == "developer"
    assert meta_item["content"][0]["text"] == expected.rstrip("\n")
    assert expected not in output
    assert b'meta="true"' not in prefix_bytes


def test_meta_fragments_translate_to_colored_terminal_text(capsys):
    fragment = (
        '<clive meta="true"><span color="#FF69B4">cache hit</span></clive>\n'
    )

    _render_meta_fragments((fragment,))

    output = capsys.readouterr().out
    assert "\x1b[38;2;255;105;180mcache hit\x1b[" in output
    assert "<clive" not in output


def test_jsonl_messages_translate_to_colored_terminal_text(capsys):
    fragment = (
        '<clive meta="true"><span color="#FF69B4">cache hit</span></clive>'
    )
    record = json.dumps({
        "role": "developer",
        "content": [{"type": "input_text", "text": fragment}],
    })

    _render_jsonl_records((record,))

    output = capsys.readouterr().out
    assert "\x1b[38;2;255;105;180mcache hit\x1b[" in output
    assert "<clive" not in output


def test_tail_uses_explicit_filename(tmp_path, monkeypatch):
    missing_log = tmp_path / "missing.log"
    monkeypatch.setattr(sys, "argv", ["clive", "tail", str(missing_log)])

    with pytest.raises(FileNotFoundError):
        main()
