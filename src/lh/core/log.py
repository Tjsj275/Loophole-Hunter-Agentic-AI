"""Structured logging for the whole app.

JSON lines (one object per event) by default, which machines and dashboards can read;
a coloured human-readable format when LH_LOG_JSON=false. Anything that looks like a
secret is masked before it is written.
"""

import logging
import sys

import structlog

from lh.core.settings import get_settings

_SECRET_MARKERS = ("api_key", "apikey", "token", "secret", "password", "authorization")


def _redact_secrets(_logger, _method_name, event_dict):
    """structlog processor: mask the value of any field whose name looks secret."""
    for key in list(event_dict):
        if any(marker in key.lower() for marker in _SECRET_MARKERS):
            event_dict[key] = "***"
    return event_dict


def configure_logging(level: str | None = None, json: bool | None = None) -> None:
    """Set up structlog once at program start (tests may call it again to reconfigure)."""
    settings = get_settings()
    level = level or settings.log_level
    json = settings.log_json if json is None else json

    processors = [
        structlog.contextvars.merge_contextvars,  # adds run_id etc. bound for the current run
        structlog.processors.add_log_level,
        structlog.processors.TimeStamper(fmt="iso"),
        _redact_secrets,
    ]
    if json:
        processors += [
            # Tracebacks as structured data, WITHOUT local variables (they can hold secrets).
            structlog.processors.ExceptionRenderer(
                structlog.tracebacks.ExceptionDictTransformer(show_locals=False)
            ),
            structlog.processors.JSONRenderer(),
        ]
    else:
        processors += [structlog.dev.ConsoleRenderer()]

    structlog.configure(
        processors=processors,
        wrapper_class=structlog.make_filtering_bound_logger(getattr(logging, level)),
        logger_factory=structlog.PrintLoggerFactory(file=sys.stderr),
        cache_logger_on_first_use=False,
    )


def get_logger(name: str) -> structlog.typing.FilteringBoundLogger:
    """Return a logger tagged with the module name, e.g. get_logger(__name__)."""
    return structlog.get_logger().bind(logger=name)
