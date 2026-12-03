import importlib
import sys

import pytest

import clive


class FakeApplication:
    def __init__(self, main):
        self.main = main


def test_main_reports_restart_command_after_import_failure(monkeypatch, capsys):
    def fail_import(_name):
        message = "broken startup"
        raise ImportError(message)

    monkeypatch.setattr(importlib, "import_module", fail_import)
    monkeypatch.setattr(
        sys, "argv", ["/opt/clive bin/clive", "--config", "user config.toml"]
    )

    with pytest.raises(SystemExit) as raised:
        clive.main()

    assert raised.value.code == 1
    error = capsys.readouterr().err
    assert "ImportError: broken startup" in error
    assert error.endswith(
        "Restart with: '/opt/clive bin/clive' --config 'user config.toml'\n"
    )


def test_main_reports_restart_command_after_application_failure(
    monkeypatch, capsys
):
    def fail_application():
        message = "broken session"
        raise RuntimeError(message)

    application = FakeApplication(fail_application)
    monkeypatch.setattr(importlib, "import_module", lambda _name: application)
    monkeypatch.setattr(sys, "argv", ["clive", "--quiet"])

    with pytest.raises(SystemExit) as raised:
        clive.main()

    assert raised.value.code == 1
    error = capsys.readouterr().err
    assert "RuntimeError: broken session" in error
    assert error.endswith("Restart with: clive --quiet\n")


@pytest.mark.parametrize("outcome", [SystemExit(2), KeyboardInterrupt()])
def test_main_does_not_report_restart_for_intentional_exit(
    monkeypatch, capsys, outcome
):
    def stop_application():
        raise outcome

    application = FakeApplication(stop_application)
    monkeypatch.setattr(importlib, "import_module", lambda _name: application)

    with pytest.raises(type(outcome)):
        clive.main()

    assert capsys.readouterr().err == ""
