---
name: camera-usb
description: "Drive, test and debug a physical camera over USB (PTP) as an agent: reach it through usbipd/WSL or a container, read and set its configuration, capture with verified metadata, take live view, copy files, query PTP vendor capabilities, show test scenes on a monitor, and work with the person holding the camera. Use when a task needs a real camera's state, frames or files, or when camera firmware or settings must be verified on hardware."
---

# Camera over USB

You are operating someone's physical camera. It is shared, stateful hardware: a person
holds it, other agents may be using it, and some actions cannot be undone (a fired
shutter, a firmware update, a vendor operation that wedges the body until a power
cycle). Prefer the smallest action that answers the question, and record evidence for
every action you take.

The tools live in `scripts/` next to this file (`${CLAUDE_SKILL_DIR}/scripts` in Claude
Code). Below, `camusb.py` means `python3 <this skill's directory>/scripts/camusb.py`;
start with `camusb.py --help`. They need Linux, Python 3.10+, libusb-1.0, and for `gp`
the gphoto2 CLI; `--expect` needs exiftool. Every command prints one JSON object and
exits 0 (ok), 1 (failed; a `gp` result's `sent` says whether the camera received a
command, so read it before deciding what happened) or 2 (refused, usage error, or
nothing was sent to the camera: no single camera, camera busy or held, no bridge).
Camera operations take a per-user lock and append to a private journal, so agents of
one user on one host queue instead of colliding and can see each other's recent work.
Tools that do not use them (plain gphoto2, your own scripts) bypass both.

## Before touching the camera

1. Look for existing evidence first: earlier sessions, run directories, notes. Do not ask
   the person to repeat physical work that was already done and recorded.
2. Run `camusb.py doctor`. It reads sysfs and `/proc` only, never opens the device, and
   is safe while someone else uses the camera. It reports the host (WSL, container,
   USB/IP), each camera's node, permissions, packet size, which processes hold it, the
   operation in progress and camera operations from other directories in the last 30
   minutes, plus advice. Do not diagnose with `lsusb 2>/dev/null`: a missing `lsusb`
   then reads exactly like a detached camera.
3. If another agent is working with the camera, agree on ownership before changing any
   camera state. One agent owns the camera for a whole experiment; the others do not
   touch it, not even to read, because every read opens a PTP session.
4. Say what "read-only" means for this task. Changing settings or starting live view
   changes volatile state; captures add files; vendor operations may change anything.
   Snapshot the configuration (`gp config`) before the first change so you can restore
   what you found and diff it afterwards.

## Reaching the camera

- The camera must be on, in its PTP/MTP USB mode (not a phone-pairing or network mode),
  and awake. Standby with USB attached has been reported to disable a body's debug paths
  until a power cycle, and auto power-off makes every timeout ambiguous; lengthen or
  disable both for long sessions.
- The tools address one camera per host. Two attached bodies of the same model cannot
  be told apart; detach one.
- Every re-enumeration (power cycle, battery swap, firmware update, re-plug) gives the
  camera a new bus address. Never hard-code `/dev/bus/usb/BBB/DDD` or `usb:BBB,DDD`;
  the tools detect the camera on every operation. Grant access with a udev rule keyed
  on vendor and product ID (`doctor` prints the exact rule), not with a `chmod` on
  today's node.
- WSL: once the person has installed usbipd-win and shared the camera, run
  `camusb.py attach --usb-id VID:PID`. It keeps one `usbipd attach --auto-attach` loop
  running, so power cycles and firmware updates no longer need the person to re-attach.
  Windows can say `Attached` while WSL sees nothing; trust WSL. See
  [setup](references/setup.md).
- Container: do not fight to pass USB in. Run `camusb.py bridge serve --root DIR` on
  the host that owns the camera, with `DIR` mounted on both sides, and call
  `camusb.py --bridge DIR gp ...` from the container. The bridge runs the current code
  for every request, so editing the tools does not require restarting it; only a change
  to the bridge's own code does, and replies then say `server_restart_needed`. Replies
  also say whether both sides run the same code. Run host and bridge as the same user
  so they share the lock and journal.

## gphoto2 operations

`camusb.py gp [--runs DIR] [--model MODEL] OPERATION`. Each operation detects exactly
one camera, runs one gphoto2 invocation in a new run directory (default
`./camera-runs/`), and writes `result.json` with the command, output, files and their
SHA-256 beside the artifacts. Serial numbers are redacted from stored output.

- **Learn this camera's keys first.** `gp config` lists every setting, its current value,
  choices and whether it is read-only. Key names differ between models and libgphoto2
  versions; never take them from documentation for another body.
- **Settings.** `gp set KEY=VALUE ...` writes and reads every key back in the same
  invocation; a different readback fails the operation. Change the exposure mode in its
  own `set` first: which keys are writable depends on it (shutter speed is read-only in
  aperture priority).
- **Captures.** `gp capture [--target ram|card]` pins the capture target, reads it back
  before the shutter, and requires every new file to be kept in that target. The
  default `ram` writes nothing to the card, so a RAM capture is no evidence about card
  writing. If the target cannot be set, gphoto2 still shoots into the old one and the
  result fails; because every capture keeps its files, such a shot is never deleted
  from the card. Kept RAM objects stay in the camera's buffer; whether a long RAM
  session fills it is untested, so prefer the card for long runs. A failed, timed-out
  or unverified capture is never repeated by the tool and says the shutter may have
  fired. Look at the camera's files before shooting again.
  When the shot itself may hang the body, use `gp trigger` (card, no download) and
  check the new file with `gp ls`, so a failed download cannot pass for a failed shot.
- **Check the frame, not the request.** Many settings are reachable only from the
  camera's menus, and some override what you set (Auto ISO replaces the ISO you wrote).
  Pass `--expect TAG=VALUE` (exiftool tags, e.g. `ISO=400`,
  `Nikon:PictureControlName=Standard`) so the capture fails when the frame's own
  metadata disagrees. Comparison ignores case and accepts printed or numeric forms.
  Without exiftool, `--expect` is refused before the shutter.
- **Live view.** `gp preview [--seconds N]` records a short live-view stream and keeps
  the last frame. It fails when every frame is identical: single `--capture-preview`
  calls have returned the same stale frame for many minutes. Returned frames are not
  the camera's frame rate (count distinct frames), and USB live view is not proof of
  what the LCD or EVF shows.
- **Files.** `gp ls` lists every storage folder as a full path and `gp ls FOLDER` the
  files in that one folder; folder names are firmware-defined, so list before you
  guess. `gp download FOLDER NAME ...` copies by exact name into a new directory; bare
  numbers are refused because gphoto2 reads them as indexes. Nothing on the camera is
  ever deleted, overwritten or uploaded.
- **Exit status lies.** gphoto2 continues after a failed action and can exit 0; the tool
  treats any `*** Error` as failure and verifies outcomes (readbacks, kept files, names).

## When the camera drops out or comes back

- "Gone from USB" has at least three causes that look identical from the host: the
  body crashed and a watchdog is restarting it, the body entered a modal state (one was
  cleared by half-pressing the shutter), or the USB link was torn down. Ask the person
  what the screen shows before prescribing recovery, and ask for power off and on
  before a battery pull.
- A changed bus address means the camera re-enumerated (restart, re-plug or
  re-attach); the same address with a refusing camera means it is locked up, not
  restarted.
- After every return, wait until a harmless read succeeds, then set and read back
  everything the next step depends on: firmware updates and restarts reset settings,
  and one voided run went unnoticed until a readback.
- If a call that wrapped a capture was interrupted, recover its outcome before doing
  anything else: its `result.json` still says `"status": "running"`, the journal
  (`doctor`) has its start without an end, the lock stays held until the gphoto2 it
  started exits, and the camera's file list shows what landed. Never re-shoot blindly.
- For multi-step experiments keep your own append-only log, one record per step:
  settings read back, trigger time, events in seconds from the trigger, outcome
  (done, crash, timeout), and a health probe such as `gp preview`. It is what survives
  context loss and camera restarts. See [measurement](references/measurement.md).

## Raw PTP and vendor operations

`camusb.py info` reads the PTP DeviceInfo over libusb (no session, no serial): the
vendor extension and every supported operation, event and device property, with vendor
codes listed separately. Use it to learn what the body offers beyond gphoto2. For your
own experiments import `scripts/ptpusb.py`: it finds the Still Image interface in sysfs,
claims it without detaching kernel drivers, frames transactions, handles zero-length
packets, and marks the session broken after any transport error. Hold
`hostlock.camera_lock("what you do")` around each session and record it with
`hostlock.journal({...})`, so other agents queue behind you and `doctor` shows your work.

- Work out what an operation does (documentation, firmware analysis) before sending it.
  Never probe unknown opcodes or parameters on a live body; an unverified vendor
  operation has wedged a camera's USB stack until a power cycle.
- Put an explicit allowlist of the opcodes a tool may send in the tool itself, and keep
  read and write tools separate. Check vendor status words in the response parameters,
  not only the response code.
- Leave every mode you enter on every path, including errors. After a transport
  timeout the byte stream is unknown: close and reopen rather than continuing.
- Before anything that writes firmware or persistent memory, require a full battery and
  the person's explicit go-ahead, and know the recovery route.
- If you also write the device-side code, make experiments selectable over USB instead
  of one firmware build per trial, and make every refusal say what it refused.

Protocol details and failure signatures: [PTP over USB](references/ptp.md).

## Working with the person

- **Never poll the camera while the person operates it.** Every gphoto2 or PTP call
  opens a session. A helper that polled every few seconds kept a body on its "connected
  to computer" screen and locked the person out of the menus. Touch the camera only
  when they say they are done, then verify once.
- Batch every physical request into one message: exact menu paths, the values you need,
  numbers instead of adjectives ("red, green and blue objects filling about half the
  frame"), and what you will do next ("then I take one grey and one chart frame,
  about 10 s"). Use a structured question with fixed answers when your harness has one.
- After "done", read back what USB can reach and take one verification frame for what
  only the frame's metadata shows; report the remaining differences as a short list.
- Things only the person can do: install usbipd and share the camera, install udev
  rules as root, flash firmware from the card (PTP storage is usually read-only with
  delete), change menu-only settings, focus, power cycle. Ask in batches, because each
  costs them a round trip. A firmware request names the file, its SHA-256, the version
  the camera will then report, what to do if it fails and how to roll back.
- Do not sleep-poll for a long manual test; ask them to tell you when it is done.
- Order experiments so each step changes one thing, and say which step comes next.
- End every session with a hand-back list: settings to restore (including menu-only
  ones), pages to close, servers you stopped.

## Test scenes on a monitor

When there is no physical target, show one on a monitor the camera sees:
`camusb.py scene serve [--port P]`, ask the person to open the printed URL on that
monitor once and go full screen, then `camusb.py scene show grey|chart|solid:RRGGBB`
before each capture. `show` returns only after the live page shows that very request
on screen (not behind its full-screen prompt, not in a hidden tab) and has settled. It
waits up to 300 s for the person and prints once on stderr what they must do; give it
a long enough tool timeout, or run it in the background and relay that line. A browser
your agent controls is not the person's monitor. Defocus slightly to remove moiré from
the screen's pixel grid, and normalise comparisons through each frame's own RAW: frames
of one scene drifted 3-4 % over minutes, from the display, the room light or exposure
repeatability. More in [measurement](references/measurement.md).

## Evidence

- Report observed, inferred and unverified separately. A tool's success message is not
  evidence; the run directory is. Its `result.json` names no local paths or callers
  (those stay in the private journal). Label each claim with where it was observed
  (camera or emulator): an emulator that completes a path says nothing about the
  body's timing.
- Read firmware identity from a fresh frame's EXIF as well as from PTP: the PTP version
  string can omit the build suffix that distinguishes a custom build.
- Prove card writing by capturing to the card, downloading the file by name and
  comparing hashes; prove "no side effects" by diffing configuration snapshots.
- Frames carry the camera's serial number in their metadata. Strip it before sharing.

## Process hygiene

- Stop processes by the PID you recorded; `pkill -f PATTERN` can match and kill your
  own shell. Bound every camera command with a timeout.
- Check that a port is free before serving on it, and tell the person if the URL changes.
- Leave nothing running that touches the camera between requests.

Known failure signatures with causes and fixes: [pitfalls](references/pitfalls.md).
