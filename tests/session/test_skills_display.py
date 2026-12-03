from pathlib import Path

from clive.claude_resources import Skill
from clive.session.rendering import format_skills


def test_skill_descriptions_wrap_without_merging_entries(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    description = (
        "Inspect shipped applications and trace selected features "
        "while preserving evidence and unresolved questions."
    )
    skills = {
        "zeta": Skill(
            "zeta", "", "", Path("local/SKILL.md"), source="claude-compat"
        ),
        "alpha": Skill(
            "alpha",
            description,
            "",
            tmp_path / ".agents/skills/alpha/SKILL.md",
            source="user-agents",
        ),
    }

    rendered = format_skills(skills, color=False, width=36, verbose=True)
    heading, alpha, zeta = rendered.split("\n\n")
    title, *wrapped, path = alpha.splitlines()

    assert heading == "Skills"
    assert title == "alpha [user-agents]"
    assert " ".join(line.strip() for line in wrapped) == description
    assert all(line.startswith("  ") and len(line) <= 36 for line in wrapped)
    assert path == "  ~/.agents/skills/alpha/SKILL.md"
    assert zeta.splitlines() == [
        "zeta [claude-compat]",
        "  No description",
        "  local/SKILL.md",
    ]


def test_skill_path_outside_home_is_not_abbreviated(monkeypatch, tmp_path):
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    path = tmp_path / "home-other/skills/check/SKILL.md"

    rendered = format_skills(
        {"check": Skill("check", "Inspect", "", path, source="project-agents")},
        color=False,
        width=80,
        verbose=True,
    )

    assert rendered.splitlines()[-1] == f"  {path}"


def test_compact_skills_has_one_bounded_line_per_skill_and_verbose_hint():
    skills = {
        "inspect": Skill(
            "inspect",
            "Inspect shipped applications. Use this for an extensive "
            "investigation of application features and their dependencies.",
            "Private body",
            Path("private/SKILL.md"),
            source="user-agents",
        )
    }

    rendered = format_skills(skills, color=False, width=64)
    heading, entry = [line for line in rendered.splitlines() if line]

    assert "/skills -v" in heading
    assert "inspect" in entry
    assert "user-agents" in entry
    assert "Inspect shipped applications" in entry
    assert len(entry) <= 64
    assert "private/SKILL.md" not in rendered
    assert "extensive" not in rendered


def test_compact_skills_keeps_long_identifiers_and_sources_on_one_line():
    name = "a-very-long-skill-identifier-that-would-otherwise-wrap"
    skill = Skill(
        name,
        "Inspect\nselected artifacts with several kinds of evidence.",
        "",
        Path("hidden/SKILL.md"),
        source="project-agents",
    )

    rendered = format_skills({name: skill}, color=False, width=36)
    _heading, entry = rendered.splitlines()

    assert len(entry) <= 36
    assert "…" in entry
    assert "hidden" not in rendered
