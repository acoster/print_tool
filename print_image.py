#!/usr/bin/env python3
import argparse
import asyncio
import os
import sys
from io import BytesIO
from bleak import BleakScanner, BleakClient

# Try to import Pillow for format conversions (e.g., PNG to JPEG) and scaling
try:
    from PIL import Image, ImageOps
except ImportError:
    Image = None
    ImageOps = None

EXIF_ORIENTATION_TAG = 0x0112

# Custom UUIDs for HP LPP Service & Characteristics
SERVICE_UUID = "6822d239-7b61-4718-bdc1-189221946209"
TX_CHAR_UUID = "6822d239-7b61-4718-bdc1-de55b3f9051e"
RX_CHAR_UUID = "6822d239-7b61-4718-bdc1-772fa9983658"
PAIRING_CHAR_UUID = "6822d239-7b61-4718-bdc1-3dd5acdd2eee"

class Colors:
    HEADER = '\033[95m'
    OKBLUE = '\033[94m'
    OKCYAN = '\033[96m'
    OKGREEN = '\033[92m'
    WARNING = '\033[93m'
    FAIL = '\033[91m'
    ENDC = '\033[0m'
    BOLD = '\033[1m'

def print_success(msg):
    print(f"✨ {Colors.OKGREEN}{msg}{Colors.ENDC}")

def print_info(msg):
    print(f"ℹ️  {Colors.OKCYAN}{msg}{Colors.ENDC}")

def print_warning(msg):
    print(f"⚠️  {Colors.WARNING}{msg}{Colors.ENDC}")

def print_error(msg):
    print(f"❌ {Colors.FAIL}{Colors.BOLD}Error:{Colors.ENDC} {Colors.FAIL}{msg}{Colors.ENDC}", file=sys.stderr)


ERROR_CODES = {
    1: "UNSPECIFIED_ERROR",
    2: "TRANSPORT_ERROR",
    3: "UNAUTHORIZED_ERROR",
    4: "COMMAND_NOT_SUPPORTED_ERROR",
    5: "NOT_FOUND_ERROR",
    6: "INVALID_ARGUMENTS_ERROR",
    7: "INVALID_LENGTH_ERROR",
    8: "ILLEGAL_STATE_ERROR",
    9: "INSUFFICIENT_RESOURCES_ERROR",
    10: "IF_MISMATCH_ERROR",
    11: "CHECK_FAILED_ERROR",
    12: "NOT_ALLOWED_ERROR",
    13: "TIMEOUT_ERROR",
    14: "MALFORMED_MESSAGE_ERROR",
    15: "OPERATION_NOT_SUPPORTED_ERROR",
    16: "OPERATION_FAILED_ERROR",
    17: "BATTERY_LOW_ERROR",
    18: "RETRY_ERROR"
}

PRINT_STATUS_LABELS = {
    1: "Idle",
    2: "Preparing",
    3: "Out of Paper",
    4: "Paper Jam",
    5: "Calibrating",
    6: "Tray Open",
    7: "Printing",
    8: "Overheating",
    9: "Feed Path Obstructed",
    10: "Out of Supplies",
    11: "No Supplies Detected",
    12: "No Tray",
    13: "Tray Misaligned",
    14: "Unrecoverable Error",
    15: "Battery Critical",
    16: "Paper Pick Failed",
    17: "Multiple Pages Picked"
}

BATTERY_STATUS_LABELS = {
    1: "In Use (Discharging)",
    2: "Charging",
    3: "Heat Protection",
    4: "Battery Error"
}

SUPPLY_TYPE_LABELS = {
    1: "Toppan Ink Cartridge",
    255: "Unrecognized / None"
}

CAP_STATUS_LABELS = {
    0: "Capped (Cover Closed)",
    1: "Uncapped (Cover Open)"
}

QUEUE_STATUS_LABELS = {
    1: "Empty",
    2: "Full",
    3: "Paused",
    4: "Populated",
    5: "Error"
}


TARGET_IMAGE_HEIGHT = 150  # Physical printhead resolution in pixels

# The packet header carries a 7-bit sequence number (bit 7 marks the last packet),
# so a single HPLPP message can span at most 127 packets.
MAX_PACKETS_PER_MESSAGE = 0x7F

# Number of consecutive FILE_WRITE responses without progress before giving up.
MAX_STALLED_WRITES = 5


class PrinterError(Exception):
    """Raised when the printer reports an error or the protocol exchange fails."""


def max_message_size(mtu):
    """Largest HPLPP message (command byte included) that fits in MAX_PACKETS_PER_MESSAGE packets."""
    return MAX_PACKETS_PER_MESSAGE * (mtu - 1)


def segment_message(msg, mtu):
    """Splits an HPLPP message into BLE packets of at most `mtu` bytes.

    Each packet is prefixed with a header byte holding the 1-based sequence number;
    the final packet additionally has bit 7 set.
    """
    if mtu < 2:
        raise ValueError(f"MTU too small to carry data: {mtu}")
    chunk_size = mtu - 1
    chunks = [msg[i : i + chunk_size] for i in range(0, len(msg), chunk_size)] or [b""]
    if len(chunks) > MAX_PACKETS_PER_MESSAGE:
        raise ValueError(
            f"Message of {len(msg)} bytes needs {len(chunks)} packets at MTU {mtu}; "
            f"the protocol allows at most {MAX_PACKETS_PER_MESSAGE}."
        )
    packets = []
    for idx, chunk in enumerate(chunks):
        seq = idx + 1
        if idx == len(chunks) - 1:
            seq |= 0x80
        packets.append(bytes([seq]) + chunk)
    return packets


def read_variable_length(data, offset):
    val = 0
    shift = 0
    while True:
        if offset >= len(data):
            raise PrinterError("Truncated variable-length integer in status response.")
        b = data[offset]
        offset += 1
        val |= (b & 0x7F) << shift
        if not (b & 0x80):
            break
        shift += 7
    return val, offset


def read_string(data, offset):
    length, offset = read_variable_length(data, offset)
    if offset + length > len(data):
        raise PrinterError("Truncated string in status response.")
    string_bytes = data[offset:offset + length]
    return string_bytes.decode('utf-8', errors='ignore'), offset + length


# Status field id -> (key, byte width) for fixed-width little-endian integer fields.
STATUS_INT_FIELDS = {
    2: ("print_status", 1),
    3: ("battery_level", 1),
    4: ("print_progress", 1),
    5: ("current_job", 2),
    6: ("battery_status", 1),
    7: ("queue_status", 1),
    8: ("current_job_copy_progress", 1),
    9: ("number_of_hosts", 1),
    10: ("supply_type", 1),
    11: ("supply_level", 1),
    12: ("supply_version", 2),
    14: ("cap_status", 1),
}


def parse_status(response):
    """Parses a STATUS response payload (Command Code 0x09) into a dict."""
    status = {}
    offset = 0
    while offset < len(response):
        field_id = response[offset]
        offset += 1

        if field_id == 1:  # SYSTEM_FLAGS
            if offset + 4 > len(response):
                raise PrinterError("Truncated SYSTEM_FLAGS field in status response.")
            val = int.from_bytes(response[offset:offset + 4], byteorder="little")
            offset += 4
            status["system_flags"] = {
                "value": val,
                "time_invalid": bool(val & 1),
                "battery_critical": bool(val & 2),
                "print_busy": bool(val & 4),
                "out_of_paper": bool(val & 8),
                "low_on_supplies": bool(val & 16),
                "low_battery": bool(val & 32)
            }
        elif field_id == 13:  # SUPPLY_SELECTABILITY
            status["supply_selectability"], offset = read_string(response, offset)
        elif field_id in STATUS_INT_FIELDS:
            key, width = STATUS_INT_FIELDS[field_id]
            if offset + width > len(response):
                raise PrinterError(f"Truncated status field {field_id} ({key}).")
            status[key] = int.from_bytes(response[offset:offset + width], byteorder="little")
            offset += width
        else:
            print_warning(f"Unknown status field code received: {field_id}")
            break
    return status


def _scaled_size(width, height, target_height=TARGET_IMAGE_HEIGHT):
    return max(1, round(target_height * width / height)), target_height


def prepare_image(path, force_scale=False):
    """Loads an image and returns JPEG bytes suitable for the printer.

    Images are rotated per their EXIF orientation, converted to RGB and scaled to
    the printhead height. A JPEG that already matches all of that is sent as-is
    unless `force_scale` is set.
    """
    if not os.path.isfile(path):
        raise FileNotFoundError(f"File not found: {path}")

    ext = os.path.splitext(path.lower())[1]
    is_jpeg = ext in (".jpg", ".jpeg")

    if Image is None:
        if is_jpeg:
            print_warning("Pillow is not installed; sending the JPEG unmodified (no scaling or rotation).")
            with open(path, "rb") as f:
                return f.read()
        raise PrinterError(f"Pillow library is required to process '{ext}' images. Please run: pip install Pillow")

    with Image.open(path) as img:
        needs_rotation = img.getexif().get(EXIF_ORIENTATION_TAG, 1) not in (0, 1)
        already_ok = (
            img.format == "JPEG"
            and img.mode == "RGB"
            and img.height == TARGET_IMAGE_HEIGHT
            and not needs_rotation
        )
        if already_ok and not force_scale:
            with open(path, "rb") as f:
                return f.read()

        img = ImageOps.exif_transpose(img)
        img = img.convert("RGB")  # Handles transparency, palette, greyscale and CMYK
        if img.height != TARGET_IMAGE_HEIGHT:
            new_size = _scaled_size(img.width, img.height)
            print_info(f"Scaling image from {img.width}x{img.height}px to {new_size[0]}x{new_size[1]}px...")
            img = img.resize(new_size, Image.Resampling.LANCZOS)

        buf = BytesIO()
        img.save(buf, format="JPEG", quality=100)
        return buf.getvalue()


class HPLPPClient:
    """Implements HP LPP (Light Weight Print Protocol) on top of BleakClient."""
    def __init__(self, client: BleakClient):
        self.client = client
        self.mtu = 20  # Default initial MTU
        self.upstream_ack_period = 0
        self.receive_buffer = bytearray()
        self.expected_seq = 1
        self.response_events = {}
        self.max_target_msg_size = None

    def rx_notification_handler(self, sender, data):
        """Processes incoming data packages and performs HPLPP reassembly."""
        if not data:
            return
        
        header = data[0]
        if header == 0:
            # Downstream ACK
            return

        seq = header & 0x7F
        is_last = bool(header & 0x80)
        payload = data[1:]

        if seq == self.expected_seq:
            self.receive_buffer.extend(payload)
            self.expected_seq += 1

            if is_last:
                # HPLPP Message fully reassembled
                assembled = bytes(self.receive_buffer)
                self.process_received_message(assembled)
                self.receive_buffer.clear()
                self.expected_seq = 1
        else:
            print_warning(f"Sequence mismatch: Expected {self.expected_seq}, got {seq}. Resetting buffer.")
            self.receive_buffer.clear()
            self.expected_seq = 1

    def process_received_message(self, message):
        """Parses fully reassembled HPLPP messages and triggers awaiting events."""
        if not message:
            return
        cmd_code = message[0]
        payload = message[1:]

        if cmd_code == 1:  # ERROR command from printer
            failed_cmd = payload[0] if len(payload) > 0 else 0
            err_code = payload[1] if len(payload) > 1 else 0
            err_str = ERROR_CODES.get(err_code, f"UNKNOWN ({err_code})")
            print_error(f"Printer returned ERROR response for command {failed_cmd}: {err_str}")
            
            # Wake up the waiting command with an error payload (responses use request code + 1)
            expected_rsp = failed_cmd + 1
            if expected_rsp in self.response_events:
                event, _ = self.response_events[expected_rsp]
                self.response_events[expected_rsp] = (event, b"ERROR:" + bytes([err_code]))
                event.set()
            return

        if cmd_code in self.response_events:
            event, _ = self.response_events[cmd_code]
            self.response_events[cmd_code] = (event, payload)
            event.set()

    async def send_and_wait(self, cmd_code, wait_cmd_code, payload=b"", timeout=10.0):
        """Registers a response event, sends an HPLPP message, and awaits the response to prevent races.

        Returns the response payload (possibly empty), or None on timeout.
        """
        event = asyncio.Event()
        self.response_events[wait_cmd_code] = (event, None)
        try:
            await self.send_hplpp_message(cmd_code, payload)
            await asyncio.wait_for(event.wait(), timeout=timeout)
            _, response_payload = self.response_events[wait_cmd_code]
            
            if response_payload and response_payload.startswith(b"ERROR:"):
                err_code = response_payload[6]
                err_str = ERROR_CODES.get(err_code, f"UNKNOWN ({err_code})")
                raise PrinterError(f"Printer returned error status: {err_str}")
                
            return response_payload
        except asyncio.TimeoutError:
            return None
        finally:
            self.response_events.pop(wait_cmd_code, None)

    async def send_hplpp_message(self, cmd_code, payload=b""):
        """Segments and transmits an HPLPP message over BLE using write-with-response."""
        msg = bytes([cmd_code]) + payload
        for packet in segment_message(msg, self.mtu):
            await self.client.write_gatt_char(TX_CHAR_UUID, packet, response=True)
            # Add a small delay between writes to allow the printer's BLE chip to process the packets
            await asyncio.sleep(0.005)

    async def perform_handshake(self):
        """Subscribes to notifications and performs the interface configuration handshake."""
        # 1. Subscribe to RX Characteristic notifications
        print_info("Subscribing to printer notifications...")
        await self.client.start_notify(RX_CHAR_UUID, self.rx_notification_handler)
        
        # Give macOS BLE stack a brief moment to settle the notification setup
        await asyncio.sleep(0.5)

        # 2. Send BLE Interface Config Request and wait for BLEIFConfigResponseMessage (0x0B)
        print_info("Negotiating protocol handshake...")
        response = await self.send_and_wait(0x0A, 0x0B, b"\x01\x00", timeout=10.0)
        if response is None:
            raise PrinterError("No response to interface configuration request.")
        if len(response) < 4:
            raise PrinterError(f"Malformed interface configuration response: {response.hex()}")

        # Parse BLEIFConfigResponseMessage
        mtu = int.from_bytes(response[1:3], byteorder="little")
        upstream_ack = response[3]

        # Clamp MTU to the maximum supported by the BLE connection to prevent fragmentation overruns
        bleak_mtu = getattr(self.client, "mtu_size", None)
        if bleak_mtu:
            self.mtu = min(mtu, bleak_mtu - 3)
            print_info(f"Handshake parsed printer MTU: {mtu}. Bleak connection MTU: {bleak_mtu}. Operating MTU: {self.mtu}")
        else:
            self.mtu = mtu
            print_info(f"Handshake parsed printer MTU: {mtu}. Operating MTU: {self.mtu}")
        if self.mtu < 2:
            raise PrinterError(f"Negotiated MTU is too small to transfer data: {self.mtu}")

        self.upstream_ack_period = upstream_ack

        # 3. Perform connection setup to negotiate maximum target message size (Command Code: 0x24 -> 0x25)
        print_info("Performing connection setup...")
        conn_setup_payload = b"\x00\x10"  # maxHostMessageSize = 4096 (little-endian short: 0x00 0x10)
        conn_rsp = await self.send_and_wait(0x24, 0x25, conn_setup_payload, timeout=10.0)
        if conn_rsp is None:
            raise PrinterError("No response to connection setup request.")
        if len(conn_rsp) < 3:
            raise PrinterError(f"Malformed connection setup response: {conn_rsp.hex()}")

        # Parse ConnSetupResponseMessage
        self.max_target_msg_size = int.from_bytes(conn_rsp[0:2], byteorder="little")
        security_level = conn_rsp[2]
        print_success(f"Connection setup complete. Max Target Message Size: {self.max_target_msg_size}, Security Level: {security_level}")

    def file_write_chunk_size(self):
        """Bytes of file data per FILE_WRITE message, bounded by the printer and the packet limit."""
        overhead = 2  # command code + file handle
        limit = min(self.max_target_msg_size, max_message_size(self.mtu)) - overhead
        if limit < 1:
            raise PrinterError("Negotiated message size is too small to transfer file data.")
        return limit

    async def read_status(self):
        """Requests and parses the printer status fields supported by the firmware (Command Code: 0x08 -> 0x09)."""
        # Request all status fields supported by the PrintMaker firmware. Requesting unsupported fields causes an INVALID_ARGUMENTS_ERROR.
        fields = [1, 2, 3, 4, 5, 6, 10, 11, 14]
        payload = bytes(fields)
        print_info("Reading printer status fields...")
        response = await self.send_and_wait(0x08, 0x09, payload, timeout=5.0)
        if response is None:
            raise PrinterError("No response to status request.")
        return parse_status(response)

    async def print_image(self, jpeg_data, copies=1):
        """Orchestrates the HPLPP print lifecycle to transmit the JPEG payload."""
        file_len = len(jpeg_data)
        if file_len == 0:
            raise PrinterError("Image data is empty.")

        # 1. Send PRINT_START_REQ (0x0C) and wait for PRINT_START_RSP (0x0D)
        print_info(f"Initializing print job. Sending JPEG size: {file_len} bytes...")
        start_payload = b"\x01" + file_len.to_bytes(4, byteorder="little")
        start_rsp = await self.send_and_wait(0x0C, 0x0D, start_payload, timeout=10.0)
        if start_rsp is None:
            raise PrinterError("Failed to start print: No response received.")
        if len(start_rsp) < 3:
            raise PrinterError(f"Malformed print start response: {start_rsp.hex()}")

        file_handle = start_rsp[0]
        job_id = int.from_bytes(start_rsp[1:3], byteorder="little")
        print_info(f"Job created. ID: {job_id}, Handle: {file_handle}")

        # 2. Send WR_JOB_PROP_REQ (0x30) and wait for WR_JOB_PROP_RSP (0x31)
        prop_payload = job_id.to_bytes(2, byteorder="little") + b"\x03" + bytes([copies])
        prop_rsp = await self.send_and_wait(0x30, 0x31, prop_payload, timeout=5.0)
        if prop_rsp is None:
            raise PrinterError("Failed to set print job properties.")

        # 3. Write file data chunks using FILE_WRITE_REQ (0x0E)
        chunk_size = self.file_write_chunk_size()
        sent_bytes = 0
        stalled_writes = 0

        print_info("Streaming print data to the printer...")
        while sent_bytes < file_len:
            chunk = jpeg_data[sent_bytes : sent_bytes + chunk_size]
            write_payload = bytes([file_handle]) + chunk
            write_rsp = await self.send_and_wait(0x0E, 0x0F, write_payload, timeout=10.0)
            if write_rsp is None:
                print()
                raise PrinterError(f"File write timed out at byte {sent_bytes}/{file_len}")
            if len(write_rsp) < 6:
                print()
                raise PrinterError(f"Malformed file write response: {write_rsp.hex()}")

            status = write_rsp[1]
            rec_len = int.from_bytes(write_rsp[2:6], byteorder="little")

            if status == 1:
                # OK / Printing
                if rec_len > file_len:
                    print()
                    raise PrinterError(f"Printer reported {rec_len} bytes received, but the file is only {file_len} bytes.")
                if rec_len <= sent_bytes:
                    stalled_writes += 1
                    if stalled_writes >= MAX_STALLED_WRITES:
                        print()
                        raise PrinterError(f"Printer stopped accepting data at byte {rec_len}/{file_len}.")
                else:
                    stalled_writes = 0
                sent_bytes = rec_len
                progress = (sent_bytes / file_len) * 100
                print(f"  └─ Progress: {progress:5.1f}% ({sent_bytes}/{file_len} bytes)", end="\r", flush=True)
            elif status == 2:
                # Complete
                print()
                print_success("Print job fully completed!")
                return
            elif status == 3:
                print()
                raise PrinterError("Print job cancelled by printer.")
            elif status == 4:
                print()
                raise PrinterError("Print job failed on printer.")
            else:
                print()
                raise PrinterError(f"Unknown printer status code: {status}")

        print()
        print_success("All print data sent; the printer is finishing the job.")


async def scan_for_printer():
    """Scans for BLE devices advertising HPLPP service."""
    print_info("Scanning for PrintMaker printers...")
    try:
        devices_and_adv = await BleakScanner.discover(timeout=5.0, return_adv=True)
        matches = []
        for address, (device, adv) in devices_and_adv.items():
            uuids = [u.lower() for u in adv.service_uuids]
            name = adv.local_name or device.name or ""
            if SERVICE_UUID.lower() in uuids or "printmaker" in name.lower() or "hp" in name.lower():
                matches.append(device)
        return matches
    except Exception as e:
        print_warning(f"Advanced scan failed: {e}. Trying fallback scan...")
        devices = await BleakScanner.discover(timeout=5.0)
        matches = []
        for d in devices:
            uuids = []
            if hasattr(d, "metadata") and isinstance(d.metadata, dict):
                uuids = d.metadata.get("uuids", [])
            uuids = [str(u).lower() for u in uuids]
            name = d.name or ""
            if SERVICE_UUID.lower() in uuids or "printmaker" in name.lower() or "hp" in name.lower():
                matches.append(d)
        return matches

def display_printer_info(status):
    """Formats and prints the printer status dictionary in a clean, visual layout."""
    print("\n" + "="*50)
    print(f"{Colors.BOLD}🖨️  PRINTMAKER PRINTER STATUS{Colors.ENDC}")
    print("="*50)
    
    # 1. System Flags (handled under Alerts section at the bottom)
    
    # 2. Print Status
    if "print_status" in status:
        print_stat = status["print_status"]
        print_stat_str = PRINT_STATUS_LABELS.get(print_stat, f"Unknown ({print_stat})")
        print(f"📈 {Colors.BOLD}Printer State:{Colors.ENDC} {print_stat_str}")
    else:
        print(f"📈 {Colors.BOLD}Printer State:{Colors.ENDC} Not reported by printer")
        
    # 3. Battery Level & 6. Battery Status
    if "battery_level" in status or "battery_status" in status:
        bat_level = status.get("battery_level", "Unknown")
        bat_stat = status.get("battery_status", 0)
        bat_stat_str = BATTERY_STATUS_LABELS.get(bat_stat, f"Unknown ({bat_stat})")
        print(f"🔋 {Colors.BOLD}Battery Level:{Colors.ENDC} {bat_level}% ({bat_stat_str})")
    else:
        print(f"🔋 {Colors.BOLD}Battery Status:{Colors.ENDC} Not reported by printer")

    # 4. Print Progress
    if "print_progress" in status:
        print(f"📊 {Colors.BOLD}Print Progress:{Colors.ENDC} {status['print_progress']}%")
    else:
        print(f"📊 {Colors.BOLD}Print Progress:{Colors.ENDC} Not reported by printer")

    # 5. Current Job ID
    if "current_job" in status:
        print(f"🆔 {Colors.BOLD}Current Job ID:{Colors.ENDC} {status['current_job']}")
    else:
        print(f"🆔 {Colors.BOLD}Current Job ID:{Colors.ENDC} Not reported by printer")
        
    # 7. Queue Status
    if "queue_status" in status:
        q_status = status["queue_status"]
        q_status_str = QUEUE_STATUS_LABELS.get(q_status, f"Unknown ({q_status})")
        print(f"📋 {Colors.BOLD}Queue State:{Colors.ENDC} {q_status_str}")
    else:
        print(f"📋 {Colors.BOLD}Queue State:{Colors.ENDC} Not reported by printer")

    # 8. Current Job Copy Progress
    if "current_job_copy_progress" in status:
        print(f"📄 {Colors.BOLD}Job Copy Progress:{Colors.ENDC} {status['current_job_copy_progress']}%")
    else:
        print(f"📄 {Colors.BOLD}Job Copy Progress:{Colors.ENDC} Not reported by printer")

    # 9. Number of Hosts
    if "number_of_hosts" in status:
        print(f"👥 {Colors.BOLD}Connected Hosts:{Colors.ENDC} {status['number_of_hosts']}")
    else:
        print(f"👥 {Colors.BOLD}Connected Hosts:{Colors.ENDC} Not reported by printer")

    # 10. Supply Type & 11. Supply Level
    if "supply_level" in status or "supply_type" in status:
        ink_level = status.get("supply_level", "Unknown")
        supply_type = status.get("supply_type", 0)
        supply_type_str = SUPPLY_TYPE_LABELS.get(supply_type, f"Unknown ({supply_type})")
        print(f"💧 {Colors.BOLD}Ink Level:{Colors.ENDC} {ink_level}% ({supply_type_str})")
    else:
        print(f"💧 {Colors.BOLD}Ink/Supply Status:{Colors.ENDC} Not reported by printer")

    # 12. Supply Version
    if "supply_version" in status:
        print(f"🏷️  {Colors.BOLD}Supply Version:{Colors.ENDC} {status['supply_version']}")
    else:
        print(f"🏷️  {Colors.BOLD}Supply Version:{Colors.ENDC} Not reported by printer")

    # 13. Supply Selectability
    if "supply_selectability" in status:
        print(f"📝 {Colors.BOLD}Supply Selectability:{Colors.ENDC} {status['supply_selectability']}")
    else:
        print(f"📝 {Colors.BOLD}Supply Selectability:{Colors.ENDC} Not reported by printer")

    # 14. Cap Status (Printhead Cover)
    if "cap_status" in status:
        cap_status = status["cap_status"]
        cap_status_str = CAP_STATUS_LABELS.get(cap_status, f"Unknown ({cap_status})")
        print(f"🔒 {Colors.BOLD}Printhead Cover:{Colors.ENDC} {cap_status_str}")
    else:
        print(f"🔒 {Colors.BOLD}Printhead Cover:{Colors.ENDC} Not reported by printer")
        
    # System Flags / Alerts (1. SYSTEM_FLAGS)
    if "system_flags" in status:
        flags = status["system_flags"]
        print("\n⚠️  " + Colors.BOLD + "Active Alerts / System Flags:" + Colors.ENDC)
        alerts = []
        if flags.get("time_invalid"):
            alerts.append("Device system time is invalid/not set.")
        if flags.get("battery_critical"):
            alerts.append("Battery is critically low!")
        if flags.get("low_battery"):
            alerts.append("Battery is low.")
        if flags.get("low_on_supplies"):
            alerts.append("Ink supply is low.")
        if flags.get("out_of_paper"):
            alerts.append("Out of paper.")
        if flags.get("print_busy"):
            alerts.append("Printer is busy.")
        
        if alerts:
            for alert in alerts:
                print(f"  ├─ {Colors.WARNING}{alert}{Colors.ENDC}")
        else:
            print(f"  └─ {Colors.OKGREEN}All systems clear. No warnings.{Colors.ENDC}")
    else:
        print("\n⚠️  " + Colors.BOLD + "Active Alerts / System Flags:" + Colors.ENDC + " Not reported by printer")
            
    print("="*50 + "\n")


async def run_print_flow(args):
    """Runs the requested operations. Returns a process exit code (0 on success)."""
    # Prepare the image before touching Bluetooth so bad input fails fast.
    jpeg_data = None
    if args.image:
        try:
            jpeg_data = prepare_image(args.image, force_scale=args.force_scale)
        except (OSError, PrinterError) as e:
            print_error(f"Failed to load image: {e}")
            return 1

    # Target Selection
    target_address = args.device
    if not target_address:
        printers = await scan_for_printer()
        if not printers:
            print_error("No PrintMaker printers found. Ensure the printer is turned on and in pairing mode.")
            return 1
        elif len(printers) == 1:
            target_address = printers[0].address
            print_info(f"Found printer: {printers[0].name} ({target_address})")
        else:
            print("\nMultiple PrintMaker printers found:")
            for idx, p in enumerate(printers):
                print(f"  [{idx}] {p.name} ({p.address})")
            try:
                choice = int(input("\nSelect a printer index: "))
            except (ValueError, EOFError):
                choice = -1
            if not 0 <= choice < len(printers):
                print_error("Invalid selection.")
                return 1
            target_address = printers[choice].address

    exit_code = 0

    # Connect to BLE client
    print_info(f"Connecting to device: {target_address}...")
    async with BleakClient(target_address) as client:
        if not client.is_connected:
            print_error("Connection failed.")
            return 1

        print_success("Connected!")
        hplpp = HPLPPClient(client)
        await hplpp.perform_handshake()

        # 1. Retrieve and Display Printer Status if requested
        if args.info:
            try:
                status = await hplpp.read_status()
                display_printer_info(status)
            except PrinterError as e:
                print_error(f"Failed to retrieve status info: {e}")
                exit_code = 1

        # 2. Print Image if provided
        if jpeg_data is not None:
            await hplpp.print_image(jpeg_data, copies=args.copies)

    return exit_code


def copies_arg(value):
    try:
        copies = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"invalid integer: {value!r}")
    if not 1 <= copies <= 255:
        raise argparse.ArgumentTypeError("must be between 1 and 255")
    return copies


def main():
    parser = argparse.ArgumentParser(
        description="Print image files directly to the PrintMaker Bluetooth handheld printer.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""Examples:
  python3 print_image.py --info
  python3 print_image.py photo.jpg
  python3 print_image.py sticker.png --copies 2
  python3 print_image.py photo.jpg -d 00:11:22:33:44:55"""
    )

    parser.add_argument("image", nargs="?", help="Path to the image file (JPEG or PNG). Optional if --info is specified.")
    parser.add_argument("-d", "--device", help="Bluetooth MAC Address/UUID of the printer. If omitted, performs a scan.")
    parser.add_argument("-c", "--copies", type=copies_arg, default=1, help="Number of copies to print, 1-255 (default: 1).")
    parser.add_argument("--info", action="store_true", help="Retrieve and print printer status information (ink level, battery, etc.). Can be combined with an image.")
    parser.add_argument("--force-scale", action="store_true", help="Always re-encode the image, even if it is already a 150px-high RGB JPEG.")

    args = parser.parse_args()

    if not args.info and not args.image:
        parser.print_help()
        return 2

    try:
        return asyncio.run(run_print_flow(args))
    except KeyboardInterrupt:
        print_warning("\nPrint job cancelled by user.")
        return 130
    except Exception as e:
        print_error(f"Error during print operation: {e}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
