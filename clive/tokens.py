import re

_TOKEN_PATTERN = re.compile(
    r"""(?i:'[a-z]+|[^\W\d_]{1,4}|\d{1,3}|[^\s\w]+|\s+)"""
)


def estimate_text_tokens(text):
    """Approximate tokens with regex chunks, not a provider tokenizer."""
    return len(_TOKEN_PATTERN.findall(text))
