"""Keep a Windows USB camera attached to WSL across power cycles with usbipd-win.

`usbipd attach --auto-attach` re-attaches the camera every time it re-enumerates, which
removes the person from the reconnect loop. Windows' "Attached" state can lag behind
what WSL sees, and stale loops for an old bus id can linger, so presence is judged from
WSL's sysfs and existing loops are reported before a new one starts.
"""

from __future__ import annotations

from pathlib import Path
import re
import shutil
import subprocess
import time

import hostlock
from ptpusb import find_cameras

DEFAULT_EXE = Path("/mnt/c/Program Files/usbipd-win/usbipd.exe")


def executable() -> str | None:
    found = shutil.which("usbipd.exe") or shutil.which("usbipd")
    return found or (str(DEFAULT_EXE) if DEFAULT_EXE.exists() else None)


def parse_list(stdout: str) -> list[dict]:
    """Rows of the Connected section of `usbipd list`."""
    rows, section = [], None
    for line in stdout.splitlines():
        if line.strip().endswith(":") and not line.startswith(" "):
            section = line.strip()[:-1]
            continue
        match = re.match(r"^(\S+)\s+([0-9a-fA-F]{4}:[0-9a-fA-F]{4})\s+(.*?)\s{2,}(\S.*?)\s*$", line)
        if section == "Connected" and match:
            rows.append({"busid": match[1], "usb_id": match[2].lower(), "device": match[3], "state": match[4]})
    return rows


def attach_loops() -> list[dict]:
    """WSL-side usbip-auto-attach helpers that `usbipd attach --auto-attach` leaves running."""
    loops = []
    for proc in Path("/proc").glob("[0-9]*"):
        try:
            argv = (proc / "cmdline").read_bytes().split(b"\0")
        except OSError:
            continue
        if argv and Path(argv[0].decode(errors="replace")).name == "usbip-auto-attach":
            args = [a.decode(errors="replace") for a in argv if a]
            busid = args[args.index("--busid") + 1] if "--busid" in args else None
            loops.append({"pid": int(proc.name), "busid": busid})
    return loops


def wait_present(usb_id: str, wait_s: float) -> list:
    deadline = time.monotonic() + wait_s
    while True:
        cameras = find_cameras(usb_id)
        if cameras or time.monotonic() >= deadline:
            return cameras
        time.sleep(1)


def attach(usb_id: str, wait_s: float = 60) -> dict:
    """wait_s covers a camera still booting after a power cycle or firmware update."""
    exe = executable()
    report = {"usb_id": usb_id.lower(), "usbipd": exe, "ok": False}
    if not exe:
        report["error"] = ("usbipd-win is not reachable from WSL. Ask the person to install it in an administrator "
                           "PowerShell (`winget install --interactive --exact dorssel.usbipd-win`) and reopen it.")
        return report
    try:
        listed = subprocess.run([exe, "list"], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as exc:
        report["error"] = f"`usbipd list` did not run: {exc}; check WSL interop and usbipd-win"
        return report
    if listed.returncode:
        report["error"] = f"`usbipd list` failed ({listed.returncode}): {listed.stderr.strip()[-500:]}"
        return report
    rows = [r for r in parse_list(listed.stdout) if r["usb_id"] == report["usb_id"]]
    report["windows"] = rows
    loops = attach_loops()
    report["attach_loops"] = loops
    if len(rows) != 1:
        report["error"] = (f"Windows lists {len(rows)} devices with {usb_id}. Check that the camera is on, "
                           "connected by a data cable and in its PTP/MTP USB mode.")
        return report
    busid = rows[0]["busid"]
    stale = [loop for loop in loops if loop["busid"] != busid]
    if stale:
        report["stale_loops"] = stale
    if rows[0]["state"].lower().startswith("not shared"):
        report["error"] = (f"The camera is not shared yet. Ask the person to run, once, in an administrator "
                           f"PowerShell: usbipd bind --busid {busid}")
        return report
    if not any(loop["busid"] == busid for loop in loops):
        log = hostlock.runtime_dir() / f"usbipd-attach-{busid}.log"
        with log.open("a") as stream:
            process = subprocess.Popen([exe, "attach", "--wsl", "--busid", busid, "--auto-attach"],
                                       stdin=subprocess.DEVNULL, stdout=stream, stderr=subprocess.STDOUT,
                                       start_new_session=True, cwd="/")
        report["started"] = {"pid": process.pid, "busid": busid, "log": str(log)}
        hostlock.journal({"op": "attach", "busid": busid, "pid": process.pid})
    cameras = wait_present(usb_id, wait_s)
    report["wsl_sees_camera"] = bool(cameras)
    if cameras:
        report["camera"] = {"model": cameras[0].model, "node": str(cameras[0].node)}
        report["ok"] = True
    else:
        report["error"] = (f"WSL does not see {usb_id} after {wait_s:.0f} s, whatever Windows reports. Check the "
                           "attach log and whether the camera is awake.")
    return report
