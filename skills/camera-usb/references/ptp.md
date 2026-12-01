# PTP over USB

## Framing

PTP (ISO 15740) runs over the Still Image interface (class 06/01/01): one bulk OUT, one
bulk IN, one interrupt IN endpoint. Every phase is a container with a 12-byte header,
little-endian: `uint32 length, uint16 type (1 command, 2 data, 3 response, 4 event),
uint16 code, uint32 transaction id`, followed by up to five `uint32` parameters
(command, response) or the payload (data).

- A transaction is command, optional data phase (either direction), response. The
  response's parameters carry results; vendor operations often put their real status
  there while the response code still says OK, so check both.
- Transaction id 0 outside a session (GetDeviceInfo, OpenSession), then 1, 2, ... A
  reply with another id means the stream is out of step.
- `OpenSession` answering `0x201E Session_Already_Open` means an earlier process died
  with its session open. Treat it as success; otherwise every later run fails at the
  same point.
- A transfer that fills its last USB packet exactly is ended by a zero-length packet.
  Hosts must send one after such a data phase; reading exactly the announced container
  length, instead of a large buffer, avoids depending on the device sending one.
  SuperSpeed bulk packets are 1024 bytes, high speed 512.
- After any transport error (timeout, stall, short write, unexpected container) the
  byte stream is unknown. Close, release the interface and open again; do not send
  more transactions, not even CloseSession, on the old stream.
- On every failure path release the interface and close the handle. A leaked claim
  plus a leaked session made one host tool fail on every later run.

`scripts/ptpusb.py` implements all of the above; hold `hostlock.camera_lock()` around
its sessions and record them with `hostlock.journal()` so other agents see them.
`camusb.py info` prints DeviceInfo: the vendor extension, supported operations, events,
device properties and formats. Vendor operations are codes from `0x9000`, vendor
properties from `0xD000`. Many camera settings that gphoto2 does not expose are vendor
properties; their presence in DeviceInfo says what the body supports, not what is safe
to write.

## Response codes seen in practice

| Code | Name | What it meant |
| --- | --- | --- |
| `0x2001` | OK | |
| `0x2005` | Operation_Not_Supported | also what a disabled debug path answered after standby (reported) |
| `0x2019` | Device_Busy | the body was still finishing a shot; retry reads after a few seconds |
| `0x201D` | Invalid_Parameter | a vendor handler refused the address, length or payload |
| `0x201E` | Session_Already_Open | an earlier process left its session open |

gphoto2 words the same failures as `PTP Device Busy (0x2019)`, `PTP No Device`,
`PTP I/O Error`, `Could not claim the USB device` (another process holds it).

## Vendor operations and experiments

- Know what an operation does before sending it (documentation, firmware analysis,
  another tool's trace). Never sweep opcodes, sub-commands or address ranges on a live
  body: an unverified vendor read was reported to stall another model's USB stack and
  leave it in a mode it could not leave until a power cycle.
- Encode the allowed opcodes in the tool that sends them, and keep reading tools and
  writing tools separate, so "read-only" is a property of the code, not of intent.
- Enter and leave vendor modes symmetrically, on every path including errors.
- Respect the device's own limits (maximum length per request, alignment) even when a
  larger request seems to work.
- Retrying is right for a transient busy after a shot and wrong for leaked state;
  distinguish them before adding a retry loop. Never retry anything that fires the
  shutter or writes persistent state.
- After a re-enumeration, do not let the first command be the real work: wait until
  the device answers a harmless status read, then proceed.
- Storage over PTP is often "read-only with delete" (`gphoto2 --storage-info`), so
  firmware cannot be uploaded over USB: updating it is the person's step, from the card.

## When you build the device side too

If the experiment includes your own firmware or on-device code:

- Make behaviour selectable at run time over USB (a control block the host writes)
  instead of one build per experiment. Each build costs the person a card copy, a menu
  flash and a power cycle; one session needed nine before this change and none after.
- Give every build a new user-visible version, so one read proves which build runs and
  the camera does not refuse a same-version update.
- Make every rejection carry enough context to locate its cause (for example echo the
  field that failed). An opaque refusal on a device you can only re-flash by hand costs
  a whole flash cycle.
- Keep a telemetry record the host can read after a crash; label anything read after a
  restart as best-effort.
- Work added inside a camera's capture path can exceed its real-time budget: the body
  hangs, then a watchdog restarts it about 20 s later and the host sees `PTP No Device`.
  Bisect on the device, one variable per shot. An emulator that runs the same path to
  completion does not show timing faults; label claims as camera or emulator evidence.
