import hashlib
import json
from difflib import unified_diff
from pathlib import Path
from xml.sax.saxutils import escape

from clive.constants import INSTRUCTION_STATE_FILENAME
from clive.constants import UNIFIED_DIFF_NULL_PATH
from clive.ids import random_id
from clive.session.history import message_item
from clive.session.journal import new_row_id
from clive.session.rendering import startup_files_message
from clive.tools.result import ToolResult


class InstructionContext:
    """Instruction snapshots owned by one AI's sequential turn loop."""

    def __init__(
        self,
        resolver,
        directory,
        *,
        explicit_paths=(),
        snapshot_directory=None,
        history=None,
    ):
        self.resolver = resolver
        self._directory = Path(directory).resolve()
        self._process_directory = Path.cwd()
        self._directories = {self._directory}
        self._delivered: tuple[dict, ...] | None = None
        self._report = None
        self._logged_report = None
        self._history = history
        self._baseline = None
        self._rebase = False
        self._restored = False
        self._saved_directories = frozenset()
        self._reported_directory = self._directory
        if snapshot_directory is None:
            self._snapshot_directory = None
        else:
            self._snapshot_directory = Path(snapshot_directory)
        self._explicit_paths = tuple(
            dict.fromkeys(
                str(Path(path).expanduser().absolute())
                for path in explicit_paths
            )
        )

    def change_directory(self, directory):
        directory = Path(directory).resolve()
        if directory != self._directory:
            self._directory = directory
            self._directories = {directory}

    def _check_directory(self):
        current = Path.cwd()
        if current != self._process_directory:
            self.change_directory(current)
            self._process_directory = current

    def message(self):
        """The prefix is immutable until a successful compaction rebases it."""
        if not self._restored:
            self._restore()
            self._restored = True
        if self._report is not None and not self._rebase:
            return self._report
        self._check_directory()
        entries = self._discover()
        baseline = random_id()
        report = startup_files_message(
            entries, None, str(self._directory), "", ""
        )
        guidance = (
            f"Instruction baseline {baseline}. This snapshot replaces earlier "
            "instruction snapshots, including inherited snapshots. Only "
            f"instruction updates tagged baseline {baseline} amend it; updates "
            "for other baselines are historical, even in retained conversation "
            "or summaries. Apply updates in conversation order. "
            "Each directory scope applies only to that subtree. More-specific "
            "rules override conflicting broader rules, not unrelated rules. "
            "Direct user instructions take precedence. Explicitly configured "
            "instruction files remain additional guidance. Before editing "
            "through shell or external tools, read the concrete target files "
            "with fs so their instruction scopes can be discovered; Clive "
            "cannot infer filesystem targets inside arbitrary commands."
        )
        # Keep shared instruction bytes before the unique baseline so caches
        # can reuse them across sessions without reusing update identities.
        report = f"{report or ''}\n<clive>{escape(guidance)}</clive>"
        self._save(entries, report, baseline)
        self._delivered = entries
        self._reported_directory = self._directory
        self._baseline = baseline
        self._report = report
        self._rebase = False
        return self._report

    def record_prefix(self, deliver):
        report = self.message()
        if report != self._logged_report:
            deliver(report)
            self._logged_report = report
        return report

    def update_message(self, deliver=None):
        """Append a delta before accepting it as the delivered snapshot."""
        self.message()
        self._check_directory()
        entries = self._discover()
        if (
            entries == self._delivered
            and self._directory == self._reported_directory
        ):
            if self._directories != self._saved_directories:
                self._save(entries, self._report, self._baseline)
            return None
        previous = {item["path"]: item for item in self._delivered or ()}
        current = {item["path"]: item for item in entries}
        update_id = new_row_id()
        changes = [
            f"Instruction update for baseline {self._baseline}.",
            f"Update: {update_id}",
            f"Working directory: {self._directory}",
            (
                "Apply these changes to the preceding instruction snapshot. "
                "Removed sources no longer apply. Unlisted sources unchanged."
            ),
        ]
        for path in dict.fromkeys((*previous, *current)):
            before = previous.get(path)
            after = current.get(path)
            if before == after:
                continue
            changes.append(f"Source: {path}")
            for label, entry in (("Before", before), ("After", after)):
                if entry is None:
                    changes.append(f"{label}: absent")
                    continue
                if entry.get("explicit"):
                    scopes = "explicit configuration, whole session"
                else:
                    scopes = ", ".join(entry["scopes"])
                changes.append(
                    f"{label}: {entry['digest']}; applies to: {scopes}"
                )
            old = "" if before is None else before["model_report_instructions"]
            new = "" if after is None else after["model_report_instructions"]
            for line in unified_diff(
                old.splitlines(keepends=True),
                new.splitlines(keepends=True),
                fromfile=path if before is not None else UNIFIED_DIFF_NULL_PATH,
                tofile=path if after is not None else UNIFIED_DIFF_NULL_PATH,
            ):
                changes.append(line.rstrip("\n"))
                if not line.endswith("\n"):
                    changes.append("\\ No newline at end of file")
        text = "\n".join(changes)
        report = f'<clive display="false">{escape(text)}</clive>'
        # Stage the entry identity before delivery so recovery can determine
        # whether the append succeeded even if the snapshot update failed.
        if deliver is not None:
            self._save(
                self._delivered or (),
                self._report,
                self._baseline,
                pending={
                    "entries": entries,
                    "update_id": update_id,
                    "directory": str(self._directory),
                },
            )
            deliver(report, update_id)
            self._delivered = entries
            self._reported_directory = self._directory
        self._save(entries, self._report, self._baseline)
        self._delivered = entries
        self._reported_directory = self._directory
        return report

    def rebase(self):
        self._rebase = True
        if self._delivered is not None:
            self._save(
                self._delivered, self._report, self._baseline, rebase=True
            )

    def _save(self, entries, report, baseline, *, rebase=False, pending=None):
        directory = self._snapshot_directory
        if directory is None:
            self._saved_directories = frozenset(self._directories)
            return
        directory.mkdir(parents=True, exist_ok=True)
        copied = (*entries, *(() if pending is None else pending["entries"]))
        for entry in copied:
            content = entry["source_content"].encode("utf-8")
            digest = hashlib.sha256(content).hexdigest()
            path = directory / f"{digest}.md"
            if not path.exists():
                temporary = path.with_suffix(".tmp")
                temporary.write_bytes(content)
                temporary.replace(path)
        active_directory = self._directory
        if pending is not None:
            active_directory = self._reported_directory
        state = {
            "report": report,
            "baseline": baseline,
            "rebase": rebase,
            "pending": pending,
            "compaction": self._compaction_generation(),
            "entries": entries,
            "directory": str(active_directory),
            "directories": sorted(str(path) for path in self._directories),
        }
        path = directory / INSTRUCTION_STATE_FILENAME
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps(state), encoding="utf-8")
        temporary.replace(path)
        self._saved_directories = frozenset(self._directories)

    def _compaction_generation(self):
        if self._history is None:
            return []
        return self._history.compaction_generation()

    def _restore(self):
        if self._snapshot_directory is None:
            return
        path = self._snapshot_directory / INSTRUCTION_STATE_FILENAME
        try:
            state = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        self._report = state["report"]
        self._baseline = state["baseline"]
        self._rebase = (
            self._rebase
            or state["rebase"]
            or state["compaction"] != self._compaction_generation()
        )
        pending = state["pending"]
        if pending is not None and self._pending_was_delivered(pending):
            state["entries"] = pending["entries"]
            state["directory"] = pending["directory"]
        self._delivered = tuple(
            {**entry, "scopes": tuple(entry["scopes"])}
            for entry in state["entries"]
        )
        self._reported_directory = Path(state["directory"])
        if self._directory == self._reported_directory:
            self._directories.update(
                Path(path) for path in state["directories"]
            )
        self._saved_directories = frozenset(self._directories)

    def _pending_was_delivered(self, pending):
        history = self._history
        if history is None:
            message = "Pending instruction update requires its history"
            raise RuntimeError(message)
        if "update_id" in pending:
            return pending["update_id"] in history.row_ids()
        # Older staged snapshots kept only the exact item text.
        return message_item("developer", pending["update"]) in (history.items())

    @property
    def delivered_report(self):
        return self._report

    def guard(self):
        return InstructionGuard(
            self.resolver, self._delivered or (), self._explicit_paths
        )

    def prepare(self, directories):
        self._directories.update(Path(path).resolve() for path in directories)
        return self._discover() != self._delivered

    def before_tool(self, cwd, tool):
        try:
            directories = tool.instruction_directories()
            scopes = () if directories is None else (cwd, *directories)
            if not self.prepare(scopes):
                return None
        except (OSError, ValueError, RuntimeError) as error:
            return ToolResult.from_details(
                {
                    "status": "error",
                    "error": f"Instruction discovery failed: {error}",
                    "message": (
                        "Tool not executed. Correct the instruction file."
                    ),
                },
                failed=True,
            )
        return ToolResult.from_details({
            "status": "instructions_changed",
            "message": (
                "Tool not executed: applicable instructions are new or "
                "changed. Read the next runtime instruction report, then "
                "reconsider and retry this operation. No operation keys "
                "were consumed."
            ),
        })

    def _discover(self):
        entries = [
            self.resolver.read_explicit(path) for path in self._explicit_paths
        ]
        seen: dict[str, dict] = {}
        for source in entries:
            seen.setdefault(source["path"], source)
        entries = list(seen.values())
        for directory in sorted(
            self._directories, key=lambda path: (len(path.parts), str(path))
        ):
            for source in self.resolver.discover(directory):
                identity = source["path"]
                if identity in seen:
                    previous = seen[identity]
                    if previous.get("explicit"):
                        continue
                    previous["scopes"] = tuple(
                        dict.fromkeys((*previous["scopes"], *source["scopes"]))
                    )
                    continue
                seen[identity] = source
                entries.append(source)
        return tuple(entries)


class InstructionGuard:
    """Immutable delivered snapshot, safe to pass to background tool jobs."""

    def __init__(self, resolver, entries, explicit_paths):
        self._resolver = resolver
        discovered = []
        explicit = []
        for entry in entries:
            if entry.get("explicit"):
                explicit.append(entry)
            else:
                discovered.append(entry)
        self._expected = _source_signatures(discovered, ())
        self._explicit_expected = _source_signatures(explicit, ())
        self._explicit_paths = frozenset(explicit_paths)

    def check(self, directories):
        try:
            explicit = tuple(
                self._resolver.read_explicit(path)
                for path in sorted(self._explicit_paths)
            )
            if _source_signatures(explicit, ()) != self._explicit_expected:
                return "Tool not executed: explicit instructions changed."
            excluded = frozenset(entry["path"] for entry in explicit)
            for directory in directories:
                scopes = {"global"}
                scopes.update(
                    str(path) for path in self._resolver.scopes(directory)
                )
                expected = frozenset(
                    item for item in self._expected if item[0] in scopes
                )
                current = _source_signatures(
                    self._resolver.discover(directory), excluded
                )
                if current != expected:
                    return (
                        "Tool not executed: applicable instructions changed. "
                        "Read the refreshed instruction report and retry."
                    )
        except (OSError, UnicodeError, RuntimeError) as error:
            return f"Instruction discovery failed; tool not executed: {error}"
        return None


def _source_signatures(entries, excluded):
    signatures = set()
    for source in entries:
        if source["path"] in excluded:
            continue
        for scope in source["scopes"]:
            signatures.add((
                scope,
                source["path"],
                source["digest"],
                source["compatibility"],
            ))
    return frozenset(signatures)
