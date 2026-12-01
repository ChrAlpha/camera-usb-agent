# Reaching the camera

## Packages (Debian/Ubuntu names)

`gphoto2` (pulls libgphoto2), `libusb-1.0-0`, `libimage-exiftool-perl`. The camera must
appear in `gphoto2 --list-cameras`; a body newer than your libgphoto2 may be missing
or only partly supported, and the set of configuration keys depends on the version.

## The camera itself

- USB data cable into a data-capable port; camera on and awake.
- The camera's USB mode must be PTP/MTP. Phone-pairing, network-over-USB and
  mass-storage modes hide the PTP interface.
- Lengthen or disable auto power-off and standby for long sessions. A sleeping body
  makes every timeout ambiguous, and standby with USB attached has been reported to
  disable debug paths until a power cycle.

## Device permissions (any Linux host)

The node `/dev/bus/usb/BBB/DDD` is usually `root:root 0664`, so opening it fails with
`Permission denied` / `LIBUSB_ERROR_ACCESS`. The bus address changes at every
re-enumeration, so a `chmod` on today's node is lost after the next power cycle and a
command that names the old node fails with `No such file or directory`. Install a
udev rule keyed on the IDs instead (as root; `camusb.py doctor` prints it with your IDs
and group):

```
# /etc/udev/rules.d/70-camera-usb.rules
SUBSYSTEM=="usb", ENV{DEVTYPE}=="usb_device", ATTR{idVendor}=="04b0", ATTR{idProduct}=="0451", GROUP="<your group>", MODE="0660"
```

Then `udevadm control --reload-rules && udevadm trigger`, or re-attach the camera.
An agent usually cannot sudo without a password: give the person these lines in one
message.

Desktop Linux: GVfs or KDE camera services claim PTP cameras on hotplug. `doctor` lists
the processes holding the node; stop or mask the service rather than racing it.

## WSL2 with usbipd-win

USB devices reach WSL only through usbipd-win on the Windows side.

1. Install, once, in an administrator PowerShell:
   `winget install --interactive --exact dorssel.usbipd-win`, then reopen the shell.
   `usbipd: The term 'usbipd' is not recognized` means this step is missing.
2. `usbipd list` shows `BUSID  VID:PID  DEVICE  STATE`. Share the camera, once, in an
   administrator PowerShell: `usbipd bind --busid <BUSID>`.
3. Attach with auto-attach, so every re-enumeration re-attaches without the person:
   from WSL, `camusb.py attach --usb-id VID:PID` finds the bus id, starts
   `usbipd.exe attach --wsl --busid <BUSID> --auto-attach` in the background unless a
   loop for that bus id already runs, and waits up to 60 s until WSL's sysfs shows the
   camera.
   WSL reaches `usbipd.exe` through interop under `/mnt/c/Program Files/usbipd-win/`.

Notes from real sessions:

- Windows' `Attached` can be stale: `usbipd list` said `Attached` while WSL saw nothing.
  Judge presence from WSL (`doctor`, sysfs), never from the Windows state.
- An auto-attach loop gives up after the camera stays away long enough, and old loops
  for another bus id can linger (`usbip-auto-attach ... --busid 2-1` processes in WSL).
  `attach` reports loops for other bus ids as `stale_loops`; keep exactly one owner.
- The loop's log is a free timeline of drops and returns, but it can lag minutes
  behind; use it for history and sysfs for now.
- `usbipd: warning: Unknown USB filter '...' may be incompatible with this software;
  'bind --force' may be required.` has been harmless: plain bind and attach worked. Use
  `--force` only if bind actually fails.
- `Detected networking mode 'mirrored'` means a server in WSL is reachable from Windows
  at `http://localhost:PORT`, which the monitor test scene relies on.
- Kernel log on disconnect: `vhci_hcd: connection closed` then
  `usb 2-1: USB disconnect, device number N`. Many `vhci_hcd: urb->status -104` /
  `unlink->seqnum` lines are ordinary and earlier; correlate `dmesg` timestamps with the
  command's own wall clock before blaming them.

## Containers

A dev container normally has no `/dev/bus/usb` (`lsusb`: `unable to initialize usb
spec`, empty `gphoto2 --auto-detect`), and re-plumbing devices into a running container
is rarely possible from inside it. Run the camera on the host that owns USB and use the
bridge:

```
host$       python3 scripts/camusb.py bridge serve --root /shared/camusb
container$  python3 scripts/camusb.py --bridge /mounted/camusb gp summary
```

- The root directory must be the same directory on both sides (find the mapping in
  `/proc/self/mountinfo` or `findmnt`, do not assume it); paths in replies are rewritten
  to the client's mount.
- Run the bridge as the same user as any agent working on the host directly: the lock
  and journal are per user (`/run/user/<uid>/camusb`, or `/tmp/camusb-<uid>` without a
  login session), and the socket is `0660` (a shared group also reaches it).
- A Unix socket path must be shorter than 108 bytes.
- The server runs each request as a fresh `camusb.py` process, so changing the tools
  does not cost the person a server restart; only changes to `bridge.py` or
  `hostlock.py` do, and replies then report `bridge.server_restart_needed`. Replies also
  report `bridge.same_code`, whether host and container run the same code.
- Requests run concurrently; camera operations still queue on the host lock, so
  `--bridge DIR doctor` answers while a capture runs.
- Prove the socket path before the camera arrives: `--bridge DIR doctor` works with no
  camera attached.
