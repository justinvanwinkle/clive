import logging
from compression import zstd

from clive.logging_config import configure_logging


def test_python_log_rotates_and_compresses_with_zstd(tmp_path):
    handler = configure_logging(tmp_path)
    assert logging.getLogger().level == logging.INFO
    handler.maxBytes = 1

    logger = logging.getLogger("clive.test")
    logger.info("first record")
    logger.info("rotation test")

    handler.flush()
    logging.getLogger().removeHandler(handler)
    handler.close()
    archive = tmp_path / "clive.log.1.zst"
    assert archive.is_file()
    text = zstd.decompress(archive.read_bytes()).decode()
    assert "INFO" in text
    assert "clive.test" in text
    assert "test_logging_config.py" in text
    assert "first record" in text
    assert "rotation test" in (tmp_path / "clive.log").read_text()
