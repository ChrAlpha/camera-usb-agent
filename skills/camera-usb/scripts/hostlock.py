"""Host-wide serialization and a shared journal of camera operations.

Agents on one host share one camera but not one working directory. Every camera
operation holds an exclusive lock while it runs and appends a line to a journal
in the user's runtime directory, so a second agent waits instead of colliding
and `doctor` can show who touched the camera recently.
"""

from __future__ import annotations

from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import time


def runtime_dir() -> Path:
    """One directory per user, whatever environment a process inherited.

    `XDG_RUNTIME_DIR` is unset for processes started without a login session (runuser,
    cron, `wsl -u`), so it cannot be what agents meet on. CAMUSB_RUNTIME_DIR exists so
    tests can isolate themselves.
    """
    uid = os.getuid()
    override = os.environ.get("CAMUSB_RUNTIME_DIR")
    session = Path(f"/run/user/{uid}")
    if override:
        path = Path(override)
    elif session.is_dir() and session.stat().st_uid == uid:
        path = session / "camusb"
    else:
        path = Path(f"/tmp/camusb-{uid}")
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    info = path.lstat()
    if info.st_uid != uid or not path.is_dir() or path.is_symlink():
        raise PermissionError(f"{path} is not a directory owned by uid {uid}; remove it")
    return path


def caller() -> dict:
    """Who is acting: this process, its parent chain's commands and working directory."""
    chain, pid = [], os.getppid()
    for _ in range(4):
        try:
            cmd = Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace").strip()
            pid = int(Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[1])
        except (OSError, ValueError, IndexError):
            break
        chain.append(cmd[:160])
        if pid <= 1:
            break
    who = {"pid": os.getpid(), "cwd": os.getcwd(), "parents": chain}
    remote = os.environ.get("CAMUSB_BRIDGE_CLIENT")  # set by the bridge for the process it runs
    if remote:
        try:
            who["bridge_client"] = json.loads(remote)
        except ValueError:
            pass
    return who


class Busy(TimeoutError):
    """Another operation held the camera for the whole wait; nothing was sent."""


@contextmanager
def camera_lock(operation: str, wait_s: float = 60):
    """Hold the host's camera lock; wait up to wait_s for another operation to finish.

    Yields the lock's file descriptor. A child process given that descriptor keeps the lock
    held after this process dies, so a killed caller cannot free the camera while its
    gphoto2 still runs."""
    path = runtime_dir() / "camera.lock"
    with path.open("a+") as lock:
        deadline = time.monotonic() + wait_s
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    lock.seek(0)
                    raise Busy(f"camera busy for {wait_s:.0f} s, held by: {summary(lock.read())}") from None
                time.sleep(0.2)
        lock.seek(0)
        lock.truncate()
        lock.write(json.dumps({"operation": operation, "since_unix": round(time.time()), **caller()}))
        lock.flush()
        try:
            yield lock.fileno()
        finally:
            lock.truncate(0)


def origin(entry: dict) -> str | None:
    """Where an operation came from: the bridge client's directory when it was forwarded."""
    return (entry.get("bridge_client") or {}).get("cwd") or entry.get("cwd")


def summary(note: str) -> str:
    """A holder note reduced to what another agent needs: what, since when, from where."""
    try:
        entry = json.loads(note)
    except ValueError:
        return "unknown"
    return f"{entry.get('operation')} since {time.strftime('%H:%M:%S', time.localtime(entry.get('since_unix', 0)))} " \
           f"from {origin(entry)}"


def holder() -> dict | None:
    """The operation holding the camera lock now, or None. A killed holder leaves its note behind,
    so the lock itself is probed rather than the note trusted."""
    path = runtime_dir() / "camera.lock"
    if not path.exists():
        return None
    with path.open("r") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            note = lock.read().strip()
            try:
                return json.loads(note) if note else {"operation": "unknown"}
            except ValueError:
                return {"operation": "unknown"}
        return None


def journal(entry: dict) -> None:
    line = json.dumps({"time_unix": round(time.time(), 3), **caller(), **entry}) + "\n"
    with (runtime_dir() / "journal.jsonl").open("a") as stream:
        stream.write(line)


def recent(minutes: float = 30) -> list[dict]:
    path = runtime_dir() / "journal.jsonl"
    if not path.exists():
        return []
    cutoff = time.time() - minutes * 60
    entries = []
    for line in path.read_text().splitlines():
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if entry.get("time_unix", 0) >= cutoff:
            entries.append(entry)
    return entries
