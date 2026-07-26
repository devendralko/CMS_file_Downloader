"""Logging configuration for the CMS downloader.

Provides a single configured logger that writes to both ``logs/automation.log``
and an in-memory ring buffer. The Streamlit UI reads the ring buffer to render
a live, scrolling log window without having to tail the file.
"""

from __future__ import annotations

import logging
from collections import deque
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Deque, List

from . import config

#: Name shared by every module so they all resolve to the same logger.
LOGGER_NAME = "cms_downloader"

#: Log line format including timestamps, as required.
_LOG_FORMAT = "%(asctime)s | %(levelname)-8s | %(name)s | %(message)s"
_DATE_FORMAT = "%Y-%m-%d %H:%M:%S"


class RingBufferHandler(logging.Handler):
    """A logging handler that keeps the most recent records in memory.

    The Streamlit app polls :meth:`get_lines` to display a live log window.
    A bounded :class:`collections.deque` guarantees constant memory use.
    """

    def __init__(self, capacity: int = 1000) -> None:
        super().__init__()
        self._buffer: Deque[str] = deque(maxlen=capacity)

    def emit(self, record: logging.LogRecord) -> None:  # noqa: D401
        try:
            self._buffer.append(self.format(record))
        except Exception:  # pragma: no cover - never let logging crash the app
            self.handleError(record)

    def get_lines(self) -> List[str]:
        """Return a snapshot copy of the buffered log lines (oldest first)."""
        return list(self._buffer)

    def clear(self) -> None:
        """Empty the buffer (used by the 'Clear logs' UI button)."""
        self._buffer.clear()


# Module-level singletons so repeated ``setup_logger`` calls are cheap and the
# same ring buffer is shared across Streamlit reruns.
_ring_handler: RingBufferHandler | None = None
_configured = False


def setup_logger(log_level: str = "INFO") -> logging.Logger:
    """Configure and return the shared application logger.

    Safe to call multiple times; handlers are only attached once. The log
    level can be adjusted on subsequent calls.

    Args:
        log_level: One of ``DEBUG``/``INFO``/``WARNING``/``ERROR``.

    Returns:
        The configured :class:`logging.Logger`.
    """
    global _ring_handler, _configured

    logger = logging.getLogger(LOGGER_NAME)
    level = getattr(logging, str(log_level).upper(), logging.INFO)
    logger.setLevel(level)

    if not _configured:
        config.LOG_DIR.mkdir(parents=True, exist_ok=True)
        formatter = logging.Formatter(_LOG_FORMAT, datefmt=_DATE_FORMAT)

        # Rotating file handler -> logs/automation.log
        file_handler = RotatingFileHandler(
            config.LOG_DIR / "automation.log",
            maxBytes=2_000_000,
            backupCount=5,
            encoding="utf-8",
        )
        file_handler.setFormatter(formatter)
        logger.addHandler(file_handler)

        # Console handler (useful when running Streamlit from a terminal)
        console_handler = logging.StreamHandler()
        console_handler.setFormatter(formatter)
        logger.addHandler(console_handler)

        # In-memory ring buffer for the live UI log window
        _ring_handler = RingBufferHandler()
        _ring_handler.setFormatter(formatter)
        logger.addHandler(_ring_handler)

        logger.propagate = False
        _configured = True

    # Keep all handlers in sync with the requested level.
    logger.setLevel(level)
    for handler in logger.handlers:
        handler.setLevel(level)

    return logger


def get_log_lines() -> List[str]:
    """Return the current in-memory log lines for the UI."""
    if _ring_handler is None:
        return []
    return _ring_handler.get_lines()


def clear_log_lines() -> None:
    """Clear the in-memory log buffer."""
    if _ring_handler is not None:
        _ring_handler.clear()
