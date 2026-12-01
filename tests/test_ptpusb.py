"""PTP framing against a scripted device; no USB involved."""

import struct
import unittest

from support import scripts  # noqa: F401  (puts the skill's scripts on sys.path)
import ptpusb
from ptpusb import HEADER, PtpError, Session, UsbCamera, parse_device_info

CAMERA = UsbCamera(port="2-1", bus=2, address=11, vendor=0x04B0, product=0x0451, manufacturer="NIKON",
                   model="NIKON DSC Z 8", interface=0, ep_out=0x02, ep_in=0x81, packet_out=1024,
                   packet_in=1024, speed_mbps="5000", driver=None)


def container(kind, code, tid, payload=b""):
    return HEADER.pack(HEADER.size + len(payload), kind, code, tid) + payload


class FakeDevice:
    """A bulk IN endpoint with USB packet semantics.

    Each queued container is one transfer sent as full packets plus a final short one. A
    container that fills its last packet exactly is followed by no zero-length packet, so a
    read that asks for more runs on into the next container or, with nothing queued, times
    out. b"" queues a zero-length packet. A packet larger than the space left overflows.
    """

    def __init__(self, packet=1024):
        self.packet = packet
        self.transfers = []
        self.writes = []

    @property
    def inbound(self):
        return b"".join(self.transfers)

    def queue(self, *blobs):
        self.transfers += [bytes(b) for b in blobs]

    def bulk(self, endpoint, data=None, size=0):
        if data is not None:
            self.writes.append(bytes(data))
            return b""
        out = bytearray()
        while True:
            if not self.transfers:
                raise PtpError("LIBUSB_ERROR_TIMEOUT")
            head = self.transfers[0]
            packet = head[:self.packet]
            if len(out) + len(packet) > size:
                raise PtpError("LIBUSB_ERROR_OVERFLOW")
            out += packet
            self.transfers[0] = head[len(packet):]
            if not self.transfers[0]:
                self.transfers.pop(0)
            if len(packet) < self.packet or len(out) == size:
                return bytes(out)


def session(device, open_session=True):
    s = Session.__new__(Session)
    s.camera, s.timeout_ms, s.open_session = CAMERA, 1000, open_session
    s.claimed, s.broken, s.tid, s.rx = False, False, 0, bytearray()
    s.session = open_session
    s._bulk = device.bulk
    return s


class FramingTests(unittest.TestCase):
    def test_transaction_ids_start_at_zero_outside_and_one_inside_a_session(self):
        device = FakeDevice()
        s = session(device, open_session=False)
        device.queue(container(3, 0x2001, 0))
        s.transact(ptpusb.OPEN_SESSION, (7,))
        self.assertEqual(HEADER.unpack_from(device.writes[0])[3], 0)
        s.session = True
        device.queue(container(3, 0x2001, 1))
        s.transact(0x9999)
        self.assertEqual(HEADER.unpack_from(device.writes[1])[3], 1)

    def test_data_phase_exact_packet_multiple_needs_no_zlp_from_the_device(self):
        device = FakeDevice()
        s = session(device)
        payload = bytes(range(256)) * 12  # 3072 B: header + data spans packets unevenly
        exact = bytes(1024 - HEADER.size)  # container of exactly one packet, no ZLP follows
        device.queue(container(2, 0x9001, 1, exact), container(3, 0x2001, 1, struct.pack("<I", 5)))
        reply = s.transact(0x9001, data_in=True)
        self.assertEqual((reply.code, reply.params, reply.data), (0x2001, (5,), exact))
        device.queue(container(2, 0x9002, 2, payload), container(3, 0x2001, 2))
        self.assertEqual(s.transact(0x9002, data_in=True).data, payload)
        self.assertFalse(device.inbound)

    def test_zero_length_packet_sent_by_the_device_is_skipped(self):
        device = FakeDevice()
        s = session(device)
        exact = bytes(2048 - HEADER.size)
        device.queue(container(2, 0x9001, 1, exact), b"", container(3, 0x2001, 1))
        self.assertEqual(s.transact(0x9001, data_in=True).data, exact)
        self.assertFalse(device.transfers)

    def test_outgoing_exact_packet_multiple_is_terminated_with_zlp(self):
        device = FakeDevice()
        s = session(device)
        device.queue(container(3, 0x2001, 1))
        s.transact(0x9003, data_out=bytes(1024 - HEADER.size))
        self.assertEqual(len(device.writes), 3)
        self.assertEqual(device.writes[2], b"")

    def test_wrong_transaction_id_breaks_the_session(self):
        device = FakeDevice()
        s = session(device)
        device.queue(container(3, 0x2001, 9))
        with self.assertRaisesRegex(PtpError, "no longer usable"):
            s.transact(0x1001)
        with self.assertRaisesRegex(PtpError, "broken"):
            s.transact(0x1001)

    def test_unrequested_data_phase_is_refused(self):
        device = FakeDevice()
        s = session(device)
        device.queue(container(2, 0x1001, 1, bytes(64)))
        with self.assertRaises(PtpError):
            s.transact(0x1001)
        self.assertTrue(s.broken)

    def test_more_than_five_parameters_is_refused_before_sending(self):
        device = FakeDevice()
        with self.assertRaises(PtpError):
            session(device).transact(0x1001, (1, 2, 3, 4, 5, 6))
        self.assertFalse(device.writes)


def ptp_string(text):
    raw = (text + "\0").encode("utf-16-le") if text else b""
    return bytes([len(raw) // 2]) + raw


def codes(values):
    return struct.pack(f"<I{len(values)}H", len(values), *values)


class DeviceInfoTests(unittest.TestCase):
    def test_parse_stops_before_the_serial_number(self):
        data = (struct.pack("<HIH", 100, 0x0A, 100) + ptp_string("microsoft.com: 1.0") + struct.pack("<H", 0)
                + codes([0x1001, 0x1002, 0x9001]) + codes([0x4002]) + codes([0x5001]) + codes([0x3801])
                + codes([0x3000, 0x3801]) + ptp_string("Nikon Corporation") + ptp_string("Z 8")
                + ptp_string("V1.00") + ptp_string("SERIAL-MUST-NOT-APPEAR"))
        info = parse_device_info(data)
        self.assertEqual(info["operations"], [0x1001, 0x1002, 0x9001])
        self.assertEqual((info["manufacturer"], info["model"], info["device_version"]),
                         ("Nikon Corporation", "Z 8", "V1.00"))
        self.assertNotIn("SERIAL", repr(info))


if __name__ == "__main__":
    unittest.main()
