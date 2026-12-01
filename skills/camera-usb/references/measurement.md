# Measuring with a camera

## Test scenes on a monitor

`camusb.py scene serve` serves a full-screen page: uniform grey (`#777777`), a
ColorChecker 24 in sRGB on a dark surround, or any `solid:RRGGBB`. The page polls the
server every 0.3 s; `scene show NAME` increments a request token and returns only when
the page reports it drew that token, the heartbeat is fresh, and 1.5 s have passed for
the monitor to settle.

- The person opens the URL once on the monitor the camera sees and goes full screen
  (click the page, or the browser's own full-screen key). Until then the page shows a
  prompt over the scene and `show` keeps waiting, up to 300 s; it also waits while the
  tab is hidden. It prints once on stderr what the person must do; relay it.
- A browser your agent drives through DevTools or Playwright is a different, invisible
  browser.
- The server binds all interfaces so a Windows browser can reach a WSL server, or a
  display on another device can reach it by host address.
- If the port is taken (another agent's server), pick another and tell the person the
  new URL. Check with `ss -ltnp` first.
- An acknowledgement scheme that only accepts "recent" acks deadlocks when the scene
  does not change; tokens per request avoid that.
- The pointer is hidden on the page; check the frame for overlays anyway.

## Shooting a screen

- A sharply focused screen aliases with the sensor (a 2-pixel period, about ±20 codes
  of pattern on a uniform field). Switch to manual focus and defocus slightly; check a
  centre crop's spread or its FFT before trusting patch means.
- Frames of one scene drifted 3-4 % over minutes; whether from the display, the room
  light or exposure repeatability was not established. Compare looks through each
  frame's own RAW: map that frame's RAW to scene values, then compare its rendered
  JPEG with the model, instead of comparing JPEGs shot minutes apart.
- Metering differs per scene (a grey field and a chart metered a full stop apart).
  Analyse with each frame's recorded exposure, never the nominal compensation.
- A preset white balance measured off the screen can still render a cast; hold white
  balance fixed for the whole session rather than trusting it to be neutral.
- At very short shutter times, check for display flicker before reading low-signal
  frames.

## Verifying camera state per frame

Many settings cannot be read or written over PTP on a given body and libgphoto2
version (picture styles, auto ISO, lens corrections, custom firmware menus). The frame
is the reliable witness: `gp capture --expect TAG=VALUE` fails a capture whose
metadata disagrees.

- exiftool prints enumerations differently with and without `-n` (`STANDARD` vs
  `Standard`, `1` vs `sRGB`); `--expect` accepts either form, case-insensitively.
- Settings written over USB can be overridden by camera logic (Auto ISO replaced a
  requested ISO 400 with 12800). Expect the value you need in the frame.
- Read firmware identity from EXIF as well as PTP: PTP showed only major and minor
  (`V1.00` style) while EXIF carried the full build string with its custom suffix.
- Some vendors keep extra state in encrypted maker notes that exiftool can decrypt
  (Nikon ShotInfo). Such fields can serve as an in-camera debug channel; verify any
  offset you rely on twice, because verbose dumps can have gaps.

## Live view

- `gphoto2 --capture-preview` has returned one byte-identical stale frame for over 20
  minutes; `gp preview` records a short stream instead and fails when it holds fewer
  than two distinct frames.
- A 5-second stream returned about 900 frames but only 148 distinct ones: count
  distinct frames, and never report the returned count as the camera's frame rate.
- USB live view is not evidence of what the LCD or EVF shows; ask the person to look
  when that matters.
- Live view is also a cheap health probe after a risky operation: if it no longer
  starts, stop and record that before the next step.

## Experiment design

- Change one thing per step and order steps so each request to the person changes
  one menu item.
- Keep an append-only record per step: settings read back, trigger time, events in
  seconds from the trigger (`camera gone`, `camera back`), outcome (done, crash,
  timeout), post-step health. It survives context loss and camera restarts.
- Write falsified hypotheses down as falsified.
- Single-frame checks miss state that carries over between frames; run multi-step
  sequences without resets when history matters.
- Take a verification frame before the risky step, so a later failure is not blamed on
  setup.
