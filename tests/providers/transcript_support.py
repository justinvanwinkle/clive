import json

# Every character a shell answer uses that raw XML cannot hold.
SHELL_TEXT = "sudo tee /etc/x > /dev/null <<'EOF' && echo \"a\" & <b>"
ESCAPED_SHELL_TEXT = (
    "sudo tee /etc/x &gt; /dev/null &lt;&lt;'EOF' &amp;&amp; "
    'echo "a" &amp; &lt;b&gt;'
)


def event(value):
    return f"data: {json.dumps(value)}\n\n".encode()


def chunks_before_failure(stream):
    chunks = []
    while True:
        try:
            chunk = next(stream)
        except StopIteration:
            message = "stream completed instead of failing"
            raise AssertionError(message) from None
        except Exception as error:
            return chunks, error
        chunks.append(chunk)


def drain(stream):
    chunks = []
    while True:
        try:
            chunks.append(next(stream))
        except StopIteration as stopped:
            return chunks, stopped.value
