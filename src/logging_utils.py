"""Structured logging helpers with millisecond timestamps for latency tracking."""

from __future__ import annotations

import logging
from pathlib import Path
import sys


def setup_logging(log_file: str | Path | None = None, level: int = logging.INFO) -> logging.Logger:
    """Configure and return the shared ``ticket_bot`` logger.

    Args:
        log_file: Optional path to append structured logs to disk.
        level: Standard logging level (default ``logging.INFO``).

    Returns:
        Configured ``logging.Logger`` instance.
    """
    logger = logging.getLogger("ticket_bot")
    logger.setLevel(level)
    logger.propagate = False

    if logger.handlers:
        logger.handlers.clear()

    formatter = logging.Formatter(
        fmt="%(asctime)s.%(msecs)03d | %(levelname)-7s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    stream_handler = logging.StreamHandler(sys.stdout)
    stream_handler.setFormatter(formatter)
    logger.addHandler(stream_handler)

    if log_file is not None:
        path = Path(log_file)
        path.parent.mkdir(parents=True, exist_ok=True)
        file_handler = logging.FileHandler(path, encoding="utf-8")
        file_handler.setFormatter(formatter)
        logger.addHandler(file_handler)

    return logger
