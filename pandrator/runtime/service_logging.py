"""How the long-lived services write their log lines."""

from __future__ import annotations

import logging

SERVICE_LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"


def configure_service_logging(level: int | None = None) -> None:
    """Give every line of a service's log a time; do nothing if logging is set up."""
    logging.basicConfig(format=SERVICE_LOG_FORMAT, level=level)
