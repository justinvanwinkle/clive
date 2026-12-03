import re
from pathlib import Path
from xml.sax.saxutils import escape
from xml.sax.saxutils import quoteattr

from clive.constants import COMMAND_OUTPUT_DIRECTORY
from clive.constants import OUTPUT_KIND_TEXT
from clive.output_artifacts import capture_output
from clive.output_artifacts import read_output_metadata
from clive.terminal.paste import inline_paste_text

_PASTED_REFERENCE = re.compile(r"\[pasted ([A-Za-z0-9_][A-Za-z0-9._-]*)\]")


def submitted_content(text, session_directory, paste_config=None):
    """Resolve explicit artifact references in their draft positions."""
    directory = (Path(session_directory) / COMMAND_OUTPUT_DIRECTORY).resolve()
    parts = []
    fragment = "<user>"
    pending_text = "<user>"
    position = 0
    for match in _PASTED_REFERENCE.finditer(text):
        path = (directory / match[1]).resolve()
        if path.parent != directory:
            message = "pasted reference leaves the command-output directory"
            raise ValueError(message)
        if paste_config is None:
            metadata = read_output_metadata(path)
            data = None
        else:
            capture = capture_output(
                path,
                kinds=(OUTPUT_KIND_TEXT,),
                prefix=paste_config.inline_max_bytes + 1,
            )
            metadata = capture.metadata
            data = None if capture.changed else capture.data
        before = escape(text[position : match.start()])
        reference = (
            f'<ref type="file" path={quoteattr(str(path))}>'
            f"{escape(match[0])}</ref>"
        )
        if data is not None and paste_config is not None:
            content = inline_paste_text(data, paste_config)
            if content is not None:
                reference += (
                    f"<pasted_text filename={quoteattr(path.name)}>"
                    f"{escape(content)}</pasted_text>"
                )
        fragment += before + reference
        pending_text += before + reference
        mime = metadata.get("mime", "application/octet-stream")
        if mime.startswith("image/"):
            parts.append({"type": "input_text", "text": pending_text})
            parts.append({
                "type": "input_image",
                "image_path": str(path),
                "mime": mime,
            })
            pending_text = ""
        position = match.end()
    tail = escape(text[position:]) + "</user>"
    parts.append({"type": "input_text", "text": pending_text + tail})
    return {"role": "user", "content": parts}, fragment + tail
