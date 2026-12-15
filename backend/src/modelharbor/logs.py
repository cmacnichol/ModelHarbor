"""The `modelharbor` service's logging (issue 152): uvicorn's own configuration plus the
`modelharbor` loggers, in uvicorn's format, on stderr. The level of the `modelharbor`
loggers is `--log-level` or MODELHARBOR_LOG_LEVEL (default info); uvicorn's lines keep
uvicorn's own level. The host agent (`modelharbor-agent`) configures its own logging."""

from __future__ import annotations

import copy
import logging.config
import os
from typing import Any

LEVEL_ENV = "MODELHARBOR_LOG_LEVEL"
LEVELS = ("debug", "info", "warning", "error", "critical")
DEFAULT_LEVEL = "info"


def normal_level(value: str | None) -> str:
    """A level name in lower case; empty means the default. Raises ValueError otherwise."""
    level = (value or "").strip().lower() or DEFAULT_LEVEL
    if level not in LEVELS:
        raise ValueError(f"log level {value!r} is not one of {', '.join(LEVELS)}")
    return level


def default_level() -> str:
    """MODELHARBOR_LOG_LEVEL, else info."""
    try:
        return normal_level(os.environ.get(LEVEL_ENV))
    except ValueError as e:
        raise ValueError(f"{LEVEL_ENV}: {e}") from None


def log_config(level: str) -> dict[str, Any]:
    """uvicorn's logging configuration with the `modelharbor` loggers added. The same dict
    goes to uvicorn.run, so uvicorn re-applying it (and a --reload worker applying it)
    leaves one handler per logger: no line is printed twice."""
    from uvicorn.config import LOGGING_CONFIG

    cfg = copy.deepcopy(LOGGING_CONFIG)
    cfg["formatters"]["modelharbor"] = {
        "()": "uvicorn.logging.DefaultFormatter",
        "fmt": "%(levelprefix)s %(name)s: %(message)s",
        "use_colors": None,
    }
    cfg["handlers"]["modelharbor"] = {
        "formatter": "modelharbor",
        "class": "logging.StreamHandler",
        "stream": "ext://sys.stderr",
    }
    cfg["loggers"]["modelharbor"] = {
        "handlers": ["modelharbor"],
        "level": normal_level(level).upper(),
        "propagate": False,
    }
    return cfg


def configure_logging(level: str) -> dict[str, Any]:
    """Apply log_config(level) and return it (for uvicorn.run's log_config)."""
    cfg = log_config(level)
    logging.config.dictConfig(cfg)
    return cfg
