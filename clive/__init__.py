import importlib
import os
import shlex
import sys
import traceback

from clive.constants import NONINTERACTIVE_PAGER_ENVIRONMENT


def main():
    try:
        os.environ.update(NONINTERACTIVE_PAGER_ENVIRONMENT)
        application = importlib.import_module("clive.app")
        application.main()
    except Exception:
        traceback.print_exc()
        command = shlex.join(sys.argv)
        print(f"\nRestart with: {command}", file=sys.stderr)
        raise SystemExit(1) from None


__all__ = ["main"]
