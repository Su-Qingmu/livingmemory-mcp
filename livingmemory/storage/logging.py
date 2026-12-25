"""Host-free logger shim replacing the upstream astrbot.api logger import.

The extracted storage/kernel packages must not import AstrBot, so every
module of the copy-on-extract port imports its logger from here instead.
The shim exposes a standard-library logger with the same
debug/info/warning/error interface that the upstream code uses.
"""

from __future__ import annotations

import logging

_LOGGER_NAME = "livingmemory.storage"


def get_logger(name: str | None = None) -> logging.Logger:
    """Return the shared storage logger (optionally a child named after name)."""
    if name:
        return logging.getLogger(_LOGGER_NAME + "." + name)
    return logging.getLogger(_LOGGER_NAME)


logger = get_logger()

__all__ = ["logger", "get_logger"]
