import unittest

from clive.tui import HELP, execute_line


class ExecuteLineTest(unittest.TestCase):
    def test_prompt_without_model_reports_configuration(self) -> None:
        transcript: list[str] = []

        should_continue = execute_line("hello", transcript)

        self.assertTrue(should_continue)
        self.assertEqual(transcript, ["> hello", "No model is configured."])

    def test_help_displays_commands(self) -> None:
        transcript: list[str] = []

        execute_line("help", transcript)

        self.assertEqual(transcript, ["> help", *HELP])

    def test_clear_removes_transcript(self) -> None:
        transcript = ["old output"]

        execute_line("clear", transcript)

        self.assertEqual(transcript, [])

    def test_exit_ends_session(self) -> None:
        transcript: list[str] = []

        should_continue = execute_line("exit", transcript)

        self.assertFalse(should_continue)
        self.assertEqual(transcript, ["> exit"])


if __name__ == "__main__":
    unittest.main()
