from copy import deepcopy


def portable_context(items, *, preserve_call_ids=False, allow_images=False):
    """Detach history for another provider, excluding opaque state.

    Live switches preserve tool IDs because retention still addresses them.
    They also allow Clive's image blocks, unlike text-only subagent seeds.
    """
    result = []
    pending = {}
    for index, item in enumerate(items):
        kind = item.get("type", "message")
        if kind == "message":
            message = _message(item, allow_images=allow_images)
            if message["content"]:
                result.append(message)
        elif kind == "reasoning":
            result.extend(_reasoning_messages(item))
        elif kind == "function_call":
            original = _text(item, "call_id")
            if not original or original in pending:
                message = "ambiguous or empty inherited tool call ID"
                raise ValueError(message)
            # Assign by occurrence rather than scrubbing: distinct vendor IDs
            # can scrub to the same string, and later turns can reuse an ID.
            identifier = original if preserve_call_ids else f"call_{index}"
            pending[original] = identifier
            result.append({
                "type": kind,
                "call_id": identifier,
                "name": _text(item, "name"),
                "arguments": _text(item, "arguments"),
            })
        elif kind == "function_call_output":
            original = _text(item, "call_id")
            if original not in pending:
                message = "inherited tool call result has no matching call"
                raise ValueError(message)
            output = item["output"]
            if isinstance(output, list):
                if not allow_images:
                    message = "inherited tool image requires image context"
                    raise ValueError(message)
                output = _portable_tool_output(output)
            else:
                output = _text(item, "output")
            result.append({
                "type": kind,
                "call_id": pending.pop(original),
                "output": output,
            })
        else:
            message = f"unsupported inherited conversation item: {kind!r}"
            raise ValueError(message)
    if pending:
        message = "inherited tool call has no matching result"
        raise ValueError(message)
    return result


def _message(item, *, allow_images):
    role = item["role"]
    if role not in {"user", "developer", "assistant"}:
        message = f"unsupported inherited conversation role: {role!r}"
        raise ValueError(message)
    kind = "output_text" if role == "assistant" else "input_text"
    content = []
    for part in item["content"]:
        part_kind = part.get("type")
        if part_kind == "input_image" and allow_images and role == "user":
            content.append(deepcopy(part))
            continue
        if part_kind in {"input_text", "output_text"}:
            text = _text(part, "text")
        elif part_kind == "refusal" and role == "assistant":
            text = _text(part, "refusal")
        else:
            message = f"unsupported inherited message content: {part_kind!r}"
            raise ValueError(message)
        # Anthropic rejects empty text blocks; they carry no visible content.
        if text:
            content.append({"type": kind, "text": text})
    return {"type": "message", "role": role, "content": content}


def _reasoning_messages(item):
    messages = []
    for field, kind, label in (
        ("summary", "summary_text", "Prior assistant reasoning summary"),
        ("content", "reasoning_text", "Prior assistant reasoning text"),
    ):
        texts = []
        for part in item.get(field, ()):
            if part.get("type") != kind:
                message = "unsupported inherited reasoning content"
                raise ValueError(message)
            text = _text(part, "text")
            if text:
                texts.append(text)
        if texts:
            messages.append({
                "type": "message",
                "role": "assistant",
                "content": [
                    {
                        "type": "output_text",
                        "text": label + ":\n" + "\n".join(texts),
                    }
                ],
            })
    return messages


def _text(item, field):
    value = item[field]
    if not isinstance(value, str):
        message = f"inherited {field} must be text"
        raise TypeError(message)
    return value


def _portable_tool_output(parts):
    content = []
    for part in parts:
        if not isinstance(part, dict):
            message = "inherited tool content must be an object"
            raise TypeError(message)
        if part.get("type") == "input_image":
            if not isinstance(part.get("image_path"), str) or not isinstance(
                part.get("mime"), str
            ):
                message = "inherited tool image needs path and MIME type"
                raise TypeError(message)
            content.append({
                "type": "input_image",
                "image_path": part["image_path"],
                "mime": part["mime"],
            })
        elif part.get("type") == "input_text":
            content.append({"type": "input_text", "text": _text(part, "text")})
        else:
            message = "unsupported inherited tool content"
            raise ValueError(message)
    if not any(part["type"] == "input_image" for part in content):
        message = "inherited tool output has no image"
        raise ValueError(message)
    return content
