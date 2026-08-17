import os
import subprocess
import time
from urllib.parse import urlsplit

from clive.constants import LOOPBACK_HOSTS
from clive.providers.http import get_json
from clive.providers.http import HttpError

# Polled in a loop against a local process, so each probe stays short.
HEALTH_TIMEOUT_SECONDS = 1


class MeridianEndpoint:
    def __init__(self, endpoint, command, startup_timeout_seconds):
        self._endpoint = endpoint
        self._command = list(command)
        self._startup_timeout_seconds = startup_timeout_seconds
        self._process = None

    def ensure(self):
        if self._is_available():
            return self._endpoint
        self._start()
        process = self._process
        assert process is not None
        deadline = time.monotonic() + self._startup_timeout_seconds
        while time.monotonic() < deadline:
            if process.poll() is not None:
                message = f"Meridian exited with status {process.returncode}"
                raise RuntimeError(message)
            if self._is_available():
                return self._endpoint
            time.sleep(0.1)
        message = "Meridian did not become healthy before the startup timeout"
        raise TimeoutError(message)

    def close(self):
        if self._process is None:
            return
        self._process.terminate()
        try:
            self._process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self._process.kill()
            self._process.wait()
        self._process = None

    def _start(self):
        parsed = urlsplit(self._endpoint)
        if parsed.hostname not in LOOPBACK_HOSTS:
            message = "Clive starts Meridian only on a loopback endpoint"
            raise ValueError(message)
        if parsed.port is None:
            message = "Meridian endpoint must include a port"
            raise ValueError(message)
        environment = {
            **os.environ,
            "MERIDIAN_HOST": parsed.hostname,
            "MERIDIAN_PORT": str(parsed.port),
            "MERIDIAN_PASSTHROUGH": "true",
        }
        try:
            self._process = subprocess.Popen(self._command, env=environment)
        except FileNotFoundError as error:
            command = self._command[0]
            message = (
                f"Meridian command {command!r} was not found; install "
                "@rynfar/meridian or configure anthropic.subscription.command"
            )
            raise RuntimeError(message) from error

    def _is_available(self):
        parsed = urlsplit(self._endpoint)
        health_url = f"{parsed.scheme}://{parsed.netloc}/health"
        try:
            health = get_json(health_url, timeout=HEALTH_TIMEOUT_SECONDS)
        except HttpError, OSError, ValueError:
            return False
        return health.get("status") in {"healthy", "degraded"}
