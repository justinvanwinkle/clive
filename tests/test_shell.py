import unittest

from clive.shell import HELP, execute_line


class ExecuteLineTest(unittest.TestCase):
    def test_prompt_without_model_reports_configuration(self) -> None:
        should_continue, output_lines = execute_line("hello")

        self.assertTrue(should_continue)
        self.assertEqual(output_lines, ("No model is configured.",))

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


if __name__ == "__main__":
    unittest.main()
