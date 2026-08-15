import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler
from http.server import ThreadingHTTPServer

from clive.openai import ResponsesClient


class ResponsesClientTest(unittest.TestCase):
    def test_stream_text_sends_response_request_and_yields_deltas(self):
        received = {}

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
            client = ResponsesClient(
                endpoint, {"Authorization": "Bearer token"}
            )

            deltas = list(
                client.stream_text(
                    model="test-model",
                    instructions="system prompt",
                    prompt="hello?",
                )
            )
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
        headers = received["headers"]
        self.assertIsInstance(headers, dict)
        assert isinstance(headers, dict)
        self.assertEqual(headers["Authorization"], "Bearer token")


if __name__ == "__main__":
    unittest.main()
