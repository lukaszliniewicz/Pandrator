"""Durable manager-owned service supervision."""

from .runtime import READ_WAIT_SECONDS, ProcessSupervisor

__all__ = ["READ_WAIT_SECONDS", "ProcessSupervisor"]
