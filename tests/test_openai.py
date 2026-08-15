import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler
from http.server import ThreadingHTTPServer

from clive.codex import Codex


class CodexResponsesTest(unittest.TestCase):
    def test_stream_response_sends_session_id_and_yields_deltas(self):
        received = {}

        class Credentials:
            access_token = "token"
            account_id = "account"

        class FakeAuth:
            def valid_credentials(self):
                return Credentials()

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers["Content-Length"])
                received["headers"] = dict(self.headers)
                received["payload"] = json.loads(self.rfile.read(length))
                body = (
                    b'data: {"type":"response.output_text.delta",'
                    b'"delta":"hello"}\n\n'
                    b'data: {"type":"response.output_text.delta",'
                    b'"delta":" world"}\n\n'
                    b'data: {"type":"response.completed","response":{}}\n\n'
                )
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            endpoint = f"http://127.0.0.1:{server.server_port}/responses"
            client = Codex(
                FakeAuth(),
                {
                    "endpoint": endpoint,
                    "model": "test-model",
                    "originator": "clive",
                },
                "system prompt",
                "ABCDEFGH",
            )

            deltas = list(client.stream_response("hello?"))
        finally:
            server.shutdown()
            thread.join()
            server.server_close()

        self.assertEqual(deltas, ["hello", " world"])
        self.assertEqual(
            received["payload"],
            {
                "model": "test-model",
                "instructions": "system prompt",
                "input": [
                    {
                        "role": "user",
                        "content": [{"type": "input_text", "text": "hello?"}],
                    }
                ],
                "store": False,
                "stream": True,
            },
        )
        received_headers = received["headers"]
        self.assertIsInstance(received_headers, dict)
        assert isinstance(received_headers, dict)
        headers = {
            name.lower(): value for name, value in received_headers.items()
        }
        self.assertEqual(headers["authorization"], "Bearer token")
        self.assertEqual(headers["session_id"], "ABCDEFGH")


if __name__ == "__main__":
    unittest.main()
