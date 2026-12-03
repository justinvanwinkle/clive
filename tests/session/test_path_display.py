from clive.session.path_display import PathDisplay


def test_the_nested_root_wins_over_the_root_containing_it(tmp_path):
    session = tmp_path / "session"
    tools = session / "tools"
    path_display = PathDisplay(session, tools)

    assert path_display.shorten(str(tools / "rg")) == "$CLIVE_TOOLS/rg"


def test_text_naming_neither_root_is_unchanged(tmp_path):
    path_display = PathDisplay(tmp_path / "session", tmp_path / "tools")

    assert path_display.shorten("clive/tools/rg") == "clive/tools/rg"
