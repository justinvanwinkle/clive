import logging
import os
import shutil
from compression import zstd
from logging.handlers import RotatingFileHandler

from clive.constants import PYTHON_LOG_BACKUP_COUNT
from clive.constants import PYTHON_LOG_DATE_FORMAT
from clive.constants import PYTHON_LOG_FILENAME
from clive.constants import PYTHON_LOG_FORMAT
from clive.constants import PYTHON_LOG_MAX_BYTES


def configure_logging(session_directory):
    """Send Python logging to one bounded, compressed session log."""
    handler = RotatingFileHandler(
        session_directory / PYTHON_LOG_FILENAME,
        maxBytes=PYTHON_LOG_MAX_BYTES,
        backupCount=PYTHON_LOG_BACKUP_COUNT,
        encoding="utf-8",
    )
    handler.namer = lambda name: f"{name}.zst"
    handler.rotator = _compress_rotated_log
    logging.basicConfig(
        level=logging.DEBUG,
        format=PYTHON_LOG_FORMAT,
        datefmt=PYTHON_LOG_DATE_FORMAT,
        handlers=[handler],
        force=True,
    )
    return handler


def _compress_rotated_log(source, destination):
    with open(source, "rb") as source_file:
        with zstd.open(destination, "wb") as destination_file:
            shutil.copyfileobj(source_file, destination_file)
    os.unlink(source)
