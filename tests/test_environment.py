import os

import clive
from clive.constants import NONINTERACTIVE_PAGER_ENVIRONMENT


class FakeApplication:
    def __init__(self, main):
        self.main = main


def test_entrypoint_unwires_pagers_before_starting_application(monkeypatch):
    observed = {}
    for name, _value in NONINTERACTIVE_PAGER_ENVIRONMENT:
        monkeypatch.setenv(name, "interactive-pager")

    def application_main():
        observed.update(os.environ)

    application = FakeApplication(application_main)
    monkeypatch.setattr(
        clive.importlib, "import_module", lambda _name: application
    )

    clive.main()

    expected = dict(NONINTERACTIVE_PAGER_ENVIRONMENT)
    assert {name: observed[name] for name in expected} == expected
