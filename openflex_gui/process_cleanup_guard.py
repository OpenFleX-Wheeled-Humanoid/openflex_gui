"""Clean up GUI-owned process groups after a crash or prolonged UI stall."""

from __future__ import annotations

import json
import os
from pathlib import Path
import signal
import shutil
import subprocess
import sys
import tempfile
import time

HEARTBEAT_TIMEOUT_SECONDS = 10.0
SHUTDOWN_HEARTBEAT_TIMEOUT_SECONDS = 90.0
WATCH_INTERVAL_SECONDS = 0.5


def process_start_time(pid: int) -> str | None:
    """Return Linux /proc start ticks, which protect against PID reuse."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="ascii")
        fields = stat[stat.rfind(")") + 2 :].split()
        return fields[19]
    except (OSError, IndexError):
        return None


def _group_file(runtime_dir: str | Path, pgid: int) -> Path:
    return Path(runtime_dir) / f"group-{int(pgid)}.json"


def register_group_file(runtime_dir: str | Path, pgid: int) -> bool:
    """Publish one session leader for the detached crash watcher."""
    pgid = int(pgid)
    if pgid <= 1:
        return False
    try:
        if os.getpgid(pgid) != pgid:
            return False
    except (ProcessLookupError, PermissionError, OSError):
        return False
    start_time = process_start_time(pgid)
    if start_time is None:
        return False

    directory = Path(runtime_dir)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    target = _group_file(directory, pgid)
    fd, temporary = tempfile.mkstemp(prefix=".group-", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="ascii") as stream:
            json.dump({"pgid": pgid, "start_time": start_time}, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, target)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
    return True


def unregister_group_file(runtime_dir: str | Path, pgid: int) -> None:
    try:
        _group_file(runtime_dir, pgid).unlink()
    except FileNotFoundError:
        pass


def registered_process_groups(runtime_dir: str | Path) -> list[int]:
    groups = []
    directory = Path(runtime_dir)
    try:
        records = directory.glob("group-*.json")
        for record in records:
            try:
                data = json.loads(record.read_text(encoding="ascii"))
                pgid = int(data["pgid"])
                current_start = process_start_time(pgid)
                if current_start is not None:
                    if current_start != data["start_time"] or os.getpgid(pgid) != pgid:
                        record.unlink(missing_ok=True)
                        continue
                elif not _group_exists(pgid):
                    record.unlink(missing_ok=True)
                    continue
                groups.append(pgid)
            except (OSError, ValueError, KeyError, TypeError, ProcessLookupError):
                record.unlink(missing_ok=True)
    except OSError:
        return []
    return groups


def _group_exists(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
        return True
    except PermissionError:
        return True
    except (ProcessLookupError, OSError):
        return False


def cleanup_process_groups(runtime_dir: str | Path, grace_seconds: float = 1.5) -> None:
    groups = registered_process_groups(runtime_dir)
    for pgid in groups:
        try:
            os.killpg(pgid, signal.SIGINT)
        except (ProcessLookupError, PermissionError, OSError):
            pass

    deadline = time.monotonic() + max(0.0, grace_seconds)
    while time.monotonic() < deadline:
        if not any(_group_exists(pgid) for pgid in groups):
            break
        time.sleep(0.1)

    for pgid in groups:
        if _group_exists(pgid):
            try:
                os.killpg(pgid, signal.SIGTERM)
            except (ProcessLookupError, PermissionError, OSError):
                pass
    time.sleep(0.2)
    for pgid in groups:
        if _group_exists(pgid):
            try:
                os.killpg(pgid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError, OSError):
                pass


def _parent_matches(pid: int, start_time: str) -> bool:
    return process_start_time(pid) == start_time


def _heartbeat_is_stale(runtime_dir: str | Path, timeout_seconds: float) -> bool:
    try:
        return time.time() - (Path(runtime_dir) / "heartbeat").stat().st_mtime > timeout_seconds
    except OSError:
        return True


def _watch_parent(pid: int, start_time: str, runtime_dir: str) -> int:
    stopping = False

    def stop_watching(_signum, _frame):
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM, stop_watching)
    signal.signal(signal.SIGINT, stop_watching)
    while not stopping:
        if not _parent_matches(pid, start_time):
            cleanup_process_groups(runtime_dir)
            shutil.rmtree(runtime_dir, ignore_errors=True)
            return 0

        is_shutting_down = (Path(runtime_dir) / "stopping").exists()
        timeout = (
            SHUTDOWN_HEARTBEAT_TIMEOUT_SECONDS
            if is_shutting_down else HEARTBEAT_TIMEOUT_SECONDS
        )
        if _heartbeat_is_stale(runtime_dir, timeout):
            if _parent_matches(pid, start_time):
                try:
                    os.kill(pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError, OSError):
                    pass
            cleanup_process_groups(runtime_dir)
            shutil.rmtree(runtime_dir, ignore_errors=True)
            return 1
        time.sleep(WATCH_INTERVAL_SECONDS)
    return 0


class ProcessGroupCleanupGuard:
    """Low-duty watcher for registered child sessions and GUI heartbeats."""

    def __init__(self):
        self.runtime_dir: str | None = None
        self._watcher: subprocess.Popen | None = None

    def start(self) -> bool:
        if self._watcher is not None:
            return True
        parent_start = process_start_time(os.getpid())
        if parent_start is None:
            return False
        runtime_root = os.environ.get("XDG_RUNTIME_DIR")
        if not runtime_root or not os.path.isdir(runtime_root) or not os.access(runtime_root, os.W_OK):
            runtime_root = tempfile.gettempdir()
        self.runtime_dir = tempfile.mkdtemp(prefix="openflex-gui-", dir=runtime_root)
        os.chmod(self.runtime_dir, 0o700)
        Path(self.runtime_dir, "heartbeat").touch()
        try:
            self._watcher = subprocess.Popen(
                [
                    sys.executable,
                    str(Path(__file__).resolve()),
                    "--watch",
                    str(os.getpid()),
                    parent_start,
                    self.runtime_dir,
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                close_fds=True,
                start_new_session=True,
            )
        except OSError:
            if self.runtime_dir:
                shutil.rmtree(self.runtime_dir, ignore_errors=True)
            self.runtime_dir = None
            return False
        return True

    def register_process_group(self, pgid: int) -> bool:
        return bool(self.runtime_dir and register_group_file(self.runtime_dir, pgid))

    def touch_heartbeat(self) -> None:
        if self.runtime_dir:
            try:
                os.utime(Path(self.runtime_dir) / "heartbeat", None)
            except OSError:
                pass

    def mark_stopping(self) -> None:
        if self.runtime_dir:
            try:
                Path(self.runtime_dir, "stopping").touch()
            except OSError:
                pass

    def unregister_process_group(self, pgid: int) -> None:
        if self.runtime_dir:
            unregister_group_file(self.runtime_dir, pgid)

    def cleanup_and_stop(self) -> None:
        runtime_dir = self.runtime_dir
        watcher = self._watcher
        if runtime_dir:
            cleanup_process_groups(runtime_dir)
        if watcher is not None and watcher.poll() is None:
            watcher.terminate()
            try:
                watcher.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                watcher.kill()
                watcher.wait(timeout=1.0)
        if runtime_dir:
            for record in Path(runtime_dir).glob("*"):
                try:
                    record.unlink()
                except OSError:
                    pass
            try:
                Path(runtime_dir).rmdir()
            except OSError:
                pass
        self._watcher = None
        self.runtime_dir = None


def main() -> int:
    if len(sys.argv) != 5 or sys.argv[1] != "--watch":
        return 64
    return _watch_parent(int(sys.argv[2]), sys.argv[3], sys.argv[4])


if __name__ == "__main__":
    raise SystemExit(main())
