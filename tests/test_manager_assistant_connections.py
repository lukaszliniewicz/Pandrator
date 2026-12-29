"""An assistant's program is ended before the installation it runs from goes."""

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import psutil

from pandrator_manager.processes.assistants import (
    assistant_connections,
    stop_assistant_connections,
)


@unittest.skipIf(os.name == "nt", "a copied interpreter does not start on Windows")
class AssistantConnectionTests(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve() / "Pandrator"
        self.beside = Path(folder.name).resolve() / "Pandrator 2"

    def start(self, installation: Path, *arguments: str) -> subprocess.Popen:
        program = installation / "bin" / "python"
        if not program.exists():
            program.parent.mkdir(parents=True)
            shutil.copy2(Path(sys.executable).resolve(), program)
        process = subprocess.Popen(
            [
                str(program),
                "-c",
                "import time; print('ready', flush=True); time.sleep(120)",
                *arguments,
            ],
            stdout=subprocess.PIPE,
            env={
                **os.environ,
                "PYTHONHOME": sys.base_prefix,
                "LD_LIBRARY_PATH": str(Path(sys.base_prefix) / "lib"),
            },
        )
        self.addCleanup(self.finish, process)
        assert process.stdout is not None
        self.assertEqual(b"ready\n", process.stdout.readline())
        return process

    @staticmethod
    def finish(process: subprocess.Popen) -> None:
        if process.poll() is None:
            process.kill()
        process.wait(timeout=10)
        assert process.stdout is not None
        process.stdout.close()

    def test_only_this_installation_s_programs_for_assistants_are_ended(self) -> None:
        launcher = self.start(self.root, "--workspace", "W", "mcp-stdio")
        server = self.start(self.root, "pandrator_mcp", "stdio", "--target", "managed-local")
        other_work = self.start(self.root, "pandrator.worker")
        neighbour = self.start(self.beside, "--workspace", "W", "mcp-stdio")

        self.assertEqual(
            {launcher.pid, server.pid},
            {process.pid for process in assistant_connections(self.root)},
        )
        self.assertEqual(2, stop_assistant_connections(self.root))

        launcher.wait(timeout=5)
        server.wait(timeout=5)
        self.assertIsNone(other_work.poll())
        self.assertIsNone(neighbour.poll())
        self.assertTrue(psutil.pid_exists(neighbour.pid))
        self.assertEqual(0, stop_assistant_connections(self.root))
