#!/usr/bin/env python3
"""DevKitC master battery — AT24C256 (I2C) + W25Q128 (SPI) + UART GPS.

The DevKitC (ESP32-S3-DevKitC-1 N16R8) runs ESP32-Bit-Pirate v1.8
(env s3-devkit-n16-r8) on /dev/ttyACM0 and drives three breakout modules
wired to the env-default pins:

  I2C   SDA=GPIO6 (J1-6)  SCL=GPIO7 (J1-7)  @100 kHz -> AT24C256 module
  SPI   MOSI=13 (J1-19) MISO=11 (J1-17) SCK=12 (J1-18) CS=10 (J1-16)
                                                           -> W25Q128 module
  UART  RX=17 (J1-10)  TX=18 (J1-11)                    -> GPS module

NOTE: BitPirateHardware's constructor defaults are the XIAO two-board-rig
wiring (I2C 5/6, UART 44/43); they are overridden below for the DevKitC.

AT24C256 pointer note: the MCP i2c_read/i2c_write tools carry a 1-byte
register, but the AT24C256 has a 16-bit pointer. Encoding used here:
  write:  i2c_write(reg=hi, data_hex=lo+payload)  -> wire [A0 hi lo <data>]
  read:   i2c_write(reg=hi, data_hex=lo)          -> pointer-only setup
          i2c_read(reg=hi, length=N)              -> wire [A0 hi] Sr [A1]

Usage:  .venv/bin/python scripts/devkitc_master_battery.py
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

# DevKitC env defaults (platformio.ini [env:s3-devkit-n16-r8])
I2C_SDA, I2C_SCL, I2C_SPEED = 6, 7, 100000
I2C_ADDR = 0x50  # AT24C256 expected (A0=A1=A2=0 on the module)
SPI_PINS = {"mosi": 13, "miso": 11, "sclk": 12, "cs": 10}
SPI_FREQ_MHZ = 20
UART_RX, UART_TX = 17, 18
RDID_EXPECT = "ef4018"

I2C_PATTERN = b"A55AA55A".decode()          # 8-byte page-safe pattern
I2C_BASELINE_LEN = 8
SPI_PATTERN = bytes([0xA5, 0x5A] * 16)      # 32 bytes
SPI_REGION = 32

results: list[dict] = []
raw_samples: dict[str, str] = {}


def record(step: str, tool: str, data: dict, ok: bool, note: str = "") -> None:
    entry = {"step": step, "tool": tool, "ok": bool(ok), "note": note,
             "result": data}
    results.append(entry)
    marker = "PASS" if ok else "FAIL"
    print(f"[{marker}] {step}: {tool}" + (f"  -- {note}" if note else ""),
          flush=True)
    text = json.dumps(data, indent=2)
    print(text[:1200] + ("\n  ..." if len(text) > 1200 else ""), flush=True)
    print(flush=True)


async def call(name: str, args: dict) -> dict:
    try:
        contents = await server.call_tool(name, args)
        return json.loads(contents[0].text)
    except Exception as exc:  # defensive: dispatcher already catches
        return {"error": f"{type(exc).__name__}: {exc}", "tool": name}


def hexdump_bytes(transcript: str) -> list[int]:
    """Parse menu-5 hexdump lines '0x000000: FF FF ...' into a byte list."""
    out: list[int] = []
    for m in re.finditer(r"^(0x[0-9A-Fa-f]{1,6}): (.+)$", transcript, re.M):
        out += [int(t, 16) for t in m.group(2).split()
                if re.fullmatch(r"[0-9A-Fa-f]{2}", t)]
    return out


async def phase_i2c(hw: BitPirateHardware) -> None:
    d = await call("open_i2c", {"engagement_name": "at24c256-module",
                                "speed": I2C_SPEED})
    sess = d.get("session_id")
    record("i2c-open", "open_i2c", d, sess is not None,
           f"pins {I2C_SDA}/{I2C_SCL} @ {I2C_SPEED} Hz")
    if not sess:
        return

    d = await call("i2c_scan", {"session_id": sess})
    addrs = [v.get("address_7bit") for v in d.get("devices", [])]
    addr = I2C_ADDR if I2C_ADDR in addrs else (
        addrs[0] if len(addrs) == 1 else None)
    found = addr == I2C_ADDR
    record("i2c-scan", "i2c_scan", d, found,
           f"expect 0x50, found={addrs}, using={hex(addr) if addr is not None else None}")
    if addr is None:
        print("NOTE: no usable I2C device found — closing session", flush=True)
        await call("close_i2c", {"session_id": sess})
        return

    def hi_lo(reg: int, payload: bytes | None = None) -> tuple[int, str]:
        hi = (reg >> 8) & 0xFF
        lo = reg & 0xFF
        data_hex = f"{lo:02X}" + (payload.hex() if payload else "")
        return hi, data_hex

    # 1) baseline (fresh chip expected to read all FF)
    hi, data_hex = hi_lo(0)
    await call("i2c_write", {"session_id": sess, "device_addr": f"0x{addr:02X}",
                             "register_addr": hi, "data_hex": data_hex,
                             "_confirmed": True})
    hi, _ = hi_lo(0)
    d = await call("i2c_read", {"session_id": sess, "device_addr": f"0x{addr:02X}",
                                "register_addr": hi,
                                "length": I2C_BASELINE_LEN})
    baseline = bytes(d.get("data_bytes", []))
    blank = baseline == bytes([0xFF] * I2C_BASELINE_LEN)
    record("i2c-baseline", "i2c_read", d, len(baseline) == I2C_BASELINE_LEN,
           f"first {I2C_BASELINE_LEN} bytes = {baseline.hex()} "
           f"(blank={blank})")
    if len(baseline) != I2C_BASELINE_LEN:
        await call("close_i2c", {"session_id": sess})
        return

    # 2) write 8-byte pattern at 0x0000 (page-safe: 8-byte page write)
    hi, data_hex = hi_lo(0, bytes.fromhex(I2C_PATTERN))
    d = await call("i2c_write", {"session_id": sess, "device_addr": f"0x{addr:02X}",
                                 "register_addr": hi, "data_hex": data_hex,
                                 "_confirmed": True})
    record("i2c-write", "i2c_write", d, "error" not in d,
           f"pattern {I2C_PATTERN} @ 0x0000")
    if "error" in d:
        await call("close_i2c", {"session_id": sess})
        return

    # 3) read-back verify
    hi, _ = hi_lo(0)
    await call("i2c_write", {"session_id": sess, "device_addr": f"0x{addr:02X}",
                             "register_addr": hi, "data_hex": "00",
                             "_confirmed": True})
    hi, _ = hi_lo(0)
    d = await call("i2c_read", {"session_id": sess, "device_addr": f"0x{addr:02X}",
                                "register_addr": hi, "length": 8})
    rd = bytes(d.get("data_bytes", []))
    record("i2c-verify", "i2c_read", d,
           rd == bytes.fromhex(I2C_PATTERN),
           f"read {rd.hex()} vs pattern {I2C_PATTERN}")

    # 4) restore baseline + verify
    hi, data_hex = hi_lo(0, baseline)
    d = await call("i2c_write", {"session_id": sess, "device_addr": f"0x{addr:02X}",
                                 "register_addr": hi, "data_hex": data_hex,
                                 "_confirmed": True})
    hi, _ = hi_lo(0)
    await call("i2c_write", {"session_id": sess, "device_addr": f"0x{addr:02X}",
                             "register_addr": hi, "data_hex": "00",
                             "_confirmed": True})
    hi, _ = hi_lo(0)
    d = await call("i2c_read", {"session_id": sess, "device_addr": f"0x{addr:02X}",
                                "register_addr": hi, "length": I2C_BASELINE_LEN})
    rd = bytes(d.get("data_bytes", []))
    record("i2c-restore", "i2c_read", d, rd == baseline,
           f"restored {rd.hex()} vs baseline {baseline.hex()}")

    d = await call("close_i2c", {"session_id": sess})
    record("i2c-close", "close_i2c", d, d.get("closed") is True)


async def phase_spi(hw: BitPirateHardware) -> None:
    d = await call("open_spi", {"engagement_name": "w25q128-module"})
    sess = d.get("session_id")
    record("spi-open", "open_spi", d, sess is not None)
    if not sess:
        return

    d = await call("spi_config", {**SPI_PINS, "freq_mhz": SPI_FREQ_MHZ,
                                  "wp": -1, "hold": -1})
    record("spi-config", "spi_config", d, d.get("configured") is True,
           f"{SPI_PINS} @{SPI_FREQ_MHZ} MHz")
    if d.get("configured") is not True:
        await call("close_spi", {"session_id": sess})
        return

    # Liveness gate: JEDEC RDID, repeated (floating nets cannot fabricate EF 40 18)
    rdids = []
    for i in range(3):
        d = await call("spi_transfer", {"instruction": "[0x9F r:3]",
                                        "timeout": 10})
        rdids.append(d.get("rx_hex", ""))
        if i < 2:
            await asyncio.sleep(0.3)
    ok = all(r.lower() == RDID_EXPECT for r in rdids)
    record("spi-rdid-gate", "spi_transfer",
           {"rdids": rdids, "expected": RDID_EXPECT}, ok,
           "RDID [0x9F D:2 r:3] x3 — must be Winbond EF 40 18")
    if not ok:
        print("NOTE: RDID gate failed — not connected to the chip's DO net. "
              "Skipping SPI write steps.", flush=True)
        await call("close_spi", {"session_id": sess})
        return

    d = await call("spi_probe", {})
    cap = d.get("capacity_bytes") or 0
    record("spi-probe", "spi_probe", d,
           d.get("present") is True and cap == 16 * 1024 * 1024,
           f"chip={d.get('model')} cap={d.get('capacity_human')}")

    # Baseline read of the low region (fresh chip expected all FF)
    d = await call("spi_read", {"address": 0, "length": 64, "timeout": 60})
    base = hexdump_bytes(d.get("hexdump", ""))[:SPI_REGION]
    blank = len(base) == SPI_REGION and all(b == 0xFF for b in base)
    record("spi-baseline", "spi_read",
           {"first32": bytes(base).hex() if base else d.get("hexdump", "")[:300]},
           blank, f"blank={blank} (must be blank before any write)")
    if not blank:
        print("NOTE: low region not blank — refusing to write (data protection).",
              flush=True)
        await call("close_spi", {"session_id": sess})
        return

    # Write 32-byte pattern @ 0x0000 (region is FF -> no erase needed)
    d = await call("spi_write", {"address": 0, "data_hex": SPI_PATTERN.hex(),
                                 "auto_erase": False, "timeout": 60,
                                 "_confirmed": True})
    record("spi-write", "spi_write", d, "error" not in d,
           f"{SPI_REGION} bytes @ 0x0000")
    if "error" in d:
        await call("close_spi", {"session_id": sess})
        return

    # Verify
    d = await call("spi_read", {"address": 0, "length": SPI_REGION,
                                "timeout": 60})
    rd = hexdump_bytes(d.get("hexdump", ""))[:SPI_REGION]
    record("spi-verify", "spi_read",
           {"read32": bytes(rd).hex() if rd else d.get("hexdump", "")[:300]},
           rd == list(SPI_PATTERN), "read-back must match pattern")

    # Restore blank (writing FF to an FF region is a no-op that leaves it erased)
    d = await call("spi_write", {"address": 0, "data_hex": "FF" * (SPI_REGION // 2),
                                 "auto_erase": False, "timeout": 60,
                                 "_confirmed": True})
    d = await call("spi_read", {"address": 0, "length": SPI_REGION,
                                "timeout": 60})
    rd = hexdump_bytes(d.get("hexdump", ""))[:SPI_REGION]
    record("spi-restore", "spi_read",
           {"read32": bytes(rd).hex() if rd else d.get("hexdump", "")[:300]},
           all(b == 0xFF for b in rd), "restored to blank (FF)")

    # Informational: on-device BinaryAnalyzer (non-gating)
    d = await call("spi_flash_analyze", {"timeout": 300})
    record("spi-analyze", "spi_flash_analyze",
           d if isinstance(d, dict) else {"raw": str(d)[:500]},
           "error" not in (d if isinstance(d, dict) else {}),
           "on-device pattern/entropy scan (informational)")

    d = await call("close_spi", {"session_id": sess})
    record("spi-close", "close_spi", d, d.get("closed") is True or "error" not in d)


async def phase_uart(hw: BitPirateHardware) -> None:
    d = await call("open_uart", {"baud": 9600, "tx_pin": UART_TX,
                                 "rx_pin": UART_RX,
                                 "engagement_name": "gps-module"})
    sess = d.get("session_id")
    record("uart-open", "open_uart", d, sess is not None,
           f"pins RX={UART_RX}/TX={UART_TX} @9600")
    if not sess:
        return

    d = await call("scan_baud", {})
    best = d.get("recommended")
    top = (d.get("candidates") or [{}])[:3]
    record("uart-scan-baud", "scan_baud",
           {"recommended": best, "top": top},
           best is not None,
           f"best candidates: {[(c.get('baud'), c.get('score')) for c in top]}")

    if best and best != 9600:
        await call("close_uart", {"session_id": sess})
        d = await call("open_uart", {"baud": best, "tx_pin": UART_TX,
                                     "rx_pin": UART_RX,
                                     "engagement_name": "gps-module"})
        sess = d.get("session_id")
        record("uart-reopen", "open_uart", d, sess is not None,
               f"re-opened at detected {best} baud")
        if not sess:
            return
    if not sess:
        return

    d = await call("read_output", {"session_id": sess, "timeout_ms": 3000})
    text = d.get("text", "")
    raw_samples["gps_nmea"] = text[:4000]
    has_nmea = bool(re.search(r"\$[A-Z]{2}[A-Z]{3}", text))
    record("uart-gps-nmea", "read_output",
           {"bytes": d.get("bytes_received"),
            "sample": text[:400]},
           has_nmea, "expect NMEA $GPGGA/$GPRMC lines")

    d = await call("close_uart", {"session_id": sess})
    record("uart-close", "close_uart", d, d.get("closed") is True)


async def main() -> int:
    os.makedirs(OUT_DIR, exist_ok=True)
    hw = BitPirateHardware.connect(PORT)
    # DevKitC env pins (driver defaults are the XIAO rig wiring)
    hw.i2c_sda, hw.i2c_scl, hw.i2c_speed = I2C_SDA, I2C_SCL, I2C_SPEED
    hw.uart_rx, hw.uart_tx = UART_RX, UART_TX
    server._hardware = hw
    server._hardware_port = PORT

    d = await call("list_devices", {})
    record("discover", "list_devices", d, "devices" in d)

    await phase_i2c(hw)
    await phase_spi(hw)
    await phase_uart(hw)

    ts = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    out_path = os.path.join(OUT_DIR, f"results-{ts}.json")
    summary = {
        "timestamp": ts,
        "board": "ESP32-S3-DevKitC-1 (N16R8) as Bit-Pirate master",
        "port": PORT,
        "modules": {"i2c": "AT24C256 (4-pin module)",
                    "spi": "W25Q128 (6-pin module)",
                    "uart": "GPS 4-pin module"},
        "steps": results,
        "passed": sum(1 for r in results if r["ok"]),
        "total": len(results),
        "raw_samples": raw_samples,
    }
    with open(out_path, "w") as f:
        json.dump(summary, f, indent=2)
    print(f"\nSUMMARY: {summary['passed']}/{summary['total']} steps passed")
    for r in results:
        print(f"  [{'PASS' if r['ok'] else 'FAIL'}] {r['step']}")
    print(f"Results: {out_path}")
    try:
        hw.disconnect()
    except Exception:
        pass
    return 0 if summary["passed"] == summary["total"] else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
