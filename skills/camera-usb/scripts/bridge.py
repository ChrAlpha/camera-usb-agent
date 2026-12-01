"""Run camusb commands on the host that owns the USB camera, for clients in a container.

The server only forwards: each request runs `camusb.py` again in a fresh process, so a
change to the tools takes effect at the next request without anyone restarting the
server. Only a change to the server's own code (this file, hostlock.py) needs a restart,
and replies say when one is due. Requests run concurrently; camera operations still
queue on the host lock, so `doctor` answers while a capture runs. The socket and the run
directories live in one directory that both sides mount.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
from pathlib import Path
import signal
import socket
import socketserver
import stat
import subprocess
import sys

import hostlock

SCRIPTS = Path(__file__).resolve().parent
FORWARDED = ("doctor", "info", "gp")
MAX_REQUEST = 16 << 10
MAX_REPLY = 8 << 20
TIMEOUT_S = 900
SERVER_CODE = ("bridge.py", "hostlock.py")   # loaded once by the server process


class Server(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True


class Unreachable(OSError):
    """No bridge answers at this directory; nothing was sent."""


def code_sha256(names=None) -> str:
    digest = hashlib.sha256()
    for path in sorted(SCRIPTS.glob("*.py")):
        if names is None or path.name in names:
            digest.update(path.name.encode() + b"\0" + path.read_bytes())
    return digest.hexdigest()


def forward(root: Path, argv: list[str], client: dict, loaded: str) -> dict:
    if not isinstance(argv, list) or not argv or argv[0] not in FORWARDED or not all(isinstance(a, str) for a in argv):
        raise ValueError(f"the bridge forwards only {', '.join(FORWARDED)}")
    if argv[0] == "gp":
        if any(a.startswith("--runs") for a in argv):
            raise ValueError("the bridge chooses the run directory")
        argv = ["gp", "--runs", str(root / "runs"), *argv[1:]]
    env = {**os.environ, "CAMUSB_BRIDGE_CLIENT": json.dumps(client)[:2000]}
    try:
        done = subprocess.run([sys.executable, str(SCRIPTS / "camusb.py"), *argv], capture_output=True, text=True,
                              timeout=TIMEOUT_S, env=env, stdin=subprocess.DEVNULL)
        returncode, stdout, stderr = done.returncode, done.stdout, done.stderr
    except subprocess.TimeoutExpired:
        returncode, stdout, stderr = 1, "", (f"the forwarded command did not finish within {TIMEOUT_S} s; it may "
                                             "have reached the camera (see the run directories); not retried")
    return {"returncode": returncode, "stdout": stdout[-MAX_REPLY // 2:], "stderr": stderr[-16000:],
            "server_root": str(root), "server_code_sha256": code_sha256(),
            "server_restart_needed": loaded != code_sha256(SERVER_CODE)}


def serve(root: Path) -> None:
    root = root.resolve()
    root.mkdir(parents=True, exist_ok=True, mode=0o770)
    address = root / "bridge.sock"
    if len(os.fsencode(address)) >= 108:
        raise ValueError("the socket path is too long for a Unix socket; use a shorter --root")
    loaded = code_sha256(SERVER_CODE)

    class Handler(socketserver.StreamRequestHandler):
        def handle(self):
            self.connection.settimeout(10)
            line = self.rfile.readline(MAX_REQUEST + 1)
            try:
                if len(line) > MAX_REQUEST or not line.endswith(b"\n"):
                    raise ValueError("send one newline-terminated JSON request")
                request = json.loads(line)
                reply = forward(root, request.get("argv"), request.get("client") or {}, loaded)
            except (ValueError, TypeError, AttributeError, OSError) as exc:
                reply = {"returncode": 2, "stdout": "", "stderr": str(exc)}
            self.wfile.write(json.dumps(reply).encode() + b"\n")

    def stop(_signal, _frame):
        raise KeyboardInterrupt

    # A plain kill must still remove the socket, or clients would talk to nothing.
    signal.signal(signal.SIGTERM, stop)
    # One server per directory; the lock also makes removing a stale socket safe.
    with (root / "bridge.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError(f"another bridge already serves {root}") from None
        if address.exists() and not stat.S_ISSOCK(address.lstat().st_mode):
            raise ValueError(f"refusing to replace {address}, which is not a socket")
        address.unlink(missing_ok=True)
        try:
            with Server(str(address), Handler) as server:
                os.chmod(address, 0o660)
                print(json.dumps({"listening": str(address), "forwards": FORWARDED,
                                  "code_sha256": code_sha256()}), flush=True)
                server.serve_forever(poll_interval=0.25)
        finally:
            address.unlink(missing_ok=True)


def call(root: Path, argv: list[str]) -> tuple[int, str, str]:
    """Run argv on the bridge host; paths in the reply are rewritten to this side's root."""
    root = root.absolute()  # the same directory may be mounted under another path on each side
    address = root / "bridge.sock"
    if len(os.fsencode(address)) >= 108:
        raise Unreachable(f"{address} is too long for a Unix socket; mount the directory at a shorter path")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(TIMEOUT_S + 60)
        try:
            client.connect(str(address))
        except (FileNotFoundError, ConnectionRefusedError) as exc:
            raise Unreachable(f"no bridge answers at {address} ({exc.strerror}); start `camusb.py bridge serve "
                              "--root DIR` on the host that owns the camera") from None
        client.sendall(json.dumps({"argv": argv, "client": hostlock.caller()}).encode() + b"\n")
        with client.makefile("rb") as stream:
            line = stream.readline(MAX_REPLY + 1)
    if len(line) > MAX_REPLY or not line.endswith(b"\n"):
        raise ValueError("the bridge reply was incomplete; the command may have run; not retried")
    reply = json.loads(line)
    # A forwarded process that was killed reports a signal; only 0, 1 and 2 mean anything to callers.
    code = reply["returncode"] if reply["returncode"] in (0, 1, 2) else 1
    if not reply["stdout"]:
        word = "refused" if code == 2 else "error"
        reply["stdout"] = json.dumps({"ok": False, word: reply.get("stderr", "").strip() or (
            f"the forwarded command ended ({reply['returncode']}) without output; it may have reached the camera")})
    stdout = reply["stdout"]
    if reply.get("server_root") and reply["server_root"] != str(root):
        stdout = stdout.replace(json.dumps(reply["server_root"])[1:-1], json.dumps(str(root))[1:-1])
    try:
        body = json.loads(stdout)
        body["bridge"] = {"server_code_sha256": reply.get("server_code_sha256"), "client_code_sha256": code_sha256(),
                          "same_code": reply.get("server_code_sha256") == code_sha256(),
                          "server_restart_needed": reply.get("server_restart_needed")}
        stdout = json.dumps(body, indent=2) + "\n"
    except ValueError:
        pass
    return code, stdout, reply.get("stderr", "")
