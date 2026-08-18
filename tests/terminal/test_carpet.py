from clive.app import load_config
from clive.terminal.carpet import Carpet
from clive.terminal.carpet import LinkedCarpet
from clive.terminal.carpet import WaitIndicator


def test_wait_indicator_phase_survives_recreation(tmp_path):
    config_owner = load_config(None, workspace=tmp_path)
    with config_owner as config:
        waiting_config = config.display.waiting

    before_restart = WaitIndicator(waiting_config)
    after_restart = WaitIndicator(waiting_config)
    before_restart.begin()
    after_restart.begin()

    wall_time = 1_800_000_123.25
    assert before_restart.row(wall_time, 40) == after_restart.row(wall_time, 40)


def test_linked_carpet_renders_each_members_slice(tmp_path):
    config_owner = load_config(None, workspace=tmp_path)
    with config_owner as config:
        waiting_config = config.display.waiting
    rows = (
        (1, 100.0, "first", "join", 24),
        (2, 110.0, "second", "join", 16),
    )

    first = LinkedCarpet("first", waiting_config).row(rows, 120.0)
    second = LinkedCarpet("second", waiting_config).row(rows, 120.0)

    assert first.count(" ") == 24
    assert second.count(" ") == 16


def test_link_failure_silently_uses_single_window(tmp_path, monkeypatch):
    config_owner = load_config(None, workspace=tmp_path)
    with config_owner as config:
        waiting_config = config.display.waiting
    indicator = WaitIndicator(waiting_config, "member")

    def fail(_width, _wall_time):
        raise OSError

    monkeypatch.setattr(indicator._link, "snapshot", fail)
    wall_time = 1_800_000_123.25

    assert indicator.row(wall_time, 40) == Carpet(
        40, waiting_config
    ).row(wall_time)
