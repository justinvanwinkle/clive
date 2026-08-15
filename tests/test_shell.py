import io
import os
import re
import sys
import tempfile
import tomllib
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from clive.shell import _run_session
from clive.shell import create_session_directory
from clive.shell import execute_line
from clive.shell import HELP
from clive.shell import load_config
from clive.shell import main
from clive.shell import run_shell_command


class TerminalOutput(io.StringIO):
    def isatty(self):
        return True


class ExecuteLineTest(unittest.TestCase):
    def test_prompt_is_left_for_model_handling(self):
        should_continue, output_lines = execute_line("hello")

        self.assertTrue(should_continue)
        self.assertEqual(output_lines, ())

    def test_help_displays_commands(self):
        should_continue, output_lines = execute_line("help")

        self.assertTrue(should_continue)
        self.assertEqual(output_lines, HELP)

    def test_clear_removes_transcript(self):
        should_continue, output_lines = execute_line("clear")

        self.assertTrue(should_continue)
        self.assertEqual(output_lines, ("\x1b[2J\x1b[H",))

    def test_exit_ends_session(self):
        should_continue, output_lines = execute_line("exit")

        self.assertFalse(should_continue)
        self.assertEqual(output_lines, ())


class ConfigTest(unittest.TestCase):
    def test_missing_config_uses_xdg_runtime_or_system_temporary_directory(
        self,
    ):
        expected_root = Path(
            os.environ.get("XDG_RUNTIME_DIR", tempfile.gettempdir())
        )

        config = load_config(None)

        self.assertEqual(config.session_root, expected_root)

    def test_relative_session_root_is_relative_to_config_file(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            config_path = Path(temporary_directory) / "config" / "clive.toml"
            config_path.parent.mkdir()
            config_path.write_text('session_root = "../sessions"\n')

            config = load_config(config_path)

            self.assertEqual(
                config.session_root, Path(temporary_directory) / "sessions"
            )

    def test_home_relative_session_root_expands_home_directory(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            config_path = Path(temporary_directory) / "clive.toml"
            config_path.write_text('session_root = "~/clive-sessions"\n')

            config = load_config(config_path)

            self.assertEqual(
                config.session_root, Path.home() / "clive-sessions"
            )

    def test_absolute_session_root_remains_absolute(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            session_root = Path(temporary_directory) / "sessions"
            config_path = Path(temporary_directory) / "clive.toml"
            config_path.write_text(f'session_root = "{session_root}"\n')

            config = load_config(config_path)

            self.assertEqual(config.session_root, session_root)

    def test_user_config_recursively_overrides_defaults(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            config_path = Path(temporary_directory) / "clive.toml"
            config_path.write_text(
                "[display]\ncolor = false\n"
                '[codex]\nmodel = "test-model"\n'
                "[codex.oauth]\ncallback_port = 9876\n"
            )

            config = load_config(config_path)

            self.assertEqual(config.codex["model"], "test-model")
            self.assertEqual(
                config.codex["endpoint"],
                "https://chatgpt.com/backend-api/codex/responses",
            )
            self.assertEqual(config.codex["oauth"]["callback_port"], 9876)
            self.assertFalse(config.display["color"])
            self.assertEqual(
                config.codex["oauth"]["issuer"], "https://auth.openai.com"
            )

    def test_user_config_loads_relative_system_prompt(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            directory = Path(temporary_directory)
            (directory / "custom-prompt.md").write_text("Custom prompt.\n")
            config_path = directory / "clive.toml"
            config_path.write_text('system_prompt_file = "custom-prompt.md"\n')

            config = load_config(config_path)

            self.assertEqual(config.system_prompt, "Custom prompt.\n")

    def test_session_directory_has_unambiguous_identifier(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            session_directory = create_session_directory(
                Path(temporary_directory)
            )

            self.assertTrue(session_directory.is_dir())
            self.assertRegex(
                session_directory.name,
                re.compile(r"^[ABCDEFGHJKMNPRSTUVWXYZ]{8}_session$"),
            )


class RunShellCommandTest(unittest.TestCase):
    def test_command_output_is_shown_and_written_to_session_log(self):
        terminal_output = io.StringIO()
        with tempfile.TemporaryDirectory() as temporary_directory:
            log_path = Path(temporary_directory) / "shell.log"
            with log_path.open("w") as shell_log:
                with redirect_stdout(terminal_output):
                    exit_code, output_path = run_shell_command(
                        "printf 'out\\n'; printf 'err\\n' >&2",
                        shell_log,
                        Path(temporary_directory),
                    )

            self.assertEqual(exit_code, 0)
            self.assertEqual(terminal_output.getvalue(), "out\nerr\n")
            self.assertEqual(log_path.read_text(), "out\nerr\n")
            output_files = list(Path(temporary_directory).glob("*_output.log"))
            self.assertEqual(len(output_files), 1)
            self.assertRegex(
                output_files[0].name,
                re.compile(r"^[ABCDEFGHJKMNPRSTUVWXYZ]{8}_output\.log$"),
            )
            self.assertEqual(output_files[0].read_text(), "out\nerr\n")
            self.assertEqual(output_path, output_files[0])

    def test_main_uses_configured_session_root_for_shell_output(self):
        terminal_output = io.StringIO()
        with tempfile.TemporaryDirectory() as temporary_directory:
            config_path = Path(temporary_directory) / "clive.toml"
            config_path.write_text('session_root = "sessions"\n')
            original_argv = sys.argv
            original_stdin = sys.stdin
            try:
                sys.argv = ["clive", "--config", str(config_path)]
                sys.stdin = io.StringIO("!printf session-output\nexit\n")
                with redirect_stdout(terminal_output):
                    main()
            finally:
                sys.argv = original_argv
                sys.stdin = original_stdin

            session_directories = list(
                (Path(temporary_directory) / "sessions").glob("*_session")
            )
            self.assertEqual(len(session_directories), 1)
            self.assertEqual(
                (session_directories[0] / "shell.log").read_text(),
                "session-output",
            )
            output_files = list(session_directories[0].glob("*_output.log"))
            self.assertEqual(len(output_files), 1)
            clive_message = (
                "<clive>Command output written to "
                f'<ref type="file" path="{output_files[0]}">'
                f"{output_files[0]}</ref></clive>"
            )
            self.assertEqual(
                (session_directories[0] / "prefix.log").read_text(),
                clive_message,
            )
            self.assertIn(clive_message, terminal_output.getvalue())
            self.assertIn("session-output", terminal_output.getvalue())
            self.assertIn(
                '[clive]\nversion = "0.1.0"', terminal_output.getvalue()
            )
            self.assertIn("model", terminal_output.getvalue())
            self.assertIn("auth", terminal_output.getvalue())
            self.assertIn("session", terminal_output.getvalue())
            header = terminal_output.getvalue().split("> ", maxsplit=1)[0]
            state = tomllib.loads(header)["clive"]
            self.assertEqual(state["provider"], "codex")
            self.assertEqual(state["model"], "gpt-5.4")
            self.assertIsInstance(state["authenticated"], bool)

    def test_main_quiet_suppresses_startup_header(self):
        terminal_output = io.StringIO()
        with tempfile.TemporaryDirectory() as temporary_directory:
            config_path = Path(temporary_directory) / "clive.toml"
            config_path.write_text('session_root = "sessions"\n')
            original_argv = sys.argv
            original_stdin = sys.stdin
            try:
                sys.argv = ["clive", "-q", "--config", str(config_path)]
                sys.stdin = io.StringIO("exit\n")
                with redirect_stdout(terminal_output):
                    main()
            finally:
                sys.argv = original_argv
                sys.stdin = original_stdin

        self.assertNotIn("[clive]", terminal_output.getvalue())
        self.assertNotIn("provider", terminal_output.getvalue())

    def test_main_colorizes_terminal_output(self):
        terminal_output = TerminalOutput()
        with tempfile.TemporaryDirectory() as temporary_directory:
            config_path = Path(temporary_directory) / "clive.toml"
            config_path.write_text('session_root = "sessions"\n')
            original_argv = sys.argv
            original_stdin = sys.stdin
            no_color = os.environ.pop("NO_COLOR", None)
            try:
                sys.argv = ["clive", "--config", str(config_path)]
                sys.stdin = io.StringIO("exit\n")
                with redirect_stdout(terminal_output):
                    main()
            finally:
                sys.argv = original_argv
                sys.stdin = original_stdin
                if no_color is not None:
                    os.environ["NO_COLOR"] = no_color

        self.assertIn(
            "\x1b[1;38;2;86;182;194m[clive]\x1b[0m", terminal_output.getvalue()
        )
        self.assertIn(
            "\x01\x1b[38;2;86;182;194m\x02>\x01\x1b[0m\x02 ",
            terminal_output.getvalue(),
        )

    def test_model_output_is_colorized_without_a_label(self):
        class FakeAuth:
            is_authenticated = True

        class FakeCodex:
            auth = FakeAuth()

            def stream_response(self, prompt):
                return iter((
                    "<respon",
                    'se><span color="#A0A0A0">hello',
                    " world</span></response>",
                ))

        terminal_output = TerminalOutput()
        original_stdin = sys.stdin
        try:
            sys.stdin = io.StringIO("question\nexit\n")
            with tempfile.TemporaryDirectory() as temporary_directory:
                shell_log = io.StringIO()
                with redirect_stdout(terminal_output):
                    _run_session(
                        shell_log,
                        io.BytesIO(),
                        FakeCodex(),
                        Path(temporary_directory),
                        "test-model",
                        quiet=True,
                        color=True,
                    )
        finally:
            sys.stdin = original_stdin

        output = terminal_output.getvalue()
        self.assertIn("\x1b[38;2;160;160;160mhello world\x1b[0m", output)
        self.assertNotIn("<response>", output)
        self.assertNotIn("Clive:", output)

    def test_no_color_displays_model_xml_unchanged(self):
        class FakeAuth:
            is_authenticated = True

        class FakeCodex:
            auth = FakeAuth()

            def stream_response(self, prompt):
                return iter(("<response>hello &amp; goodbye</response>",))

        terminal_output = io.StringIO()
        original_stdin = sys.stdin
        try:
            sys.stdin = io.StringIO("question\nexit\n")
            with tempfile.TemporaryDirectory() as temporary_directory:
                with redirect_stdout(terminal_output):
                    _run_session(
                        io.StringIO(),
                        io.BytesIO(),
                        FakeCodex(),
                        Path(temporary_directory),
                        "test-model",
                        quiet=True,
                        color=False,
                    )
        finally:
            sys.stdin = original_stdin

        self.assertIn(
            "<response>hello &amp; goodbye</response>",
            terminal_output.getvalue(),
        )

    def test_each_prompt_has_byte_exact_session_history_prefix(self):
        class FakeAuth:
            is_authenticated = True

        class FakeCodex:
            auth = FakeAuth()

            def __init__(self):
                self.prompts = []

            def stream_response(self, prompt):
                self.prompts.append(prompt)
                if len(self.prompts) == 1:
                    return iter(("<response>first ", "response\n</response>"))
                return iter(("<response>second response</response>",))

        codex = FakeCodex()
        terminal_output = io.StringIO()
        original_stdin = sys.stdin
        try:
            sys.stdin = io.StringIO("caf\u00e9\nnext\nexit\n")
            with tempfile.TemporaryDirectory() as temporary_directory:
                directory = Path(temporary_directory)
                with (directory / "prefix.log").open("w+b") as prefix_log:
                    with redirect_stdout(terminal_output):
                        _run_session(
                            io.StringIO(),
                            prefix_log,
                            codex,
                            directory,
                            "test-model",
                            quiet=True,
                            color=False,
                        )
                prefix_bytes = (directory / "prefix.log").read_bytes()
        finally:
            sys.stdin = original_stdin

        self.assertEqual(
            codex.prompts,
            [
                "<user>caf\u00e9</user>",
                (
                    "<user>caf\u00e9</user>"
                    "<response>first response\n</response>"
                    "<user>next</user>"
                ),
            ],
        )
        self.assertEqual(
            prefix_bytes,
            (
                "<user>caf\u00e9</user>"
                "<response>first response\n</response>"
                "<user>next</user>"
                "<response>second response</response>"
            ).encode(),
        )


if __name__ == "__main__":
    unittest.main()
