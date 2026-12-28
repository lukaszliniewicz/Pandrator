"""Start Pandrator from its installed wheel once: a new database, the API, the pages."""

from __future__ import annotations

import sys
from pathlib import Path

import pandrator
from pandrator.web.api import create_app


def main() -> None:
    checkout = Path(__file__).resolve().parents[1]
    package = Path(pandrator.__file__).resolve()
    if package.is_relative_to(checkout):
        raise SystemExit(f"This is the source tree, not the installed wheel: {package}")
    client = create_app(data_root=sys.argv[1], testing=True).test_client()
    for address in ("/api/v1/health", "/"):
        response = client.get(address)
        if response.status_code != 200:
            raise SystemExit(f"{address} answered {response.status_code}")
    print(f"Started from {package.parent}")


if __name__ == "__main__":
    main()
