from clive.app import load_config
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
