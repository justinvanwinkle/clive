"""Values shared across Clive subsystems."""

ANTHROPIC_PROVIDER = "anthropic"
CODEX_PROVIDER = "codex"
SUPPORTED_PROVIDERS = frozenset((ANTHROPIC_PROVIDER, CODEX_PROVIDER))

CONVERSATION_LOG_FILENAME = "conversation.jsonl"
AI_REGISTRY_FILENAME = "ais.json"
SESSION_LOCK_FILENAME = ".session.lock"
COMMAND_OUTPUT_DIRECTORY = "command_outputs"
SHELL_POLL_SECONDS = 0.05
SHELL_CLEANUP_GRACE_SECONDS = 0.5
NONINTERACTIVE_PAGER = "cat"
PYTHON_LOG_FILENAME = "clive.log"
PYTHON_LOG_MAX_BYTES = 100 * 1024 * 1024
PYTHON_LOG_BACKUP_COUNT = 10
PYTHON_LOG_FORMAT = (
    "%(asctime)s | %(levelname)-8s | pid=%(process)d "
    "thread=%(threadName)s | %(name)s | %(filename)s:%(lineno)d | "
    "%(message)s"
)
PYTHON_LOG_DATE_FORMAT = "%Y-%m-%dT%H:%M:%S%z"
ID_ALPHABET = "ABCDEFGHJKMNPRSTUVWXYZ"
ID_LENGTH = 8
SESSION_TIMESTAMP_FORMAT = "%Y%m%dT%H%MZ"
CARPET_DATABASE_FILENAME = "carpet.sqlite3"
CARPET_DATABASE_TIMEOUT_SECONDS = 0.1
CARPET_HEARTBEAT_SECONDS = 1.0
CARPET_SYNC_SECONDS = 1.0
CARPET_STALE_SECONDS = 5.0
LOOPBACK_HOSTS = frozenset(("127.0.0.1", "::1", "localhost"))
MCP_AUTH_FILENAME = "mcp-auth.json"
MCP_PROTOCOL_VERSION = "2025-06-18"
MCP_CLIENT_NAME = "clive"
UNIFIED_DIFF_NULL_PATH = "/dev/null"

CYAN = "38;2;86;182;194"
DEFAULT_BACKGROUND = "\x1b[49m"
REDRAW_TERMINAL = "\x1b[3J\x1b[2J\x1b[H"
BRIGHTEST_CHANNEL = 255

COMPACTION_TRIGGER_MULTIPLIER = 2
COMPACTION_RETAINED_MULTIPLIER = 0.75
COMPACTION_SUMMARY_RESERVE_TOKENS = 8000
TOKEN_ESTIMATE_CHARACTERS = 4
COMPACTION_PROMPT = (
    "Summarize the conversation for an agent that will continue the work. "
    "Preserve goals, constraints, completed work, current work, decisions, "
    "next steps, critical facts, and files read or modified. Be concise but "
    "self-contained."
)

CTRL_C = "\x03"
CTRL_D = "\x04"
CTRL_R = "\x12"
CTRL_Z = "\x1a"
ESCAPE = "\x1b"
BACKSPACE = "\x08"
DELETE_BACKWARD = "\x7f"

ESCAPE_KEY = "ESCAPE"
EOF_KEY = "EOF"

# Either key abandons a request that is still in flight.
INTERRUPT_KEYS = (CTRL_C, ESCAPE)
INTERRUPT_KEY_BYTES = tuple(key.encode() for key in INTERRUPT_KEYS)
