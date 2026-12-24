"""Log output. Loguru's default prints the value of every variable in a traceback, which here would include API keys
and lead data."""

from __future__ import annotations

import os
import sys

from loguru import logger


def configure() -> None:
    """Replace every sink. At DEBUG, pipecat also logs what is said on a call, so INFO is the default."""
    logger.remove()
    logger.add(lambda line: sys.stderr.write(line), level=os.environ.get("LOGURU_LEVEL", "INFO"),
               colorize=sys.stderr.isatty(), backtrace=False, diagnose=False)
