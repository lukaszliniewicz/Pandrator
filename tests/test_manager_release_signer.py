import json
import zipfile

import pytest

from scripts import sign_manager_release


@pytest.mark.parametrize(
    ("system", "program"),
    [
        ("Windows", "runtime/PandratorManager.exe"),
        ("Linux", "runtime/pandrator-manager"),
    ],
)
def test_a_bundle_is_signed_only_for_its_own_system(tmp_path, system, program):
    path = tmp_path / "bundle.zip"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(
            "pandrator-release.json",
            json.dumps(
                {
                    "product": "pandrator-manager",
                    "version": "1.0",
                    "python": program,
                    "runtime_kind": "native_launcher",
                }
            ),
        )

    def bundle(for_system):
        return sign_manager_release._bundle(
            path, product="pandrator-manager", version="1.0", system=for_system
        )

    assert bundle(system) == path.resolve()
    with pytest.raises(RuntimeError, match="is not for"):
        bundle("Linux" if system == "Windows" else "Windows")
