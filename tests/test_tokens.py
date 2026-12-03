import pytest

from clive.tokens import estimate_text_tokens


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("", 0),
        ("Hello world!", 6),
        ("1234567", 3),
        ("a\nb", 3),
        ("café", 1),
        ("你好", 1),
    ],
)
def test_estimate_text_tokens(text, expected):
    assert estimate_text_tokens(text) == expected
