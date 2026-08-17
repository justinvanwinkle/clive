"""Control characters the terminal editor and its tests both name.

Keys reach the editor either as one of these raw characters or as a
decoded name such as "ESCAPE" for the escape key and "EOF" for a closed
input, so both spellings are named here.
"""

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
