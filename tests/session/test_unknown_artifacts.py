import io
import json
import os

import pytest

from clive.output_artifacts import write_output
from clive.session.rendering import command_output_reference
from clive.session.rendering import display_xml
from clive.session.rendering import render_jsonl_records
from clive.session.rendering import replay_transcript
from clive.session.rendering import tail_meta_log
from clive.session.rendering import tool_presentation_journal_message
from clive.session.rendering import XmlTerminalFilter


class ByteStream:
    def __init__(self):
        self.buffer = io.BytesIO()

    def write(self, text):
        return self.buffer.write(text.encode("utf-8"))

    def flush(self):
        pass


def artifacts(directory, payload):
    unknown = directory / "unknown.log"
    unknown.write_bytes(payload)
    terminal = directory / "terminal.log"
    write_output(terminal, payload, kind="terminal")
    return unknown, terminal


def untrusted_replay(stream, *, color=False, directory=None):
    return XmlTerminalFilter(
        color=color,
        pygments_style=None,
        base_directory=directory,
        stream=stream,
        summarize_untrusted_legacy=True,
    )


def test_display_references_unknown_but_replays_identical_terminal(tmp_path):
    payload = b'{"secret":"legacy-json"}\n'
    unknown, terminal = artifacts(tmp_path, payload)
    output = ByteStream()
    fragment = command_output_reference(unknown) + command_output_reference(
        terminal
    )

    display_xml(
        fragment,
        color=True,
        pygments_style=None,
        base_directory=tmp_path,
        output=output,
    )

    shown = output.buffer.getvalue()
    assert shown.count(payload) == 1
    assert b"unknown.log" in shown
    assert b"unknown" in shown
    assert unknown.read_bytes() == payload
    assert terminal.read_bytes() == payload


def test_replay_references_artifact_after_provenance_is_removed(tmp_path):
    path = tmp_path / "racing.log"
    native = b"\x1b[31mnative\xff\x1b[0m\n"
    write_output(path, native, kind="terminal")
    metadata = tmp_path / ".racing.log.metadata.json"
    metadata.unlink()
    path.write_bytes(b'{"secret":"changed-body"}')
    output = ByteStream()

    display_xml(
        command_output_reference(path),
        color=True,
        pygments_style=None,
        base_directory=tmp_path,
        output=output,
    )

    shown = output.buffer.getvalue()
    assert native not in shown
    assert b"changed-body" not in shown
    assert b"racing.log" in shown
    assert b"unknown" in shown.lower()


def test_replay_preserves_known_native_bytes_and_hides_unknown(tmp_path):
    payload = b'{"secret":"legacy-json"}\n'
    unknown, terminal = artifacts(tmp_path, payload)
    controls = b"\x1b[31mred\xff\x1b[0m\n"
    binary_terminal = tmp_path / "controls.log"
    write_output(binary_terminal, controls, kind="terminal")
    hidden = '<clive display="false">private-audit-result</clive>'
    document = (
        hidden
        + "\n"
        + command_output_reference(unknown)
        + "\n"
        + command_output_reference(terminal)
        + "\n"
        + command_output_reference(binary_terminal)
        + "\n<response>after replay</response>\n"
    )
    transcript = tmp_path / "prefix.log"
    transcript.write_text(document)
    output = ByteStream()

    replay_transcript(
        transcript, color=True, pygments_style=None, stream=output
    )

    shown = output.buffer.getvalue()
    assert shown.count(payload) == 1
    assert controls in shown
    assert b"unknown.log" in shown
    assert b"private-audit-result" not in shown
    assert b"after " in shown and b"replay" in shown
    assert transcript.read_text() == document


def test_tail_references_unknown_and_replays_known_output(
    tmp_path, monkeypatch, capsysbinary
):
    payload = b'{"secret":"legacy-json"}\n'
    unknown, terminal = artifacts(tmp_path, payload)
    transcript = tmp_path / "prefix.log"
    transcript.write_text(
        '<clive display="false">private-audit-result</clive>\n'
        + command_output_reference(unknown)
        + "\n"
        + command_output_reference(terminal)
        + "\n<response>after tail</response>\n"
    )

    def stop(_seconds):
        raise StopIteration

    monkeypatch.setattr("clive.session.rendering.time.sleep", stop)
    with pytest.raises(StopIteration):
        tail_meta_log(transcript, 0.01, None)

    shown = capsysbinary.readouterr().out
    assert shown.count(payload) == 1
    assert b"unknown.log" in shown
    assert b"private-audit-result" not in shown
    assert b"after " in shown and b"tail" in shown


def test_replay_mixed_structured_result_preserves_native_output(tmp_path):
    native = b"\x1b[31mnative\xff\x1b[0m\n"
    artifact = tmp_path / "native.log"
    write_output(artifact, native, kind="terminal")
    document = (
        '<clive>request failed: {"icon":"private-icon"}'
        + command_output_reference(artifact)
        + "</clive>\n<response>after replay</response>\n"
    )
    transcript = tmp_path / "prefix.log"
    transcript.write_text(document)
    output = ByteStream()

    replay_transcript(
        transcript, color=True, pygments_style=None, stream=output
    )

    shown = output.buffer.getvalue()
    assert b"session history" in shown
    assert b"private-icon" not in shown
    assert native in shown
    assert b"after " in shown and b"replay" in shown
    assert transcript.read_text() == document


def test_tail_mixed_result_hides_json_and_keeps_native_bytes(tmp_path):
    native = b"\x1b[31mnative\xff\x1b[0m\n"
    artifact = tmp_path / "native.log"
    write_output(artifact, native, kind="terminal")
    output = ByteStream()
    with untrusted_replay(output, color=True, directory=tmp_path) as terminal:
        terminal.feed("<clive>request failed: {")
        terminal.feed('"icon":"private-icon"}')
        terminal.feed(command_output_reference(artifact))
        terminal.feed("</clive><response>after tail</response>")

    shown = output.buffer.getvalue()
    assert b"session history" in shown
    assert b"private-icon" not in shown
    assert native in shown
    assert b"after " in shown and b"tail" in shown


def test_replay_recovers_after_malformed_mixed_result(tmp_path):
    native = b"\x1b[31mnative\xff\x1b[0m\n"
    artifact = tmp_path / "native.log"
    write_output(artifact, native, kind="terminal")
    transcript = tmp_path / "prefix.log"
    transcript.write_text(
        '<clive>failed: {"icon":"private-icon"} &invalid;</clive>\n'
        + command_output_reference(artifact)
        + "\n<response>after malformed</response>\n"
    )
    output = ByteStream()

    replay_transcript(
        transcript, color=True, pygments_style=None, stream=output
    )

    shown = output.buffer.getvalue()
    assert b"private-icon" not in shown
    assert native in shown
    assert b"after " in shown and b"malformed" in shown


@pytest.mark.parametrize("size", [1, 5, 4096])
def test_tail_recovers_native_output_after_unclosed_malformed_result(
    tmp_path, size
):
    native = b"native\xff\x1b[31m"
    artifact = tmp_path / "native.log"
    write_output(artifact, native, kind="terminal")
    output = ByteStream()
    with untrusted_replay(output, color=True, directory=tmp_path) as terminal:
        terminal.feed("<clive>private-result\x00\n")
        reference = command_output_reference(artifact) + "\n"
        for start in range(0, len(reference), size):
            terminal.feed(reference[start : start + size])
        terminal.feed("<response>after tail</response>")

    shown = output.buffer.getvalue()
    assert b"private-result" not in shown
    assert native in shown
    assert b"after " in shown and b"tail" in shown


def test_tail_keeps_references_hidden_in_malformed_audit_fragment(tmp_path):
    artifact = tmp_path / "native.log"
    write_output(artifact, b"private-native\xff", kind="terminal")
    output = ByteStream()
    with untrusted_replay(output, color=True, directory=tmp_path) as terminal:
        terminal.feed('<clive display="false">private-result\x00\n')
        terminal.feed(command_output_reference(artifact) + "\n")
        terminal.feed("</clive><response>after tail</response>")

    shown = output.buffer.getvalue()
    assert b"private-result" not in shown
    assert b"private-native" not in shown
    assert b"after " in shown and b"tail" in shown


@pytest.mark.parametrize("payload", ['"scalar value"', "42", "true"])
def test_replay_summarizes_untyped_json_scalars(tmp_path, payload):
    transcript = tmp_path / "prefix.log"
    transcript.write_text(f"<clive>{payload}</clive>")
    output = io.StringIO()

    replay_transcript(
        transcript, color=False, pygments_style=None, stream=output
    )

    shown = output.getvalue()
    assert "session history" in shown
    assert "result" in shown.lower()
    assert shown.strip() != payload


@pytest.mark.parametrize("payload", ['"scalar value"', "42", "true"])
def test_tail_summarizes_split_untyped_json_scalars(payload):
    output = io.StringIO()
    with untrusted_replay(output) as terminal:
        terminal.feed("<clive>")
        for character in payload:
            terminal.feed(character)
        terminal.feed("</clive>")

    shown = output.getvalue()
    assert "session history" in shown
    assert "result" in shown.lower()
    assert shown.strip() != payload


def test_tail_summarizes_untyped_numeric_error():
    message = "403 failed with {repo}"
    output = io.StringIO()
    with untrusted_replay(output) as terminal:
        terminal.feed("<clive>")
        for character in message:
            terminal.feed(character)
        terminal.feed("</clive>")

    assert "session history" in output.getvalue()


def test_tail_hides_encoded_json_scalar():
    output = io.StringIO()
    with untrusted_replay(output) as terminal:
        terminal.feed('<clive>"data:image/png;base64,')
        terminal.feed('private-icon"</clive>')

    shown = output.getvalue()
    assert "private-icon" not in shown
    assert "result" in shown.lower()


@pytest.mark.parametrize("split_at", range(1, 28))
def test_tail_hides_split_inline_data_uri_and_preserves_responses(split_at):
    uri = "data:image/png;base64,private-encoded-body"
    output = io.StringIO()
    with untrusted_replay(output) as terminal:
        terminal.feed("<response>before result</response>")
        assert "before result" in output.getvalue()
        terminal.feed("<clive>connection failed: ")
        terminal.feed(uri[:split_at])
        terminal.feed(uri[split_at:])
        terminal.feed("</clive><response>after result</response>")

    shown = output.getvalue()
    assert "private-encoded-body" not in shown
    assert "data:image" not in shown
    assert "session history" in shown
    assert "after result" in shown


@pytest.mark.parametrize("mixed", [False, True])
def test_replay_hides_inline_data_uri_and_preserves_native_output(
    tmp_path, mixed
):
    artifact = tmp_path / "native.log"
    native = b"\x1b[31mcommand\xff\x1b[0m\n"
    write_output(artifact, native, kind="terminal")
    document = "<clive>connection failed: data:image/png;base64,private-icon"
    if mixed:
        document += command_output_reference(artifact)
    document += "</clive>\n<response>after result</response>\n"
    transcript = tmp_path / "prefix.log"
    transcript.write_text(document)
    output = ByteStream()

    replay_transcript(
        transcript, color=True, pygments_style=None, stream=output
    )

    shown = output.buffer.getvalue()
    assert b"session history" in shown
    assert b"private-icon" not in shown
    assert b"data:image" not in shown
    if mixed:
        assert native in shown
    assert b"after " in shown and b"result" in shown
    assert transcript.read_text() == document


def test_jsonl_rendering_hides_inline_data_uri(capsys):
    record = json.dumps({
        "role": "developer",
        "content": [
            {
                "type": "input_text",
                "text": (
                    "<clive>connection failed: "
                    "data:image/png;base64,private-icon</clive>"
                ),
            }
        ],
    })

    render_jsonl_records((record,), None)

    shown = capsys.readouterr().out
    assert "private-icon" not in shown
    assert "session history" in shown


def test_tail_summarizes_untyped_data_status():
    output = io.StringIO()
    with untrusted_replay(output) as terminal:
        terminal.feed("<clive>metadata: unavailable; data: normal end")
        terminal.feed("</clive>")

    assert "session history" in output.getvalue()


def test_tail_summarizes_untyped_error_before_structured_result():
    output = io.StringIO()
    with untrusted_replay(output) as terminal:
        terminal.feed('<clive>request failed{"icon":"private-icon"}</clive>')

    shown = output.getvalue()
    assert "session history" in shown
    assert "private-icon" not in shown


def test_tail_bounds_unfinished_data_uri_header():
    output = io.StringIO()
    with untrusted_replay(output) as terminal:
        terminal.feed("<clive>connection failed: data:")
        terminal.feed("x" * (io.DEFAULT_BUFFER_SIZE * 2))
        terminal.feed("</clive><response>after result</response>")

    shown = output.getvalue()
    assert "x" * 120 not in shown
    assert "session history" in shown
    assert "after result" in shown


def test_tail_hides_incomplete_base64_data_uri():
    output = io.StringIO()
    with untrusted_replay(output) as terminal:
        terminal.feed("<clive>failure: data:image/png;base64")
        terminal.feed("private-encoded-body</clive>")

    assert "private-encoded-body" not in output.getvalue()
    assert "session history" in output.getvalue()


def test_tail_hides_data_uri_split_across_nested_markup():
    output = io.StringIO()
    with untrusted_replay(output) as terminal:
        terminal.feed("<clive>failure: da")
        terminal.feed('<span color="#aabbcc">ta:image/png;base64,')
        terminal.feed("private-icon</span></clive>")

    assert "private-icon" not in output.getvalue()
    assert "session history" in output.getvalue()


@pytest.mark.parametrize(
    "fragment",
    [
        (
            '<clive>resource: <ref type="file" path="/tmp/file">Ends d</ref>'
            " done</clive>"
        ),
        '<clive><ref type="file" path="/tmp/file">d</ref></clive>',
        '<clive><ref type="file" path="/tmp/file">42</ref></clive>',
        '<clive><span color="#aabbcc">Ends d</span> done</clive>',
    ],
)
def test_replay_preserves_marked_link_and_style_bytes(tmp_path, fragment):
    live = io.StringIO()
    with XmlTerminalFilter(
        color=True, pygments_style=None, stream=live
    ) as terminal:
        terminal.feed(fragment)
    transcript = tmp_path / "prefix.log"
    transcript.write_text(tool_presentation_journal_message(fragment, fragment))
    replay = io.StringIO()

    replay_transcript(
        transcript, color=True, pygments_style=None, stream=replay
    )

    assert replay.getvalue() == live.getvalue()


@pytest.mark.parametrize("split_at", [1, 2, 3, 4, 5, 6, 10, 15, 21, 22, 24])
def test_tail_hides_data_uri_split_across_hyperlink_boundary(split_at):
    output = io.StringIO()
    uri = "data:image/png;base64,private-icon"
    with untrusted_replay(output, color=True) as terminal:
        terminal.feed(
            '<clive>failure: <ref type="file" path="/tmp/file">'
            + uri[:split_at]
        )
        terminal.feed("</ref>" + uri[split_at:] + "</clive>")

    shown = output.getvalue()
    assert "private-icon" not in shown
    assert "session history" in shown


def test_tail_hides_data_uri_with_bracketed_header():
    output = io.StringIO()
    with untrusted_replay(output) as terminal:
        terminal.feed("<clive>failure: data:image/png;name=")
        terminal.feed("[icon];base64,private-icon</clive>")

    assert "private-icon" not in output.getvalue()
    assert "session history" in output.getvalue()


def test_tail_bounds_large_unfinished_scalar_and_recovers():
    output = io.StringIO()
    with untrusted_replay(output) as terminal:
        terminal.feed('<clive>"' + "x" * (io.DEFAULT_BUFFER_SIZE * 2))
        terminal.feed("</clive><response>after tail</response>")

    shown = output.getvalue()
    assert "x" * 120 not in shown
    assert "session history" in shown
    assert "after tail" in shown


@pytest.mark.parametrize("metadata", ["{}", "{invalid"])
@pytest.mark.parametrize("color", [False, True])
def test_invalid_metadata_reports_error_and_continues(
    tmp_path, metadata, color
):
    path = tmp_path / "invalid.log"
    path.write_bytes(b'{"secret":"private-body"}')
    (tmp_path / ".invalid.log.metadata.json").write_text(metadata)
    output = ByteStream()

    display_xml(
        command_output_reference(path) + "<response>still usable</response>",
        color=color,
        pygments_style=None,
        base_directory=tmp_path,
        output=output,
    )

    shown = output.buffer.getvalue()
    assert b"invalid.log" in shown
    assert b"metadata" in shown.lower()
    assert b"private-body" not in shown
    assert b"still " in shown and b"usable" in shown


def test_unreadable_metadata_reports_error_and_continues(tmp_path):
    path = tmp_path / "unreadable.log"
    path.write_bytes(b'{"secret":"private-body"}')
    metadata = tmp_path / ".unreadable.log.metadata.json"
    metadata.symlink_to(metadata.name)
    output = ByteStream()

    display_xml(
        command_output_reference(path) + "<response>still usable</response>",
        color=True,
        pygments_style=None,
        base_directory=tmp_path,
        output=output,
    )

    shown = output.buffer.getvalue()
    assert b"unreadable.log" in shown
    assert b"error" in shown.lower()
    assert b"private-body" not in shown
    assert b"still " in shown and b"usable" in shown


@pytest.mark.parametrize(
    "link_kind", ["symlink", "broken", "hardlink", "dir", "fifo"]
)
@pytest.mark.parametrize("color", [False, True])
def test_forged_metadata_never_replays_unknown_artifact(
    tmp_path, link_kind, color
):
    native = tmp_path / "native.log"
    write_output(native, b"native output\n", kind="terminal")
    native_metadata = tmp_path / ".native.log.metadata.json"
    native_metadata_bytes = native_metadata.read_bytes()
    unknown = tmp_path / "unknown.log"
    payload = b'{"secret":"private-json"}\n'
    unknown.write_bytes(payload)
    forged = tmp_path / ".unknown.log.metadata.json"
    if link_kind == "symlink":
        forged.symlink_to(native_metadata)
    elif link_kind == "broken":
        forged.symlink_to(tmp_path / "missing.metadata.json")
    elif link_kind == "hardlink":
        os.link(native_metadata, forged)
    elif link_kind == "dir":
        forged.mkdir()
    else:
        os.mkfifo(forged)
    output = ByteStream()

    display_xml(
        command_output_reference(unknown) + "<response>still usable</response>",
        color=color,
        pygments_style=None,
        base_directory=tmp_path,
        output=output,
    )

    shown = output.buffer.getvalue()
    assert b"private-json" not in shown
    assert b"unknown.log" in shown
    assert b"metadata" in shown.lower()
    assert b"error" in shown.lower()
    assert b"still " in shown and b"usable" in shown
    assert unknown.read_bytes() == payload
    assert native_metadata.read_bytes() == native_metadata_bytes


def test_replay_rejects_forged_metadata_and_keeps_native_bytes(tmp_path):
    native = tmp_path / "native.log"
    native_data = b"\x1b[31mnative\xff\x1b[0m\n"
    write_output(native, native_data, kind="terminal")
    unknown = tmp_path / "unknown.log"
    payload = b'{"secret":"private-json"}\n'
    unknown.write_bytes(payload)
    (tmp_path / ".unknown.log.metadata.json").symlink_to(
        tmp_path / ".native.log.metadata.json"
    )
    document = (
        command_output_reference(unknown)
        + "\n"
        + command_output_reference(native)
        + "\n<response>after replay</response>\n"
    )
    transcript = tmp_path / "prefix.log"
    transcript.write_text(document)
    output = ByteStream()

    replay_transcript(
        transcript, color=True, pygments_style=None, stream=output
    )

    shown = output.buffer.getvalue()
    assert b"private-json" not in shown
    assert b"invalid output metadata" in shown
    assert native_data in shown
    assert b"after " in shown and b"replay" in shown
    assert unknown.read_bytes() == payload
    assert native.read_bytes() == native_data
    assert transcript.read_text() == document


@pytest.mark.parametrize(
    "link_kind", ["symlink", "broken", "hardlink", "dir", "fifo"]
)
@pytest.mark.parametrize("color", [False, True])
def test_invalid_provenance_marker_never_replays_artifact(
    tmp_path, link_kind, color
):
    path = tmp_path / "output.log"
    payload = b'{"secret":"private-json"}\n'
    write_output(path, payload, kind="terminal")
    foreign = tmp_path / "foreign.json"
    foreign.write_text('{"output_kind":"unknown"}')
    marker = tmp_path / ".output.log.provenance-invalidated.json"
    if link_kind == "symlink":
        marker.symlink_to(foreign)
    elif link_kind == "broken":
        marker.symlink_to(tmp_path / "missing.json")
    elif link_kind == "hardlink":
        os.link(foreign, marker)
    elif link_kind == "dir":
        marker.mkdir()
    else:
        os.mkfifo(marker)
    output = ByteStream()

    display_xml(
        command_output_reference(path) + "<response>still usable</response>",
        color=color,
        pygments_style=None,
        base_directory=tmp_path,
        output=output,
    )

    shown = output.buffer.getvalue()
    assert b"private-json" not in shown
    assert b"output.log" in shown
    assert b"provenance" in shown.lower()
    assert b"error" in shown.lower()
    assert b"still " in shown and b"usable" in shown
    assert path.read_bytes() == payload
    assert foreign.read_text() == '{"output_kind":"unknown"}'


def test_missing_and_escaping_artifacts_report_without_leaking(tmp_path):
    outside = tmp_path.parent / "unknown-artifact-outside.log"
    outside.write_bytes(b'{"secret":"outside-body"}')
    output = ByteStream()

    display_xml(
        '<command-output path="missing.log"/>'
        '<command-output path="../unknown-artifact-outside.log"/>'
        "<response>still usable</response>",
        color=True,
        pygments_style=None,
        base_directory=tmp_path,
        output=output,
    )

    shown = output.buffer.getvalue()
    assert b"missing.log" in shown
    assert b"unavailable" in shown
    assert b"outside-body" not in shown
    assert b"still " in shown and b"usable" in shown


def test_no_color_reference_hides_structured_path(tmp_path):
    output = io.StringIO()

    display_xml(
        '<command-output path="{&quot;secret&quot;:&quot;private&quot;}"/>',
        color=False,
        pygments_style=None,
        base_directory=tmp_path,
        output=output,
    )

    assert "command output" in output.getvalue()
    assert "private" not in output.getvalue()
