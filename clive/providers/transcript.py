from xml.sax.saxutils import escape

_REPLACEMENT_CHARACTER = chr(0xFFFD)
_RESPONSE_ELEMENT = "response"
_REASONING_ELEMENT = "reasoning"


def legal_xml_text(text):
    characters = []
    for character in text:
        if _is_xml_character(ord(character)):
            characters.append(character)
        else:
            characters.append(_REPLACEMENT_CHARACTER)
    return "".join(characters)


def _is_xml_character(code):
    # The XML 1.0 Char production. Expat rejects everything else, including
    # the lone surrogates JSON decoding produces from an unpaired escape.
    if code < 0x20:
        return code in (0x09, 0x0A, 0x0D)
    return not (0xD800 <= code <= 0xDFFF or code in (0xFFFE, 0xFFFF))


# Session consumers format raw provider events as legal XML. Only one
# response or reasoning element is open at a time.
class TranscriptWriter:
    def __init__(self):
        self._open_element = None

    def format(self, event):
        kind = event["type"]
        if kind == "text":
            return self._write(_RESPONSE_ELEMENT, event["text"])
        if kind == "reasoning":
            return self._write(_REASONING_ELEMENT, event["text"])
        if kind == "content_end":
            return self.close()
        if kind == "notice":
            text = escape(legal_xml_text(event["text"]))
            return f"{self.close()}<clive>{text}</clive>\n"
        message = f"unsupported provider event: {kind!r}"
        raise ValueError(message)

    def close(self):
        if self._open_element is None:
            return ""
        closing = f"</{self._open_element}>\n"
        self._open_element = None
        return closing

    def _write(self, element, delta):
        if not delta:
            return ""
        opening = ""
        if self._open_element != element:
            opening = f"{self.close()}<{element}>"
            self._open_element = element
        return opening + escape(legal_xml_text(delta))
