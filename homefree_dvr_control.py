"""Read tuner state directly using the HDHomeRun TCP control protocol."""
import socket
import struct
import time
from zlib import crc32


CONTROL_PORT = 65001
QUERY_TIMEOUT = 3.0
MAX_PAYLOAD = 1452
QUERY_TYPE = 0x0004
REPLY_TYPE = 0x0005
NAME = 0x03
VALUE = 0x04
ERROR = 0x05
HEADER = struct.Struct("!HH")
CHECKSUM = struct.Struct("<I")


class ControlError(Exception):
    pass


def remaining(end):
    seconds = end - time.monotonic()
    if seconds <= 0:
        raise TimeoutError
    return seconds


def receive(connection, size, end):
    data = bytearray()
    while len(data) < size:
        connection.settimeout(remaining(end))
        chunk = connection.recv(size - len(data))
        if not chunk:
            raise ControlError("Connection closed before the complete reply arrived.")
        data.extend(chunk)
    return bytes(data)


def reply_fields(payload):
    fields = {}
    position = 0
    while position < len(payload):
        if position + 2 > len(payload):
            raise ControlError("Invalid reply field header.")
        tag, size = payload[position:position + 2]
        position += 2
        if size & 0x80:
            if position == len(payload):
                raise ControlError("Invalid extended reply field length.")
            size = (size & 0x7F) | (payload[position] << 7)
            position += 1
        end = position + size
        if end > len(payload):
            raise ControlError("Reply field extends beyond the packet.")
        if tag in (NAME, VALUE, ERROR):
            if tag in fields:
                raise ControlError("Duplicate field in control reply.")
            fields[tag] = payload[position:end]
        position = end
    return fields


def read_tuner_field(ip, index, field, deadline):
    if not 0 <= index < 64 or field not in ("status", "lockkey", "target"):
        raise ValueError("Only tuner status, lockkey and target can be read.")
    path = f"/tuner{index}/{field}"
    name = path.encode("ascii") + b"\0"
    # A name-only request is read-only. There is no value or lock-key tag.
    payload = bytes((NAME, len(name))) + name
    packet = HEADER.pack(QUERY_TYPE, len(payload)) + payload
    packet += CHECKSUM.pack(crc32(packet))
    end = time.monotonic() + min(QUERY_TIMEOUT, deadline - time.time())
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as connection:
            connection.settimeout(remaining(end))
            connection.connect((ip, CONTROL_PORT))
            connection.settimeout(remaining(end))
            connection.sendall(packet)
            header = receive(connection, HEADER.size, end)
            kind, size = HEADER.unpack(header)
            if kind != REPLY_TYPE or size > MAX_PAYLOAD:
                raise ControlError("Unexpected reply type or length.")
            payload = receive(connection, size, end)
            checksum = receive(connection, CHECKSUM.size, end)
            if checksum != CHECKSUM.pack(crc32(header + payload)):
                raise ControlError("Invalid control reply CRC.")

        fields = reply_fields(payload)
        if ERROR in fields:
            message = fields[ERROR].split(b"\0", 1)[0].decode("utf-8", "replace")
            raise ControlError(f"Device rejected the read ({message!r}).")
        if fields.get(NAME) != name or VALUE not in fields:
            raise ControlError("Reply does not identify the requested tuner field.")
        value = fields[VALUE]
        if not value.endswith(b"\0") or b"\0" in value[:-1]:
            raise ControlError("Malformed tuner value.")
        return value[:-1].decode("ascii").strip()
    except TimeoutError as exc:
        raise ControlError(f"{path} timed out on TCP port {CONTROL_PORT}.") from exc
    except (OSError, ControlError, UnicodeError) as exc:
        raise ControlError(f"Could not read {path} on TCP port {CONTROL_PORT}. {exc}") from exc
