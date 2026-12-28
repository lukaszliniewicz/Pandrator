import socket
import subprocess
import sys


def test_a_port_in_use_is_named_without_a_traceback(tmp_path):
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        taken.listen()
        port = taken.getsockname()[1]
        run = subprocess.run(
            [
                sys.executable,
                "-m",
                "pandrator",
                "--data-dir",
                str(tmp_path / "data"),
                "serve",
                "--port",
                str(port),
            ],
            capture_output=True,
            text=True,
            timeout=90,
        )
    assert run.returncode == 1
    assert f"Port {port} is in use." in run.stderr
    assert "--port" in run.stderr
    assert "Traceback" not in run.stderr
