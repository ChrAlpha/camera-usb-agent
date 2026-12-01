"""PTP (ISO 15740) over USB through libusb-1.0 and ctypes; Python standard library only.

Discovery reads Linux sysfs and never opens a device. A Session claims the camera's
Still Image interface, opens a PTP session and runs transactions. It never detaches a
kernel driver and never reads the serial number.

    from ptpusb import Session, find_cameras
    with Session(find_cameras()[0]) as ptp:
        reply = ptp.transact(0x1001, data_in=True)
"""

from __future__ import annotations

import ctypes
import ctypes.util
from dataclasses import dataclass
from pathlib import Path
import secrets
import struct

SYSFS = Path("/sys/bus/usb/devices")
HEADER = struct.Struct("<IHHI")  # length, container type, code, transaction id
COMMAND, DATA, RESPONSE = 1, 2, 3
OK, SESSION_ALREADY_OPEN = 0x2001, 0x201E
GET_DEVICE_INFO, OPEN_SESSION, CLOSE_SESSION = 0x1001, 0x1002, 0x1003
# Cap one bulk read; a multiple of every USB packet size, so only the final read is short.
READ_CHUNK = 1 << 20

RESPONSES = {
    0x2001: "OK", 0x2002: "General_Error", 0x2003: "Session_Not_Open",
    0x2004: "Invalid_TransactionID", 0x2005: "Operation_Not_Supported",
    0x2006: "Parameter_Not_Supported", 0x2007: "Incomplete_Transfer",
    0x2008: "Invalid_StorageID", 0x2009: "Invalid_ObjectHandle",
    0x200A: "DeviceProp_Not_Supported", 0x200B: "Invalid_ObjectFormatCode",
    0x200C: "Store_Full", 0x200D: "Object_WriteProtected", 0x200E: "Store_Read_Only",
    0x200F: "Access_Denied", 0x2010: "No_Thumbnail_Present", 0x2011: "SelfTest_Failed",
    0x2012: "Partial_Deletion", 0x2013: "Store_Not_Available",
    0x2014: "Specification_By_Format_Unsupported", 0x2015: "No_Valid_ObjectInfo",
    0x2016: "Invalid_Code_Format", 0x2017: "Unknown_Vendor_Code",
    0x2018: "Capture_Already_Terminated", 0x2019: "Device_Busy",
    0x201A: "Invalid_ParentObject", 0x201B: "Invalid_DeviceProp_Format",
    0x201C: "Invalid_DeviceProp_Value", 0x201D: "Invalid_Parameter",
    0x201E: "Session_Already_Open", 0x201F: "Transaction_Cancelled",
    0x2020: "Specification_of_Destination_Unsupported",
}


class PtpError(RuntimeError):
    """A transport or protocol failure. After one, the session refuses further transactions."""


def response_name(code: int) -> str:
    return RESPONSES.get(code, f"0x{code:04X}")


@dataclass(frozen=True)
class UsbCamera:
    """One USB Still Image interface as sysfs describes it; nothing here opens the device."""

    port: str            # sysfs device name such as "2-1": stable across re-enumeration on one port
    bus: int
    address: int         # devnum; changes every time the camera re-enumerates
    vendor: int
    product: int
    manufacturer: str
    model: str
    interface: int
    ep_out: int
    ep_in: int
    packet_out: int      # wMaxPacketSize of the bulk endpoints
    packet_in: int
    speed_mbps: str
    driver: str | None   # kernel driver bound to the interface, normally none

    @property
    def node(self) -> Path:
        return Path(f"/dev/bus/usb/{self.bus:03d}/{self.address:03d}")

    @property
    def usb_id(self) -> str:
        return f"{self.vendor:04x}:{self.product:04x}"


def _read(path: Path, default: str = "") -> str:
    try:
        return path.read_text().strip()
    except OSError:
        return default


def find_cameras(usb_id: str | None = None) -> list[UsbCamera]:
    """Every Still Image class interface (06/01/01) in sysfs, optionally limited to VID:PID."""
    found = []
    for interface in sorted(SYSFS.glob("*:*")):
        if (_read(interface / "bInterfaceClass"), _read(interface / "bInterfaceSubClass"),
                _read(interface / "bInterfaceProtocol")) != ("06", "01", "01"):
            continue
        device = SYSFS / interface.name.split(":")[0]
        endpoints = {}
        for ep in interface.glob("ep_*"):
            kind = (_read(ep / "type"), _read(ep / "direction"))
            endpoints[kind] = (int(ep.name[3:], 16), int(_read(ep / "wMaxPacketSize", "0"), 16))
        if ("Bulk", "out") not in endpoints or ("Bulk", "in") not in endpoints:
            continue
        driver = interface / "driver"
        camera = UsbCamera(
            port=device.name, bus=int(_read(device / "busnum", "0")),
            address=int(_read(device / "devnum", "0")),
            vendor=int(_read(device / "idVendor", "0"), 16),
            product=int(_read(device / "idProduct", "0"), 16),
            manufacturer=_read(device / "manufacturer"), model=_read(device / "product"),
            interface=int(_read(interface / "bInterfaceNumber", "0"), 16),
            ep_out=endpoints[("Bulk", "out")][0], ep_in=endpoints[("Bulk", "in")][0],
            packet_out=endpoints[("Bulk", "out")][1], packet_in=endpoints[("Bulk", "in")][1],
            speed_mbps=_read(device / "speed"),
            driver=driver.resolve().name if driver.exists() else None,
        )
        if usb_id is None or camera.usb_id == usb_id.lower():
            found.append(camera)
    return found


@dataclass
class Reply:
    code: int
    params: tuple[int, ...]
    data: bytes = b""

    @property
    def ok(self) -> bool:
        return self.code == OK

    @property
    def name(self) -> str:
        return response_name(self.code)


class _Libusb:
    def __init__(self):
        name = ctypes.util.find_library("usb-1.0")
        if not name:
            raise PtpError("libusb-1.0 is not installed (Debian/Ubuntu: libusb-1.0-0)")
        lib = self.lib = ctypes.CDLL(name)
        vp, ip = ctypes.c_void_p, ctypes.c_int
        lib.libusb_init.argtypes = [ctypes.POINTER(vp)]
        lib.libusb_exit.argtypes = [vp]
        lib.libusb_get_device_list.argtypes = [vp, ctypes.POINTER(ctypes.POINTER(vp))]
        lib.libusb_get_device_list.restype = ctypes.c_ssize_t
        lib.libusb_free_device_list.argtypes = [ctypes.POINTER(vp), ip]
        lib.libusb_get_bus_number.argtypes = [vp]
        lib.libusb_get_bus_number.restype = ctypes.c_uint8
        lib.libusb_get_device_address.argtypes = [vp]
        lib.libusb_get_device_address.restype = ctypes.c_uint8
        lib.libusb_open.argtypes = [vp, ctypes.POINTER(vp)]
        lib.libusb_close.argtypes = [vp]
        lib.libusb_kernel_driver_active.argtypes = [vp, ip]
        lib.libusb_claim_interface.argtypes = [vp, ip]
        lib.libusb_release_interface.argtypes = [vp, ip]
        lib.libusb_bulk_transfer.argtypes = [vp, ctypes.c_ubyte, vp, ip, ctypes.POINTER(ip), ctypes.c_uint]
        lib.libusb_error_name.argtypes = [ip]
        lib.libusb_error_name.restype = ctypes.c_char_p

    def error(self, rc: int) -> str:
        return self.lib.libusb_error_name(rc).decode()


class Session:
    """One claimed interface and one PTP session on it.

    Any transport error (timeout, stall, short write, unexpected container) marks the
    session broken: the byte stream can no longer be trusted, so it sends nothing more,
    including CloseSession, and only releases the interface.
    """

    def __init__(self, camera: UsbCamera, timeout_ms: int = 20000, open_session: bool = True):
        self.camera = camera
        self.timeout_ms = timeout_ms
        self.open_session = open_session
        self.usb = _Libusb()
        self.ctx = ctypes.c_void_p()
        self.handle = ctypes.c_void_p()
        self.claimed = self.session = self.broken = False
        self.tid = 0
        self.rx = bytearray()

    def __enter__(self) -> "Session":
        try:
            self._open()
        except BaseException:
            self.close()
            raise
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def _open(self) -> None:
        lib, cam = self.usb.lib, self.camera
        rc = lib.libusb_init(ctypes.byref(self.ctx))
        if rc:
            raise PtpError(f"libusb_init: {self.usb.error(rc)}")
        devices = ctypes.POINTER(ctypes.c_void_p)()
        count = lib.libusb_get_device_list(self.ctx, ctypes.byref(devices))
        try:
            for i in range(max(count, 0)):
                dev = devices[i]
                if (lib.libusb_get_bus_number(dev), lib.libusb_get_device_address(dev)) == (cam.bus, cam.address):
                    rc = lib.libusb_open(dev, ctypes.byref(self.handle))
                    if rc:
                        raise PtpError(f"open {cam.node}: {self.usb.error(rc)}; check permissions with "
                                       "`camusb.py doctor`")
                    break
            else:
                raise PtpError(f"{cam.model} is no longer at {cam.node}; it re-enumerated or detached, "
                               "find it again")
        finally:
            lib.libusb_free_device_list(devices, 1)
        if lib.libusb_kernel_driver_active(self.handle, cam.interface) == 1:
            raise PtpError("A kernel driver owns the camera interface; stop it rather than detaching it")
        rc = lib.libusb_claim_interface(self.handle, cam.interface)
        if rc:
            raise PtpError(f"claim interface {cam.interface}: {self.usb.error(rc)}; another process "
                           "(gphoto2, a GVfs/KDE monitor, another agent) holds the camera")
        self.claimed = True
        if self.open_session:
            reply = self.transact(OPEN_SESSION, (secrets.randbelow(0x7FFFFFFE) + 1,))
            if reply.code not in (OK, SESSION_ALREADY_OPEN):
                raise PtpError(f"OpenSession: {reply.name}")
            self.session = True

    def close(self) -> None:
        lib = self.usb.lib
        try:
            if self.session and not self.broken:
                self.transact(CLOSE_SESSION)
        except PtpError:
            pass
        finally:
            self.session = False
            if self.claimed:
                lib.libusb_release_interface(self.handle, self.camera.interface)
                self.claimed = False
            if self.handle:
                lib.libusb_close(self.handle)
                self.handle = ctypes.c_void_p()
            if self.ctx:
                lib.libusb_exit(self.ctx)
                self.ctx = ctypes.c_void_p()

    def _bulk(self, endpoint: int, data: bytes | None = None, size: int = 0) -> bytes:
        buf = (ctypes.c_ubyte * len(data)).from_buffer_copy(data) if data else (ctypes.c_ubyte * size)()
        length = len(data) if data is not None else size
        done = ctypes.c_int(0)
        rc = self.usb.lib.libusb_bulk_transfer(self.handle, endpoint, ctypes.cast(buf, ctypes.c_void_p),
                                               length, ctypes.byref(done), self.timeout_ms)
        if rc or (data is not None and done.value != length):
            self.broken = True
            raise PtpError(f"bulk 0x{endpoint:02x} {length} B: {self.usb.error(rc) if rc else 'short write'} "
                           f"after {done.value} B; session is no longer usable")
        return bytes(buf[:done.value])

    def _write(self, data: bytes) -> None:
        self._bulk(self.camera.ep_out, data)
        # A transfer that fills its last packet exactly must be ended by a zero-length packet.
        if self.camera.packet_out and len(data) % self.camera.packet_out == 0:
            self._bulk(self.camera.ep_out, b"")

    def _fill(self, want: int) -> None:
        """Read until rx holds `want` bytes, never asking past what the container announced.

        Asking for exactly the missing bytes completes each transfer without depending on
        the device to end an exact-multiple transfer with a zero-length packet.
        """
        while len(self.rx) < want:
            missing = want - len(self.rx)
            self.rx += self._bulk(self.camera.ep_in, size=min(missing, READ_CHUNK))

    def _container(self, max_payload: int) -> tuple[int, int, bytes]:
        if not self.rx:
            # The first read must accept a whole packet; a container shorter than one ends it.
            self.rx += self._bulk(self.camera.ep_in, size=max(self.camera.packet_in, 512))
            while not self.rx:   # a zero-length packet left over from the previous transfer
                self.rx += self._bulk(self.camera.ep_in, size=max(self.camera.packet_in, 512))
        self._fill(HEADER.size)
        length, kind, code, tid = HEADER.unpack_from(self.rx)
        if kind not in (DATA, RESPONSE) or tid != self.tid or not HEADER.size <= length <= HEADER.size + max_payload:
            self.broken = True
            raise PtpError(f"Unexpected container type={kind} code=0x{code:04X} tid={tid} length={length} "
                           f"(expected tid {self.tid}); session is no longer usable")
        self._fill(length)
        payload = bytes(self.rx[HEADER.size:length])
        del self.rx[:length]
        return kind, code, payload

    def transact(self, opcode: int, params: tuple[int, ...] = (), data_out: bytes | None = None,
                 data_in: bool = False, max_data: int = 64 << 20) -> Reply:
        """One PTP transaction: command, optional data phase, response."""
        if self.broken:
            raise PtpError("The session is broken; close it and open a new one")
        if len(params) > 5:
            raise PtpError("PTP allows at most 5 parameters")
        # Outside a session (GetDeviceInfo, OpenSession) the transaction id is 0; inside, 1, 2, ...
        self.tid = self.tid + 1 if self.session else 0
        body = struct.pack(f"<{len(params)}I", *params)
        self._write(HEADER.pack(HEADER.size + len(body), COMMAND, opcode, self.tid) + body)
        if data_out is not None:
            self._write(HEADER.pack(HEADER.size + len(data_out), DATA, opcode, self.tid) + data_out)
        kind, code, payload = self._container(max_data if data_in else 20)
        data = b""
        if kind == DATA:
            data = payload
            kind, code, payload = self._container(20)
        if kind != RESPONSE or len(payload) % 4:
            self.broken = True
            raise PtpError(f"Malformed response to 0x{opcode:04X}; session is no longer usable")
        return Reply(code, struct.unpack(f"<{len(payload) // 4}I", payload), data)


def _string(data: bytes, at: int) -> tuple[str, int]:
    count = data[at]
    raw = data[at + 1:at + 1 + 2 * count]
    return raw.decode("utf-16-le").rstrip("\0"), at + 1 + 2 * count


def _codes(data: bytes, at: int) -> tuple[list[int], int]:
    count, = struct.unpack_from("<I", data, at)
    return list(struct.unpack_from(f"<{count}H", data, at + 4)), at + 4 + 2 * count


def parse_device_info(data: bytes) -> dict:
    """The DeviceInfo dataset without its serial number."""
    standard, vendor, vendor_version = struct.unpack_from("<HIH", data, 0)
    extension, at = _string(data, 8)
    mode, = struct.unpack_from("<H", data, at)
    info = {"standard_version": standard, "vendor_extension_id": vendor,
            "vendor_extension_version": vendor_version, "vendor_extension": extension,
            "functional_mode": mode}
    at += 2
    for key in ("operations", "events", "device_properties", "capture_formats", "image_formats"):
        info[key], at = _codes(data, at)
    for key in ("manufacturer", "model", "device_version"):
        info[key], at = _string(data, at)
    return info  # SerialNumber follows and is deliberately not decoded
