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


def _process_fields(pid: int) -> list[str]:
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
        fields = stat[stat.rfind(")") + 2 :].split()
        return fields
    except OSError:
        return []


def process_start_time(pid: int) -> str | None:
    fields = _process_fields(pid)
    return fields[19] if len(fields) > 19 else None


def _group_file(runtime_dir: str | Path, pgid: int) -> Path:
    return Path(runtime_dir) / f"group-{int(pgid)}.json"


def register_group_file(runtime_dir: str | Path, pgid: int, task: str = "") -> bool:
    """Publish one session leader for the detached crash watcher."""
    pgid = int(pgid)
    if pgid <= 1:
        return False
    try:
        if os.getsid(pgid) != pgid:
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
            json.dump({"pgid": pgid, "start_time": start_time, "task": task}, stream)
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
    return list(_registered_sessions(runtime_dir))


def _registered_sessions(runtime_dir: str | Path) -> dict[int, str]:
    sessions = {}
    directory = Path(runtime_dir)
    try:
        records = directory.glob("group-*.json")
        for record in records:
            try:
                data = json.loads(record.read_text(encoding="ascii"))
                pgid = int(data["pgid"])
                current_start = process_start_time(pgid)
                if current_start is not None:
                    if current_start != data["start_time"]:
                        record.unlink(missing_ok=True)
                        continue
                if not _session_groups(pgid):
                    record.unlink(missing_ok=True)
                    continue
                sessions[pgid] = data.get("task", "")
            except (OSError, ValueError, KeyError, TypeError, ProcessLookupError):
                record.unlink(missing_ok=True)
    except OSError:
        return {}
    return sessions


def _session_groups(session: int) -> set[int]:
    groups = set()
    for entry in Path("/proc").iterdir():
        if entry.name.isdecimal():
            fields = _process_fields(int(entry.name))
            if len(fields) > 3 and fields[0] not in ("Z", "X") and fields[3] == str(session):
                groups.add(int(fields[2]))
    return groups


def signal_tasks(runtime_dir, sig, tasks=None) -> None:
    for session, task in _registered_sessions(runtime_dir).items():
        if tasks is not None and task not in tasks:
            continue
        for group in _session_groups(session):
            try:
                os.killpg(group, sig)
            except OSError:
                pass


def cleanup_process_groups(runtime_dir: str | Path, grace_seconds: float = 1.5) -> bool:
    for sig, wait in ((signal.SIGINT, grace_seconds), (signal.SIGTERM, 0.5), (signal.SIGKILL, 0.5)):
        signal_tasks(runtime_dir, sig)
        deadline = time.monotonic() + wait
        while registered_process_groups(runtime_dir) and time.monotonic() < deadline:
            time.sleep(0.05)
        if not registered_process_groups(runtime_dir):
            return True
    return False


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
            if cleanup_process_groups(runtime_dir):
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
            if cleanup_process_groups(runtime_dir):
                shutil.rmtree(runtime_dir, ignore_errors=True)
            return 1
        time.sleep(WATCH_INTERVAL_SECONDS)
    return 0


class ProcessGroupCleanupGuard:
    """Low-duty watcher for registered child sessions and GUI heartbeats."""

    def __init__(self):
        self.runtime_dir: str | None = None
        self._watcher: subprocess.Popen | None = None

    def start(self, instance_dir=None) -> bool:
        if self._watcher is not None:
            return True
        parent_start = process_start_time(os.getpid())
        if parent_start is None:
            return False
        runtime_root = os.environ.get("XDG_RUNTIME_DIR")
        if not runtime_root or not os.path.isdir(runtime_root) or not os.access(runtime_root, os.W_OK):
            runtime_root = tempfile.gettempdir()
        if instance_dir is not None:
            runtime_root = instance_dir
            for old in Path(instance_dir).glob("openflex-gui-*"):
                if not cleanup_process_groups(old):
                    return False
                shutil.rmtree(old, ignore_errors=True)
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

    def resume_heartbeat(self) -> None:
        if self.runtime_dir:
            Path(self.runtime_dir, "stopping").unlink(missing_ok=True)
            self.touch_heartbeat()

    def unregister_process_group(self, pgid: int) -> None:
        if self.runtime_dir and not _session_groups(pgid):
            unregister_group_file(self.runtime_dir, pgid)

    def active_tasks(self) -> set[str]:
        return set(_registered_sessions(self.runtime_dir).values()) if self.runtime_dir else set()

    def command(self, task, arguments):
        if self.runtime_dir:
            return managed_command(self.runtime_dir, task, arguments)
        return list(arguments)

    def signal_task(self, task, sig):
        if self.runtime_dir:
            signal_tasks(self.runtime_dir, sig, {task})

    def cleanup_and_stop(self) -> bool:
        runtime_dir = self.runtime_dir
        watcher = self._watcher
        if runtime_dir and not cleanup_process_groups(runtime_dir):
            self.resume_heartbeat()
            return False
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
        return True


def managed_command(runtime_dir, task, arguments):
    return [sys.executable, str(Path(__file__).resolve()), "--run", str(runtime_dir), task, *arguments]


def main() -> int:
    if len(sys.argv) >= 5 and sys.argv[1] == "--run":
        runtime_dir, task, command, *arguments = sys.argv[2:]
        if not register_group_file(runtime_dir, os.getsid(0), task):
            print(f"Could not register OpenFlex task {task}", file=sys.stderr)
            return 1
        os.execvp(command, [command, *arguments])
    if len(sys.argv) != 5 or sys.argv[1] != "--watch":
        return 64
    return _watch_parent(int(sys.argv[2]), sys.argv[3], sys.argv[4])


if __name__ == "__main__":
    raise SystemExit(main())
