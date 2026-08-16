"""Hand-written fake LSP server for the Python mode tests.

Speaks Content-Length framed JSON-RPC over stdio like ty's language
server. Every received message is appended to the journal file named by
argv[1] so tests can assert on the exact protocol traffic. argv[2]
selects the diagnostics behavior:

- "pull": textDocument/diagnostic requests return one diagnostic item.
- "push": diagnostic requests return null, and every didOpen triggers a
  textDocument/publishDiagnostics notification instead.

After answering initialize, the server sends a workspace/configuration
request so tests can verify the client answers server-to-client
requests.
"""

import json
import sys

DIAGNOSTIC = {
    "range": {
        "start": {"line": 0, "character": 0},
        "end": {"line": 0, "character": 4},
    },
    "severity": 2,
    "code": "fake-warning",
    "message": "fake diagnostic",
}
CONFIGURATION_REQUEST_ID = 1000


def read_message(stdin):
    length = None
    while True:
        line = stdin.readline()
        if not line:
            return None
        if line == b"\r\n":
            break
        name, _, value = line.decode("ascii").partition(":")
        if name.lower() == "content-length":
            length = int(value.strip())
    return json.loads(stdin.read(length))


def send(stdout, message):
    body = json.dumps(message).encode()
    stdout.write(f"Content-Length: {len(body)}\r\n\r\n".encode())
    stdout.write(body)
    stdout.flush()


def reply(stdout, request_id, result):
    send(stdout, {"jsonrpc": "2.0", "id": request_id, "result": result})


def handle(stdout, message, mode):
    method = message.get("method")
    if method == "initialize":
        reply(stdout, message["id"], {"capabilities": {}})
        send(
            stdout,
            {
                "jsonrpc": "2.0",
                "id": CONFIGURATION_REQUEST_ID,
                "method": "workspace/configuration",
                "params": {"items": [{"section": "ty"}]},
            },
        )
    elif method == "textDocument/didOpen" and mode == "push":
        uri = message["params"]["textDocument"]["uri"]
        send(
            stdout,
            {
                "jsonrpc": "2.0",
                "method": "textDocument/publishDiagnostics",
                "params": {"uri": uri, "diagnostics": [DIAGNOSTIC]},
            },
        )
    elif method == "textDocument/diagnostic":
        if mode == "pull":
            reply(
                stdout, message["id"], {"kind": "full", "items": [DIAGNOSTIC]}
            )
        else:
            reply(stdout, message["id"], None)
    elif method == "shutdown":
        reply(stdout, message["id"], None)


def main():
    journal_path = sys.argv[1]
    mode = sys.argv[2]
    stdin = sys.stdin.buffer
    stdout = sys.stdout.buffer
    with open(journal_path, "a", encoding="utf-8") as journal:
        while True:
            message = read_message(stdin)
            if message is None:
                return
            journal.write(json.dumps(message) + "\n")
            journal.flush()
            if message.get("method") == "exit":
                return
            handle(stdout, message, mode)


if __name__ == "__main__":
    main()
