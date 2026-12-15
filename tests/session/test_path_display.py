from clive.session.path_display import PathDisplay


def test_the_nested_root_wins_over_the_root_containing_it(tmp_path):
    session = tmp_path / "session"
    tools = session / "tools"
    path_display = PathDisplay(session, tools)

    assert path_display.shorten(str(tools / "rg")) == "$CLIVE_TOOLS/rg"


def test_shortening_preserves_unrelated_paths(tmp_path):
    session = tmp_path / "run"
    tools = tmp_path / "tools"
    display = PathDisplay(session, tools)
    text = f"{session}time {session}.old /other{session} {tools}-extra"
    assert display.shorten(text) == text
    assert display.shorten(f'"{session}" {session}/log') == (
        '"$SESSION_PATH" $SESSION_PATH/log'
    )


def test_text_naming_neither_root_is_unchanged(tmp_path):
    path_display = PathDisplay(tmp_path / "session", tmp_path / "tools")

    assert path_display.shorten("clive/tools/rg") == "clive/tools/rg"
