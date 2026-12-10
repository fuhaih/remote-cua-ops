"""Host-direct serial port tools (no VM passthrough needed for local COM cables)."""

from __future__ import annotations

import time
import serial
from serial.tools import list_ports


def list_serial_ports() -> list[dict]:
    ports = []
    for p in list_ports.comports():
        ports.append(
            {
                "device": p.device,
                "description": p.description,
                "hwid": p.hwid,
                "manufacturer": p.manufacturer,
            }
        )
    return ports


def send_serial_command(
    port: str,
    command: str,
    baudrate: int = 115200,
    read_wait_sec: float = 1.5,
    line_ending: str = "\r\n",
) -> dict:
    with serial.Serial(port=port, baudrate=baudrate, timeout=0.5) as ser:
        ser.reset_input_buffer()
        payload = (command + line_ending).encode("utf-8", errors="replace")
        ser.write(payload)
        ser.flush()

        deadline = time.monotonic() + max(0.2, min(read_wait_sec, 15.0))
        chunks: list[bytes] = []
        while time.monotonic() < deadline:
            waiting = ser.in_waiting
            if waiting:
                chunks.append(ser.read(waiting))
            else:
                time.sleep(0.05)

        output = b"".join(chunks).decode("utf-8", errors="replace")
        return {
            "ok": True,
            "port": port,
            "baudrate": baudrate,
            "command": command,
            "output": output,
        }
