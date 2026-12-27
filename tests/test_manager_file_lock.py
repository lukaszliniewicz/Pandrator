from __future__ import annotations

import subprocess
import sys
import threading
import time

from pandrator_manager.file_lock import FileLock, is_locked

HOLD = """
import sys, time
from pathlib import Path
from pandrator_manager.file_lock import FileLock
assert FileLock(Path(sys.argv[1])).acquire()
print("held", flush=True)
time.sleep(60)
"""


def test_one_holder_at_a_time(tmp_path):
    path = tmp_path / "helper.lock"
    assert not is_locked(path)
    first, second = FileLock(path), FileLock(path)
    assert first.acquire()
    assert is_locked(path)
    assert not second.acquire()
    first.release()
    assert not path.exists()
    assert second.acquire()
    second.release()
    second.release()


def test_the_lock_ends_with_its_process(tmp_path):
    path = tmp_path / "helper.lock"
    holder = subprocess.Popen([sys.executable, "-c", HOLD, str(path)], stdout=subprocess.PIPE)
    try:
        assert holder.stdout is not None
        assert holder.stdout.readline().strip() == b"held"
        assert is_locked(path)
        assert not FileLock(path).acquire(timeout=0.2)
    finally:
        holder.kill()
        holder.communicate()
    lock = FileLock(path)
    assert lock.acquire(timeout=5)
    lock.release()


def test_only_one_of_many_works_at_a_time(tmp_path):
    path = tmp_path / "helper.lock"
    working, most, done = [], [], []

    def work():
        for _round in range(10):
            lock = FileLock(path)
            assert lock.acquire(timeout=30)
            working.append(1)
            most.append(len(working))
            time.sleep(0.001)
            working.pop()
            lock.release()
        done.append(1)

    threads = [threading.Thread(target=work) for _ in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)
    assert len(done) == 6
    assert max(most) == 1
