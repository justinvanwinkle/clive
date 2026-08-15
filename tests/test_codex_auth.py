import base64
import json
import stat
import tempfile
import threading
import unittest
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs
from urllib.parse import urlencode
from urllib.parse import urlsplit

from clive.codex_auth import CodexAuth
from clive.codex_auth import Credentials
from clive.codex_auth import CredentialStore


def jwt(claims):
    payload = (
        base64
        .urlsafe_b64encode(json.dumps(claims).encode())
        .decode()
        .rstrip("=")
    )
    return f"header.{payload}.signature"


class CredentialStoreTest(unittest.TestCase):
    def test_save_round_trips_with_owner_only_permissions(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "clive" / "auth.json"
            store = CredentialStore(path)
            credentials = Credentials("access", "refresh", "account", 123.0)

            store.save(credentials)

            self.assertEqual(store.load(), credentials)
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(path.parent.stat().st_mode), 0o700)


class CodexAuthTest(unittest.TestCase):
    def test_browser_authorization_exchanges_and_stores_credentials(self):
        requests = []
        authorization_urls = []
        callback_threads = []
        token = jwt({
            "https://api.openai.com/auth": {"chatgpt_account_id": "acct-1"}
        })

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers["Content-Length"])
                body = self.rfile.read(length)
                if self.path == "/oauth/token":
                    requests.append((self.path, parse_qs(body.decode())))
                    self._json({
                        "id_token": token,
                        "access_token": "access-1",
                        "refresh_token": "refresh-1",
                        "expires_in": 3600,
                    })
                    return
                self.send_error(404)

            def _json(self, value):
                body = json.dumps(value).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format, *args):
                pass

        def visit(authorization_url):
            authorization_urls.append(authorization_url)
            parameters = parse_qs(urlsplit(authorization_url).query)
            redirect = urlsplit(parameters["redirect_uri"][0])
            callback_query = urlencode({
                "code": "code-1",
                "state": parameters["state"][0],
            })

            def send_callback():
                connection = HTTPConnection(redirect.hostname, redirect.port)
                connection.request("GET", f"{redirect.path}?{callback_query}")
                response = connection.getresponse()
                response.read()
                connection.close()

            thread = threading.Thread(target=send_callback)
            callback_threads.append(thread)
            thread.start()

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            with tempfile.TemporaryDirectory() as directory:
                store = CredentialStore(Path(directory) / "auth.json")
                issuer = f"http://127.0.0.1:{server.server_port}"
                auth = CodexAuth(
                    store,
                    {
                        "issuer": issuer,
                        "client_id": "client-1",
                        "callback_port": 0,
                        "originator": "opencode",
                        "scope": "openid profile email offline_access",
                        "login_timeout_seconds": 300,
                        "refresh_margin_seconds": 60,
                    },
                )

                credentials = auth.login(visit)

                self.assertEqual(credentials.access_token, "access-1")
                self.assertEqual(credentials.account_id, "acct-1")
                self.assertEqual(store.load(), credentials)
        finally:
            for callback_thread in callback_threads:
                callback_thread.join()
            server.shutdown()
            thread.join()
            server.server_close()

        authorization_parameters = parse_qs(
            urlsplit(authorization_urls[0]).query
        )
        self.assertEqual(authorization_parameters["client_id"], ["client-1"])
        self.assertEqual(
            authorization_parameters["code_challenge_method"], ["S256"]
        )
        self.assertRegex(
            authorization_parameters["redirect_uri"][0],
            r"^http://localhost:\d+/auth/callback$",
        )
        self.assertEqual(authorization_parameters["originator"], ["opencode"])
        token_fields = requests[0][1]
        self.assertIsInstance(token_fields, dict)
        assert isinstance(token_fields, dict)
        self.assertEqual(token_fields["grant_type"], ["authorization_code"])
        self.assertEqual(
            token_fields["redirect_uri"],
            authorization_parameters["redirect_uri"],
        )


if __name__ == "__main__":
    unittest.main()
