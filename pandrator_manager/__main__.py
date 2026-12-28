"""Allow ``python -m pandrator_manager`` to run the Manager command line."""

from __future__ import annotations

from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())
