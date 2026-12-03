from time import monotonic
from time import sleep


def wait_for_artifact_bytes(path, expected, *, timeout):
    deadline = monotonic() + timeout
    while True:
        data = path.read_bytes()
        if data == expected:
            return
        remaining = deadline - monotonic()
        if remaining <= 0:
            assert data == expected, f"unexpected output in {path}"
        sleep(min(0.01, remaining))
