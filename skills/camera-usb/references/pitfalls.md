# Failure signatures

Entries come from real agent sessions driving a Nikon Z 8 over usbipd/WSL2 with
libgphoto2 2.5.31 to 2.5.33, unless marked: "virtual camera" was observed on gphoto2's
built-in Directory Browse camera, "reported" comes from a third-party report those
sessions relied on. Messages are quoted as they appeared. "General" marks behaviour
expected on other PTP cameras; the rest is specific to that setup.

## Finding the camera

| Symptom | Cause | Do |
| --- | --- | --- |
| `lsusb 2>/dev/null` prints nothing, read as "camera detached" | `lsusb` was not installed; stderr was hidden | Check presence in sysfs (`doctor`); never hide stderr in a diagnosis. General |
| `Permission denied` opening `/dev/bus/usb/002/002` | node is `root:root 0664` | udev rule on VID:PID (see setup). General |
| `chgrp: cannot access '/dev/bus/usb/002/002': No such file or directory` | the camera re-enumerated as `002/003` meanwhile | never name a node or `usb:BBB,DDD` port; detect per operation. General |
| One message, `not found or permission denied`, for every failure | a tool collapsed absent, claimed, permission and re-enumerating into one error | distinguish them; `doctor` shows presence, access and holders separately. General |
| Windows `usbipd list` says `Attached`, WSL sees nothing | Windows state lags after re-enumeration | trust WSL sysfs; keep `usbipd attach --auto-attach` running (`camusb.py attach`) |
| Camera gone after every power cycle or firmware update | plain `usbipd attach` does not survive re-enumeration | auto-attach; before it, the person re-attached by hand after every flash |
| `usbipd: The term 'usbipd' is not recognized` | usbipd-win not installed | install with winget as administrator, reopen PowerShell |
| Container: `unable to initialize usb spec`, empty `--auto-detect` | no USB devices in the container | bridge from the host (see setup). General |

## Operating with gphoto2

| Symptom | Cause | Do |
| --- | --- | --- |
| Camera keeps jumping to "Connected to computer", menus unusable | a helper polled with captures and settings every few seconds while the person worked the menus | never poll while the person operates the camera; act once after "done". General (UI lock varies by body) |
| `firmwareversion not found in configuration tree` | key names came from docs for other bodies (`deviceversion`, `expprogram` on this body) | read `gp config` from the real camera first. General |
| Capture printed `Keeping file /capt0000.jpg on the camera`, nothing on the card | `capturetarget` was `Internal RAM`; `--keep` only means "do not delete" | pin and read back the target in the same invocation (`gp capture --target card`). General for libgphoto2 |
| Exit status 0 although an action failed (virtual camera) | gphoto2 continues after a failed action | treat `*** Error` as failure; verify outcomes. General |
| `--filename preview.jpg` produced `thumb_preview.jpg`; `--capture-movie` wrote `movie.mjpg`; preview exited 2 | gphoto2 names these itself | discover outputs by listing the run directory. General |
| 8 of 9 previews over 23 minutes byte-identical | single `--capture-preview` calls returned a stale buffered frame | use a short stream and require distinct frames (`gp preview`) |
| `Movie capture finished (905 frames)` from 148 distinct frames | gphoto2 polls faster than live view refreshes | count distinct frames; never call it frame rate. General |
| `list-files` parsed `"mime": "8256x5504"` | newer gphoto2 prints dimensions before the MIME type | parser accepts optional dimensions |
| `--get-file 0002` read as an index, not a name (virtual camera) | gphoto2 reads bare numbers as indexes | download by exact name with an extension; names are case-sensitive. General |
| `Overwrite? [y|n] *** Error` with stdin closed (virtual camera) | download into a directory that already holds the file | fresh run directory per operation, never `--force-overwrite`. General |
| ISO set to 400 over USB, frame says 12800 | Auto ISO (a menu-only setting) overrides it | `--expect ISO=400`; ask the person to switch Auto ISO off. General for bodies with Auto ISO |
| `shutterspeed` shows `Readonly: 1` with one choice | read-only in aperture priority | set the exposure mode first, in its own `set`. General |
| `--set-config shutterspeed=...` reported success, readback unchanged | a write that did not take | `set` reads back and fails on mismatch. General |
| ISO back at 100, capture target reset after a firmware update; a whole run silently voided | settings do not survive updates or restarts | after every re-attach, set and read back everything the experiment depends on. General |
| `PTP Device Busy (0x2019)` repeated, then gphoto2 gives up; live view `Invalid Status` / `Hardware Error` | body state left by an experimental shot while USB stayed healthy | do not blame USB; probe live view after risky steps; only a power cycle cleared it |
| Card folder `100NZ_8` assumed; real `101NCZ_8` | folder names are firmware-defined and increment | `gp ls` before `ls FOLDER` or `download`. General |
| Stored `--summary` output contained the serial number | summary and config include it | tools redact stored output; frames still carry it in EXIF. General |

## Sessions, crashes and recovery

| Symptom | Cause | Do |
| --- | --- | --- |
| `OpenSession 0x201e` on every run, a loop that never progressed | an aborted run left a session open and a failed open leaked the libusb claim | accept `0x201E`; run full cleanup on a failed open. General |
| Vendor status refused for a few seconds right after a shot, then fine | probably the body finishing the capture (not established) | retry reads with a bounded delay; never retry the shutter. General |
| `PTP No Device` ~20 s after triggering, `vhci_hcd: connection closed` | the body hung in the capture path and a watchdog restarted it | bisect on the device, one variable per shot; the emulator did not reproduce it |
| Same host signature, but the camera had not crashed | it was in a modal "upload priority" state that a shutter half-press cleared | ask what the screen shows before prescribing recovery; re-read device state before assuming it lost. General |
| Agent asked for a battery pull | a soft hang needed only power off and on | ask for off/on first. General |
| After standby with USB attached, every debug operation answers `0x2005` (reported, custom debug runtime) | standby disabled the debug path | keep the body awake; power cycle to recover |
| An unverified vendor read timed out, then stalled, and the body could not leave its service mode (reported, another model) | the operation is not implemented the same way on that model | never probe operations on a live body; power cycle recovers. General |
| Vendor write answered `0x201d` and nothing else | rejection without diagnostic context | have device code echo what it rejected; each blind retry cost a firmware flash |
| First read after a restart refused, and the shot hung | device-side state was created lazily on first contact, inside the capture path | require a successful status read after every re-enumeration before real work |
| A tool call that wrapped a real capture was interrupted, outcome unknown | the session ended mid-call | read the run directory, journal and camera file list; never re-shoot blindly. General |

## Agent processes

| Symptom | Cause | Do |
| --- | --- | --- |
| `pkill -f "python3 drive.py"` exited 144 and killed a background wait | the pattern matched the agent's own shell | kill by recorded PID, or bracket the pattern (`'[d]rive.py'`). General |
| Port 8765 taken by another agent's server | several agents on one host | check `ss -ltnp`, pick another port, tell the person the new URL. General |
| Camera calls from an unknown caller during an acceptance run | two agents used one camera without coordination | one owner per experiment; `doctor` shows recent operations from other directories. General |
| `ValueError: unsupported format character ';'` starting an HTML server | `%`-formatting a template containing CSS `100%;` | use a placeholder and `.replace()`. General |
| Physical test requested that had already been done | prior evidence lived in another tool's local transcripts | search existing records before asking for camera time. General |
| A long manual test awaited with `sleep` until the turn was aborted | sleep-polling for a person | ask the person to report when done. General |
