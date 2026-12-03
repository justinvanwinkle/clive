import json
import sys
import threading
from pathlib import Path

from tests.modes.fake_lsp_server import read_message
from tests.modes.fake_lsp_server import reply
from tests.modes.fake_lsp_server import send


def main():
    journal = Path(sys.argv[1])
    mode = sys.argv[2]
    stdin = sys.stdin.buffer
    stdout = sys.stdout.buffer
    while message := read_message(stdin):
        with journal.open("a") as output:
            output.write(json.dumps(message) + "\n")
        method = message.get("method")
        if method == "initialize":
            hover = not (
                mode.startswith("shrink")
                and journal.read_text().count('"initialize"') > 1
            )
            if hover and mode == "shrink-options":
                hover = {}
            reply(
                stdout,
                message["id"],
                {
                    "capabilities": {
                        "definitionProvider": True,
                        "hoverProvider": hover,
                        "positionEncoding": "utf-8"
                        if mode == "utf8"
                        else "utf-16",
                    }
                },
            )
        elif mode == "hang" and method in {
            "textDocument/hover",
            "textDocument/diagnostic",
        }:
            while True:
                send(
                    stdout,
                    {
                        "jsonrpc": "2.0",
                        "method": "window/logMessage",
                        "params": {"type": 3, "message": "still alive"},
                    },
                )
                threading.Event().wait(0.01)
        elif method == "textDocument/definition":
            if mode == "apply":
                send(
                    stdout,
                    {
                        "jsonrpc": "2.0",
                        "id": "apply",
                        "method": "workspace/applyEdit",
                        "params": {"edit": {"changes": {}}},
                    },
                )
            reply(stdout, message["id"], [message["params"]])
        elif method == "textDocument/hover":
            reply(stdout, message["id"], {"contents": "hello"})
        elif method == "textDocument/diagnostic":
            reply(stdout, message["id"], {"items": []})
        elif method == "test/crash":
            return


if __name__ == "__main__":
    main()
