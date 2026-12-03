import io

import pytest

from clive.claude_resources import discover_claude_resources
from clive.claude_resources import PromptCommand
from clive.claude_resources import SkillTool
from clive.session.rendering import replay_transcript
from clive.session.rendering import tool_call_message
from clive.session.rendering import tool_presentation_journal_message
from clive.session.rendering import XmlTerminalFilter
from tests.tool_server import execute_tool


def test_project_commands_override_user_commands_and_expand_arguments(tmp_path):
    home = tmp_path / "home"
    project = tmp_path / "project"
    user_command = home / ".claude" / "commands" / "review.md"
    project_command = project / ".claude" / "commands" / "review.md"
    nested = project / ".claude" / "commands" / "git" / "fix.md"
    for path, text in (
        (user_command, "user $ARGUMENTS"),
        (project_command, "---\ndescription: Review changes\n---\nproject $1"),
        (nested, "fix this"),
    ):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    resources = discover_claude_resources(project, home)

    assert sorted(resources.commands) == ["git/fix", "review"]
    assert resources.commands["review"].description == "Review changes"
    assert resources.commands["review"].expand("one two") == ("project one two")


def test_command_without_placeholder_appends_arguments():
    command = PromptCommand("review", "", "Review this", None)

    assert command.expand("src/main.py") == "Review this\n\nsrc/main.py"


def test_skills_are_discovered_and_loaded_only_through_skill_tool(tmp_path):
    skill_file = tmp_path / ".claude" / "skills" / "pdf" / "SKILL.md"
    skill_file.parent.mkdir(parents=True)
    skill_file.write_text(
        "---\nname: pdf\ndescription: Work with PDFs\n---\nUse pdftotext.",
        encoding="utf-8",
    )
    resources = discover_claude_resources(tmp_path, tmp_path / "home")
    tool = SkillTool(resources.skills)

    assert tool.input_schema["properties"]["name"]["enum"] == [
        "pdf",
        "programming-treatise",
        "timezones",
    ]
    result = execute_tool(tool, {"name": "pdf"})
    text = result.text
    assert f"Base directory: {skill_file.parent}" in text
    assert "Use pdftotext." in text


@pytest.mark.parametrize("color", [False, True])
def test_skill_pushes_full_instructions_but_displays_only_file_link(
    tmp_path, color
):
    skill_file = tmp_path / ".agents/skills/inspect/SKILL.md"
    skill_file.parent.mkdir(parents=True)
    body = "Follow the inspection procedure.\n" * 300 + "Unique skill guidance."
    skill_file.write_text(f"---\nname: inspect\n---\n{body}")
    resources = discover_claude_resources(tmp_path, tmp_path / "home")
    tool = SkillTool(resources.skills)
    arguments = {"name": "inspect", "key": "load-inspection"}

    result = execute_tool(tool, arguments)
    model_text = result.text
    assert model_text == f"Base directory: {skill_file.parent}\n\n{body}"
    visible = tool.present_compact(arguments, result).render()
    live = io.StringIO()
    with XmlTerminalFilter(
        color=color, pygments_style="one-dark", stream=live
    ) as terminal_filter:
        terminal_filter.feed(visible)
    assert str(skill_file) in live.getvalue()
    assert "Unique skill guidance." not in live.getvalue()
    if color:
        assert f"file://{skill_file}" in live.getvalue()

    transcript = tmp_path / "prefix.log"
    transcript.write_text(
        tool_presentation_journal_message(
            tool_call_message("skill", model_text), visible
        )
    )
    replay = io.StringIO()
    replay_transcript(
        transcript, color=color, pygments_style="one-dark", stream=replay
    )
    assert replay.getvalue() == live.getvalue()


def test_skill_without_name_is_ignored(tmp_path):
    skill_file = tmp_path / ".claude" / "skills" / "bad" / "SKILL.md"
    skill_file.parent.mkdir(parents=True)
    skill_file.write_text("---\ndescription: Missing name\n---\nBody")

    resources = discover_claude_resources(tmp_path, tmp_path / "home")

    assert set(resources.skills) == {"programming-treatise", "timezones"}


@pytest.mark.parametrize("scope", ["user", "project"])
def test_agents_skills_override_claude_by_name_and_keep_fallbacks(
    tmp_path, scope
):
    home = tmp_path / "home"
    project = tmp_path / "project"
    root = home if scope == "user" else project
    for directory, folder, name, body in (
        (".claude", "legacy-audit", "audit", "Legacy audit"),
        (".claude", "pdf", "pdf", "Legacy PDF"),
        (".agents", "standard-audit", "audit", "Standard audit"),
        (".agents", "standard-only", "standard-only", "Standard only"),
    ):
        path = root / directory / "skills" / folder / "SKILL.md"
        path.parent.mkdir(parents=True)
        path.write_text(f"---\nname: {name}\n---\n{body}")

    resources = discover_claude_resources(project, home)
    tool = SkillTool(resources.skills)

    assert execute_tool(tool, {"name": "audit"}).text.endswith("Standard audit")
    assert execute_tool(tool, {"name": "pdf"}).text.endswith("Legacy PDF")
    assert execute_tool(tool, {"name": "standard-only"}).text.endswith(
        "Standard only"
    )
    assert tool.input_schema["properties"]["name"]["enum"].count("audit") == 1
    assert resources.skills["audit"].source == f"{scope}-agents"
    assert resources.skills["pdf"].source == "claude-compat"


@pytest.mark.parametrize("project_directory", [".agents", ".claude"])
def test_project_skills_override_user_agents_skills(
    tmp_path, project_directory
):
    home = tmp_path / "home"
    project = tmp_path / "project"
    for root, directory, body in (
        (home, ".agents", "User guidance"),
        (project, project_directory, "Project guidance"),
    ):
        path = root / directory / "skills" / "audit" / "SKILL.md"
        path.parent.mkdir(parents=True)
        path.write_text(f"---\nname: audit\n---\n{body}")

    resources = discover_claude_resources(project, home)

    assert execute_tool(
        SkillTool(resources.skills), {"name": "audit"}
    ).text.endswith("Project guidance")


@pytest.mark.parametrize(
    ("description", "expected"),
    [
        (
            ">-\n  Inspect a repository\n  for defects.",
            "Inspect a repository for defects.",
        ),
        ("|-\n  first\n  second", "first\nsecond"),
        ('"Keep # text" # comment', "Keep # text"),
    ],
)
def test_frontmatter_description_reaches_skill_and_command(
    tmp_path, description, expected
):
    content = f"---\nname: audit\ndescription: {description}\n---\nBody"
    skill = tmp_path / ".claude/skills/audit/SKILL.md"
    command = tmp_path / ".claude/commands/audit.md"
    for path in (skill, command):
        path.parent.mkdir(parents=True)
        path.write_text(content)

    resources = discover_claude_resources(tmp_path, tmp_path / "home")

    assert resources.skills["audit"].description == expected
    assert resources.commands["audit"].description == expected
    tool = SkillTool(resources.skills)
    assert expected in tool.description
    assert execute_tool(tool, {"name": "audit"}).text.endswith("Body")


@pytest.mark.parametrize(
    "metadata", ["not a mapping", "name: 42", "name: audit\ndescription: true"]
)
def test_invalid_frontmatter_does_not_break_discovery(tmp_path, metadata):
    root = tmp_path / ".claude/skills"
    for name, fields in (("bad", metadata), ("good", "name: good")):
        path = root / name / "SKILL.md"
        path.parent.mkdir(parents=True)
        path.write_text(f"---\n{fields}\n---\nBody")

    resources = discover_claude_resources(tmp_path, tmp_path / "home")

    assert set(resources.skills) == {
        "good",
        "programming-treatise",
        "timezones",
    }


def test_builtin_treatise_is_advertised_but_body_requires_skill_call(tmp_path):
    resources = discover_claude_resources(tmp_path, tmp_path / "home")
    tool = SkillTool(resources.skills)
    signature = "# A Treatise on Literate Object-Oriented Programming"

    assert "programming-treatise" in tool.description
    assert signature not in tool.description
    assert "programming-treatise" not in resources.commands
    assert resources.skills["programming-treatise"].source == "clive-builtin"
    result = execute_tool(tool, {"name": "programming-treatise"})
    assert signature in result.text


def test_builtin_timezones_is_advertised_but_body_requires_skill_call(tmp_path):
    resources = discover_claude_resources(tmp_path, tmp_path / "home")
    tool = SkillTool(resources.skills)

    assert "timezones" in tool.description
    assert "local-mean-time offset" not in tool.description
    assert "timezones" not in resources.commands
    result = execute_tool(tool, {"name": "timezones"})
    assert "local-mean-time offset" in result.text


def test_project_skill_overrides_user_and_builtin_treatise(tmp_path):
    home = tmp_path / "home"
    project = tmp_path / "project"
    for root, body in ((home, "User guidance"), (project, "Project guidance")):
        path = root / ".claude/skills/programming/SKILL.md"
        path.parent.mkdir(parents=True)
        path.write_text(
            "---\nname: programming-treatise\n"
            f"description: Custom programming guidance\n---\n{body}"
        )
        resources = discover_claude_resources(project, home)
        result = execute_tool(
            SkillTool(resources.skills), {"name": "programming-treatise"}
        )
        assert result.text.endswith(body)


def test_symlinked_skill_source_follows_discovery_root(tmp_path):
    home = tmp_path / "home"
    canonical = tmp_path / "canonical/SKILL.md"
    canonical.parent.mkdir()
    canonical.write_text("---\nname: linked\n---\nShared guidance")
    exposed = home / ".agents/skills/linked/SKILL.md"
    exposed.parent.mkdir(parents=True)
    exposed.symlink_to(canonical)

    resources = discover_claude_resources(tmp_path / "project", home)

    assert resources.skills["linked"].source == "user-agents"
    assert resources.skills["linked"].path == exposed

    result = execute_tool(SkillTool(resources.skills), {"name": "linked"})
    assert result.text.startswith(f"Base directory: {canonical.parent}\n")


@pytest.mark.parametrize("scope", ["user", "project"])
def test_linked_skill_directories_prefer_agents_and_load_resources(
    tmp_path, scope
):
    home = tmp_path / "home"
    project = tmp_path / "project"
    canonical = tmp_path / "external/skill/llvm"
    canonical.mkdir(parents=True)
    (canonical / "SKILL.md").write_text(
        "---\nname: llvm\n---\nRead topics/ir.md."
    )
    topic = canonical / "topics/ir.md"
    topic.parent.mkdir()
    topic.write_text("LLVM semantics")
    (canonical / "cycle").symlink_to(canonical, target_is_directory=True)
    root = home if scope == "user" else project
    for directory in (".claude", ".agents"):
        exposed = root / directory / "skills/llvm"
        exposed.parent.mkdir(parents=True)
        exposed.symlink_to(canonical, target_is_directory=True)

    resources = discover_claude_resources(project, home)

    skill = resources.skills["llvm"]
    assert skill.source == f"{scope}-agents"
    assert skill.path == root / ".agents/skills/llvm/SKILL.md"
    tool = SkillTool(resources.skills)
    assert tool.input_schema["properties"]["name"]["enum"].count("llvm") == 1
    result = execute_tool(tool, {"name": "llvm"})
    assert result.text.startswith(f"Base directory: {canonical}\n")
    assert (skill.path.resolve().parent / "topics/ir.md").read_text() == (
        "LLVM semantics"
    )
