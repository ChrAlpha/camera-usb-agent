# camera-usb-agent

An agent skill, with its tools, for driving and debugging a physical camera over USB:
reach it from WSL or a container, read and change its settings, capture with verified
metadata, take live view, copy files, inspect its PTP capabilities, show test scenes on
a monitor, and work with the person holding the camera.

It distils what went wrong and what worked when coding agents tested camera firmware and
image pipelines on a real body over many sessions: cameras that re-enumerate after every
power cycle, previews that return the same stale frame for twenty minutes, captures that
never reach the card, settings the camera silently overrides, polling that locks the
person out of the menus, two agents sharing one camera, and recoveries that needed a
half-pressed shutter rather than a battery pull.

## Install

Claude Code:

```sh
claude plugin marketplace add ChrAlpha/camera-usb-agent
claude plugin install camera-usb@camera-usb-agent
```

Codex:

```sh
codex plugin marketplace add ChrAlpha/camera-usb-agent
codex plugin add camera-usb@camera-usb-agent
```

Other agents: copy or link `skills/camera-usb` into the agent's skills directory. The
skill is self-contained; its tools are in `skills/camera-usb/scripts`.

Requirements on the machine that owns the camera: Linux (including WSL2), Python 3.10+,
libusb-1.0, gphoto2, and exiftool for metadata checks. No Python packages.

## What is inside

- [`SKILL.md`](skills/camera-usb/SKILL.md): how an agent should approach a camera, step
  by step, with the reasons.
- [`references/`](skills/camera-usb/references): setup for WSL, udev and containers;
  PTP framing and vendor-operation discipline; measuring with a camera and a monitor;
  a catalogue of failure signatures with their causes.
- [`scripts/camusb.py`](skills/camera-usb/scripts/camusb.py): one command line for the
  tools.

| Command | Does |
| --- | --- |
| `doctor` | Read-only readiness report from sysfs and `/proc`: host kind, camera, permissions, who holds it, recent camera operations on this host |
| `attach --usb-id VID:PID` | WSL: keep the camera attached across power cycles with usbipd-win auto-attach |
| `info` | PTP DeviceInfo over libusb: vendor extension, operations, properties (no serial number) |
| `gp ...` | gphoto2 operations, each in its own run directory with `result.json` and file hashes: `config`, `get`, `set` (read back), `capture` (target pinned and verified, `--expect` metadata checks), `trigger`, `preview` (stream with stale-frame detection), `ls`, `download` |
| `bridge serve` / `--bridge DIR` | Run the camera commands on the host that owns USB, from a container |
| `scene serve` / `scene show` | Full-screen test scenes on a monitor, with a handshake that confirms what was drawn |

The tools never retry a shutter action, never delete, overwrite or upload camera files,
redact serial numbers from stored output, and serialize camera operations across one
user's agents on a host.

```console
$ python3 skills/camera-usb/scripts/camusb.py doctor
$ python3 skills/camera-usb/scripts/camusb.py gp set iso=400 whitebalance=Daylight
$ python3 skills/camera-usb/scripts/camusb.py gp capture --target card --expect ISO=400
```

## Evidence base

The lessons and the gphoto2 behaviour were observed on a Nikon Z 8 attached to WSL2
through usbipd-win, with libgphoto2 2.5.31 to 2.5.33. The PTP rules apply to any PTP
camera; configuration keys, menus, file naming and vendor operations differ between
bodies, and the skill says which is which.

## Development

```sh
python3 -m unittest discover -s tests
```

The tests use a fake gphoto2 that prints what gphoto2 printed for the real camera, a
simulated USB endpoint with packet semantics, a fixture sysfs tree and a simulated
scene page. They need no camera.

## License

MIT
