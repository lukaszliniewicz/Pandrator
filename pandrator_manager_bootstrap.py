"""PyInstaller entry point for the Qt-free Pandrator Manager bootstrap."""

import os
import sys

from pandrator_manager.launcher import main

if __name__ == "__main__":
    if getattr(sys, "frozen", False):
        # The Manager, its tray and its helpers are started from this same file
        # and outlive the process that starts them. Without this, they would use
        # its unpacked files, which are deleted when it ends.
        os.environ["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    raise SystemExit(main())
