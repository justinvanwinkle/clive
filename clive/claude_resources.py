import logging
import re
import shlex
from pathlib import Path
from xml.sax.saxutils import escape
from xml.sax.saxutils import quoteattr

from clive.constants import SKILL_SOURCE_BUILTIN
from clive.constants import SKILL_SOURCE_CLAUDE
from clive.constants import SKILL_SOURCE_PROJECT
from clive.constants import SKILL_SOURCE_USER
from clive.tools.result import ToolResult
from clive.tools.tool import AICallableTool
from clive.tools.tool import ResultPresentation
from clive.yaml import parse_string
from clive.yaml import PoyoException

log = logging.getLogger(__name__)

_FRONTMATTER_BOUNDARY = "---"
_NUMBERED_ARGUMENT = re.compile(r"\$(\d+)")


class PromptCommand:
    def __init__(self, name, description, template, path):
        self.name = name
        self.description = description
        self.template = template
        self.path = path

    def expand(self, arguments):
        try:
            values = shlex.split(arguments)
        except ValueError as error:
            message = f"invalid arguments for %{self.name}: {error}"
            raise ValueError(message) from error
        positions = [
            int(match.group(1))
            for match in _NUMBERED_ARGUMENT.finditer(self.template)
        ]
        last = max(positions, default=0)

        def substitute(match):
            position = int(match.group(1))
            index = position - 1
            if index >= len(values):
                return ""
            if position == last:
                return " ".join(values[index:])
            return values[index]

        expanded = _NUMBERED_ARGUMENT.sub(substitute, self.template)
        uses_arguments = "$ARGUMENTS" in self.template
        expanded = expanded.replace("$ARGUMENTS", arguments)
        if not positions and not uses_arguments and arguments.strip():
            expanded = f"{expanded}\n\n{arguments}"
        return expanded.strip()


class Skill:
    def __init__(self, name, description, content, path, *, source):
        self.name = name
        self.description = description
        self.content = content
        self.path = path
        self.source = source


class ClaudeResources:
    def __init__(self, commands, skills):
        self.commands = dict(commands)
        self.skills = dict(skills)


class SkillTool(AICallableTool):
    def __init__(self, skills, *, skill=None):
        self._skills = dict(skills)
        self._skill = skill
        descriptions = "\n".join(
            f"- {skill.name}: {skill.description or 'No description'}"
            for skill in self._skills.values()
        )
        description = (
            "Load one built-in or configured skill when its description "
            "matches the current task. Available skills:\n"
            f"{descriptions}"
        )
        super().__init__(
            "skill",
            description,
            {
                "type": "object",
                "properties": {
                    "name": {
                        "type": "string",
                        "enum": sorted(self._skills),
                        "description": "Available skill name.",
                    }
                },
                "required": ["name"],
                "additionalProperties": False,
            },
        )

    def from_dict(self, fields, inputs):
        name = fields.get("name")
        skill = self._skills.get(name) if isinstance(name, str) else None
        if skill is None:
            message = "unknown skill"
            raise ValueError(message)
        return SkillTool(self._skills, skill=skill)

    def execute(self, cancel, output_path=None):
        skill = self._skill
        assert skill is not None
        path = skill.path.resolve()
        text = f"Base directory: {path.parent}\n\n{skill.content}"
        return ToolResult(text, details={"skill_path": str(path)})

    def present(self, arguments, output):
        details = output.details
        if output.failed or details is None or "skill_path" not in details:
            return super().present(arguments, output)
        path = details["skill_path"]
        name = arguments["name"]
        return ResultPresentation(
            "xml",
            f"<clive>Loaded skill {escape(name)}: "
            f'<ref type="file" path={quoteattr(path)}>'
            f"{escape(path)}</ref></clive>",
        )


def discover_claude_resources(project_root, home=None):
    home = Path.home() if home is None else Path(home)
    project_root = Path(project_root)
    managed_roots = (
        Path("/etc/claude-code"),
        Path("/Library/Application Support/ClaudeCode"),
    )
    resource_roots = (
        *managed_roots,
        home / ".claude",
        project_root / ".claude",
    )
    commands = {}
    for base in resource_roots:
        root = base / "commands"
        for path in _resource_files(root, "*.md", "command"):
            parsed = _read_markdown(path)
            if parsed is None:
                continue
            metadata, body = parsed
            name = path.relative_to(root).with_suffix("").as_posix()
            commands[name] = PromptCommand(
                name, metadata.get("description", ""), body, path
            )
    skills = {}
    treatise_path = Path(__file__).with_name("programming_treatise.md")
    parsed = _read_markdown(treatise_path)
    if parsed is not None:
        skills["programming-treatise"] = Skill(
            "programming-treatise",
            "Built-in reference for literate programming, object and "
            "protocol design, state ownership, architecture, contracts, "
            "and testing. Use when explicitly requested or when the task "
            "needs general programming design guidance and no configured "
            "programming treatise covers it. Prefer jv-programming when "
            "available for the same decision; do not load both for it.",
            parsed[1],
            treatise_path,
            source=SKILL_SOURCE_BUILTIN,
        )
    timezone_path = Path(__file__).with_name("timezone_skill.md")
    parsed = _read_markdown(timezone_path)
    if parsed is not None:
        skills["timezones"] = Skill(
            "timezones",
            "Use to implement, review, or debug time zone semantics in "
            "Python, pandas, Rust, Go, or PostgreSQL. Trigger on naive and "
            "aware timestamps, UTC and local time conversion, IANA zones, "
            "DST gaps and repeated times, local calendar arithmetic, or "
            "AT TIME ZONE and timestamp versus timestamptz. Not for "
            "formatting a date when timezone semantics do not change.",
            parsed[1],
            timezone_path,
            source=SKILL_SOURCE_BUILTIN,
        )
    skill_roots = (
        *((root, SKILL_SOURCE_CLAUDE) for root in managed_roots),
        (home / ".claude", SKILL_SOURCE_CLAUDE),
        (home / ".agents", SKILL_SOURCE_USER),
        (project_root / ".claude", SKILL_SOURCE_CLAUDE),
        (project_root / ".agents", SKILL_SOURCE_PROJECT),
    )
    for base, source in skill_roots:
        for path in _resource_files(
            base / "skills", "SKILL.md", "skill", follow_symlinks=True
        ):
            parsed = _read_markdown(path)
            if parsed is None:
                continue
            metadata, body = parsed
            name = metadata.get("name")
            if not name:
                log.warning("Skill has no name path=%s", path)
                continue
            skills[name] = Skill(
                name, metadata.get("description", ""), body, path, source=source
            )
    log.info(
        "Claude resources discovered commands=%d skills=%d",
        len(commands),
        len(skills),
    )
    return ClaudeResources(commands, skills)


def _resource_files(root, pattern, kind, *, follow_symlinks=False):
    if not root.is_dir():
        return ()
    try:
        if not follow_symlinks:
            return sorted(
                path for path in root.rglob(pattern) if path.is_file()
            )
        paths = []
        visited = set()
        for directory, subdirectories, filenames in root.walk(
            follow_symlinks=True
        ):
            canonical = directory.resolve()
            if canonical in visited:
                subdirectories.clear()
                continue
            visited.add(canonical)
            subdirectories.sort()
            for name in filenames:
                if not Path(name).match(pattern):
                    continue
                candidate = directory / name
                if candidate.is_file():
                    paths.append(candidate)
        return sorted(paths)
    except OSError as error:
        log.warning("Claude %s discovery failed root=%s: %s", kind, root, error)
        return ()


def _read_markdown(path):
    try:
        text = path.read_text(encoding="utf-8").replace("\r\n", "\n")
    except (OSError, UnicodeError) as error:
        log.warning(
            "Claude resource could not be read path=%s: %s", path, error
        )
        return None
    if not text.startswith(f"{_FRONTMATTER_BOUNDARY}\n"):
        return {}, text.strip()
    boundary = text.find(f"\n{_FRONTMATTER_BOUNDARY}\n", 4)
    if boundary < 0:
        log.warning("Claude markdown has unclosed frontmatter path=%s", path)
        return {}, text.strip()
    try:
        metadata = parse_string(text[4:boundary] + "\n")
    except PoyoException:
        log.warning("Claude markdown has invalid frontmatter path=%s", path)
        return None
    for field in ("name", "description"):
        if field in metadata and not isinstance(metadata[field], str):
            log.warning(
                "Claude frontmatter %s must be a string path=%s", field, path
            )
            return None
    return metadata, text[boundary + 5 :].strip()
