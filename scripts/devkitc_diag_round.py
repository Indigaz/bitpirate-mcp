#!/usr/bin/env python3
"""DevKitC diagnostic round — root-cause the 3 battery failures.

1. I2C: is the write-verify fail a tWR timing gap (AT24C256 needs up to 5 ms
   write cycle) or a pointer-encoding offset? Write with delay, read 0x0000,
   also probe 0x00A5 (where the data would land if the pointer was off by
   one byte).
2. SPI: is the RDID=000000 a raw-instruction syntax issue or a missing flash?
   spi_probe (driver path, real CS) + canonical [0x9F r:3] + [0x03 D:4 r:16].
3. UART: are there really zero bytes on the wire at every baud? Probe
   9600/4800/19200/38400/115200 with settle + read windows.

Usage: .venv/bin/python scripts/devkitc_diag_round.py
"""
from __future__ import annotations

import asyncio
import datetime
import json
import os
import re
import sys

sys.path.insert(0, "/home/christian/opt/bitpirate-mcp/src")
import buspirate_mcp.server as server
from buspirate_mcp.bitpirate_hardware import BitPirateHardware

PORT = "/dev/ttyACM0"
OUT_DIR = "/home/christian/re-lab/devkitc-battery"
I2C_SDA, I2C_SCL, I2C_SPEED = 6, 7, 100000
I2C_ADDR = 0x50
SPI_PINS = {"mosi": 13, "miso": 11, "sclk": 12, "cs": 10}
UART_RX, UART_TX = 17, 18

results: list[dict] = []


def record(step: str, data: dict, note: str = "") -> None:
    results.append({"step": step, "note": note, "result": data})
    print(f"==== {step}" + (f"  -- {note}" if note else ""), flush=True)
    print(json.dumps(data, indent=1)[:1500], flush=True)
    print(flush=True)


async def call(name: str, args: dict) -> dict:
    try:
        contents = await server.call_tool(name, args)
        return json.loads(contents[0].text)
    except Exception as exc:
        return {"error": f"{type(exc).__name__}: {exc}", "tool": name}


def hi_lo(reg: int, payload: bytes | None = None) -> tuple[int, str]:
    hi = (reg >> 8) & 0xFF
    lo = reg & 0xFF
    return hi, f"{lo:02X}" + (payload.hex() if payload else "")


async def i2c_diag(hw: BitPirateHardware) -> None:
    d = await call("open_i2c", {"engagement_name": "at24c256-dbg",
                                "speed": I2C_SPEED})
    sess = d.get("session_id")
    if not sess:
        record("i2c-open", d)
        return

    # baseline at 0x0000
    d = await call("i2c_read", {"session_id": sess, "device_addr": f"0x{I2C_ADDR:02X}",
                                "register_addr": 0, "length": 8})
    base0 = bytes(d.get("data_bytes", []))

    # 8-byte pattern @ 0x0000 (wire: A0 00 00 <8 bytes>)
    hi, data_hex = hi_lo(0, bytes.fromhex("A55AA55A"))
    await call("i2c_write", {"session_id": sess, "device_addr": f"0x{I2C_ADDR:02X}",
                             "register_addr": hi, "data_hex": data_hex,
                             "_confirmed": True})
    await asyncio.sleep(0.05)  # AT24C256 tWR max 5 ms; 50 ms margin
    d = await call("i2c_read", {"session_id": sess, "device_addr": f"0x{I2C_ADDR:02X}",
                                "register_addr": 0, "length": 8})
    rd0 = bytes(d.get("data_bytes", []))
    # pointer-offset probe: read @ 0x00A5 (where data lands if off-by-one)
    hi, data_hex = hi_lo(0x00A5)
    await call("i2c_write", {"session_id": sess, "device_addr": f"0x{I2C_ADDR:02X}",
                             "register_addr": hi, "data_hex": data_hex,
                             "_confirmed": True})
    await asyncio.sleep(0.01)
    hi, _ = hi_lo(0x00A5)
    d = await call("i2c_read", {"session_id": sess, "device_addr": f"0x{I2C_ADDR:02X}",
                                "register_addr": hi, "length": 8})
    rd_a5 = bytes(d.get("data_bytes", []))
    record("i2c-write-delay-verify",
           {"baseline0": base0.hex(), "read0x0000": rd0.hex(),
            "read0x00A5": rd_a5.hex(),
            "expect0x0000": "a55aa55a",
            "expect0x00A5": "ffffffff"},
           "if read0x0000==pattern -> tWR timing was the bug")

    # restore
    hi, data_hex = hi_lo(0, base0)
    await call("i2c_write", {"session_id": sess, "device_addr": f"0x{I2C_ADDR:02X}",
                             "register_addr": hi, "data_hex": data_hex,
                             "_confirmed": True})
    await asyncio.sleep(0.05)
    d = await call("i2c_read", {"session_id": sess, "device_addr": f"0x{I2C_ADDR:02X}",
                                "register_addr": 0, "length": 8})
    record("i2c-restore", {"read0x0000": bytes(d.get("data_bytes", [])).hex(),
                           "expect": base0.hex()})
    await call("close_i2c", {"session_id": sess})


async def spi_diag(hw: BitPirateHardware) -> None:
    d = await call("open_spi", {"engagement_name": "w25q128-dbg"})
    sess = d.get("session_id")
    if not sess:
        record("spi-open", d)
        return
    d = await call("spi_config", {**SPI_PINS, "freq_mhz": 20, "wp": -1,
                                  "hold": -1})
    record("spi-config", d)

    d = await call("spi_transfer", {"instruction": "[0x9F r:3]", "timeout": 10})
    record("spi-rdid-canonical", d, "expect EF4018 if flash present")

    d = await call("spi_probe", {"timeout": 15})
    record("spi-probe", d, "driver path w/ real CS")

    d = await call("spi_transfer", {"instruction": "[0x03 D:4 r:16]",
                                    "timeout": 10})
    record("spi-read16-at-0", d, "expect FF*16 if flash present and blank")
    await call("close_spi", {"session_id": sess})


async def uart_diag(hw: BitPirateHardware) -> None:
    for baud in (9600, 4800, 19200, 38400, 115200):
        d = await call("open_uart", {"baud": baud, "tx_pin": UART_TX,
                                     "rx_pin": UART_RX,
                                     "engagement_name": f"gps-dbg-{baud}"})
        sess = d.get("session_id")
        if not sess:
            record(f"uart-open-{baud}", d)
            continue
        await asyncio.sleep(4)  # let any stream fill the buffer
        d = await call("read_output", {"session_id": sess, "timeout_ms": 2500})
        text = d.get("text", "")
        sample = re.sub(r"[\x00-\x08\x0b-\x1f]", ".", text[:300])
        record(f"uart-read-{baud}",
               {"bytes": d.get("bytes_received"), "sample": sample})
        await call("close_uart", {"session_id": sess})
        await asyncio.sleep(0.5)


async def main() -> None:
    os.makedirs(OUT_DIR, exist_ok=True)
    hw = BitPirateHardware.connect(PORT)
    hw.i2c_sda, hw.i2c_scl, hw.i2c_speed = I2C_SDA, I2C_SCL, I2C_SPEED
    hw.uart_rx, hw.uart_tx = UART_RX, UART_TX
    server._hardware = hw
    server._hardware_port = PORT

    await i2c_diag(hw)
    await spi_diag(hw)
    await uart_diag(hw)

    ts = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    out_path = os.path.join(OUT_DIR, f"diag-{ts}.json")
    with open(out_path, "w") as f:
        json.dump(results, f, indent=2)
    print(f"Diag results: {out_path}")
    try:
        hw.disconnect()
    except Exception:
        pass


if __name__ == "__main__":
    asyncio.run(main())
