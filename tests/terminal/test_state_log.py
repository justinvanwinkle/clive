import json

from clive.terminal.state_log import TerminalStateLog


def test_terminal_state_log_appends_durable_snapshots(tmp_path):
    class Screen:
        def info(self):
            return {"termios": {"local_flags": 7}}

    path = tmp_path / "terminal-state.jsonl"
    state_log = TerminalStateLog(path, Screen())

    state_log.capture("startup")
    state_log.capture("exit")

    records = [json.loads(line) for line in path.read_text().splitlines()]
    assert [record["event"] for record in records] == ["startup", "exit"]
    assert records[0]["state"]["termios"]["local_flags"] == 7
    assert records[0]["timestamp"].endswith("+00:00")


def test_terminal_state_log_does_not_replace_probe_base_exception(tmp_path):
    class Screen:
        def info(self):
            raise KeyboardInterrupt

    state_log = TerminalStateLog(tmp_path / "terminal-state.jsonl", Screen())

    state_log.capture("startup")
