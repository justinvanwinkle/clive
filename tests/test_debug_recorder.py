import json

from clive.debug_recorder import RequestRecorder


def _entries(directory):
    index = directory / "requests.jsonl"
    return [
        json.loads(line)
        for line in index.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def _request(system, messages):
    return {
        "model": "test-model",
        "system": [{"type": "text", "text": system}],
        "messages": messages,
    }


def _user(text):
    return {"role": "user", "content": [{"type": "text", "text": text}]}


def test_recorder_names_the_first_changed_chunk(tmp_path):
    recorder = RequestRecorder(tmp_path, record_bodies=False)
    recorder.record(
        transport="https://example.test/v1/messages",
        payload=_request("stable", [_user("one"), _user("two")]),
    )
    recorder.record(
        transport="https://example.test/v1/messages",
        payload=_request("stable", [_user("one"), _user("changed")]),
    )

    first, second = _entries(tmp_path)
    assert first["first_change"] is None
    assert second["first_change"] == "messages/1/content/0/text"
    assert second["stable_chars"] == len("test-model") + len("text") * 3 + (
        len("stable") + len("user") * 2 + len("one")
    )


def test_recorder_reports_an_unchanged_prefix_when_only_appending(tmp_path):
    recorder = RequestRecorder(tmp_path, record_bodies=False)
    recorder.record(transport="cli", payload=_request("stable", [_user("one")]))
    recorder.record(
        transport="cli",
        payload=_request("stable", [_user("one"), _user("two")]),
    )

    _, second = _entries(tmp_path)
    assert second["first_change"] is None
    assert second["stable_chunks"] == second["previous_chunks"]
    assert second["chunks"] > second["previous_chunks"]


def test_recorder_compares_each_transport_separately(tmp_path):
    recorder = RequestRecorder(tmp_path, record_bodies=False)
    recorder.record(transport="a", payload=_request("a", [_user("one")]))
    recorder.record(transport="b", payload=_request("b", [_user("other")]))
    recorder.record(transport="a", payload=_request("a", [_user("one")]))

    entries = _entries(tmp_path)
    assert [entry["sequence"] for entry in entries] == [1, 2, 3]
    # The b request between them must not count as a's previous request.
    assert entries[1]["previous_chunks"] == 0
    assert entries[2]["first_change"] is None
    assert entries[2]["stable_chunks"] == entries[2]["chunks"]


def test_recorder_records_breakpoint_positions(tmp_path):
    recorder = RequestRecorder(tmp_path, record_bodies=False)
    payload = _request("stable", [_user("one"), _user("two")])
    payload["system"][0]["cache_control"] = {"type": "ephemeral"}
    payload["messages"][1]["content"][0]["cache_control"] = {
        "type": "ephemeral"
    }
    recorder.record(transport="a", payload=payload)

    (entry,) = _entries(tmp_path)
    assert entry["breakpoints"] == ["system/0", "messages/1/content/0"]


def test_recorder_writes_the_exact_body_when_enabled(tmp_path):
    recorder = RequestRecorder(tmp_path, record_bodies=True)
    payload = _request("stable", [_user("one")])
    recorder.record(transport="a", payload=payload)

    (entry,) = _entries(tmp_path)
    assert entry["body"] == "bodies/000001.json"
    recorded = json.loads((tmp_path / entry["body"]).read_text())
    assert recorded == payload


def test_recorder_omits_bodies_when_disabled(tmp_path):
    recorder = RequestRecorder(tmp_path, record_bodies=False)
    recorder.record(transport="a", payload=_request("stable", [_user("one")]))

    (entry,) = _entries(tmp_path)
    assert "body" not in entry
    assert not (tmp_path / "bodies").exists()


def test_recorder_redacts_credential_headers(tmp_path):
    recorder = RequestRecorder(tmp_path, record_bodies=False)
    recorder.record(
        transport="a",
        payload=_request("stable", [_user("one")]),
        headers={
            "X-Api-Key": "secret-value",
            "Authorization": "Bearer token",
            "anthropic-version": "2023-06-01",
        },
    )

    (entry,) = _entries(tmp_path)
    assert entry["headers"]["anthropic-version"] == "2023-06-01"
    assert "secret-value" not in json.dumps(entry)
    assert "Bearer token" not in json.dumps(entry)
    assert entry["headers"]["x-api-key"] == "<redacted 12 chars>"
