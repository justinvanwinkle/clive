import io
import os
import re
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from clive.shell import create_session_directory
from clive.shell import execute_line
from clive.shell import HELP
from clive.shell import load_config
from clive.shell import main
from clive.shell import run_shell_command


class ExecuteLineTest(unittest.TestCase):
    def test_prompt_is_left_for_model_handling(self) -> None:
        should_continue, output_lines = execute_line("hello")

        self.assertTrue(should_continue)
        self.assertEqual(output_lines, ())

    def test_help_displays_commands(self) -> None:
        should_continue, output_lines = execute_line("help")

        self.assertTrue(should_continue)
        self.assertEqual(output_lines, HELP)

    def test_clear_removes_transcript(self) -> None:
        should_continue, output_lines = execute_line("clear")

        self.assertTrue(should_continue)
        self.assertEqual(output_lines, ("\x1b[2J\x1b[H",))

    def test_exit_ends_session(self) -> None:
        should_continue, output_lines = execute_line("exit")

        self.assertFalse(should_continue)
        self.assertEqual(output_lines, ())


class ConfigTest(unittest.TestCase):
    def test_missing_config_uses_xdg_runtime_or_system_temporary_directory(
        self,
    ) -> None:
        expected_root = Path(
            os.environ.get("XDG_RUNTIME_DIR", tempfile.gettempdir())
        )

        config = load_config(None)

        self.assertEqual(config.session_root, expected_root)

    def test_relative_session_root_is_relative_to_config_file(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            config_path = Path(temporary_directory) / "config" / "clive.toml"
            config_path.parent.mkdir()
            config_path.write_text('session_root = "../sessions"\n')

            config = load_config(config_path)

            self.assertEqual(
                config.session_root, Path(temporary_directory) / "sessions"
            )

    def test_home_relative_session_root_expands_home_directory(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            config_path = Path(temporary_directory) / "clive.toml"
            config_path.write_text('session_root = "~/clive-sessions"\n')

            config = load_config(config_path)

            self.assertEqual(
                config.session_root, Path.home() / "clive-sessions"
            )

    def test_absolute_session_root_remains_absolute(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            session_root = Path(temporary_directory) / "sessions"
            config_path = Path(temporary_directory) / "clive.toml"
            config_path.write_text(f'session_root = "{session_root}"\n')

            config = load_config(config_path)

            self.assertEqual(config.session_root, session_root)

    def test_session_directory_has_eight_digit_identifier(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            session_directory = create_session_directory(
                Path(temporary_directory)
            )

            self.assertTrue(session_directory.is_dir())
            self.assertRegex(
                session_directory.name, re.compile(r"^\d{8}_session$")
            )


class RunShellCommandTest(unittest.TestCase):
    def test_command_output_is_shown_and_written_to_session_log(self) -> None:
        terminal_output = io.StringIO()
        with tempfile.TemporaryDirectory() as temporary_directory:
            log_path = Path(temporary_directory) / "shell.log"
            with log_path.open("w") as shell_log:
                with redirect_stdout(terminal_output):
                    exit_code = run_shell_command(
                        "printf 'out\\n'; printf 'err\\n' >&2", shell_log
                    )

            self.assertEqual(exit_code, 0)
            self.assertEqual(terminal_output.getvalue(), "out\nerr\n")
            self.assertEqual(log_path.read_text(), "out\nerr\n")

    def test_main_uses_configured_session_root_for_shell_output(self) -> None:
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
            self.assertIn("session-output", terminal_output.getvalue())


if __name__ == "__main__":
    unittest.main()
