"""Hand-written fake LSP server for the Python mode tests.

Speaks Content-Length framed JSON-RPC over stdio like ty's language
server. Every received message is appended to the journal file named by
argv[1] so tests can assert on the exact protocol traffic. argv[2]
selects the diagnostics behavior:

- "pull": textDocument/diagnostic requests return one diagnostic item.
- "push": diagnostic requests return null, and every didOpen triggers a
  textDocument/publishDiagnostics notification instead.
- "status_pull": initialized triggers a quiescent server-status notification,
  then diagnostic requests behave like "pull".
- "status_push": initialized triggers a quiescent server-status notification,
  then every didOpen publishes diagnostics like "push".
- "crash": the process exits without replying to any diagnostic request.
- "crash_once": the first diagnostic request ever made against the
  journal crashes the process (a sentinel file records that it
  happened); a relaunched server then behaves like "pull".
- "wedge": diagnostic requests are read but never answered.
- "wedge_shutdown": behaves like "pull" but never answers shutdown.

After answering initialize, the server sends a workspace/configuration
request for argv[3] items (default 1) so tests can verify the client
answers server-to-client requests. Like ty, it treats a reply whose
result is not one entry per requested item as fatal and exits.
"""

import json
import sys
from pathlib import Path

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


def handle(stdout, message, mode, sentinel, configuration_items):
    method = message.get("method")
    if method is None and message.get("id") == CONFIGURATION_REQUEST_ID:
        result = message.get("result")
        if not isinstance(result, list) or len(result) != configuration_items:
            sys.exit(1)
    elif method == "initialize":
        reply(stdout, message["id"], {"capabilities": {}})
        send(
            stdout,
            {
                "jsonrpc": "2.0",
                "id": CONFIGURATION_REQUEST_ID,
                "method": "workspace/configuration",
                "params": {"items": [{"section": "ty"}] * configuration_items},
            },
        )
    elif method == "initialized" and mode in {"status_pull", "status_push"}:
        send(
            stdout,
            {
                "jsonrpc": "2.0",
                "method": "experimental/serverStatus",
                "params": {"health": "ok", "quiescent": True},
            },
        )
    elif method in {
        "textDocument/didOpen",
        "textDocument/didChange",
    } and mode in {"push", "status_push"}:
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
        if mode == "crash":
            sys.exit(1)
        if mode == "crash_once" and not sentinel.exists():
            sentinel.touch()
            sys.exit(1)
        if mode == "wedge":
            return
        if mode in {"push", "status_push"}:
            reply(stdout, message["id"], None)
        else:
            reply(
                stdout, message["id"], {"kind": "full", "items": [DIAGNOSTIC]}
            )
    elif method == "shutdown" and mode != "wedge_shutdown":
        reply(stdout, message["id"], None)


def main():
    journal_path = sys.argv[1]
    mode = sys.argv[2]
    configuration_items = int(sys.argv[3]) if len(sys.argv) > 3 else 1
    sentinel = Path(f"{journal_path}.crashed")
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
            handle(stdout, message, mode, sentinel, configuration_items)


if __name__ == "__main__":
    main()
