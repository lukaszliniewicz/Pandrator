"""The source installer no longer removes a workspace; uninstall goes through the Manager."""

import contextlib
import io
import tempfile
import unittest
from pathlib import Path

from pandrator_installer.lifecycle import main

WITNESSES = (
    "Pandrator/Outputs/witness.txt",
    "Pandrator/config.json",
    "Pandrator/pandrator_state.sqlite3",
    "Pandrator/rvc_models/voice.pth",
    "Pandrator/secrets.json",
    "envs/default/witness.txt",
)


class InstallerUninstallRemovedTests(unittest.TestCase):
    def test_uninstall_command_is_gone_and_touches_nothing(self):
        with tempfile.TemporaryDirectory() as temporary:
            workspace = Path(temporary)
            for relative in WITNESSES:
                path = workspace / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"witness")

            for options in (["--yes"], ["--yes", "--purge-data"], ["--dry-run"]):
                with self.subTest(options=options):
                    code = None
                    with (
                        contextlib.redirect_stdout(io.StringIO()),
                        contextlib.redirect_stderr(io.StringIO()),
                    ):
                        try:
                            code = main(
                                ["uninstall", "--workspace", str(workspace), *options]
                            )
                        except SystemExit as error:
                            code = error.code
                    self.assertNotEqual(code, 0)
                    for relative in WITNESSES:
                        self.assertEqual(
                            (workspace / relative).read_bytes(),
                            b"witness",
                            relative,
                        )


if __name__ == "__main__":
    unittest.main()
