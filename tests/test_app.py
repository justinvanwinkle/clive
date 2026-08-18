import io
import json
import os
import re
import stat
import sys
import tempfile
from contextlib import redirect_stdout
from pathlib import Path

import pytest

from clive.app import _find_session_directory
from clive.app import _resume_command
from clive.app import _resume_session_lease
from clive.app import _without_resume
from clive.app import Config
from clive.app import ConfigView
from clive.app import create_session_directory
from clive.app import load_config
from clive.app import main
from clive.app import require_free_threading
from clive.app import SessionInUseError
from clive.app import SessionLease
from clive.session import rendering
from clive.session.rendering import content_digest


class TerminalOutput(io.StringIO):
    def isatty(self):
        return True


def config_view(config):
    with config as conf:
        return conf


def test_config_is_composed_from_explicit_sections(tmp_path):
    config = load_config(None, workspace=tmp_path)
    conf = config_view(config)

    assert isinstance(config, Config)
    assert conf.provider == "codex"
    assert conf.tools.enabled
    assert conf.undo.max_bytes == 10 * 1024 * 1024
    assert conf.typescript.bun_version == "1.3.14"
    assert conf.typescript.install_timeout_seconds == 120
    assert conf.rust.analyzer_version == "2026-08-17.4"
    assert conf.rust.install_timeout_seconds == 120
    assert conf.go.gopls_version == "0.23.0"
    assert conf.go.install_timeout_seconds == 300


def test_config_context_pins_a_dot_notation_view(tmp_path):
    config = load_config(None, workspace=tmp_path)

    with config as conf:
        assert isinstance(conf, ConfigView)
        assert conf.tools.enabled
        assert conf.display.waiting.revival_seconds > 0
        with pytest.raises(AttributeError):
            _ = conf.tools.unknown


def test_child_config_rejects_unknown_keys(tmp_path):
    path = tmp_path / "clive.toml"
    path.write_text("[tools]\nshell_timout_seconds = 10\n")

    with pytest.raises(ValueError, match=r"tools\.shell_timout_seconds"):
        load_config(path, workspace=tmp_path)


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ('[tools]\nenabled = "yes"\n', "tools.enabled must be bool"),
        (
            "[display.waiting]\nquiet_seconds = 1\n",
            "display.waiting.quiet_seconds must be float, got int",
        ),
        (
            '[display.waiting]\nbaseline_rgb = ["0"]\n',
            "display.waiting.baseline_rgb elements must be int",
        ),
    ],
)
def test_child_config_rejects_type_changes(tmp_path, text, message):
    path = tmp_path / "clive.toml"
    path.write_text(text)

    with pytest.raises(TypeError, match=message):
        load_config(path, workspace=tmp_path)


def test_missing_config_uses_runtime_or_temporary_directory(
    tmp_path, monkeypatch
):
    expected = Path(os.environ.get("XDG_RUNTIME_DIR", tempfile.gettempdir()))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))

    assert config_view(load_config(None)).session_root == expected


def test_default_config_loads_from_xdg_config_home(tmp_path, monkeypatch):
    path = tmp_path / "config" / "clive" / "clive.toml"
    path.parent.mkdir(parents=True)
    path.write_text('[codex]\nmodel = "xdg-model"\n')
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))

    assert config_view(load_config(None)).codex.model == "xdg-model"


def test_default_config_falls_back_to_dot_config(tmp_path, monkeypatch):
    path = tmp_path / ".config" / "clive" / "clive.toml"
    path.parent.mkdir(parents=True)
    path.write_text('[codex]\nmodel = "home-model"\n')
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))

    assert config_view(load_config(None)).codex.model == "home-model"


@pytest.mark.parametrize("session_root", ["../sessions", "~/clive-sessions"])
def test_config_resolves_relative_and_home_session_roots(
    tmp_path, session_root
):
    path = tmp_path / "config" / "clive.toml"
    path.parent.mkdir()
    path.write_text(f'session_root = "{session_root}"\n')

    config = load_config(path)
    conf = config_view(config)

    expected = (
        tmp_path / "sessions"
        if session_root.startswith("..")
        else Path.home() / "clive-sessions"
    )
    assert conf.session_root == expected


def test_user_config_recursively_overrides_defaults(tmp_path):
    path = tmp_path / "clive.toml"
    path.write_text(
        "[display]\ncolor = false\n"
        '[codex]\nmodel = "test-model"\n'
        "[codex.oauth]\ncallback_port = 9876\n"
    )

    config = load_config(path)
    conf = config_view(config)

    assert conf.codex.model == "test-model"
    assert conf.codex.oauth.callback_port == 9876
    assert conf.codex.oauth.issuer == "https://auth.openai.com"
    assert not conf.display.color


def test_python_defaults_to_ty_and_ruff(tmp_path):
    conf = config_view(load_config(None, workspace=tmp_path))

    assert conf.python.command == ["ty", "server"]
    assert conf.python.servers == [
        {
            "name": "ruff",
            "command": ["ruff", "server"],
            "diagnostics_kind": "pull",
        }
    ]


def test_project_config_overrides_user_and_packaged_defaults(tmp_path):
    user_path = tmp_path / "user" / "clive.toml"
    user_path.parent.mkdir()
    user_path.write_text(
        '[codex]\nmodel = "user-model"\n[tools]\nmax_rounds = 12\n'
    )
    project_path = tmp_path / "project" / ".clive" / ".clive.toml"
    project_path.parent.mkdir(parents=True)
    project_path.write_text(
        '[codex]\nmodel = "project-model"\n[tools]\nenabled = false\n'
    )

    conf = config_view(load_config(user_path, workspace=tmp_path / "project"))

    assert conf.codex.model == "project-model"
    assert conf.tools.max_rounds == 12
    assert not conf.tools.enabled
    assert [Path(item["path"]).name for item in conf.startup_files[:3]] == [
        "default.toml",
        "clive.toml",
        ".clive.toml",
    ]


def test_mcp_definitions_merge_by_name_across_config_layers(tmp_path):
    user_path = tmp_path / "user.toml"
    user_path.write_text(
        "[mcps.files]\n"
        'type = "local"\n'
        'command = ["mcp-files", "--stdio"]\n'
        "enabled = true\n"
        "timeout_seconds = 30\n"
    )
    project_path = tmp_path / ".clive" / ".clive.toml"
    project_path.parent.mkdir()
    project_path.write_text(
        "[mcps.files]\nenabled = false\n"
        "[mcps.docs]\n"
        'type = "remote"\n'
        'url = "https://example.test/mcp"\n'
        'headers = { Authorization = "Bearer token" }\n'
        'user_agent = "custom-client/1"\n'
        "enabled = true\n"
        "timeout_seconds = 20\n"
    )

    conf = config_view(load_config(user_path, workspace=tmp_path))

    assert not conf.mcps.files.enabled
    assert conf.mcps.files.command == ["mcp-files", "--stdio"]
    assert conf.mcps.docs.type == "remote"
    assert conf.mcps.docs.headers["Authorization"] == "Bearer token"
    assert conf.mcps.docs.user_agent == "custom-client/1"


def test_project_relative_paths_resolve_from_project_config(tmp_path):
    project_path = tmp_path / ".clive" / ".clive.toml"
    project_path.parent.mkdir()
    (project_path.parent / "prompt.md").write_text("Project prompt.\n")
    project_path.write_text(
        'session_root = "sessions"\nsystem_prompt_file = "prompt.md"\n'
    )

    conf = config_view(load_config(None, workspace=tmp_path))

    assert conf.session_root == project_path.parent / "sessions"
    assert conf.system_prompt == "Project prompt.\n"


def test_config_accepts_named_secondary_ais(tmp_path):
    path = tmp_path / "clive.toml"
    path.write_text(
        '[ai]\nprimary_name = "lead"\n'
        "[[ai.secondary]]\n"
        'name = "reviewer"\nprovider = "anthropic"\n'
        'model = "claude-sonnet-4-6"\n'
    )

    conf = config_view(load_config(path))

    assert conf.ai.primary_name == "lead"
    assert conf.ai.secondary == [
        {
            "name": "reviewer",
            "provider": "anthropic",
            "model": "claude-sonnet-4-6",
        }
    ]


def test_config_rejects_duplicate_ai_names(tmp_path):
    path = tmp_path / "clive.toml"
    path.write_text(
        '[ai]\nprimary_name = "reviewer"\n'
        "[[ai.secondary]]\n"
        'name = "reviewer"\nprovider = "codex"\nmodel = "model"\n'
    )

    with pytest.raises(ValueError, match="duplicate AI name: reviewer"):
        load_config(path)


def test_relative_system_prompt_and_startup_sources_are_tracked(tmp_path):
    (tmp_path / "prompt.md").write_text("Custom prompt.\n")
    (tmp_path / "AGENTS.md").write_text("Use the smallest change.\n")
    path = tmp_path / "clive.toml"
    path.write_text('system_prompt_file = "prompt.md"\n')

    config = load_config(path, workspace=tmp_path)
    conf = config_view(config)

    assert conf.system_prompt.endswith("Use the smallest change.\n")
    assert [Path(item["path"]).name for item in conf.startup_files] == [
        "default.toml",
        "clive.toml",
        "prompt.md",
        "AGENTS.md",
    ]
    assert [item["instructions"] for item in conf.startup_files] == [
        False,
        False,
        True,
        True,
    ]
    instructions = [item for item in conf.startup_files if item["instructions"]]
    assert [item["digest"] for item in instructions] == [
        content_digest(b"Custom prompt.\n"),
        content_digest(b"Use the smallest change.\n"),
    ]


def test_instruction_digest_changes_with_the_file(tmp_path):
    """A path alone stops describing what was sent once the file moves on."""
    prompt_path = tmp_path / "prompt.md"
    prompt_path.write_text("First prompt.\n")
    path = tmp_path / "clive.toml"
    path.write_text('system_prompt_file = "prompt.md"\n')
    before_config = load_config(path, workspace=tmp_path)
    before = config_view(before_config).startup_files[-1]

    prompt_path.write_text("Second prompt.\n")
    after = config_view(load_config(path, workspace=tmp_path)).startup_files[-1]

    assert before["path"] == after["path"]
    assert before["digest"] != after["digest"]


def test_claude_instructions_are_fallback_only(tmp_path):
    (tmp_path / "AGENTS.md").write_text("")
    (tmp_path / "CLAUDE.md").write_text("must not load\n")

    config = load_config(None, workspace=tmp_path)
    conf = config_view(config)

    assert "loaded from `AGENTS.md`" in conf.system_prompt
    assert "must not load" not in conf.system_prompt


def test_session_directory_has_unambiguous_identifier(tmp_path):
    directory = create_session_directory(tmp_path)

    assert re.fullmatch(
        r"\d{8}T\d{4}Z_[ABCDEFGHJKMNPRSTUVWXYZ]{8}_session", directory.name
    )


def test_short_code_finds_one_existing_session(tmp_path):
    first = tmp_path / "20260818T0100Z_ABCDEFGH_session"
    second = tmp_path / "20260818T0200Z_ZYXWVUTS_session"
    first.mkdir()
    second.mkdir()

    assert _find_session_directory(tmp_path, "abc") == first


def test_ambiguous_resume_code_is_rejected(tmp_path):
    (tmp_path / "20260818T0100Z_ABCDEFGH_session").mkdir()
    (tmp_path / "20260818T0200Z_ABCPRSTU_session").mkdir()

    with pytest.raises(ValueError, match="ambiguous"):
        _find_session_directory(tmp_path, "abc")


def test_resume_command_preserves_arguments_and_replaces_old_code():
    arguments = [
        "/opt/clive bin/clive",
        "--config",
        "/home/user/my config.toml",
        "--resume=OLD",
        "--shitbox",
    ]

    assert _resume_command(arguments, "ABCDEFGH") == (
        "'/opt/clive bin/clive' --config '/home/user/my config.toml' "
        "--shitbox -r ABCDEFGH"
    )


def test_new_session_arguments_drop_resume_option():
    arguments = ["clive", "--config", "clive.toml", "-r", "OLD", "-q"]

    assert _without_resume(arguments) == [
        "clive",
        "--config",
        "clive.toml",
        "-q",
    ]


def test_active_session_resume_is_rejected_without_copying(tmp_path):
    source = tmp_path / "20260818T0100Z_ABCDEFGH_session"
    source.mkdir()
    (source / "prefix.log").write_text("<response>history</response>\n")

    with SessionLease.acquire(source):
        with pytest.raises(SessionInUseError, match="already active"):
            _resume_session_lease(source, None)

    assert list(tmp_path.iterdir()) == [source]


def test_inactive_session_resume_locks_original_without_copy(tmp_path):
    source = tmp_path / "20260818T0100Z_ABCDEFGH_session"
    source.mkdir()

    with _resume_session_lease(source, None):
        assert (source / ".session.lock").is_file()


def test_main_uses_configured_session_root_and_tracks_startup(
    tmp_path, monkeypatch, capsys
):
    path = tmp_path / "clive.toml"
    path.write_text('session_root = "sessions"\n')
    monkeypatch.setattr(sys, "argv", ["clive", "--config", str(path)])
    monkeypatch.setattr(sys, "stdin", io.StringIO("/exit\n"))

    main()

    directory = next((tmp_path / "sessions").iterdir())
    assert "Startup files read:" in (directory / "prefix.log").read_text()
    output = capsys.readouterr().out
    assert "CLIVE / 0.1.0" in output
    assert "Startup files read:" not in output
    assert "Tools offered:" not in output


def test_main_quiet_suppresses_startup_output(tmp_path, monkeypatch, capsys):
    path = tmp_path / "clive.toml"
    path.write_text('session_root = "sessions"\n')
    monkeypatch.setattr(sys, "argv", ["clive", "-q", "--config", str(path)])
    monkeypatch.setattr(sys, "stdin", io.StringIO("/exit\n"))

    main()

    assert capsys.readouterr().out == ""


def test_main_creates_ai_registry_and_secondary_conversation(
    tmp_path, monkeypatch
):
    path = tmp_path / "clive.toml"
    path.write_text(
        'session_root = "sessions"\n'
        "[ai]\n"
        "[[ai.secondary]]\n"
        'name = "reviewer"\nprovider = "codex"\n'
        'model = "review-model"\n'
    )
    monkeypatch.setattr(sys, "argv", ["clive", "--config", str(path)])
    monkeypatch.setattr(sys, "stdin", io.StringIO("/exit\n"))

    main()

    directory = next((tmp_path / "sessions").iterdir())
    registry = json.loads((directory / "ais.json").read_text())
    assert [item["name"] for item in registry] == ["primary", "reviewer"]
    assert registry[1]["model"] == "review-model"
    assert (directory / "conversation.reviewer.jsonl").is_file()


def test_main_resumes_existing_session_by_short_code(tmp_path, monkeypatch):
    path = tmp_path / "clive.toml"
    path.write_text('session_root = "sessions"\n')
    monkeypatch.setattr(sys, "argv", ["clive", "--config", str(path)])
    monkeypatch.setattr(sys, "stdin", io.StringIO("/exit\n"))
    main()
    directory = next((tmp_path / "sessions").iterdir())
    code = directory.name.split("_")[1]

    monkeypatch.setattr(
        sys, "argv", ["clive", "--config", str(path), "-r", code[:3]]
    )
    monkeypatch.setattr(sys, "stdin", io.StringIO("/exit\n"))
    main()

    assert list((tmp_path / "sessions").iterdir()) == [directory]


def test_main_rejects_removed_verbose_flag(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["clive", "-v"])

    with pytest.raises(SystemExit) as raised:
        main()

    assert raised.value.code == 2


def test_main_reports_unsupported_provider_tools(tmp_path, monkeypatch, capsys):
    claude = tmp_path / "claude"
    claude.write_text("#!/bin/sh\nprintf '{\"loggedIn\":true}\n'\n")
    claude.chmod(claude.stat().st_mode | stat.S_IXUSR)
    path = tmp_path / "clive.toml"
    path.write_text(
        'session_root = "sessions"\nprovider = "anthropic"\n'
        '[anthropic]\nauthentication = "subscription"\n'
        f'[anthropic.subscription]\nclaude_command = ["{claude}"]\n'
    )
    monkeypatch.setattr(sys, "argv", ["clive", "--config", str(path)])
    monkeypatch.setattr(sys, "stdin", io.StringIO("/exit\n"))

    main()

    assert "tools disabled: the anthropic provider" in capsys.readouterr().out


def test_main_colorizes_terminal_output(tmp_path, monkeypatch):
    path = tmp_path / "clive.toml"
    path.write_text('session_root = "sessions"\n')
    output = TerminalOutput()
    monkeypatch.setattr(sys, "argv", ["clive", "--config", str(path)])
    monkeypatch.setattr(sys, "stdin", io.StringIO("/exit\n"))
    monkeypatch.delenv("NO_COLOR", raising=False)

    with redirect_stdout(output):
        main()

    assert "\x1b[1;38;2;86;182;194mCLIVE\x1b[0m" in output.getvalue()


def test_main_shitbox_uses_urxvt_color_output(tmp_path, monkeypatch):
    path = tmp_path / "clive.toml"
    path.write_text('session_root = "sessions"\n')
    output = TerminalOutput()
    monkeypatch.setattr(
        sys, "argv", ["clive", "--shitbox", "--config", str(path)]
    )
    monkeypatch.setattr(sys, "stdin", io.StringIO("/exit\n"))
    monkeypatch.delenv("NO_COLOR", raising=False)

    with redirect_stdout(output):
        main()

    assert "38;2" not in output.getvalue()
    assert "\x1b[1;38;5;" in output.getvalue()


def test_tail_replays_a_fragment_that_spans_lines_once(
    tmp_path, monkeypatch, capsys
):
    """Splitting a transcript on newlines cuts elements in half."""
    transcript = tmp_path / "prefix.log"
    transcript.write_text("<clive>first\nsecond</clive>\n")

    def stop_tailing(_seconds):
        raise KeyboardInterrupt

    monkeypatch.setattr(rendering.time, "sleep", stop_tailing)
    monkeypatch.setattr(sys, "argv", ["clive", "tail", str(transcript)])

    main()

    output = re.sub(r"\x1b\[[0-9;]*m", "", capsys.readouterr().out)
    assert output.count("second") == 1
    assert "</clive>" not in output


def test_tail_replays_command_output_beside_the_transcript(
    tmp_path, monkeypatch, capsys
):
    transcript = tmp_path / "prefix.log"
    (tmp_path / "AAAAAAAA_output.log").write_text("\x1b[31mred\x1b[0m\n")
    transcript.write_text(
        '<command-output path="AAAAAAAA_output.log" '
        'max-bytes="12" bytes="12"/>\n'
    )

    def stop_tailing(_seconds):
        raise KeyboardInterrupt

    monkeypatch.setattr(rendering.time, "sleep", stop_tailing)
    monkeypatch.setattr(sys, "argv", ["clive", "tail", str(transcript)])

    main()

    assert "\x1b[31mred\x1b[0m\n" in capsys.readouterr().out


def test_tail_uses_explicit_filename(tmp_path, monkeypatch):
    missing = tmp_path / "missing.log"
    monkeypatch.setattr(sys, "argv", ["clive", "tail", str(missing)])

    with pytest.raises(FileNotFoundError):
        main()


def test_user_config_selects_anthropic_provider(tmp_path):
    path = tmp_path / "clive.toml"
    path.write_text(
        'provider = "anthropic"\n'
        '[anthropic]\nmodel = "claude-opus"\nmax_tokens = 32000\n'
    )
    config = load_config(path)
    conf = config_view(config)
    assert conf.provider == "anthropic"
    assert conf.anthropic.model == "claude-opus"
    assert conf.anthropic.max_tokens == 32_000


def test_compaction_target_must_be_positive(tmp_path):
    path = tmp_path / "clive.toml"
    path.write_text("[compaction]\ntarget_tokens = 0\n")

    with pytest.raises(
        ValueError, match=r"compaction\.target_tokens must be positive"
    ):
        load_config(path)


def test_absolute_session_root_remains_absolute(tmp_path):
    session_root = tmp_path / "sessions"
    path = tmp_path / "clive.toml"
    path.write_text(f'session_root = "{session_root}"\n')
    assert config_view(load_config(path)).session_root == session_root


def test_config_reloads_by_swapping_complete_views(tmp_path):
    path = tmp_path / "clive.toml"
    path.write_text("[tools]\nmax_rounds = 10\n")
    config = load_config(path, workspace=tmp_path)

    with config as before:
        assert before.tools.max_rounds == 10
        path.write_text("[tools]\nmax_rounds = 30\n")
        with config as after:
            assert after.tools.max_rounds == 30
        assert before.tools.max_rounds == 10


def test_a_build_with_the_gil_enabled_is_refused(monkeypatch):
    monkeypatch.setattr(sys, "_is_gil_enabled", lambda: True)

    with pytest.raises(SystemExit) as refusal:
        require_free_threading()

    assert "free-threaded" in str(refusal.value)


def test_a_free_threaded_build_starts():
    assert sys._is_gil_enabled() is False
    assert require_free_threading() is None
