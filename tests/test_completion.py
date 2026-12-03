import subprocess
import threading

import pytest

from clive.completion import CommandArgumentCompleter
from clive.completion import CommandCompleter
from clive.completion import CompletionEngine
from clive.completion import CompletionMenu
from clive.completion import CompletionMetadata
from clive.completion import CustomCommandCompleter
from clive.completion import default_engine
from clive.completion import EmojiCompleter
from clive.completion import FileCompleter
from clive.completion import ProjectFiles
from clive.constants import COMPLETION_LIMIT
from clive.constants import COMPLETION_SELECTED_MARKER
from clive.constants import ESCAPE_KEY
from clive.emoji import EMOJI_NAMES
from clive.emoji import matching_names
from clive.emoji import pending_name
from clive.input_history import InputHistory
from clive.models import list_models
from clive.terminal.input import TerminalEditor
from clive.worker_thread import Shutdown

_COMMANDS = (
    ("/restart", "restart Clive in place"),
    ("/resume", "resume a session"),
    ("/exit", "leave Clive"),
)


class RecordingRenderer:
    def __init__(self):
        self.text = ""
        self.cursor = 0
        self.rows = ()
        self.submitted = None

    def render(self, text, cursor, suggestions=()):
        self.text = text
        self.cursor = cursor
        self.rows = suggestions

    def submit(self, submission):
        self.submitted = submission


def _commands_engine():
    return CompletionEngine((CommandCompleter(_COMMANDS),), COMPLETION_LIMIT)


def _numbered_emoji_engine():
    names = {f"fire{index}": "F" for index in range(20)}
    return CompletionEngine((EmojiCompleter(names),), COMPLETION_LIMIT)


def _editor(engine, text="", history=()):
    editor = TerminalEditor(
        "",
        RecordingRenderer(),
        stop=None,
        terminal_input=None,
        input_history=InputHistory(history),
        input_poll_seconds=0.01,
        escape_sequence_seconds=0.01,
        completion_engine=engine,
    )
    editor._characters = list(text)
    editor._cursor = len(editor._characters)
    editor._render()
    return editor


def test_command_completer_lists_matching_commands():
    proposal = _commands_engine().propose(list("/res"), 4)

    assert [entry.label for entry in proposal.entries] == [
        "/restart",
        "/resume",
    ]
    assert [entry.detail for entry in proposal.entries] == [
        "restart Clive in place",
        "resume a session",
    ]


@pytest.mark.parametrize("text", ["/foo/bar", "/restart please"])
def test_command_completer_ignores_paths_and_prose(text):
    engine = _commands_engine()

    assert engine.propose(list(text), len(text)) is None


def test_custom_command_completer_uses_percent_and_allows_namespaces():
    completer = CustomCommandCompleter((
        ("%code-review", "Review code"),
        ("%git/fix", "Fix Git state"),
    ))
    engine = CompletionEngine((completer,), COMPLETION_LIMIT)

    proposal = engine.propose(list("%git/"), 5)

    assert [entry.value for entry in proposal.entries] == ["%git/fix"]


def test_model_completer_matches_argument_prefix_and_sorts_models(metadata):
    _select(metadata, CompletionProvider(("zeta", "alpha", "alpine")))
    engine = default_engine(metadata=metadata)

    proposal = engine.propose(list("/model codex/al"), len("/model codex/al"))

    assert (proposal.start, proposal.end) == (7, 15)
    assert [entry.value for entry in proposal.entries] == [
        "codex/alpha",
        "codex/alpine",
    ]


def test_model_completer_uses_local_data_and_recovers_after_failure(metadata):
    class Client(CompletionProvider):
        def __init__(self):
            super().__init__(("model",))
            self.lookup_started = threading.Event()
            self.release_lookup = threading.Event()
            self.calls = 0

        def model_names(self):
            self.calls += 1
            if self.calls == 1:
                message = "catalog unavailable"
                raise OSError(message)
            self.lookup_started.set()
            assert self.release_lookup.wait(2)
            return self.names

    client = Client()
    metadata.select(client)
    engine = default_engine(metadata=metadata)
    assert engine.propose(list("hello"), 5) is None
    assert not client.lookup_started.is_set()
    assert engine.propose(list("/model "), 7) is None

    try:
        assert client.lookup_started.wait(2)
        revision = metadata.revision()
        assert engine.propose(list("/model m"), 8) is None
        assert engine.propose(list("/model "), 7) is None
    finally:
        client.release_lookup.set()

    assert metadata.wait_for_update(revision, 2)
    assert _choices(engine, "/model ") == ["codex/model"]
    assert client.calls == 2


def test_effort_completer_uses_supported_effort_values():
    completer = CommandArgumentCompleter(
        "/effort",
        lambda: ("none", "minimal", "low", "medium", "high", "xhigh"),
        "reasoning effort",
    )
    engine = CompletionEngine((completer,), COMPLETION_LIMIT)

    proposal = engine.propose(list("/effort "), len("/effort "))

    assert [entry.value for entry in proposal.entries] == [
        "none",
        "minimal",
        "low",
        "medium",
        "high",
        "xhigh",
    ]


class CompletionProvider:
    def __init__(self, names, *, provider="codex", efforts=()):
        self.provider = provider
        self.names = names
        self.efforts = efforts
        self.available = True

    def model_names(self):
        if not self.available:
            message = "catalog unavailable"
            raise OSError(message)
        return self.names

    def supported_efforts(self):
        return self.efforts


@pytest.fixture
def metadata():
    with Shutdown() as shutdown:
        worker = ObservableCompletionMetadata(
            shutdown, shutdown_timeout_seconds=2, retry_seconds=0.01
        )
        worker.start()
        yield worker


class ObservableCompletionMetadata(CompletionMetadata):
    def wait_for_update(self, revision, timeout):
        with self._changed:
            return self._changed.wait_for(
                lambda: self._revision != revision, timeout
            )


@pytest.fixture
def project_files(tmp_path):
    with Shutdown() as shutdown:

        def start(*, max_files=100):
            files = ProjectFiles(
                tmp_path,
                max_files=max_files,
                timeout_seconds=2,
                shutdown=shutdown,
                shutdown_timeout_seconds=2,
            )
            files.start()
            return files

        yield start


def _select(metadata, client):
    # The first revision publishes invalidation; the next publishes results.
    metadata.models()
    metadata.efforts()
    metadata.select(client)
    revision = metadata.revision()
    if not metadata.models():
        assert metadata.wait_for_update(revision, 2)


def _choices(engine, text):
    proposal = engine.propose(list(text), len(text))
    return [entry.value for entry in proposal.matches]


def test_model_completion_uses_cli_default_filters(metadata):
    provider = CompletionProvider((
        "gpt-4o",
        "gpt-4o-2024-08-06",
        "text-embedding-3-small",
        "future-agent",
    ))
    providers = {"codex": provider}
    _select(metadata, provider)
    engine = default_engine(metadata=metadata)

    proposal = engine.propose(list("/model "), 7)
    names = [entry.value for entry in proposal.matches]

    assert names == ["codex/future-agent"]
    assert names == list_models(providers)
    suppressed = "/model codex/gpt-4o"
    assert engine.propose(list(suppressed), len(suppressed)) is None


def test_configured_catalog_is_reused_for_same_client(metadata):
    provider = CompletionProvider(("astra",))
    _select(metadata, provider)
    engine = default_engine(metadata=metadata)

    first = engine.propose(list("/model "), 7)
    metadata.select(provider)
    second = engine.propose(list("/model codex/"), 13)

    assert [entry.value for entry in first.matches] == ["codex/astra"]
    assert [entry.value for entry in second.matches] == ["codex/astra"]


def test_default_engine_includes_model_and_effort_arguments(metadata):
    _select(
        metadata,
        CompletionProvider(("alpha", "beta"), efforts=("low", "high", "xhigh")),
    )
    engine = default_engine(metadata=metadata)

    model = engine.propose(list("/model codex/b"), len("/model codex/b"))
    effort = engine.propose(list("/effort x"), len("/effort x"))

    assert [entry.value for entry in model.entries] == ["codex/beta"]
    assert [entry.value for entry in effort.entries] == ["xhigh"]


def test_effort_completion_discards_results_from_old_selection(metadata):
    class BlockedClient(CompletionProvider):
        def __init__(self):
            super().__init__(("old",), efforts=("max",))
            self.lookup_started = threading.Event()
            self.release_lookup = threading.Event()

        def supported_efforts(self):
            self.lookup_started.set()
            assert self.release_lookup.wait(2)
            return self.efforts

    old = BlockedClient()
    current = CompletionProvider(("new",), provider="openai", efforts=("low",))
    metadata.select(old)
    engine = default_engine(metadata=metadata)
    assert engine.propose(list("/effort "), 8) is None
    assert engine.propose(list("/model "), 7) is None
    try:
        assert old.lookup_started.wait(2)
        metadata.select(current)
        revision = metadata.revision()
        assert engine.propose(list("/effort "), 8) is None
    finally:
        old.release_lookup.set()

    assert metadata.wait_for_update(revision, 2)
    assert _choices(engine, "/effort ") == ["low"]
    assert _choices(engine, "/model ") == ["openai/new"]


def test_effort_completion_refreshes_when_the_same_client_switches(metadata):
    client = CompletionProvider(("old", "new"), efforts=("max",))
    _select(metadata, client)
    engine = default_engine(metadata=metadata)
    assert _choices(engine, "/effort ") == ["max"]

    client.efforts = ("low", "high")
    revision = metadata.revision()
    metadata.select(client)
    assert metadata.wait_for_update(revision + 1, 2)

    assert _choices(engine, "/effort ") == ["low", "high"]
    assert _choices(engine, "/model ") == ["codex/new", "codex/old"]


def test_metadata_shutdown_does_not_publish_a_late_catalog():
    class BlockedClient(CompletionProvider):
        def __init__(self):
            super().__init__(("old",))
            self.lookup_started = threading.Event()
            self.release_lookup = threading.Event()

        def model_names(self):
            self.lookup_started.set()
            assert self.release_lookup.wait(2)
            return self.names

    client = BlockedClient()
    with Shutdown() as shutdown:
        metadata = CompletionMetadata(
            shutdown, shutdown_timeout_seconds=2, retry_seconds=0.01
        )
        metadata.select(client)
        metadata.models()
        revision = metadata.revision()
        metadata.start()
        try:
            assert client.lookup_started.wait(2)
            shutdown.begin()
        finally:
            client.release_lookup.set()

    assert metadata.wait_finished(2)
    assert metadata.models() == ()
    assert metadata.revision() == revision


def test_default_engine_completes_skills_command():
    proposal = default_engine().propose(list("/ski"), 4)

    assert [entry.value for entry in proposal.entries] == ["/skills"]


def test_file_completion_finds_fuzzy_paths_and_inserts_relative_path(
    tmp_path, project_files
):
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_completion.py").write_text("test")
    (tmp_path / "tests" / "test_models.py").write_text("test")
    files = project_files()
    assert files.wait_ready(2)
    engine = CompletionEngine((FileCompleter(files),), COMPLETION_LIMIT)
    text = "Please inspect @tcmp before editing"
    cursor = text.index(" before")

    proposal = engine.propose(list(text), cursor)

    assert (proposal.start, proposal.end) == (
        text.index("@"),
        text.index(" before"),
    )
    assert [entry.value for entry in proposal.matches] == [
        "@tests/test_completion.py"
    ]
    editor = _editor(engine, "Inspect @tcmp")
    editor._handle_key("\t", None)
    assert "".join(editor._characters) == ("Inspect @tests/test_completion.py")


def test_file_completion_obeys_gitignore_and_skips_git_metadata(
    tmp_path, project_files
):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / ".gitignore").write_text("ignored.py\n")
    (tmp_path / "ignored.py").write_text("no")
    (tmp_path / "included.py").write_text("yes")
    files = project_files()
    assert files.wait_ready(2)
    engine = CompletionEngine((FileCompleter(files),), COMPLETION_LIMIT)

    proposal = engine.propose(list("@"), 1)
    assert [entry.value for entry in proposal.matches] == [
        "@.gitignore",
        "@included.py",
    ]


def test_file_completion_omits_tracked_file_deleted_from_worktree(
    tmp_path, project_files
):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    missing = tmp_path / "removed.py"
    missing.write_text("old")
    subprocess.run(
        ["git", "-C", str(tmp_path), "add", "removed.py"], check=True
    )
    missing.unlink()
    (tmp_path / "present.py").write_text("current")
    files = project_files()
    assert files.wait_ready(2)
    engine = CompletionEngine((FileCompleter(files),), COMPLETION_LIMIT)

    proposal = engine.propose(list("@"), 1)
    assert [entry.value for entry in proposal.matches] == ["@present.py"]


@pytest.mark.parametrize("git_repository", [False, True])
def test_file_completion_prefers_matching_symlink_over_fuzzy_names(
    tmp_path, git_repository, project_files
):
    if git_repository:
        subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / "README.md").write_text("read me")
    (tmp_path / "AGENTS.md").symlink_to("README.md")
    (tmp_path / "subagents.py").write_text("agents")
    files = project_files()
    assert files.wait_ready(2)
    engine = CompletionEngine((FileCompleter(files),), COMPLETION_LIMIT)
    editor = _editor(engine, "@AGENTS")

    assert [entry.value for entry in editor._menu.proposal.matches] == [
        "@AGENTS.md"
    ]
    editor._handle_key("\t", None)
    assert "".join(editor._characters) == "@AGENTS.md"


def test_file_completion_does_not_spend_scan_budget_in_ignored_tree(
    tmp_path, project_files
):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / ".gitignore").write_text("ignored/\n")
    ignored = tmp_path / "ignored"
    ignored.mkdir()
    for index in range(20):
        (ignored / f"extra{index}.py").write_text("no")
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "target.py").write_text("yes")
    files = project_files(max_files=10)
    assert files.wait_ready(2)
    engine = CompletionEngine((FileCompleter(files),), COMPLETION_LIMIT)

    proposal = engine.propose(list("@target"), 7)
    assert [entry.value for entry in proposal.matches] == ["@docs/target.py"]


def test_file_completion_does_not_claim_email_or_shell_command(
    tmp_path, project_files
):
    (tmp_path / "answer.py").write_text("yes")
    files = project_files()
    assert files.wait_ready(2)
    engine = CompletionEngine((FileCompleter(files),), COMPLETION_LIMIT)

    for text in ("mail me@answer.py", "!echo @ans"):
        assert engine.propose(list(text), len(text)) is None


def test_file_completion_does_not_render_terminal_controls_in_names(
    tmp_path, project_files
):
    (tmp_path / "unsafe\x1b[31m.py").write_text("no")
    (tmp_path / "safe.py").write_text("yes")
    files = project_files()
    assert files.wait_ready(2)
    engine = CompletionEngine((FileCompleter(files),), COMPLETION_LIMIT)

    proposal = engine.propose(list("@"), 1)
    assert [entry.value for entry in proposal.matches] == ["@safe.py"]


def test_file_completion_fuzzy_choices_do_not_replace_query_with_at(
    tmp_path, project_files
):
    (tmp_path / "alpha_test.py").write_text("test")
    (tmp_path / "alpine_test.py").write_text("test")
    files = project_files()
    assert files.wait_ready(2)
    editor = _editor(
        CompletionEngine((FileCompleter(files),), COMPLETION_LIMIT),
        "Look at @atpy",
    )

    editor._handle_key("\t", None)

    assert "".join(editor._characters) == "Look at @atpy"
    assert editor._menu.is_active


def test_file_completion_refreshes_when_background_index_is_ready(tmp_path):
    (tmp_path / "answer.py").write_text("test")
    with Shutdown() as shutdown:
        files = ProjectFiles(
            tmp_path,
            max_files=100,
            timeout_seconds=2,
            shutdown=shutdown,
            shutdown_timeout_seconds=2,
        )
        editor = _editor(default_engine(project_files=files), "Look at @ans")
        files.start()
        assert files.wait_ready(2)

    assert editor._completion_update_pending()
    editor._handle_key("COMPLETION_UPDATE", None)

    assert [entry.value for entry in editor._menu.proposal.matches] == [
        "@answer.py"
    ]
    assert not editor._completion_update_pending()


def test_command_argument_completer_rejects_extra_arguments():
    completer = CommandArgumentCompleter("/model", lambda: ("one",), "model")

    assert completer.matches(list("/model one more"), 15) is None


def test_engine_gives_the_span_to_the_first_matching_source():
    engine = CompletionEngine(
        (CommandCompleter(_COMMANDS), EmojiCompleter({"rock": "R"})),
        COMPLETION_LIMIT,
    )

    proposal = engine.propose(list("hi :roc"), 7)

    assert (proposal.start, proposal.end) == (3, 7)
    assert proposal.token(list("hi :roc")) == ":roc"


def test_proposal_reports_an_exact_name_and_a_shared_prefix():
    proposal = _commands_engine().propose(list("/res"), 4)

    assert proposal.partial == "/res"
    assert proposal.exact("/res") is None
    assert proposal.exact("/resume").value == "/resume"


def test_proposal_limits_entries_and_counts_the_rest():
    proposal = _numbered_emoji_engine().propose(list(":fire"), 5)

    assert len(proposal.entries) == COMPLETION_LIMIT
    assert proposal.total == 20


def test_menu_rows_mark_the_selection_and_the_remainder():
    menu = CompletionMenu(_numbered_emoji_engine())

    menu.refresh(list(":fire"), 5)
    menu.activate()
    rows = menu.rows()

    assert len(rows) == COMPLETION_LIMIT + 1
    assert COMPLETION_SELECTED_MARKER in rows[0]
    assert COMPLETION_SELECTED_MARKER not in rows[1]
    assert f"{20 - COMPLETION_LIMIT} more" in rows[-1]


def test_menu_scrolls_down_through_matches_beyond_visible_limit():
    menu = CompletionMenu(_numbered_emoji_engine())
    menu.refresh(list(":fire"), 5)
    menu.activate()

    for _ in range(COMPLETION_LIMIT):
        menu.move(1)

    rows = menu.rows()
    assert menu.selection().label == ":fire8:"
    assert ":fire0:" not in "".join(rows)
    assert ":fire8:" in rows[COMPLETION_LIMIT - 1]
    assert COMPLETION_SELECTED_MARKER in rows[COMPLETION_LIMIT - 1]


def test_menu_wraps_up_to_last_match_and_scrolls_to_it():
    menu = CompletionMenu(_numbered_emoji_engine())
    menu.refresh(list(":fire"), 5)
    menu.activate()

    menu.move(-1)

    rows = menu.rows()
    assert menu.selection().label == ":fire19:"
    assert ":fire19:" in rows[COMPLETION_LIMIT - 1]
    assert COMPLETION_SELECTED_MARKER in rows[COMPLETION_LIMIT - 1]


def test_return_accepts_selection_after_menu_scrolls():
    values = tuple(f"item{index:02}" for index in range(20))
    engine = CompletionEngine(
        (CommandArgumentCompleter("/model", lambda: values, "model"),),
        COMPLETION_LIMIT,
    )
    editor = _editor(engine, "/model item")

    editor._handle_key("\t", None)
    for _ in range(COMPLETION_LIMIT):
        editor._handle_key("DOWN", None)
    editor._handle_key("\r", None)

    assert "".join(editor._characters) == "/model item08"


def test_menu_hides_itself_until_a_source_matches():
    menu = CompletionMenu(_commands_engine())

    menu.refresh(list("hello"), 5)

    assert menu.proposal is None
    assert menu.rows() == ()


def test_menu_forgets_its_selection_when_the_token_changes():
    menu = CompletionMenu(_commands_engine())

    menu.refresh(list("/res"), 4)
    menu.activate()
    assert menu.is_active

    menu.refresh(list("/resu"), 5)

    assert not menu.is_active


def test_menu_forgets_its_selection_when_the_candidate_disappears():
    values = ["one", "two", "three"]
    engine = CompletionEngine(
        (CommandArgumentCompleter("/model", lambda: tuple(values), "model"),),
        COMPLETION_LIMIT,
    )
    menu = CompletionMenu(engine)
    menu.refresh(list("/model "), 7)
    menu.activate()
    menu.move(1)
    assert menu.selection().value == "two"

    values.remove("two")
    menu.refresh(list("/model "), 7)

    assert menu.selection() is None
    assert not menu.is_active


def test_tab_completes_the_only_candidate():
    editor = _editor(_commands_engine(), "/ex")

    editor._handle_key("\t", None)

    assert "".join(editor._characters) == "/exit"
    assert not editor._menu.is_active


def test_tab_grows_the_shared_prefix_before_opening_the_menu():
    editor = _editor(_commands_engine(), "/r")

    editor._handle_key("\t", None)

    assert "".join(editor._characters) == "/res"
    assert not editor._menu.is_active

    editor._handle_key("\t", None)

    assert editor._menu.is_active


def test_menu_navigation_accepts_the_selection_with_return():
    editor = _editor(_commands_engine(), "/res")

    editor._handle_key("\t", None)
    editor._handle_key("DOWN", None)
    result = editor._handle_key("\r", None)

    assert result is None
    assert "".join(editor._characters) == "/resume"
    assert not editor._menu.is_active


def test_escape_dismisses_the_menu_instead_of_the_line():
    editor = _editor(_commands_engine(), "/res")

    editor._handle_key("\t", None)
    editor._handle_key(ESCAPE_KEY, None)

    assert not editor._menu.is_active
    assert editor._menu.rows() == ()
    assert "".join(editor._characters) == "/res"


def test_up_navigates_history_while_no_selection_is_open():
    editor = _editor(_commands_engine(), history=("earlier",))

    editor._handle_key("UP", None)

    assert "".join(editor._characters) == "earlier"


def test_closing_marker_commits_the_named_emoji():
    engine = CompletionEngine(
        (EmojiCompleter({"rock": "R"}),), COMPLETION_LIMIT
    )
    editor = _editor(engine, ":rock")

    editor._handle_key(":", None)

    assert "".join(editor._characters) == "R"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("hi :roc", (3, "roc")),
        (":roc", (0, "roc")),
        ("12:30", None),
        ("a:roc", None),
        (":", None),
    ],
    ids=["after-space", "at-start", "time", "inside-word", "empty-name"],
)
def test_emoji_name_requires_a_word_boundary_and_nonempty_name(text, expected):
    assert pending_name(list(text), len(text)) == expected


def test_matching_names_returns_every_prefix_match():
    names = {"rock": "R", "rocket": "K", "fire": "F"}

    assert matching_names("roc", names) == (("rock", "R"), ("rocket", "K"))


def test_emoji_table_uses_unicode_names():
    assert EMOJI_NAMES["rocket"] == "\U0001f680"
    assert EMOJI_NAMES["fire"] == "\U0001f525"
