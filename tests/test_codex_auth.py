import base64
import json
import stat
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs

from clive.codex_auth import CodexAuth
from clive.codex_auth import Credentials
from clive.codex_auth import CredentialStore


def jwt(claims: dict[str, object]) -> str:
    payload = (
        base64
        .urlsafe_b64encode(json.dumps(claims).encode())
        .decode()
        .rstrip("=")
    )
    return f"header.{payload}.signature"


class CredentialStoreTest(unittest.TestCase):
    def test_save_round_trips_with_owner_only_permissions(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "clive" / "auth.json"
            store = CredentialStore(path)
            credentials = Credentials("access", "refresh", "account", 123.0)

            store.save(credentials)

            self.assertEqual(store.load(), credentials)
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(path.parent.stat().st_mode), 0o700)


class CodexAuthTest(unittest.TestCase):
    def test_device_authorization_exchanges_and_stores_credentials(
        self,
    ) -> None:
        requests: list[tuple[str, object]] = []
        token = jwt({
            "https://api.openai.com/auth": {"chatgpt_account_id": "acct-1"}
        })

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                length = int(self.headers["Content-Length"])
                body = self.rfile.read(length)
                if self.path == "/api/accounts/deviceauth/usercode":
                    requests.append((self.path, json.loads(body)))
                    self._json({
                        "device_auth_id": "device-1",
                        "user_code": "ABCD-EFGH",
                        "interval": "1",
                    })
                    return
                if self.path == "/api/accounts/deviceauth/token":
                    requests.append((self.path, json.loads(body)))
                    self._json({
                        "authorization_code": "code-1",
                        "code_verifier": "verify-1",
                    })
                    return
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

            def _json(self, value: dict[str, object]) -> None:
                body = json.dumps(value).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: object) -> None:
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            with tempfile.TemporaryDirectory() as directory:
                store = CredentialStore(Path(directory) / "auth.json")
                issuer = f"http://127.0.0.1:{server.server_port}"
                auth = CodexAuth(store, issuer=issuer, client_id="client-1")

                device = auth.begin_device_authorization()
                credentials = auth.complete_device_authorization(device)

                self.assertEqual(credentials.access_token, "access-1")
                self.assertEqual(credentials.account_id, "acct-1")
                self.assertEqual(store.load(), credentials)
        finally:
            server.shutdown()
            thread.join()
            server.server_close()

        self.assertEqual(requests[0][1], {"client_id": "client-1"})
        self.assertEqual(
            requests[1][1],
            {"device_auth_id": "device-1", "user_code": "ABCD-EFGH"},
        )
        token_fields = requests[2][1]
        self.assertIsInstance(token_fields, dict)
        assert isinstance(token_fields, dict)
        self.assertEqual(token_fields["grant_type"], ["authorization_code"])
        self.assertEqual(token_fields["code_verifier"], ["verify-1"])


if __name__ == "__main__":
    unittest.main()
