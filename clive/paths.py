import os
from pathlib import Path

from clive.constants import MANAGED_TOOL_DIRECTORY


def managed_cache_root():
    configured = os.environ.get("XDG_CACHE_HOME")
    if configured and Path(configured).is_absolute():
        return Path(configured)
    return Path.home() / ".cache"


def managed_tools_root():
    """The directory every managed tool installs beneath."""
    return managed_cache_root() / MANAGED_TOOL_DIRECTORY
