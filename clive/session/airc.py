import json
import re
import threading
from contextlib import suppress
from copy import deepcopy
from datetime import datetime
from datetime import UTC
from pathlib import Path

from clive.constants import AIRC_TOOL_NAME
from clive.providers.transcript import legal_xml_text
from clive.tools.result import ToolResult
from clive.tools.tool import ResultPresentation
from clive.tools.tool import SessionControlTool

_PARTICIPANT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*\Z")
_MENTION = re.compile(r"(?<![\w@./-])@([A-Za-z0-9][A-Za-z0-9_-]*)(?![\w-])")


class AircChannel:
    """Own one public transcript and the current process's notifications.

    The channel lock serializes persistence, registration and pending delivery.
    Callbacks run outside that lock and may inspect or post to the channel.
    Closing a registration prevents new callback admission; a callback already
    admitted may finish afterwards. Recipients must tolerate late callbacks.
    """

    def __init__(self, path, *, max_message_chars, read_limit):
        _require_positive_integer(max_message_chars, "max_message_chars")
        _require_positive_integer(read_limit, "read_limit")
        self._path = Path(path)
        self._max_message_chars = max_message_chars
        self._read_limit = read_limit
        self._lock = threading.Lock()
        self._participants = {}
        self._closed = False
        self._messages = _load_messages(self._path)

    def register(self, name, *, kind, on_message=None):
        if not isinstance(name, str) or _PARTICIPANT.fullmatch(name) is None:
            message = "participant ID must be an alphanumeric ID"
            raise ValueError(message)
        if kind not in ("agent", "child"):
            message = "participant kind must be agent or child"
            raise ValueError(message)
        if on_message is not None and not callable(on_message):
            message = "on_message must be callable"
            raise ValueError(message)
        with self._lock:
            self._require_open()
            if name in self._participants:
                message = f"participant already registered: {name}"
                raise ValueError(message)
            participant = AircParticipant(self, name, kind, on_message)
            self._participants[name] = participant
            return participant

    def unregister(self, participant):
        with self._lock:
            if self._participants.get(participant.name) is participant:
                del self._participants[participant.name]
                participant._pending.clear()

    def close(self):
        with self._lock:
            self._closed = True
            for participant in self._participants.values():
                participant._pending.clear()
            self._participants.clear()

    def post(self, sender, text):
        """Post user input; agents post through their registered endpoint."""
        if sender != "user":
            message = "agent posts require their registered participant"
            raise ValueError(message)
        return self._post(None, text)

    def _post(self, participant, text):
        if not isinstance(text, str) or not text.strip():
            message = "channel text must be a non-empty string"
            raise ValueError(message)
        if len(text) > self._max_message_chars:
            message = (
                "channel text exceeds max_message_chars "
                f"({self._max_message_chars})"
            )
            raise ValueError(message)
        with self._lock:
            self._require_open()
            if participant is not None:
                self._require_registered(participant)
            mentioned = tuple(dict.fromkeys(_MENTION.findall(text)))
            mentions = []
            unresolved_mentions = []
            for name in mentioned:
                if name in self._participants:
                    mentions.append(name)
                else:
                    unresolved_mentions.append(name)
            if participant is None:
                sender = "user"
                sender_kind = "user"
            else:
                sender = participant.name
                sender_kind = participant.kind
            message = {
                "id": len(self._messages) + 1,
                "sender": sender,
                "sender_kind": sender_kind,
                "text": text,
                "created_at": datetime.now(UTC).isoformat(),
                "mentions": mentions,
                "unresolved_mentions": unresolved_mentions,
            }
            # Close flushes the complete record before any recipient sees it.
            with self._path.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(message, ensure_ascii=False) + "\n")
            self._messages.append(message)
            for name in message["mentions"]:
                self._participants[name]._pending[message["id"]] = message
            recipients = tuple(self._participants.values())
        delivery_errors = []
        for recipient in recipients:
            with self._lock:
                if self._participants.get(recipient.name) is not recipient:
                    continue
                callback = recipient._on_message
            if callback is None:
                continue
            try:
                callback(deepcopy(message))
            except Exception as error:
                # The post is committed. Report notification failures without
                # inviting a retry that would post the same text again.
                delivery_errors.append({
                    "participant": recipient.name,
                    "error": f"{type(error).__name__}: {error}",
                })
        result = {
            **deepcopy(message),
            "posted": True,
            "delivery_errors": delivery_errors,
        }
        if delivery_errors:
            result["error"] = (
                "Message posted, but a notification failed. Do not repost; "
                "inspect delivery_errors. Mention notifications remain queued."
            )
        return result

    def read(self, after=0):
        with self._lock:
            self._require_open()
            return self._read(after)

    def _read(self, after):
        if type(after) is not int or not 0 <= after <= len(self._messages):
            message = "after must be an integer within the channel history"
            raise ValueError(message)
        page = self._messages[after : after + self._read_limit]
        next_after = page[-1]["id"] if page else after
        return {
            "messages": deepcopy(page),
            "next_after": next_after,
            "more": next_after < len(self._messages),
            "participants": [
                {"name": item.name, "kind": item.kind}
                for item in self._participants.values()
            ],
        }

    def _require_open(self):
        if self._closed:
            message = "AIRC channel is closed"
            raise ValueError(message)

    def _require_registered(self, participant):
        self._require_open()
        if self._participants.get(participant.name) is not participant:
            message = f"participant is no longer registered: {participant.name}"
            raise ValueError(message)


class AircParticipant:
    """A sender identity and mention inbox protected by its channel's lock."""

    def __init__(self, channel, name, kind, on_message):
        self._channel = channel
        self._name = name
        self._kind = kind
        self._on_message = on_message
        self._pending = {}

    @property
    def name(self):
        return self._name

    @property
    def kind(self):
        return self._kind

    def post(self, text):
        return self._channel._post(self, text)

    def read(self, after=0):
        with self._channel._lock:
            self._channel._require_registered(self)
            return {**self._channel._read(after), "self": self.name}

    def pending(self):
        with self._channel._lock:
            self._channel._require_registered(self)
            return deepcopy(list(self._pending.values()))

    def is_pending(self, message_id):
        with self._channel._lock:
            self._channel._require_registered(self)
            return message_id in self._pending

    def latest_id(self):
        """Snapshot the admission boundary for out-of-order callbacks."""
        with self._channel._lock:
            self._channel._require_registered(self)
            return len(self._channel._messages)

    def acknowledge(self, ids):
        ids = tuple(ids)
        if not all(_positive_integer(item) for item in ids):
            message = "notification IDs must be positive integers"
            raise ValueError(message)
        with self._channel._lock:
            self._channel._require_registered(self)
            for item in ids:
                self._pending.pop(item, None)

    def close(self):
        self._channel.unregister(self)


class AircTool(SessionControlTool):
    after_budget = False

    def __init__(self, participant, *, action="read", text=None, after=0):
        super().__init__(
            AIRC_TOOL_NAME,
            "Post to or read the one shared AIRC channel. All agents can read "
            "every message. @ID mentions arrive at that agent's next turn; "
            "other messages require an explicit read. Post /interrupt @ID "
            "reason as channel text to request a child interrupt. The child "
            "interprets it; this tool does not cancel work. Read with after "
            "and continue from next_after while more is true. Read also lists "
            "registered participants and your short ID in self. Your sender "
            "identity is fixed.",
            {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["post", "read"]},
                    "text": {"type": "string", "minLength": 1},
                    "after": {"type": "integer", "minimum": 0},
                },
                "required": ["action"],
                "additionalProperties": False,
            },
        )
        self._participant = participant
        self._action = action
        self._text = text
        self._after = after

    def present(self, arguments, output):
        del arguments
        if output.details is None:
            return ResultPresentation("text", "* AIRC error: invalid result")
        return airc_presentation(output.details)

    def from_dict(self, fields, inputs):
        if fields.keys() - {"action", "text", "after"}:
            msg = "unknown airc argument"
            raise ValueError(msg)
        action = fields.get("action")
        if action == "post":
            if "after" in fields:
                msg = "after applies only to airc read"
                raise ValueError(msg)
            return AircTool(
                self._participant, action="post", text=fields.get("text")
            )
        if action == "read":
            if "text" in fields:
                msg = "text applies only to airc post"
                raise ValueError(msg)
            return AircTool(self._participant, after=fields.get("after", 0))
        msg = "airc action must be post or read"
        raise ValueError(msg)

    def execute(self, cancel, output_path=None):
        if self._participant is None:
            return ToolResult.error("AIRC participant is unavailable")
        if cancel.is_cancelled:
            return ToolResult.error("airc call cancelled")
        try:
            if self._action == "post":
                result = self._participant.post(self._text)
            else:
                result = self._participant.read(self._after)
        except (OSError, ValueError) as error:
            return ToolResult.error(str(error))
        return ToolResult(
            json.dumps(result, ensure_ascii=False),
            failed=bool(result.get("delivery_errors")),
            details=result,
        )


def airc_message(message):
    """Format channel text independently of its machine-readable record."""
    timestamp = message["created_at"]
    # Preserve malformed historical timestamps instead of inventing one.
    with suppress(ValueError):
        timestamp = (
            datetime
            .fromisoformat(timestamp)
            .astimezone(UTC)
            .strftime("%H:%M:%SZ")
        )
    sender = message["sender"]
    if sender == "user" and message.get("sender_kind", "user") != "user":
        sender = f"user/{message['sender_kind']}"
    prefix = f"[{timestamp}] <{sender}> "
    lines = message["text"].split("\n")
    return legal_xml_text(prefix + ("\n" + " " * len(prefix)).join(lines))


def airc_presentation(result):
    lines = []
    if "messages" in result:
        lines.extend(airc_message(message) for message in result["messages"])
        if not result["messages"]:
            lines.append("* No new messages in #airc")
        participants = []
        for item in result["participants"]:
            label = item["name"]
            if label == result.get("self"):
                label = f"{label} (you)"
            participants.append(label)
        lines.append("* #airc: " + ", ".join(participants))
        if result["more"]:
            lines.append(f"* More messages: /airc /read {result['next_after']}")
    elif result.get("posted"):
        lines.append(airc_message(result))
    for name in result.get("unresolved_mentions", ()):
        lines.append(f"* Unknown participant: @{name}")
    if "error" in result:
        lines.append(f"* AIRC error: {result['error']}")
    for error in result.get("delivery_errors", ()):
        lines.append(
            f"* Notification failed for {error['participant']}: "
            f"{error['error']}"
        )
    return ResultPresentation("text", legal_xml_text("\n".join(lines)))


def _positive_integer(value):
    return type(value) is int and value >= 1


def _require_positive_integer(value, field):
    if not _positive_integer(value):
        message = f"{field} must be a positive integer"
        raise ValueError(message)


def _load_messages(path):
    try:
        stream = path.open(encoding="utf-8")
    except FileNotFoundError:
        return []
    messages = []
    with stream:
        for number, line in enumerate(stream, 1):
            try:
                message = json.loads(line)
                valid = (
                    isinstance(message, dict)
                    and type(message.get("id")) is int
                    and message["id"] == number
                    and isinstance(message.get("sender"), str)
                    and isinstance(message.get("text"), str)
                    and isinstance(message.get("created_at"), str)
                    and isinstance(message.get("mentions"), list)
                    and isinstance(message.get("unresolved_mentions"), list)
                    and (
                        "sender_kind" not in message
                        or message["sender_kind"] in ("user", "agent", "child")
                    )
                )
                if not valid:
                    reason = "invalid channel message"
                    raise ValueError(reason)
            except ValueError as error:
                reason = f"cannot read AIRC transcript {path}:{number}: {error}"
                raise ValueError(reason) from error
            messages.append(message)
    return messages
