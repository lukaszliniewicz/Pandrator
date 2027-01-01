"""How the long-lived services write their log lines."""

from __future__ import annotations

import logging
from collections.abc import Callable
from contextvars import ContextVar
from typing import ParamSpec, TypeVar

SERVICE_LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s:%(job_tag)s %(message)s"

current_log_job: ContextVar[str] = ContextVar("pandrator_log_job", default="")
"""The job that the running code works for, so that its lines can be told apart."""

_Parameters = ParamSpec("_Parameters")
_Result = TypeVar("_Result")


def for_this_job(work: Callable[_Parameters, _Result]) -> Callable[_Parameters, _Result]:
    """``work`` for another thread, still logging for the job of this one."""
    job_id = current_log_job.get()

    def run(*args: _Parameters.args, **kwargs: _Parameters.kwargs) -> _Result:
        token = current_log_job.set(job_id)
        try:
            return work(*args, **kwargs)
        finally:
            current_log_job.reset(token)

    return run


class _JobTag(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        job_id = current_log_job.get()
        record.job_tag = f" [job {job_id}]" if job_id else ""
        return True


def configure_service_logging(level: int | None = None) -> None:
    """Give every line of a service's log a time; do nothing if logging is set up."""
    root = logging.getLogger()
    if root.handlers:
        logging.basicConfig(level=level)
        return
    logging.basicConfig(format=SERVICE_LOG_FORMAT, level=level)
    for handler in root.handlers:
        handler.addFilter(_JobTag())
