"""Read-only readiness report: host kind, visible cameras, device access, holders, tools.

Nothing here opens a USB device, so it is safe while another process uses the camera.
"""

from __future__ import annotations

import ctypes.util
import grp
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess

import hostlock
from ptpusb import find_cameras


def host() -> dict:
    release = Path("/proc/sys/kernel/osrelease").read_text().strip() if Path("/proc/sys/kernel/osrelease").exists() else ""
    vhci = any("USB/IP" in (p / "product").read_text(errors="replace")
               for p in Path("/sys/bus/usb/devices").glob("usb*") if (p / "product").exists())
    return {
        "wsl": "microsoft" in release.lower(),
        "container": Path("/.dockerenv").exists() or Path("/run/.containerenv").exists(),
        "usbip_host_controller": vhci,
        "dev_bus_usb_visible": Path("/dev/bus/usb").is_dir(),
        "uid": os.getuid(),
    }


def holders(node: Path) -> list[dict]:
    """Processes, among those this user may inspect, that hold the device node open."""
    found = []
    for proc in Path("/proc").glob("[0-9]*"):
        try:
            if any(os.readlink(fd) == str(node) for fd in (proc / "fd").iterdir()):
                cmd = (proc / "cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace").strip()
                found.append({"pid": int(proc.name), "command": cmd[:200]})
        except OSError:
            continue
    return found


def tool_versions() -> dict:
    versions = {"libusb": ctypes.util.find_library("usb-1.0"), "exiftool": shutil.which("exiftool")}
    gphoto2 = shutil.which("gphoto2")
    versions["gphoto2"] = gphoto2
    if gphoto2:
        out = subprocess.run([gphoto2, "--version"], capture_output=True, text=True, timeout=20,
                             env={**os.environ, "LC_ALL": "C"}).stdout
        for name in ("gphoto2", "libgphoto2", "libgphoto2_port"):
            match = re.search(rf"^{name}\s+(\S+)", out, re.M)
            versions[f"{name}_version"] = match[1] if match else None
    return versions


def camera_report(camera) -> dict:
    node = camera.node
    entry = {
        "model": camera.model, "manufacturer": camera.manufacturer, "usb_id": camera.usb_id,
        "port": camera.port, "node": str(node), "interface": camera.interface,
        "speed_mbps": camera.speed_mbps, "packet_size": camera.packet_in,
        # usbfs means a user-space program (gphoto2, libusb) has claimed the interface.
        "claimed": camera.driver == "usbfs",
        "kernel_driver": camera.driver if camera.driver not in (None, "usbfs") else None,
    }
    try:
        st = node.stat()
        entry["node_mode"] = stat.filemode(st.st_mode)
        entry["node_owner"] = f"{st.st_uid}:{st.st_gid}"
        entry["accessible"] = os.access(node, os.R_OK | os.W_OK)
    except OSError as exc:
        entry["accessible"] = False
        entry["node_error"] = exc.strerror
    entry["holders"] = holders(node)
    return entry


def advice(report: dict) -> list[str]:
    tips = []
    h, cams = report["host"], report["cameras"]
    if not cams:
        if h["wsl"]:
            tips.append("No camera in WSL. Run `camusb.py attach --usb-id VID:PID`; it reports what the person must "
                        "do on Windows (install usbipd-win, share the camera once as administrator) and keeps the "
                        "camera attached across re-enumeration. The camera must be on and in PTP/MTP USB mode.")
        elif h["container"]:
            tips.append("No camera in the container. Run `camusb.py bridge serve --root DIR` on the host that owns "
                        "USB and `camusb.py --bridge DIR doctor|info|gp ...` from here, with DIR mounted on both "
                        "sides.")
        else:
            tips.append("No Still Image interface on the bus. Check power, cable, and the camera's USB mode.")
    for cam in cams:
        if not cam["accessible"]:
            vid, pid = cam["usb_id"].split(":")
            try:
                group = grp.getgrgid(os.getgid()).gr_name
            except KeyError:   # a gid without a name, common in containers
                group = str(os.getgid())
            tips.append(f"{cam['node']} is {cam.get('node_mode')} {cam.get('node_owner')}. Ask the person to add, "
                        f"as root, /etc/udev/rules.d/70-camera-usb.rules containing: SUBSYSTEM==\"usb\", "
                        f"ENV{{DEVTYPE}}==\"usb_device\", ATTR{{idVendor}}==\"{vid}\", ATTR{{idProduct}}==\"{pid}\", "
                        f"GROUP=\"{group}\", MODE=\"0660\"; then `udevadm control --reload-rules && udevadm "
                        "trigger`, or re-attach the camera. The rule follows the camera across re-enumeration.")
        if cam["kernel_driver"]:
            tips.append(f"Kernel driver {cam['kernel_driver']} owns the interface; unbind it rather than detaching "
                        "it from a camera tool.")
        if cam["holders"]:
            tips.append(f"{cam['node']} is open in {[(x['pid'], x['command']) for x in cam['holders']]}. Find out "
                        "whose work that is (another agent, a desktop camera monitor) before touching the camera.")
        elif cam["claimed"]:
            tips.append("The camera interface was claimed during the check by a process that is gone or that you "
                        "cannot inspect: someone polls the camera with short-lived commands. Find out who before "
                        "touching it; check again to see whether it repeats.")
    busy = report["activity"]["in_progress"]
    if busy:
        tips.append(f"A camera operation is running now: {busy.get('operation')} from {hostlock.origin(busy)}.")
    others = {hostlock.origin(e) for e in report["activity"]["recent"]} - {hostlock.origin(hostlock.caller())}
    if others:
        tips.append(f"Camera operations from other working directories in the last 30 minutes: {sorted(others)}. "
                    "Another agent may be mid-experiment; agree on ownership before changing camera state.")
    if not report["tools"]["gphoto2"]:
        tips.append("gphoto2 is not installed (Debian/Ubuntu: gphoto2).")
    if not report["tools"]["exiftool"]:
        tips.append("exiftool is not installed; `gp capture --expect` needs it (Debian/Ubuntu: "
                    "libimage-exiftool-perl).")
    if not report["tools"]["libusb"]:
        tips.append("libusb-1.0 is not installed (Debian/Ubuntu: libusb-1.0-0).")
    return tips


def activity() -> dict:
    """The operation holding the camera now, and camera operations on this host in the last 30 minutes."""
    return {"in_progress": hostlock.holder(), "recent": hostlock.recent(30)[-12:]}


def doctor(usb_id: str | None = None) -> dict:
    report = {"host": host(), "cameras": [camera_report(c) for c in find_cameras(usb_id)],
              "tools": tool_versions(), "activity": activity()}
    report["ready"] = len(report["cameras"]) == 1 and report["cameras"][0]["accessible"] \
        and not report["cameras"][0]["holders"] and not report["cameras"][0]["claimed"] \
        and not report["cameras"][0]["kernel_driver"]
    report["advice"] = advice(report)
    return report
