import re
import stat
import threading
from pathlib import Path

from clive.constants import AGENT_INSTRUCTION_FILENAMES
from clive.constants import AGENT_RULE_TRIGGERS
from clive.constants import AGENT_RULES_DIRECTORY
from clive.constants import CLAUDE_INSTRUCTIONS_PATH
from clive.constants import COMPATIBILITY_INSTRUCTION_CAVEAT
from clive.constants import OPENCODE_INSTRUCTIONS_PATH
from clive.constants import PROJECT_ROOT_MARKER
from clive.digests import content_digest
from clive.startup_files import startup_file_paths
from clive.tokens import estimate_text_tokens
from clive.yaml import parse_string
from clive.yaml import PoyoException

_RULE_FRONTMATTER = re.compile(
    r"\A---\r?\n(.*?)\r?\n---(?:\r?\n|\Z)(?:\r?\n)?", re.DOTALL
)


class InstructionResolver:
    def __init__(self, fallback_filenames, *, home, config_home, codex_home):
        names = tuple(fallback_filenames)
        for name in names:
            if (
                not isinstance(name, str)
                or not name
                or name in (".", "..")
                or "/" in name
                or "\\" in name
                or "\0" in name
                or any(character in name for character in "*?[]")
            ):
                message = "instruction fallback must be a filename"
                raise ValueError(message)
        self._names = tuple(
            dict.fromkeys((*AGENT_INSTRUCTION_FILENAMES, *names))
        )
        home = Path(home).expanduser().absolute()
        config_home = Path(config_home).expanduser().absolute()
        codex_home = Path(codex_home).expanduser().absolute()
        self._home = home
        global_candidates = []
        for root, compatibility in (
            (home, False),
            (config_home / "clive", False),
            (codex_home, True),
        ):
            for name in AGENT_INSTRUCTION_FILENAMES:
                global_candidates.append((root / name, compatibility))
        global_candidates.extend((
            (config_home / OPENCODE_INSTRUCTIONS_PATH, True),
            (home / CLAUDE_INSTRUCTIONS_PATH, True),
        ))
        self._global_candidates = tuple(global_candidates)
        self._cache = {}
        self._cache_lock = threading.Lock()

    def discover(self, directory):
        """Return fresh global and root-to-directory instruction sources."""
        directory = Path(directory).expanduser().resolve()
        unique = {}
        if not self._discover_rules(self._home, "global", unique):
            for path, compatibility in self._global_candidates:
                if _is_file(path):
                    self._select(
                        path, "global", unique, compatibility=compatibility
                    )
                    break
        for scope in self.scopes(directory):
            if self._discover_rules(scope, str(scope), unique):
                continue
            for name in self._names:
                path = scope / name
                if _is_file(path):
                    compatibility = name not in AGENT_INSTRUCTION_FILENAMES
                    self._select(
                        path, str(scope), unique, compatibility=compatibility
                    )
                    break
        return tuple(unique.values())

    def _discover_rules(self, base, scope, unique):
        current = base
        for part in Path(AGENT_RULES_DIRECTORY).parts:
            current = current / part
            if not _is_directory(current):
                return False
        try:
            children = sorted(current.iterdir(), key=lambda item: item.name)
        except OSError as error:
            message = f"Cannot inspect instruction directory {current}"
            raise OSError(message) from error
        matched = False
        for path in children:
            if path.name.startswith(".") or not path.name.endswith(".md"):
                continue
            if not _is_file(path):
                continue
            if self._select(
                path, scope, unique, compatibility=False, rule=True
            ):
                matched = True
        return matched

    def _select(self, path, scope, unique, *, compatibility=False, rule=False):
        canonical = str(path.resolve())
        previous = unique.get(canonical)
        if previous is not None:
            previous["scopes"] = tuple(
                dict.fromkeys((*previous["scopes"], scope))
            )
            return True
        entry = self._read(path, scope, compatibility=compatibility, rule=rule)
        if entry is None:
            return False
        unique[canonical] = entry
        return True

    def scopes(self, directory):
        return _project_scopes(Path(directory).expanduser().resolve())

    def read_explicit(self, path):
        """Read required whole-session guidance without wrapping."""
        path = Path(path).expanduser().absolute()
        if not _is_file(path):
            message = f"Instruction file is missing or not a file: {path}"
            raise OSError(message)
        entry = self._read(path, "global", compatibility=False)
        assert entry is not None
        return {**entry, "explicit": True}

    def _read(self, path, scope, *, compatibility=False, rule=False):
        # The resolver is shared by independently running AI contexts. Return
        # fresh metadata dictionaries so scope merging cannot mutate the cache.
        key = (path, compatibility, rule)
        with self._cache_lock:
            signature = _file_signature(path)
            cached = self._cache.get(key)
            if cached is not None and cached[0] == signature:
                entry = cached[1]
            else:
                entry = _read(
                    path, scope, compatibility=compatibility, rule=rule
                )
                if _file_signature(path) != signature:
                    message = f"Instruction file changed while reading: {path}"
                    raise OSError(message)
                self._cache[key] = (signature, entry)
            if entry is None:
                return None
            return {**entry, "scope": scope, "scopes": (scope,)}


def _file_signature(path):
    canonical = path.resolve()
    details = path.stat()
    return (
        canonical,
        details.st_dev,
        details.st_ino,
        details.st_size,
        details.st_mtime_ns,
        details.st_ctime_ns,
    )


def _project_scopes(directory):
    scopes = []
    for current in (directory, *directory.parents):
        scopes.append(current)
        marker = current / PROJECT_ROOT_MARKER
        try:
            mode = marker.stat().st_mode
        except FileNotFoundError:
            continue
        except OSError as error:
            message = f"Cannot inspect project boundary {marker}"
            raise OSError(message) from error
        if stat.S_ISREG(mode) or stat.S_ISDIR(mode):
            return tuple(reversed(scopes))
    return (directory,)


def _is_directory(path):
    try:
        return stat.S_ISDIR(path.stat().st_mode)
    except FileNotFoundError as error:
        if path.is_symlink():
            message = f"Broken instruction symlink: {path}"
            raise OSError(message) from error
        return False
    except OSError as error:
        message = f"Cannot inspect instruction directory {path}"
        raise OSError(message) from error


def _is_file(path):
    try:
        return stat.S_ISREG(path.stat().st_mode)
    except FileNotFoundError as error:
        if path.is_symlink():
            message = f"Broken instruction symlink: {path}"
            raise OSError(message) from error
        return False
    except OSError as error:
        message = f"Cannot inspect instruction file {path}"
        raise OSError(message) from error


def _parse_rule(path, content):
    if not content.startswith(("---\n", "---\r\n")):
        return content
    match = _RULE_FRONTMATTER.match(content)
    if match is None:
        message = f"Unclosed instruction frontmatter in {path}"
        raise OSError(message)
    frontmatter = match.group(1).replace("\r\n", "\n") + "\n"
    try:
        metadata = parse_string(frontmatter)
    except (PoyoException, ValueError) as error:
        message = f"Invalid instruction frontmatter in {path}"
        raise OSError(message) from error
    trigger = metadata.get("trigger")
    if trigger is not None and trigger not in AGENT_RULE_TRIGGERS:
        message = f"Invalid instruction trigger in {path}: {trigger!r}"
        raise OSError(message)
    if trigger is not None and trigger != "always_on":
        return None
    return content[match.end() :]


def _read(path, scope, *, compatibility=False, rule=False):
    try:
        data = path.read_bytes()
        content = data.decode("utf-8")
    except UnicodeError as error:
        message = f"Instruction file is not UTF-8: {path}"
        raise UnicodeError(message) from error
    except OSError as error:
        message = f"Cannot read instruction file {path}"
        raise OSError(message) from error
    source_content = content
    if rule:
        parsed = _parse_rule(path, content)
        if parsed is None:
            return None
        content = parsed
    token_count = estimate_text_tokens(content)
    if compatibility:
        content = (
            f"Compatibility instructions from {path}.\n"
            f"{COMPATIBILITY_INSTRUCTION_CAVEAT}\n\n"
            f"{content}"
        )
    return {
        **startup_file_paths(path),
        "instructions": False,
        "digest": content_digest(content.encode()),
        "source_digest": content_digest(data),
        "source_content": source_content,
        "token_count": token_count,
        "model_report_instructions": content,
        "scope": scope,
        "scopes": (scope,),
        "compatibility": compatibility,
    }
