"""Start Pandrator from its installed wheel once: a new database, the API, the first voice, the pages."""

from __future__ import annotations

import sys
from pathlib import Path

import pandrator
from pandrator.web.accounts.auth import BootstrapTokenStore
from pandrator.web.api import create_app


def main() -> None:
    checkout = Path(__file__).resolve().parents[1]
    package = Path(pandrator.__file__).resolve()
    if package.is_relative_to(checkout):
        raise SystemExit(f"This is the source tree, not the installed wheel: {package}")
    bootstrap = BootstrapTokenStore()
    token = bootstrap.issue()
    client = create_app(
        data_root=sys.argv[1], testing=True, bootstrap_tokens=bootstrap
    ).test_client()
    client.post("/api/v1/auth/bootstrap", json={"token": token})
    # The list of voices sets up the voice that comes with the package.
    for address in ("/api/v1/health", "/api/v1/voices", "/"):
        response = client.get(address)
        if response.status_code != 200:
            raise SystemExit(f"{address} answered {response.status_code}")
        if address == "/api/v1/voices" and not any(
            voice["bundled"] and voice["available_sample_count"]
            for voice in response.get_json()["items"]
        ):
            raise SystemExit("The voice that comes with Pandrator has no sample.")
    print(f"Started from {package.parent}")


if __name__ == "__main__":
    main()
