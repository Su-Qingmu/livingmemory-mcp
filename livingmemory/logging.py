"""Local logging shim for the standalone service.

Upstream modules do ``from astrbot.api import logger``; the standalone
package has no host, so every ported module imports `logger` from here.
The shim exposes the call surface the upstream modules use (debug / info /
warning / error / exception) and accepts the `exc_info=True` keyword that
upstream passes to `logger.error`.
"""

from __future__ import annotations

import logging
from typing import Any

_ROOT_NAME = "livingmemory"
_configured = False


def _configure() -> None:
    global _configured
    if _configured:
        return
    root = logging.getLogger(_ROOT_NAME)
    if not root.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(
            logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
        )
        root.addHandler(handler)
        root.setLevel(logging.INFO)
        root.propagate = False
    _configured = True


class _Logger:
    """Minimal drop-in for the host logger object."""

    __slots__ = ("_log",)

    def __init__(self, name: str = _ROOT_NAME) -> None:
        _configure()
        self._log = logging.getLogger(name)

    def debug(self, msg: Any, *args: Any, **kwargs: Any) -> None:
        self._log.debug(msg, *args, **kwargs)

    def info(self, msg: Any, *args: Any, **kwargs: Any) -> None:
        self._log.info(msg, *args, **kwargs)

    def warning(self, msg: Any, *args: Any, **kwargs: Any) -> None:
        self._log.warning(msg, *args, **kwargs)

    def error(self, msg: Any, *args: Any, **kwargs: Any) -> None:
        self._log.error(msg, *args, **kwargs)

    def exception(self, msg: Any, *args: Any, **kwargs: Any) -> None:
        self._log.exception(msg, *args, **kwargs)

    def log(self, level: int, msg: Any, *args: Any, **kwargs: Any) -> None:
        self._log.log(level, msg, *args, **kwargs)

    def isEnabledFor(self, level: int) -> bool:
        return self._log.isEnabledFor(level)


logger = _Logger()
