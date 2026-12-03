import io

import pytest

from clive.app import _open_airc
from clive.configuration import ConfigView
from clive.configuration import load_config


def test_airc_limits_are_configurable(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text("[airc]\nmax_message_chars = 100\nread_limit = 2\n")
    with load_config(path, workspace=tmp_path) as config:
        assert config.airc.max_message_chars == 100
        assert config.airc.read_limit == 2


@pytest.mark.parametrize("field", ["max_message_chars", "read_limit"])
@pytest.mark.parametrize("value", [0, -1])
def test_airc_limits_reject_nonpositive_values(tmp_path, field, value):
    path = tmp_path / "config.toml"
    path.write_text(f"[airc]\n{field} = {value}\n")
    with pytest.raises(ValueError, match=field):
        load_config(path, workspace=tmp_path)


@pytest.mark.parametrize("content", [b'{"id":1', b"not-json\n", b"\xff\n"])
def test_damaged_airc_log_disables_channel_without_rewriting_it(
    tmp_path, content
):
    path = tmp_path / "airc.jsonl"
    path.write_bytes(content)
    output = io.StringIO()
    channel = _open_airc(
        tmp_path,
        ConfigView({"max_message_chars": 8000, "read_limit": 50}),
        output,
        color=False,
    )
    assert channel is None
    assert path.read_bytes() == content
    assert "AIRC unavailable" in output.getvalue()
    assert str(path) in output.getvalue()
