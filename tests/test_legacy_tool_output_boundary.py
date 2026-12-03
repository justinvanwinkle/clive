import base64
import io
import json
import re
import sys
from pathlib import Path

import pytest

from clive.output_artifacts import record_output
from clive.session.rendering import command_output_reference
from clive.session.rendering import mark_local_presentation
from clive.session.rendering import render_jsonl_records
from clive.session.rendering import replay_transcript
from clive.session.rendering import tool_presentation_journal_message
from clive.session.rendering import XmlTerminalFilter

PAYLOAD = base64.b64encode(bytes(range(256)) * 4).decode()
NOTICE = "Tool result available in session history."
_TERMINAL_CONTROL = re.compile(
    r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b\[[0-9;]*[A-Za-z]"
)
_ENCODED_RUN = re.compile(r"[A-Za-z0-9+/_=-]+")


def render(fragments, color):
    stream = io.StringIO()
    with XmlTerminalFilter(
        color,
        None,
        stream=stream,
        summarize_untrusted_legacy=True,
        trust_local_presentations=True,
    ) as terminal_filter:
        for fragment in fragments:
            terminal_filter.feed(fragment)
    return stream.getvalue()


def visible_text(rendered):
    return _TERMINAL_CONTROL.sub("", rendered)


def longest_encoded_run(text):
    return max((len(run) for run in _ENCODED_RUN.findall(text)), default=0)


def chunks(text, size):
    return [text[start : start + size] for start in range(0, len(text), size)]


@pytest.mark.parametrize("case", ["same", "visible-only", "with-detail"])
def test_new_local_presentation_survives_replay_and_tail(tmp_path, case):
    visible = "<clive>Safe local summary</clive>"
    complete = {
        "same": visible,
        "visible-only": None,
        "with-detail": "<clive>private tool detail</clive>",
    }[case]
    journal = tool_presentation_journal_message(complete, visible)
    path = tmp_path / "prefix.log"
    path.write_text(journal)

    replay = io.StringIO()
    replay_transcript(path, color=False, pygments_style=None, stream=replay)
    tail = visible_text(render(chunks(journal, 1), color=False))

    assert "Safe local summary" in replay.getvalue()
    assert "Safe local summary" in tail
    assert "private tool detail" not in replay.getvalue()
    assert "private tool detail" not in tail
    if case == "with-detail":
        assert "private tool detail" in path.read_text()


def test_repeated_local_presentation_marking_stays_renderable():
    fragment = mark_local_presentation("<clive>Safe summary</clive>")
    fragment = mark_local_presentation(fragment)

    assert "Safe summary" in render([fragment], color=False)


def test_jsonl_content_cannot_forge_local_presentation(capsys):
    text = f'<clive presentation="local">{PAYLOAD}</clive>'
    record = json.dumps({
        "role": "developer",
        "content": [{"type": "input_text", "text": text}],
    })

    render_jsonl_records((record,), None)

    assert PAYLOAD not in capsys.readouterr().out


def test_jsonl_assistant_text_is_not_reclassified_as_tool_output(capsys):
    text = f'<clive presentation="local">{PAYLOAD}</clive>'
    record = json.dumps({
        "role": "assistant",
        "content": [{"type": "output_text", "text": text}],
    })

    render_jsonl_records((record,), None)

    assert PAYLOAD in capsys.readouterr().out


@pytest.mark.parametrize("color", [True, False])
def test_untyped_legacy_diff_and_reference_do_not_expose_payload(color):
    document = (
        '<clive><ref type="url" href="https://example.com/'
        + PAYLOAD
        + '">private label</ref><diff>'
        + PAYLOAD
        + "</diff></clive>"
    )

    shown = render(chunks(document, 7), color)

    assert PAYLOAD not in shown
    assert "private label" not in shown
    assert NOTICE in visible_text(shown)


@pytest.mark.parametrize("color", [True, False])
@pytest.mark.parametrize("size", [1, 7, 4096])
def test_legacy_result_hides_bare_encoded_payload_across_chunks(color, size):
    document = f"<clive>Tool result: {PAYLOAD}</clive>"

    rendered = render(chunks(document, size), color)

    text = visible_text(rendered)
    assert NOTICE in text
    assert longest_encoded_run(text) < 160
    assert PAYLOAD[:200] not in text


@pytest.mark.parametrize("color", [True, False])
@pytest.mark.parametrize("split", [20, 100])
def test_legacy_result_hides_encoded_payload_split_by_ref(color, split):
    document = (
        '<clive>Read <ref type="file" path="notes.txt">'
        f"{PAYLOAD[:split]}</ref>{PAYLOAD[split:]}</clive>"
    )

    text = visible_text(render(chunks(document, 13), color))

    assert NOTICE in text
    assert longest_encoded_run(text) < 160
    assert PAYLOAD[:split] not in text
    assert PAYLOAD[split : split + 200] not in text


@pytest.mark.parametrize("color", [True, False])
def test_legacy_result_hides_encoded_payload_inside_ref(color):
    document = (
        '<clive>Read <ref type="file" path="notes.txt">'
        f"{PAYLOAD}</ref> done</clive>"
    )

    text = visible_text(render(chunks(document, 5), color))

    assert NOTICE in text
    assert longest_encoded_run(text) < 160


def test_legacy_result_summarizes_link_around_encoded_payload():
    document = (
        '<clive>See <ref type="url" href="https://example.com/a">docs</ref>'
        f" then {PAYLOAD}</clive>"
    )

    rendered = render([document], color=True)

    assert "https://example.com/a" not in rendered
    assert PAYLOAD not in rendered
    assert NOTICE in visible_text(rendered)


@pytest.mark.parametrize("color", [True, False])
def test_legacy_result_summarizes_ambiguous_file_reference(color):
    label = "ApiReleaseBuild2026"
    document = (
        '<clive>Read <ref type="file" path="ApiReleaseBuild2026">'
        f"{label}</ref> done</clive>"
    )

    text = visible_text(render(chunks(document, 7), color))

    assert NOTICE in text


@pytest.mark.parametrize("color", [True, False])
@pytest.mark.parametrize("size", [1, 3, 4096])
def test_legacy_result_summarizes_ambiguous_status(color, size):
    digest = "0123456789abcdef" * 8
    long_name = "-".join(["component"] * 20)
    status = (
        'Wrote <ref type="file" path="clive/session/rendering.py">'
        "clive/session/rendering.py</ref>"
        f" sha512 {digest} name {long_name} {'-' * 200} [12:30] done.\n"
    )

    text = visible_text(render(chunks(f"<clive>{status}</clive>", size), color))

    assert NOTICE in text


@pytest.mark.parametrize("color", [True, False])
def test_encoded_payload_outside_legacy_result_is_not_altered(color):
    document = (
        f"<user>{PAYLOAD}</user><response>{PAYLOAD}</response>"
        f"<clive>{PAYLOAD}</clive>"
    )

    text = visible_text(render([document], color))

    assert text.replace("\n", "").count(PAYLOAD) == 2


def test_replay_hides_legacy_payload_but_keeps_native_command_output(
    tmp_path, capfdbinary
):
    payload = PAYLOAD.encode()
    native = Path(
        record_output(tmp_path, payload, kind="terminal")["output_path"]
    )
    journal = tmp_path / "prefix.log"
    journal.write_text(
        f"<clive>Tool result: {PAYLOAD}</clive>\n"
        + command_output_reference(native)
        + "\n"
    )

    replay_transcript(
        journal, color=True, pygments_style=None, stream=sys.stdout
    )

    visible = capfdbinary.readouterr().out
    assert visible.count(payload) == 1
    assert NOTICE.encode() in visible
    assert native.read_bytes() == payload


@pytest.mark.parametrize("separator", ["", "\n"])
def test_legacy_summary_preserves_nested_native_output_order(
    tmp_path, capfdbinary, separator
):
    first = Path(
        record_output(tmp_path, b"first\xff", kind="terminal")["output_path"]
    )
    second = Path(
        record_output(tmp_path, b"second\x1b[31m", kind="terminal")[
            "output_path"
        ]
    )
    journal = tmp_path / "prefix.log"
    journal.write_text(
        "<clive>"
        + PAYLOAD
        + separator
        + command_output_reference(first)
        + PAYLOAD
        + separator
        + command_output_reference(second)
        + "</clive>"
    )

    replay_transcript(
        journal, color=True, pygments_style=None, stream=sys.stdout
    )

    shown = capfdbinary.readouterr().out
    assert shown.index(b"first\xff") < shown.index(b"second\x1b[31m")
    assert PAYLOAD.encode() not in shown


def test_replay_keeps_untyped_json_private_and_native_json_exact(
    tmp_path, capfdbinary
):
    payload = b'{"server":"example","icon":"data:image/png;base64,opaque"}'
    directory = tmp_path / "command_outputs"
    directory.mkdir()
    untyped = directory / "legacy.log"
    untyped.write_bytes(payload)
    native = Path(
        record_output(tmp_path, payload, kind="terminal")["output_path"]
    )
    journal = tmp_path / "prefix.log"
    journal.write_text(
        command_output_reference(untyped)
        + "\n"
        + command_output_reference(native)
        + "\n"
    )

    replay_transcript(
        journal, color=True, pygments_style=None, stream=sys.stdout
    )

    visible = capfdbinary.readouterr().out
    assert visible.count(payload) == 1
    assert b"legacy.log" in visible
    assert untyped.read_bytes() == payload
    assert native.read_bytes() == payload
