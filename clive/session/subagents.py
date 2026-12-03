import json
import logging
import threading
import time
from contextlib import ExitStack
from copy import deepcopy
from pathlib import Path

from clive.constants import ACK_TOOL_NAME
from clive.constants import BACKGROUND_TOOL_FIELD
from clive.constants import DIRECTORY_STATE_FILENAME
from clive.constants import KILL_TOOL_NAME
from clive.constants import PS_TOOL_NAME
from clive.constants import SUBAGENT_DIRECTORY
from clive.constants import SUBAGENT_READ_TOOLS
from clive.constants import SUBAGENT_STATE_FILENAME
from clive.constants import SUBAGENT_TOOL_NAME
from clive.ids import random_id
from clive.providers.context import portable_context
from clive.providers.http import Cancellation
from clive.providers.http import RequestCancelled
from clive.session.history import message_item
from clive.session.ownership import ResourceOwner
from clive.tools.catalog import StaticToolClient
from clive.tools.catalog import ToolEntry
from clive.tools.result import ToolResult
from clive.tools.tool import ResultPresentation
from clive.tools.tool import SessionControlTool
from clive.tools.tool import tool_failure_summary
from clive.worker_thread import WorkScope

log = logging.getLogger(__name__)


class ForkRequest:
    """A detached request prefix and per-target first-request coordination."""

    def __init__(self, client, items, *, seed_poll_seconds):
        self.model = client.model
        self.provider = client.provider
        self._effort = client.reasoning_effort
        self._fork = client.fork
        self._items = deepcopy(items)
        self._seeds = {}
        self._lock = threading.Lock()
        self._seed_poll_seconds = seed_poll_seconds

    def items(self, provider=None):
        if provider is not None and provider != self.provider:
            return portable_context(self._items)
        return deepcopy(self._items)

    def client(self, model, *, prompt_cache_key=None, owner=None):
        client = self._fork(
            model=model,
            reasoning_effort=self._effort,
            prompt_cache_key=prompt_cache_key,
        )
        if owner is not None:
            try:
                owner.add(client)
            except BaseException:
                client.close()
                raise
        return client

    def seed(self, model, *, provider=None, tools=None):
        provider = self.provider if provider is None else provider
        if (provider, model) == (self.provider, self.model):
            return None
        key = (provider, model, json.dumps(tools, sort_keys=True))
        with self._lock:
            if key not in self._seeds:
                self._seeds[key] = SeedGate(self._seed_poll_seconds)
            return self._seeds[key]


class SeedGate:
    """One productive first response warms a changed model before fan-out."""

    def __init__(self, poll_seconds):
        self._condition = threading.Condition()
        self._state = "cold"
        self._error = None
        self._poll_seconds = poll_seconds

    def enter(self, cancel, timeout):
        deadline = time.monotonic() + timeout
        with self._condition:
            while True:
                if cancel.is_cancelled:
                    raise RequestCancelled
                if self._state == "cold":
                    self._state = "seeding"
                    return True
                if self._state == "ready":
                    return False
                if self._state == "failed":
                    raise RuntimeError(self._error)
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    message = "waiting for subagent model seed"
                    raise TimeoutError(message)
                self._condition.wait(min(remaining, self._poll_seconds))

    def finish(self, error):
        with self._condition:
            self._error = error
            self._state = "ready" if error is None else "failed"
            self._condition.notify_all()


class ForkClient:
    """Coordinate the first request without replacing the child's catalog."""

    def __init__(self, client, fork, model, seed_wait_seconds):
        self._client = client
        self._fork = fork
        self._target_model = model
        self._first_request = True
        self._seed_wait_seconds = seed_wait_seconds
        self.provider = client.provider
        self.model = client.model
        self.auth = client.auth
        self.supports_tools = client.supports_tools
        self.supports_ephemeral_tail = client.supports_ephemeral_tail

    @property
    def reasoning_effort(self):
        return self._client.reasoning_effort

    @property
    def context_window(self):
        return self._client.context_window

    @property
    def output_token_limit(self):
        return self._client.output_token_limit

    @property
    def provider_limits(self):
        return self._client.provider_limits

    def set_model(self, model):
        self.model = model
        self._client.set_model(model)

    def set_reasoning_effort(self, effort):
        self._client.set_reasoning_effort(effort)

    def model_names(self):
        return self._client.model_names()

    def fork(self, *, model, reasoning_effort, prompt_cache_key=None):
        return self._client.fork(
            model=model,
            reasoning_effort=reasoning_effort,
            prompt_cache_key=prompt_cache_key,
        )

    def __enter__(self):
        self._client.__enter__()
        return self

    def __exit__(self, error_type, error, traceback):
        return self._client.__exit__(error_type, error, traceback)

    def compaction_client(self):
        return self

    def close(self):
        pass

    def validate_response_format(self, response_format):
        self._client.validate_response_format(response_format)

    def stream_response(
        self,
        input_items,
        tools=None,
        *,
        cancel,
        instructions=None,
        response_format=None,
        **kwargs,
    ):
        seed = None
        if self._first_request:
            self._first_request = False
            seed = self._fork.seed(
                self._target_model, provider=self.provider, tools=tools
            )
        # Only the request that entered the gate first reports the outcome.
        if seed is not None and not seed.enter(cancel, self._seed_wait_seconds):
            seed = None
        options = dict(kwargs)
        if response_format is not None:
            options["response_format"] = response_format
        try:
            response = yield from self._client.stream_response(
                input_items,
                tools=tools,
                cancel=cancel,
                instructions=instructions,
                **options,
            )
        except BaseException as error:
            if seed is not None:
                seed.finish(f"subagent seed failed: {type(error).__name__}")
            raise
        if seed is not None:
            seed.finish(None)
        return response


class AgentCancellation:
    def __init__(self):
        self.http = Cancellation()
        self.shell = Cancellation()
        self._scope = WorkScope(lambda attempt: attempt.cancel())

    @property
    def is_cancelled(self):
        return self._scope.is_cancelled()

    def blocking_on(self, attempt):
        return self._scope.blocking_on(attempt)

    def cancel(self):
        try:
            self._scope.cancel()
        finally:
            try:
                self.shell.cancel()
            finally:
                self.http.cancel()


class ToolRoundBudget:
    """Worker-confined allowance shared by all attempts of one assignment."""

    def __init__(self, limit):
        self.limit = limit
        self.rounds = 0

    def advance(self):
        self.rounds += 1
        return bool(self.limit) and self.rounds > self.limit


class SubagentTools(StaticToolClient):
    def __init__(self, client, access):
        snapshot = client.snapshot()
        super().__init__(
            self._permitted_entries(snapshot, access), snapshot.directory
        )

    def _permitted_entries(self, client, access):
        for entry in client.entries():
            name = entry.name
            if name in {
                SUBAGENT_TOOL_NAME,
                PS_TOOL_NAME,
                KILL_TOOL_NAME,
                ACK_TOOL_NAME,
            }:
                continue
            if access == "read_only" and name not in SUBAGENT_READ_TOOLS:
                continue
            definition = deepcopy(entry.definition)
            parameters = definition["parameters"]
            parameters.get("properties", {}).pop(BACKGROUND_TOOL_FIELD, None)
            if BACKGROUND_TOOL_FIELD in parameters.get("required", ()):
                parameters["required"].remove(BACKGROUND_TOOL_FIELD)
            yield ToolEntry(
                definition,
                entry.tool,
                result_filter=entry.result_filter,
                read_only=entry.read_only
                or (access == "read_only" and name == "fs"),
            )

    def responses_tools(self):
        return deepcopy(list(super().responses_tools()))


class ChildRegistry:
    def __init__(self):
        self.fork = None
        self.lock = threading.Lock()
        self.active = 0
        self.children = {}
        self.closed = False


class SubagentTool(SessionControlTool):
    after_budget = False

    def __init__(
        self,
        resources,
        background,
        ai_name,
        directory,
        runner,
        usage_ledger,
        *,
        airc=None,
        directory_state,
        registry=None,
        task=None,
        agent_id=None,
        model=None,
        access="workspace",
        context="fork",
    ):
        super().__init__(
            SUBAGENT_TOOL_NAME,
            "Start a background subagent, or continue a finished child with "
            "agent_id and a new task. Submit independent launches together "
            "using multi_tool_use_parallel or multiple calls in one response. "
            "This tool already returns immediately; omit background. "
            "context=fork inherits the parent conversation. "
            "context=startup starts a fresh project session. "
            "context=empty receives only the task. "
            "Resume retains its context and tools; "
            "do not supply model or access on resume. Only successful children "
            "in this live session can resume. Results carry stable agent_id "
            "and turn; id is the per-turn job ID for ps/kill/ack. The default "
            "model is the parent's current model; use PROVIDER/MODEL for "
            "any configured provider. Changed-target siblings wait for one "
            "seed response. workspace (default) permits all ordinary tools, "
            "including MCP, in the shared workspace, not a sandbox. "
            "read_only denies shell, edits and MCP. Children cannot launch "
            "background tools or delegate. Assign disjoint files for edits. "
            "Use completion notices for job status and airc for shared chat. "
            "Read result artifacts only for missing task-relevant evidence; "
            "ack completed job IDs without redundant file reads.",
            {
                "type": "object",
                "properties": {
                    "task": {"type": "string", "minLength": 1},
                    "agent_id": {
                        "type": "string",
                        "minLength": 1,
                        "description": "Continue this successful child.",
                    },
                    "model": {
                        "type": "string",
                        "minLength": 1,
                        "description": (
                            "MODEL in the parent's provider, or "
                            "PROVIDER/MODEL. Configured providers: "
                            + ", ".join(sorted(resources.providers))
                        ),
                    },
                    "access": {
                        "type": "string",
                        "enum": ["read_only", "workspace"],
                        "default": "workspace",
                    },
                    "context": {
                        "type": "string",
                        "enum": ["fork", "startup", "empty"],
                        "default": "fork",
                        "description": (
                            "fork inherits this conversation; startup starts "
                            "fresh; empty receives only the task."
                        ),
                    },
                },
                "required": ["task"],
                "additionalProperties": False,
            },
        )
        self._resources = resources
        self._background = background
        self._ai_name = ai_name
        self._directory = Path(directory)
        self._runner = runner
        self._usage = usage_ledger
        self._airc = airc
        self._directory_state = directory_state
        self._registry = ChildRegistry() if registry is None else registry
        self._task = task
        self._agent_id = agent_id
        self._model = model
        self._access = access
        self._context = context

    @property
    def resources(self):
        return self._resources

    def present(self, arguments, output):
        key = arguments.get("key", self.name)
        if output.failed:
            return ResultPresentation(
                "error", tool_failure_summary(output), key
            )
        details = output.details
        if details is not None and details.get("status") == "running":
            return ResultPresentation("empty")
        return ResultPresentation(
            "error", "Invalid subagent launch result", key
        )

    def capture(self, client, items):
        fork = ForkRequest(
            client,
            items,
            seed_poll_seconds=self._resources.settings["seed_poll_seconds"],
        )
        with self._registry.lock:
            self._registry.fork = fork

    def close(self):
        with self._registry.lock:
            if self._registry.closed:
                return
            self._registry.closed = True
            idle = [
                child
                for child in self._registry.children.values()
                if child.status != "running"
            ]
        try:
            self._background.close_jobs(self._ai_name, self.name)
        finally:
            # Active workers release their own resources after cancellation,
            # even if a bounded shutdown wait expires before they return.
            with ExitStack() as cleanup:
                for child in idle:
                    cleanup.callback(child.close)

    def from_dict(self, fields, inputs):
        accepted = self.input_schema["properties"]
        unknown = fields.keys() - accepted.keys()
        if unknown:
            message = (
                "Unknown subagent fields: "
                + ", ".join(sorted(unknown))
                + ". Remove them. Accepted fields: "
                + ", ".join(sorted(accepted))
            )
            raise ValueError(message)
        task = fields.get("task")
        if not isinstance(task, str) or not task.strip():
            message = "task must be a non-empty string"
            raise ValueError(message)
        agent_id = fields.get("agent_id")
        if "agent_id" in fields:
            if not isinstance(agent_id, str) or not agent_id.strip():
                message = "agent_id must be a non-empty string"
                raise ValueError(message)
            overrides = {"model", "access", "context"} & fields.keys()
            if overrides:
                message = (
                    "Resume cannot override "
                    + ", ".join(sorted(overrides))
                    + ". Remove those fields to continue this child, or omit "
                    "agent_id to launch a new child with different settings."
                )
                raise ValueError(message)
        model = fields.get("model")
        if "model" in fields and (
            not isinstance(model, str) or not model.strip()
        ):
            message = "model must be a non-empty string"
            raise ValueError(message)
        access = fields.get("access", "workspace")
        if access not in ("read_only", "workspace"):
            message = "access must be read_only or workspace"
            raise ValueError(message)
        context = fields.get("context", "fork")
        if context not in ("fork", "startup", "empty"):
            message = "context must be fork, startup, or empty"
            raise ValueError(message)
        return SubagentTool(
            self._resources,
            self._background,
            self._ai_name,
            self._directory,
            self._runner,
            self._usage,
            airc=self._airc,
            directory_state=self._directory_state,
            registry=self._registry,
            task=task,
            agent_id=agent_id,
            model=model,
            access=access,
            context=context,
        )

    def execute(self, cancel, output_path=None):
        task = self._task
        if cancel.is_cancelled:
            return ToolResult.error("subagent launch cancelled")
        with self._registry.lock:
            if self._registry.closed:
                return ToolResult.error("subagent tool is closed")
            try:
                if self._agent_id is None:
                    target = self._target(
                        self._model, self._access, self._context
                    )
                    child = None
                else:
                    child = self._select_child(self._agent_id)
            except ValueError as error:
                return ToolResult.error(str(error))
            if self._registry.active >= self._resources.settings["max_active"]:
                limit = self._resources.settings["max_active"]
                return ToolResult.error(
                    f"Subagent limit reached: {self._registry.active} active, "
                    f"limit {limit}. Wait for a completion before launching "
                    "another child. This call did not launch work."
                )
            if child is None:
                child = self._new_child(*target)
                self._registry.children[child.directory.name] = child
            previous_status = child.admit(task)
            lease = None
            try:
                if child.directories is not None:
                    lease = child.directories.lease(self._directory)
            except (OSError, ValueError) as error:
                self._rollback_launch(child, previous_status)
                return ToolResult.error(str(error))
            try:
                result = self._background.start(
                    self._ai_name,
                    self.name,
                    child.run,
                    command=task,
                    cancellation=AgentCancellation(),
                    on_complete=None if lease is None else lease.close,
                )
            except BaseException:
                self._rollback_launch(child, previous_status)
                raise
            if "error" in result:
                self._rollback_launch(child, previous_status)
            else:
                result.update(agent_id=child.directory.name, turn=child.turn)
        return ToolResult.from_details(result, failed="error" in result)

    def _select_child(self, agent_id):
        """Validate before allocation, while holding the registry lock."""
        child = self._registry.children.get(agent_id)
        if child is None:
            message = (
                f"Unknown agent_id {agent_id!r} in this live parent "
                "session. Use agent_id from a successful subagent result, "
                "not its background job id; children from a previous "
                "session cannot resume."
            )
            raise ValueError(message)
        if child.status != "success":
            message = (
                f"Child {agent_id!r} cannot resume while {child.status}; "
                "only successfully finished children can resume."
            )
            raise ValueError(message)
        return child

    def _target(self, requested_model, access, context):
        fork = self._registry.fork
        if fork is None:
            message = "no parent request is available to fork"
            raise ValueError(message)
        model = fork.model if requested_model is None else requested_model
        provider = fork.provider
        if requested_model is not None and "/" in model:
            provider, model = model.split("/", 1)
            if not provider or not model.strip():
                message = "model must use PROVIDER/MODEL format"
                raise ValueError(message)
        if provider not in self._resources.providers:
            message = f"unsupported provider: {provider}"
            raise ValueError(message)
        return fork, provider, model, access, context

    def _new_child(self, fork, provider, model, access, context):
        root = self._directory / SUBAGENT_DIRECTORY
        root.mkdir(exist_ok=True)
        while True:
            directory = root / random_id()
            try:
                directory.mkdir()
                break
            except FileExistsError:
                continue
        try:
            directory_state = self._directory_state.fork(
                context == "fork", path=directory / DIRECTORY_STATE_FILENAME
            )
            return ChildSession(
                directory,
                fork,
                provider,
                model,
                access,
                context,
                registry=self._registry,
                parent=self._ai_name,
                resources=self._resources,
                runner=self._runner,
                usage=self._usage,
                airc=self._airc,
                directory_state=directory_state,
            )
        except BaseException:
            (directory / DIRECTORY_STATE_FILENAME).unlink(missing_ok=True)
            directory.rmdir()
            raise

    def _rollback_launch(self, child, previous_status):
        child.rollback_admission(previous_status)
        if child.turn == 0:
            del self._registry.children[child.directory.name]
            child.close()
            (child.directory / DIRECTORY_STATE_FILENAME).unlink(missing_ok=True)
            child.directory.rmdir()


class ChildSession:
    """Own a child's live resources across sequential turns.

    The registry lock protects status and turn admission. The channel lock
    protects only notification admission and the current attempt. Resources
    and conversation writes belong to the single admitted worker.
    """

    def __init__(
        self,
        directory,
        fork,
        provider,
        model,
        access,
        context,
        *,
        registry,
        parent,
        resources,
        runner,
        usage,
        airc=None,
        directory_state,
    ):
        self.directory = directory
        self.status = "new"
        self.turn = 0
        self._task = None
        self._registry = registry
        self._parent = parent
        self._resources = resources
        self._runner = runner
        self._usage = usage
        self._fork = fork
        self._provider = provider
        self._model = model
        self._access = access
        self._context = context
        self.directories = directory_state
        self._resource_owner = None
        self._close_lock = threading.Lock()
        self._client = None
        self._tools = None
        self._channel_lock = threading.Lock()
        self._attempt = None
        self._attempt_after = 0
        self._interrupts = []
        self._closed = False
        self._airc = None
        if airc is not None:
            with self._channel_lock:
                self._airc = airc.register(
                    directory.name, kind="child", on_message=self._on_message
                )

    def admit(self, task):
        # Admission and rollback are serialized by the registry lock.
        previous_status = self.status
        self._task = task
        self.status = "running"
        self.turn += 1
        self._registry.active += 1
        return previous_status

    def rollback_admission(self, previous_status):
        self._task = None
        self.status = previous_status
        self.turn -= 1
        self._registry.active -= 1

    def close(self):
        with self._close_lock:
            with self._channel_lock:
                self._closed = True
            try:
                if self._airc is not None:
                    self._airc.close()
            finally:
                if self._resource_owner is not None:
                    self._resource_owner.close()

    def _on_message(self, message):
        parts = message["text"].split(maxsplit=2)
        if (
            len(parts) < 2
            or parts[0] != "/interrupt"
            or parts[1] != f"@{self.directory.name}"
        ):
            return
        with self._channel_lock:
            if self._closed or self._airc is None:
                return
            invalid = len(parts) != 3
            if not invalid:
                if (
                    self._attempt is None
                    or message["id"] <= self._attempt_after
                    or not self._airc.is_pending(message["id"])
                ):
                    return
                attempt = self._attempt
                self._interrupts.append(message["id"])
        if invalid:
            self._post_status(
                f"Invalid interrupt #{message['id']}: use /interrupt "
                f"@{self.directory.name} followed by a reason."
            )
            return
        # A delayed callback can only cancel the attempt it captured. Never
        # reset its tokens or redirect it to replacement work.
        attempt.cancel()

    def _post_status(self, text):
        if self._airc is None:
            return
        try:
            self._airc.post(text)
        except Exception:
            log.exception("could not publish child AIRC status")

    def run(self, cancellation, output_path):
        with self._registry.lock:
            task = self._task
            assert task is not None
        status = "error"
        try:
            output, status, elapsed = self._run_task(
                task, cancellation, output_path
            )
            return output, status, elapsed
        finally:
            with self._registry.lock:
                self._task = None
                self.status = status
                self._registry.active -= 1
                close_child = self._registry.closed or status != "success"
            if close_child:
                self.close()

    def _run_task(self, task, cancellation, output_path):
        resources = self._resources
        started = time.monotonic()
        state = {
            "agent_id": self.directory.name,
            "turn": self.turn,
            "parent": self._parent,
            "model": self._model,
            "provider": self._provider,
            "access": self._access,
            "task": task,
            "status": "running",
            "directory": str(self.directory),
            "output_file": str(output_path),
        }
        state_path = self.directory / SUBAGENT_STATE_FILENAME
        _write_state(state_path, state)
        timer = threading.Timer(
            resources.settings["timeout_seconds"], cancellation.cancel
        )
        timer.start()
        try:
            result = self._run_attempts(task, cancellation)
            state.update(status="success", result=result)
        except Exception as error:
            state.update(
                status="error", error=f"{type(error).__name__}: {error}"
            )
        finally:
            timer.cancel()
            timer.join(timeout=resources.settings["seed_wait_seconds"])
        if cancellation.is_cancelled or resources.shutdown.is_beginning():
            state.update(status="interrupted")
        _write_state(state_path, state)
        status = state["status"]
        output = ToolResult.from_details(state, failed=status != "success")
        return output, status, time.monotonic() - started

    def _prepare_resources(self, cancellation):
        if self._client is not None:
            return []
        resources = self._resources
        owner = ResourceOwner()
        try:
            if cancellation.is_cancelled:
                raise RequestCancelled
            items = self._initial_items()
            client = resources.client(
                self._fork,
                self._provider,
                self._model,
                self.directory.name,
                owner=owner,
            )
            wrapped_client = ForkClient(
                client,
                self._fork,
                self._model,
                resources.settings["seed_wait_seconds"],
            )
            tools = resources.tools(
                client,
                self.directory,
                self._access,
                owner=owner,
                cancel=cancellation.http,
            )
            wrapped_tools = SubagentTools(tools, self._access)
            with self._close_lock:
                if self._closed or cancellation.is_cancelled:
                    raise RequestCancelled
                self._resource_owner = owner
                self._client = wrapped_client
                self._tools = wrapped_tools
        except BaseException:
            owner.close()
            raise
        return items

    def _initial_items(self):
        if self._context == "empty":
            return []
        if self._context == "startup":
            message = self._resources.startup_message()
            if message is None:
                return []
            return [message_item("developer", message)]
        return self._fork.items(self._provider)

    def _run_attempts(self, task, cancellation):
        resources = self._resources
        budget = ToolRoundBudget(resources.settings["max_tool_rounds"])
        continuing = False
        while True:
            if cancellation.is_cancelled or resources.shutdown.is_beginning():
                raise RequestCancelled
            attempt = AgentCancellation()
            with self._channel_lock:
                if self._closed:
                    raise RequestCancelled
                # A persisted command may still be waiting in another
                # participant's callback. It cannot interrupt a later attempt.
                if self._airc is None:
                    self._attempt_after = 0
                else:
                    self._attempt_after = self._airc.latest_id()
                self._attempt = attempt
            interrupted = False
            failure = None
            try:
                with cancellation.blocking_on(attempt):
                    items = self._prepare_resources(attempt)
                    was_continuing = continuing
                    # Once the runner is entered, its seed and assignment
                    # belong to the journal. Setup retries have written neither.
                    continuing = True
                    result = self._runner(
                        self._client,
                        self._tools,
                        items,
                        task,
                        self.directory,
                        attempt,
                        self._usage,
                        resources.settings["max_tool_rounds"],
                        self._access,
                        shutdown=resources.shutdown,
                        airc=self._airc,
                        continuing=was_continuing,
                        round_budget=budget,
                        directory_state=self.directories,
                    )
            except RequestCancelled:
                interrupted = True
            except Exception as error:
                failure = error
            finally:
                with self._channel_lock:
                    self._attempt = None
                    requests = self._interrupts
                    self._interrupts = []
            if cancellation.is_cancelled or resources.shutdown.is_beginning():
                if requests:
                    self._post_status(
                        f"Interrupt requests {requests}: work stopped; "
                        "assignment cancellation prevents continuation."
                    )
                raise RequestCancelled
            if failure is not None:
                if requests:
                    self._post_status(
                        f"Interrupt requests {requests}: work failed with "
                        f"{type(failure).__name__}; no continuation started."
                    )
                raise failure
            if not requests:
                if interrupted:
                    raise RequestCancelled
                return result
            self._post_status(
                f"Interrupt requests {requests}: previous work stopped; "
                "continuing with the channel messages. Completed effects "
                "have not been undone."
            )


def _write_state(path, state):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(state), encoding="utf-8")
    temporary.replace(path)


def recover_subagents(directory):
    """A leased session restart cannot resume workers from the old process."""
    root = Path(directory) / SUBAGENT_DIRECTORY
    for path in root.glob(f"*/{SUBAGENT_STATE_FILENAME}"):
        try:
            state = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(state, dict) and state.get("status") == "running":
                state.update(status="interrupted", error="session restarted")
                _write_state(path, state)
        except OSError, ValueError:
            log.exception("could not recover subagent metadata: %s", path)
