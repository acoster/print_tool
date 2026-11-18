import asyncio
import os
import sys
from io import BytesIO

import pytest
from PIL import Image

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import print_image as pi  # noqa: E402


# --- Packet segmentation -----------------------------------------------------

def test_segment_single_packet_sets_last_flag():
    assert pi.segment_message(b"\x0a\x01\x00", mtu=20) == [b"\x81\x0a\x01\x00"]


def test_segment_multiple_packets():
    msg = bytes(range(10))
    packets = pi.segment_message(msg, mtu=5)  # 4 data bytes per packet
    assert packets == [b"\x01" + msg[0:4], b"\x02" + msg[4:8], b"\x83" + msg[8:10]]
    assert all(len(p) <= 5 for p in packets)


def test_segment_exact_multiple_of_chunk_size():
    packets = pi.segment_message(bytes(8), mtu=5)
    assert [p[0] for p in packets] == [0x01, 0x82]


def test_segment_max_packets_allowed():
    mtu = 20
    packets = pi.segment_message(bytes(pi.max_message_size(mtu)), mtu)
    assert len(packets) == 127
    # No intermediate packet may carry the "last" flag
    assert all(not p[0] & 0x80 for p in packets[:-1])
    assert packets[-1][0] == 0x80 | 127


def test_segment_rejects_sequence_overflow():
    with pytest.raises(ValueError):
        pi.segment_message(bytes(pi.max_message_size(20) + 1), mtu=20)


def test_file_write_chunk_size_respects_packet_limit():
    client = pi.HPLPPClient(client=None)
    client.mtu = 20
    client.max_target_msg_size = 4096
    chunk = client.file_write_chunk_size()
    assert chunk == 127 * 19 - 2
    assert len(pi.segment_message(bytes(chunk + 2), client.mtu)) <= 127

    client.mtu = 500
    assert client.file_write_chunk_size() == 4096 - 2


# --- Reassembly ---------------------------------------------------------------

def test_reassembly_wakes_waiter():
    client = pi.HPLPPClient(client=None)
    event = asyncio.Event()
    client.response_events[0x09] = (event, None)
    client.rx_notification_handler(None, b"\x01\x09\x02")
    client.rx_notification_handler(None, b"\x82\x07\x03")
    assert event.is_set()
    assert client.response_events[0x09][1] == b"\x02\x07\x03"


def test_error_response_routes_to_waiter():
    client = pi.HPLPPClient(client=None)
    event = asyncio.Event()
    client.response_events[0x31] = (event, None)
    client.rx_notification_handler(None, b"\x81\x01\x30\x06")
    assert event.is_set()
    assert client.response_events[0x31][1] == b"ERROR:\x06"


# --- Status parsing -----------------------------------------------------------

def test_parse_status_all_fields():
    response = (
        b"\x01" + (2 | 32).to_bytes(4, "little")
        + b"\x02\x07"
        + b"\x03\x55"
        + b"\x05" + (513).to_bytes(2, "little")
        + b"\x0b\x40"
        + b"\x0d\x03abc"
        + b"\x0e\x01"
    )
    status = pi.parse_status(response)
    assert status["system_flags"]["battery_critical"]
    assert status["system_flags"]["low_battery"]
    assert not status["system_flags"]["print_busy"]
    assert status["print_status"] == 7
    assert status["battery_level"] == 0x55
    assert status["current_job"] == 513
    assert status["supply_level"] == 0x40
    assert status["supply_selectability"] == "abc"
    assert status["cap_status"] == 1


@pytest.mark.parametrize("response", [b"\x02", b"\x01\x00\x00", b"\x05\x01", b"\x0d\x05ab"])
def test_parse_status_truncated(response):
    with pytest.raises(pi.PrinterError):
        pi.parse_status(response)


def test_parse_status_unknown_field_stops():
    assert pi.parse_status(b"\x02\x01\x63\x00\x00") == {"print_status": 1}


# --- Image preparation --------------------------------------------------------

def _save(tmp_path, name, img, **kwargs):
    path = tmp_path / name
    img.save(path, **kwargs)
    return str(path)


def _decode(data):
    img = Image.open(BytesIO(data))
    assert img.format == "JPEG"
    return img


def test_prepare_png_with_alpha(tmp_path):
    path = _save(tmp_path, "a.png", Image.new("RGBA", (300, 600), (255, 0, 0, 128)))
    img = _decode(pi.prepare_image(path))
    assert img.mode == "RGB"
    assert img.size == (75, 150)


def test_prepare_very_tall_image_has_nonzero_width(tmp_path):
    path = _save(tmp_path, "tall.png", Image.new("RGB", (1, 1000)))
    assert _decode(pi.prepare_image(path)).size == (1, 150)


def test_prepare_matching_jpeg_is_sent_unmodified(tmp_path):
    path = _save(tmp_path, "ok.jpg", Image.new("RGB", (200, 150)), quality=80)
    with open(path, "rb") as f:
        original = f.read()
    assert pi.prepare_image(path) == original
    assert pi.prepare_image(path, force_scale=True) != original


def test_prepare_cmyk_jpeg_converted_to_rgb(tmp_path):
    path = _save(tmp_path, "cmyk.jpg", Image.new("CMYK", (200, 150)))
    assert _decode(pi.prepare_image(path)).mode == "RGB"


def test_prepare_applies_exif_orientation(tmp_path):
    img = Image.new("RGB", (300, 150))
    exif = img.getexif()
    exif[pi.EXIF_ORIENTATION_TAG] = 6  # Rotate 90° CW on display
    path = _save(tmp_path, "rot.jpg", img, exif=exif)
    # After rotation the image is 150x300, scaled to height 150 -> 75x150
    assert _decode(pi.prepare_image(path)).size == (75, 150)


def test_prepare_missing_file(tmp_path):
    with pytest.raises(FileNotFoundError):
        pi.prepare_image(str(tmp_path / "nope.png"))


# --- CLI argument validation ----------------------------------------------------

@pytest.mark.parametrize("value", ["1", "255"])
def test_copies_valid(value):
    assert pi.copies_arg(value) == int(value)


@pytest.mark.parametrize("value", ["0", "-1", "256", "two"])
def test_copies_invalid(value):
    import argparse
    with pytest.raises(argparse.ArgumentTypeError):
        pi.copies_arg(value)


# --- Print flow -----------------------------------------------------------------

class ScriptedClient(pi.HPLPPClient):
    """HPLPPClient whose send_and_wait returns scripted FILE_WRITE responses."""

    def __init__(self, write_responses):
        super().__init__(client=None)
        self.mtu = 500
        self.max_target_msg_size = 100
        self.write_responses = list(write_responses)
        self.writes = []

    async def send_and_wait(self, cmd_code, wait_cmd_code, payload=b"", timeout=10.0):
        if cmd_code == 0x0C:
            return b"\x07" + (42).to_bytes(2, "little")
        if cmd_code == 0x30:
            return b""  # Empty but valid response
        if cmd_code == 0x0E:
            self.writes.append(payload)
            return self.write_responses.pop(0)
        raise AssertionError(f"unexpected command {cmd_code:#x}")


def _write_rsp(status, received):
    return b"\x07" + bytes([status]) + received.to_bytes(4, "little")


def test_print_streams_all_data():
    data = bytes(250)
    client = ScriptedClient([_write_rsp(1, 98), _write_rsp(1, 196), _write_rsp(2, 250)])
    asyncio.run(client.print_image(data))
    assert [len(w) - 1 for w in client.writes] == [98, 98, 54]
    assert all(w[0] == 0x07 for w in client.writes)


def test_print_detects_stall():
    client = ScriptedClient([_write_rsp(1, 0)] * pi.MAX_STALLED_WRITES)
    with pytest.raises(pi.PrinterError, match="stopped accepting"):
        asyncio.run(client.print_image(bytes(250)))


def test_print_rejects_short_response():
    client = ScriptedClient([b"\x07\x01"])
    with pytest.raises(pi.PrinterError, match="Malformed"):
        asyncio.run(client.print_image(bytes(250)))


def test_print_reports_printer_failure():
    client = ScriptedClient([_write_rsp(4, 0)])
    with pytest.raises(pi.PrinterError, match="failed"):
        asyncio.run(client.print_image(bytes(250)))
