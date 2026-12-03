import logging
import math
import os
import subprocess
import threading
from collections import deque
from functools import partial
from pathlib import Path

from clive.constants import COMMAND_HELP
from clive.constants import COMPLETION_DETAIL_STYLE
from clive.constants import COMPLETION_LABEL_GAP
from clive.constants import COMPLETION_LIMIT
from clive.constants import COMPLETION_MORE_ROW
from clive.constants import COMPLETION_ROW_MARKER
from clive.constants import COMPLETION_ROW_STYLE
from clive.constants import COMPLETION_SELECTED_MARKER
from clive.constants import COMPLETION_SELECTED_STYLE
from clive.constants import EMOJI_MARKER
from clive.emoji import EMOJI_NAMES
from clive.emoji import matching_names
from clive.emoji import pending_name
from clive.models import is_suppressed
from clive.worker_thread import WorkerThread

log = logging.getLogger(__name__)


def _shared_prefix(values):
    # Every value between these two shares their common prefix.
    first = min(values, default="")
    last = max(values, default="")
    for index, (left, right) in enumerate(zip(first, last, strict=False)):
        if left != right:
            return first[:index]
    return first


class Completion:
    def __init__(self, label, value, partial, detail=""):
        self.label = label
        self.value = value
        # What typing more of the name would produce. Completing to it
        # narrows the candidates without committing to one of them,
        # which is what a shared prefix and an exact name are compared
        # against.
        self.partial = partial
        self.detail = detail


class Proposal:
    """What the characters between start and end could become."""

    def __init__(self, start, end, matches, limit):
        self.start = start
        self.end = end
        self.matches = tuple(matches)
        self.limit = limit
        self.entries = self.matches[:limit]
        self.total = len(self.matches)
        self.partial = _shared_prefix([match.partial for match in self.matches])

    def token(self, characters):
        return "".join(characters[self.start : self.end])

    def exact(self, token):
        """The candidate the token already names, if it names one.

        A complete name wins over the longer names it prefixes, so
        `:rock` completes to the rock rather than stalling because
        `rocket` also matches it.
        """
        for match in self.matches:
            if match.partial == token:
                return match
        return None


class Completer:
    def matches(self, characters, cursor):
        """The span this source completes and its candidates."""
        del characters, cursor
        raise NotImplementedError

    def commit(self, characters, cursor, key):
        """The replacement this key completes, when it completes one."""
        del characters, cursor, key


class CommandCompleter(Completer):
    """Complete a whole line that names one command after a marker."""

    def __init__(self, command_help, marker="/"):
        self._command_help = command_help
        self._marker = marker

    def matches(self, characters, cursor):
        # A command is the whole line, so where the cursor sits inside
        # it does not change what it can become.
        del cursor
        text = "".join(characters)
        # A second slash marks a path such as /tmp, not a slash command.
        if (
            not text.startswith(self._marker)
            or " " in text
            or (self._marker == "/" and "/" in text[1:])
        ):
            return None
        found = [
            Completion(name, name, name, description)
            for name, description in self._command_help
            if name.startswith(text)
        ]
        if not found:
            return None
        return 0, len(characters), found


class CustomCommandCompleter(CommandCompleter):
    def __init__(self, command_help):
        super().__init__(command_help, "%")


class CommandArgumentCompleter(Completer):
    """Complete one whitespace-free argument to one slash command."""

    def __init__(self, command, values, detail):
        self._prefix = f"{command} "
        self._values = values
        self._detail = detail

    def matches(self, characters, cursor):
        del cursor
        text = "".join(characters)
        if not text.startswith(self._prefix):
            return None
        token = text[len(self._prefix) :]
        if " " in token:
            return None
        found = [
            Completion(value, value, value, self._detail)
            for value in self._values()
            if value.startswith(token)
        ]
        if not found:
            return None
        return len(self._prefix), len(characters), found


class CompletionMetadata(WorkerThread):
    """Publish local model and effort candidates for the session's selection."""

    def __init__(self, shutdown, *, shutdown_timeout_seconds, retry_seconds):
        if not math.isfinite(retry_seconds) or retry_seconds <= 0:
            message = (
                "completion.metadata_retry_seconds must be positive and finite"
            )
            raise ValueError(message)
        super().__init__(
            "completion metadata",
            shutdown,
            shutdown_timeout_seconds=shutdown_timeout_seconds,
        )
        self._retry_seconds = retry_seconds
        self._changed = threading.Condition()
        self._client = None
        self._selection = 0
        self._revision = 0
        self._models = None
        self._efforts = None
        self._models_requested = False
        self._efforts_requested = False

    def select(self, client):
        with self._changed:
            if self.is_stopping():
                return
            if client is not self._client:
                self._models = None
            self._client = client
            self._selection += 1
            self._efforts = None
            self._publish()

    def models(self):
        with self._changed:
            if not self._models_requested:
                self._models_requested = True
                self._changed.notify_all()
            return () if self._models is None else self._models

    def efforts(self):
        with self._changed:
            if not self._efforts_requested:
                self._efforts_requested = True
                self._changed.notify_all()
            return () if self._efforts is None else self._efforts

    def revision(self):
        with self._changed:
            return self._revision

    def wake_waiters(self):
        with self._changed:
            self._changed.notify_all()

    def _publish(self):
        self._revision += 1
        self._changed.notify_all()

    def work(self):
        while True:
            with self._changed:
                if self.is_stopping():
                    return
                client = self._client
                selection = self._selection
                models = self._models
                efforts = self._efforts
                load_models = models is None and self._models_requested
                load_efforts = efforts is None and self._efforts_requested
                if client is None or not (load_models or load_efforts):
                    self._changed.wait(self._retry_seconds)
                    continue

            if load_models:
                models = self._load_models(client)
            if load_efforts and not self.is_stopping():
                efforts = self._load_efforts(client)

            with self._changed:
                if self.is_stopping() or selection != self._selection:
                    continue
                if self._models != models or self._efforts != efforts:
                    self._models = models
                    self._efforts = efforts
                    self._publish()
                retry_models = load_models and models is None
                retry_efforts = load_efforts and efforts is None
                if retry_models or retry_efforts:
                    self._changed.wait_for(
                        partial(
                            self._lookup_changed,
                            selection,
                            load_models,
                            load_efforts,
                        ),
                        self._retry_seconds,
                    )

    def _lookup_changed(self, selection, loaded_models, loaded_efforts):
        return (
            self.is_stopping()
            or selection != self._selection
            or (
                not loaded_models
                and self._models_requested
                and self._models is None
            )
            or (
                not loaded_efforts
                and self._efforts_requested
                and self._efforts is None
            )
        )

    def _load_models(self, client):
        provider = client.provider
        try:
            values = set()
            for model in client.model_names():
                if not is_suppressed(provider, model):
                    values.add(f"{provider}/{model}")
            return tuple(sorted(values))
        except OSError, ValueError:
            log.debug(
                "completion catalog unavailable provider=%s",
                provider,
                exc_info=True,
            )
            return None

    def _load_efforts(self, client):
        try:
            return tuple(client.supported_efforts())
        except ValueError:
            return ()
        except OSError:
            log.debug("completion effort lookup failed", exc_info=True)
            return None


class EmojiCompleter(Completer):
    def __init__(self, names):
        self._names = names

    def matches(self, characters, cursor):
        pending = pending_name(characters, cursor)
        if pending is None:
            return None
        marker, name = pending
        found = [
            Completion(
                f"{EMOJI_MARKER}{key}{EMOJI_MARKER}",
                character,
                f"{EMOJI_MARKER}{key}",
                character,
            )
            for key, character in matching_names(name, self._names)
        ]
        if not found:
            return None
        return marker, cursor, found

    def commit(self, characters, cursor, key):
        if key != EMOJI_MARKER:
            return None
        pending = pending_name(characters, cursor)
        if pending is None:
            return None
        marker, name = pending
        character = self._names.get(name)
        if character is None:
            return None
        return marker, cursor, character


class ProjectFiles(WorkerThread):
    """Build one bounded project-file snapshot outside the editor thread."""

    def __init__(
        self,
        root,
        *,
        max_files,
        timeout_seconds,
        shutdown,
        shutdown_timeout_seconds,
    ):
        super().__init__(
            "completion files",
            shutdown,
            shutdown_timeout_seconds=shutdown_timeout_seconds,
        )
        self._root = Path(root)
        self._max_files = max_files
        self._timeout_seconds = timeout_seconds
        self._paths = ()
        self._ready = threading.Event()

    def wait_ready(self, timeout_seconds):
        return self._ready.wait(timeout_seconds)

    def paths(self):
        return self._paths if self._ready.is_set() else ()

    def revision(self):
        return self._ready.is_set()

    def work(self):
        try:
            paths = self._git_paths()
            if paths is None:
                paths = self._walk_paths()
            if not self.is_stopping():
                self._paths = tuple(sorted(paths))
        except Exception:
            log.exception("project file completion scan failed")
        finally:
            if not self.is_stopping():
                self._ready.set()

    def _git_paths(self):
        try:
            result = subprocess.run(
                [
                    "git",
                    "ls-files",
                    "--cached",
                    "--others",
                    "--exclude-standard",
                    "-z",
                ],
                cwd=self._root,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=self._timeout_seconds,
                check=False,
            )
        except OSError, subprocess.TimeoutExpired:
            return None
        if result.returncode != 0:
            return None
        paths = set()
        for raw in result.stdout.split(b"\0")[: self._max_files]:
            if self.is_stopping():
                break
            if not raw:
                continue
            name = os.fsdecode(raw)
            if name and (self._root / name).is_file():
                paths.add(name)
        return paths

    def _walk_paths(self):
        paths = set()
        pending = deque([(self._root, "")])
        scanned = 0
        while pending and scanned < self._max_files and not self.is_stopping():
            directory, prefix = pending.popleft()
            try:
                with os.scandir(directory) as entries:
                    for entry in entries:
                        scanned += 1
                        if scanned > self._max_files or self.is_stopping():
                            break
                        if entry.name == ".git":
                            continue
                        name = f"{prefix}{entry.name}"
                        if entry.is_dir(follow_symlinks=False):
                            pending.append((Path(entry.path), f"{name}/"))
                        elif entry.is_file():
                            paths.add(name)
            except OSError:
                log.debug("file completion cannot scan %s", directory)
        return paths


class FileCompleter(Completer):
    def __init__(self, files):
        self._files = files

    def matches(self, characters, cursor):
        text = "".join(characters)
        if text.lstrip().startswith(("/", "%", "!")):
            return None
        start = cursor
        while start and not characters[start - 1].isspace():
            start -= 1
        if start == cursor or characters[start] != "@":
            return None
        end = cursor
        while end < len(characters) and not characters[end].isspace():
            end += 1
        query = text[start + 1 : cursor].casefold()
        ranked = []
        for path in self._files.paths():
            if not path.isprintable():
                continue
            folded = path.casefold()
            position = 0
            for character in query:
                position = folded.find(character, position)
                if position < 0:
                    break
                position += 1
            else:
                filename = path.rsplit("/", 1)[-1].casefold()
                if query and (
                    filename == query or filename.startswith(f"{query}.")
                ):
                    rank = -1
                elif filename.startswith(query):
                    rank = 0
                elif query in filename:
                    rank = 1
                elif query in folded:
                    rank = 2
                else:
                    rank = 3
                ranked.append((rank, len(path), path))
        ranked.sort()
        if ranked and ranked[0][0] == -1:
            ranked = [match for match in ranked if match[0] == -1]
        found = [
            Completion(f"@{path}", f"@{path}", f"@{path}", "file")
            for _, _, path in ranked
        ]
        if not found:
            return None
        return start, end, found


class CompletionEngine:
    """Ask each source, in order, what the cursor could become.

    The first source that offers anything owns the completion, so a
    source added later cannot silently take over text an earlier one
    already claims.
    """

    def __init__(self, completers, limit, *, snapshots=()):
        self._completers = tuple(completers)
        self._limit = limit
        self._snapshots = tuple(snapshots)

    def propose(self, characters, cursor):
        for completer in self._completers:
            found = completer.matches(characters, cursor)
            if found is None:
                continue
            start, end, entries = found
            return Proposal(start, end, entries, self._limit)
        return None

    def commit(self, characters, cursor, key):
        for completer in self._completers:
            replacement = completer.commit(characters, cursor, key)
            if replacement is not None:
                return replacement
        return None

    def revision(self):
        return tuple(source.revision() for source in self._snapshots)


class CompletionMenu:
    """Own what one editor line offers and which row is selected.

    The menu shows itself as soon as a source proposes anything, but a
    selection exists only once the user asks for one. Until then Up,
    Down, Return and Escape keep their ordinary meanings, so a menu that
    appeared unbidden never steals a keystroke.
    """

    def __init__(self, engine):
        self._engine = engine
        self._proposal = None
        self._context = None
        self._selected = None
        self._is_dismissed = False

    @property
    def proposal(self):
        return self._proposal

    @property
    def is_active(self):
        return self._selected is not None

    def refresh(self, characters, cursor):
        selection = self.selection()
        proposal = self._engine.propose(characters, cursor)
        context = None
        if proposal is not None:
            context = (proposal.start, proposal.end, proposal.token(characters))
        # A redraw of the same text keeps the selection; different text
        # is a different question, so it also revives a dismissed menu.
        if context != self._context:
            self._selected = None
            self._is_dismissed = False
        elif selection is not None and proposal is not None:
            self._selected = None
            for index, candidate in enumerate(proposal.matches):
                if candidate.value == selection.value:
                    self._selected = index
                    break
        self._context = context
        self._proposal = proposal

    def commit(self, characters, cursor, key):
        return self._engine.commit(characters, cursor, key)

    def activate(self):
        if self._proposal is None or not self._proposal.matches:
            return False
        self._selected = 0
        self._is_dismissed = False
        return True

    def deactivate(self):
        self._selected = None

    def dismiss(self):
        self._selected = None
        self._is_dismissed = True

    def move(self, step):
        proposal = self._proposal
        if proposal is None or self._selected is None:
            return
        self._selected = (self._selected + step) % len(proposal.matches)

    def selection(self):
        if self._proposal is None or self._selected is None:
            return None
        return self._proposal.matches[self._selected]

    def rows(self):
        proposal = self._proposal
        if proposal is None or self._is_dismissed or not proposal.matches:
            return ()
        window_start = _completion_window_start(proposal, self._selected)
        entries = proposal.matches[window_start : window_start + proposal.limit]
        selected = (
            None if self._selected is None else self._selected - window_start
        )
        width = max(len(entry.label) for entry in entries)
        rows = [
            _row(entry, width, index == selected)
            for index, entry in enumerate(entries)
        ]
        remaining = proposal.total - len(entries)
        if remaining:
            rows.append(
                f"\x1b[{COMPLETION_DETAIL_STYLE}m{COMPLETION_ROW_MARKER}"
                f"{COMPLETION_MORE_ROW.format(count=remaining)}\x1b[0m"
            )
        return tuple(rows)


def _completion_window_start(proposal, selected):
    if selected is None:
        return 0
    return min(
        max(selected - proposal.limit + 1, 0),
        max(proposal.total - proposal.limit, 0),
    )


def default_engine(custom_commands=(), *, project_files=None, metadata=None):
    completers = [CommandCompleter(COMMAND_HELP)]
    snapshots = []
    if custom_commands:
        completers.append(CustomCommandCompleter(custom_commands))
    if metadata is not None:
        completers.extend((
            CommandArgumentCompleter("/model", metadata.models, "model"),
            CommandArgumentCompleter(
                "/effort", metadata.efforts, "reasoning effort"
            ),
        ))
        snapshots.append(metadata)
    completers.append(EmojiCompleter(EMOJI_NAMES))
    if project_files is not None:
        completers.append(FileCompleter(project_files))
        snapshots.append(project_files)
    return CompletionEngine(completers, COMPLETION_LIMIT, snapshots=snapshots)


def _row(entry, width, is_selected):
    marker = (
        COMPLETION_SELECTED_MARKER if is_selected else COMPLETION_ROW_MARKER
    )
    style = COMPLETION_SELECTED_STYLE if is_selected else COMPLETION_ROW_STYLE
    row = f"\x1b[{style}m{marker}{entry.label.ljust(width)}"
    if entry.detail:
        gap = " " * COMPLETION_LABEL_GAP
        row += f"\x1b[{COMPLETION_DETAIL_STYLE}m{gap}{entry.detail}"
    return f"{row}\x1b[0m"
