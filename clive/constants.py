"""Values shared across Clive subsystems."""

ANTHROPIC_PROVIDER = "anthropic"
CODEX_PROVIDER = "codex"
SUPPORTED_PROVIDERS = frozenset((ANTHROPIC_PROVIDER, CODEX_PROVIDER))

CONVERSATION_LOG_FILENAME = "conversation.jsonl"
ID_ALPHABET = "ABCDEFGHJKMNPRSTUVWXYZ"
ID_LENGTH = 8
LOOPBACK_HOSTS = frozenset(("127.0.0.1", "::1", "localhost"))
UNIFIED_DIFF_NULL_PATH = "/dev/null"
GOPLS_BUILD_PROGRESS_SECONDS = 5
GOPLS_TERMINATION_TIMEOUT_SECONDS = 5

CYAN = "38;2;86;182;194"
# The waiting strip interpolates up from black, and a cell that rounds
# to black is drawn with the terminal's own default background instead,
# so an empty region clears the row rather than tinting it.
PACKET_BASELINE_RGB = (0, 0, 0)
DEFAULT_BACKGROUND = "\x1b[49m"
# A channel below this is under the perceptual floor on most displays,
# so painting it gains nothing and only risks a faint bar on a terminal
# whose background is not black.
PACKET_VISIBLE_CHANNEL = 8

WAIT_REVIVAL_SECONDS = 90
# Long enough that a steady stream never flickers the strip back on,
# short enough that a stalled response admits it quickly.
WAIT_QUIET_SECONDS = 0.5
# Redraw the waiting strip this often. Nothing faster reaches the eye.
WAIT_FRAME_SECONDS = 1 / 60

# Fractions of the box, so the waiting packet looks the same at any
# terminal width.
PACKET_WIDTH = 1 / 18
PACKET_CROSSINGS_PER_COLUMN = 1 / 10
# A mode contributing less than this cannot be seen once rendered.
PACKET_NEGLIGIBLE_MODE = 1e-4
# Above 1 this darkens the interference between revivals, trading some
# structure for a calmer strip beneath the text being read.
PACKET_CONTRAST = 1.4
# Each channel rises as its own power of density, which is smooth
# everywhere rather than piecewise: blue leads, green follows, red
# arrives last, so faint is deep blue and only a crest reaches white.
PACKET_CHANNEL_EXPONENTS = (2.3, 0.95, 0.45)
BRIGHTEST_CHANNEL = 255

CTRL_C = "\x03"
CTRL_D = "\x04"
ESCAPE = "\x1b"
BACKSPACE = "\x08"
DELETE_BACKWARD = "\x7f"

ESCAPE_KEY = "ESCAPE"
EOF_KEY = "EOF"

# Either key abandons a request that is still in flight.
INTERRUPT_KEYS = (CTRL_C, ESCAPE)
INTERRUPT_KEY_BYTES = tuple(key.encode() for key in INTERRUPT_KEYS)
