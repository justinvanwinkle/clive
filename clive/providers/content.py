import base64
from pathlib import Path

from clive.constants import SUPPORTED_IMAGE_MIMES


def replay_output_item(item):
    return {key: value for key, value in item.items() if key != "id"}


def responses_input(items):
    """Convert path-backed image parts only at the HTTP request boundary."""
    converted = []
    for item in items:
        kind = item.get("type", "message")
        if kind == "function_call_output" and isinstance(item["output"], list):
            converted.append({
                **item,
                "output": _convert_image_parts(item["output"]),
            })
            continue
        if kind != "message":
            converted.append(item)
            continue
        converted.append({
            **item,
            "content": _convert_image_parts(item["content"]),
        })
    return converted


def _convert_image_parts(parts):
    converted = []
    for part in parts:
        if part["type"] == "input_image":
            part = {"type": "input_image", "image_url": image_data_url(part)}
        converted.append(part)
    return converted


def image_data_url(part):
    mime, data = encoded_image(part)
    return f"data:{mime};base64,{data}"


def encoded_image(part):
    mime = part["mime"]
    if mime not in SUPPORTED_IMAGE_MIMES:
        message = f"unsupported image MIME type: {mime!r}"
        raise ValueError(message)
    path = Path(part["image_path"])
    if not path.is_absolute():
        message = "image_path must be absolute"
        raise ValueError(message)
    data = path.read_bytes()
    if not data:
        message = f"image file is empty: {path}"
        raise ValueError(message)
    return mime, base64.b64encode(data).decode("ascii")
