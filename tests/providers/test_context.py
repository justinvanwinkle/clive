import re
from copy import deepcopy

import pytest

from clive.providers.anthropic import _messages
from clive.providers.context import portable_context
from clive.providers.general import _chat_messages


def test_portable_context_preserves_text_roles_and_detaches_metadata():
    source = [
        {
            "type": "message",
            "id": "vendor-id",
            "status": "completed",
            "phase": "final",
            "role": role,
            "content": [{"type": kind, "text": "evidence", "annotations": []}],
        }
        for role, kind in (
            ("user", "input_text"),
            ("developer", "input_text"),
            ("assistant", "output_text"),
        )
    ]
    before = deepcopy(source)

    result = portable_context(source)

    assert result == [
        {
            "type": "message",
            "role": role,
            "content": [{"type": kind, "text": "evidence"}],
        }
        for role, kind in (
            ("user", "input_text"),
            ("developer", "input_text"),
            ("assistant", "output_text"),
        )
    ]
    result[0]["content"][0]["text"] = "changed"
    assert source == before


def test_public_reasoning_summary_is_labeled_and_opaque_state_is_dropped():
    source = [
        {
            "type": "reasoning",
            "id": "rs_vendor",
            "encrypted_content": "opaque-private-state",
            "summary": [
                {"type": "summary_text", "text": "Checked the caller."},
                {"type": "summary_text", "text": "Need boundary tests."},
            ],
        },
        {"type": "reasoning", "encrypted_content": "opaque", "summary": []},
    ]

    assert portable_context(source) == [
        {
            "type": "message",
            "role": "assistant",
            "content": [
                {
                    "type": "output_text",
                    "text": (
                        "Prior assistant reasoning summary:\n"
                        "Checked the caller.\nNeed boundary tests."
                    ),
                }
            ],
        }
    ]


def call(identifier, name="read"):
    return {
        "type": "function_call",
        "call_id": identifier,
        "name": name,
        "arguments": '{"path":"a.txt"}',
        "id": "vendor-item",
        "status": "completed",
    }


def output(identifier, text="file evidence"):
    return {
        "type": "function_call_output",
        "call_id": identifier,
        "output": text,
    }


def test_tool_ids_are_portable_unique_and_results_keep_their_associations():
    identifiers = ["space id", "space/id", "x" * 200, "Unicode-π"]
    source = [call(identifier) for identifier in identifiers]
    source.extend(output(identifier, identifier) for identifier in identifiers)
    before = deepcopy(source)

    result = portable_context(source)

    ids = [item["call_id"] for item in result[:4]]
    assert len(set(ids)) == 4
    assert all(re.fullmatch(r"[A-Za-z0-9_-]{1,64}", value) for value in ids)
    assert [item["call_id"] for item in result[4:]] == ids
    assert [item["output"] for item in result[4:]] == identifiers
    assert result == portable_context(source)
    assert source == before
    assert all("id" not in item and "status" not in item for item in result)


def test_sequential_reuse_of_original_call_id_gets_distinct_pairs():
    result = portable_context([
        call("same"),
        output("same", "one"),
        call("same"),
        output("same", "two"),
    ])

    assert result[0]["call_id"] == result[1]["call_id"]
    assert result[2]["call_id"] == result[3]["call_id"]
    assert result[0]["call_id"] != result[2]["call_id"]


@pytest.mark.parametrize(
    "source",
    [
        [call("same"), call("same"), output("same")],
        [output("missing")],
        [call("missing-result")],
        [call("same"), output("same"), output("same")],
    ],
)
def test_ambiguous_or_incomplete_tool_pairs_fail_explicitly(source):
    with pytest.raises(ValueError, match="tool call"):
        portable_context(source)


def test_adapter_translations_preserve_portable_tool_exchange():
    source = [
        {"role": "user", "content": [{"type": "input_text", "text": "read"}]},
        call("vendor/id"),
        output("vendor/id"),
        {
            "role": "assistant",
            "content": [{"type": "output_text", "text": "done"}],
        },
    ]
    result = portable_context(source)
    identifier = result[1]["call_id"]

    assert _messages(result)[0] == [
        {"role": "user", "content": [{"type": "text", "text": "read"}]},
        {
            "role": "assistant",
            "content": [
                {
                    "type": "tool_use",
                    "id": identifier,
                    "name": "read",
                    "input": {"path": "a.txt"},
                }
            ],
        },
        {
            "role": "user",
            "content": [
                {
                    "type": "tool_result",
                    "tool_use_id": identifier,
                    "content": "file evidence",
                }
            ],
        },
        {"role": "assistant", "content": [{"type": "text", "text": "done"}]},
    ]
    assert _chat_messages(result, "system") == [
        {"role": "system", "content": "system"},
        {"role": "user", "content": "read"},
        {
            "role": "assistant",
            "tool_calls": [
                {
                    "id": identifier,
                    "type": "function",
                    "function": {
                        "name": "read",
                        "arguments": '{"path":"a.txt"}',
                    },
                }
            ],
        },
        {
            "role": "tool",
            "tool_call_id": identifier,
            "content": "file evidence",
        },
        {"role": "assistant", "content": "done"},
    ]


@pytest.mark.parametrize(
    "source",
    [
        [{"type": "unknown", "text": "must not disappear"}],
        [{"role": "system", "content": []}],
        [{"role": "user", "content": [{"type": "input_image"}]}],
        [{"role": "user", "content": [{"type": "input_text", "text": 7}]}],
        [{"type": "reasoning", "summary": [{"type": "unknown"}]}],
        [{"type": "reasoning", "content": [{"type": "unknown"}]}],
        [call("id"), {**output("id"), "output": [{"type": "image"}]}],
    ],
)
def test_unsupported_visible_data_is_not_silently_discarded(source):
    with pytest.raises((ValueError, TypeError)):
        portable_context(source)


def test_empty_messages_are_omitted_without_losing_nonempty_text():
    assert portable_context([
        {"role": "user", "content": []},
        {
            "role": "user",
            "content": [
                {"type": "input_text", "text": ""},
                {"type": "input_text", "text": "keep"},
            ],
        },
    ]) == [
        {
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": "keep"}],
        }
    ]


def test_refusal_text_is_preserved_as_assistant_text():
    result = portable_context([
        {
            "role": "assistant",
            "content": [{"type": "refusal", "refusal": "Cannot do that."}],
        }
    ])

    assert result[0]["content"] == [
        {"type": "output_text", "text": "Cannot do that."}
    ]


def test_empty_context_is_valid():
    assert portable_context([]) == []
