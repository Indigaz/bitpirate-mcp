#!/usr/bin/env python3
"""DevKitC wiring probe — electrical line tests for the SPI + UART modules.

For each line: measure_pin (PinAnalyzer: edges/duty/class) + set_pin/read_pin
drive test (can the S3 hold the line HIGH and LOW?).

  GPIO11 (MISO <- W25Q128 module DO)
  GPIO17 (UART1 RX <- GPS module TX)
  GPIO10 (CS  -> flash)      [idle-HIGH output; sanity only]
  GPIO12 (SCK -> flash)      [idle; sanity only]

Interpretation:
  hold-high=1 + analyze=Noise/Idle   -> line OK, nothing driving it: module
                                         unpowered or DO/TX pin unconnected
  hold-high=0 (stays LOW)            -> line pulled/driven LOW: wire on GND
                                         or module pin tied LOW (check wiring)
  hold-high=1 + analyze=DataLike     -> live signal present on the line
"""
from __future__ import annotations

import asyncio
import datetime
import json
import os
import sys

sys.path.insert(0, "/home/christian/opt/bitpirate-mcp/src")
import buspirate_mcp.server as server
from buspirate_mcp.bitpirate_hardware import BitPirateHardware

PORT = "/dev/ttyACM0"
OUT_DIR = "/home/christian/re-lab/devkitc-battery"

LINES = [
    (11, "MISO (SPI, <- W25Q128 DO)"),
    (17, "UART1 RX (<- GPS TX)"),
    (10, "CS (SPI -> flash)"),
    (12, "SCK (SPI -> flash)"),
]


async def call(name: str, args: dict) -> dict:
    try:
        contents = await server.call_tool(name, args)
        return json.loads(contents[0].text)
    except Exception as exc:
        return {"error": f"{type(exc).__name__}: {exc}", "tool": name}


async def main() -> None:
    os.makedirs(OUT_DIR, exist_ok=True)
    hw = BitPirateHardware.connect(PORT)
    server._hardware = hw
    server._hardware_port = PORT

    out: list[dict] = []
    for pin, label in LINES:
        entry = {"pin": pin, "label": label}
        m = await call("measure_pin", {"pin": pin, "duration_ms": 4000})
        entry["analyze"] = m
        print(f"==== {label} (GPIO{pin}) -- measure_pin 4s", flush=True)
        print(json.dumps(m, indent=1)[:800], flush=True)

        await call("set_pin", {"pin": pin, "level": True})
        hi = await call("read_pin", {"pin": pin})
        await call("set_pin", {"pin": pin, "level": False})
        lo = await call("read_pin", {"pin": pin})
        entry["hold_high"] = hi
        entry["hold_low"] = lo
        print(f"hold-high={hi} hold-low={lo}", flush=True)
        print(flush=True)
        out.append(entry)
        await asyncio.sleep(0.2)

    ts = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    out_path = os.path.join(OUT_DIR, f"probe-{ts}.json")
    with open(out_path, "w") as f:
        json.dump(out, f, indent=2)
    print(f"Probe results: {out_path}")
    try:
        hw.disconnect()
    except Exception:
        pass


if __name__ == "__main__":
    asyncio.run(main())
