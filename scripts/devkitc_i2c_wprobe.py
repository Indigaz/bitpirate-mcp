#!/usr/bin/env python3
"""I2C write-cycle probe: discriminate accepted-but-slow vs rejected write.

Test A: write-only transaction (r:0), then poll the address at ~2 ms and
  ~50 ms. A healthy AT24C256 in its write cycle NACKs the address until the
  cycle completes -> poll#1 empty (NACK), poll#2 pattern (committed).
Test B: combined transaction (write + 1-byte readback in same START cycle,
  r:1). If the firmware's write-only path is broken, this forces the write
  to execute; pattern should appear after tWR.

Each test uses a different 8-byte page so they don't clobber each other,
and everything is restored to FF afterwards.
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
ADDR_W = 0xA0          # 0x50 << 1
PATTERN = bytes.fromhex("A55AA55A")


async def call(name: str, args: dict) -> dict:
    try:
        contents = await server.call_tool(name, args)
        return json.loads(contents[0].text)
    except Exception as exc:
        return {"error": f"{type(exc).__name__}: {exc}", "tool": name}


async def main() -> None:
    os.makedirs(OUT_DIR, exist_ok=True)
    hw = BitPirateHardware.connect(PORT)
    hw.i2c_sda, hw.i2c_scl, hw.i2c_speed = 6, 7, 100000
    server._hardware = hw
    server._hardware_port = PORT

    d = await call("open_i2c", {"engagement_name": "at24c256-wprobe",
                                "speed": 100000})
    sess = d.get("session_id")
    print(f"session: {sess}")

    out = {}

    # ---- Test A: write-only (r:0) + address polling ----
    write_tx = [ADDR_W, 0x00, 0x00, *PATTERN]          # pointer 0x0000 + 8 bytes
    hw.i2c_transfer(write_tx, read_bytes=0)            # r:0
    t0 = asyncio.get_event_loop().time()
    await asyncio.sleep(0.002)
    r_early = hw.i2c_transfer([ADDR_W, 0x00], read_bytes=8)
    dt_early = (asyncio.get_event_loop().time() - t0) * 1000
    await asyncio.sleep(0.050)
    r_late = hw.i2c_transfer([ADDR_W, 0x00], read_bytes=8)
    dt_late = (asyncio.get_event_loop().time() - t0) * 1000
    out["testA_write_only"] = {
        "poll_early_ms": round(dt_early, 1),
        "poll_early": r_early.hex() if r_early else "NACK/empty",
        "poll_late_ms": round(dt_late, 1),
        "poll_late": r_late.hex() if r_late else "NACK/empty",
        "expect_early": "NACK (write cycle in progress) or FF (write rejected)",
        "expect_late": PATTERN.hex() + " (write accepted & committed)",
    }
    print("TEST A:", json.dumps(out["testA_write_only"], indent=1))

    # ---- Test B: combined write + 1-byte readback (r:1) at page 0x0008 ----
    write_tx_b = [ADDR_W, 0x00, 0x08, *PATTERN]        # pointer 0x0008 + 8 bytes
    r_b_inline = hw.i2c_transfer(write_tx_b, read_bytes=1)
    await asyncio.sleep(0.050)
    r_b_late = hw.i2c_transfer([ADDR_W, 0x00, 0x08], read_bytes=8)
    out["testB_write_plus_read"] = {
        "inline_readback": r_b_inline.hex() if r_b_inline else "NACK/empty",
        "late_read": (r_b_late.hex() if r_b_late else "NACK/empty"),
        "expect_late": PATTERN.hex(),
    }
    print("TEST B:", json.dumps(out["testB_write_plus_read"], indent=1))

    # ---- Restore both pages to FF ----
    hw.i2c_transfer([ADDR_W, 0x00, 0x00] + [0xFF] * 8, read_bytes=0)
    await asyncio.sleep(0.050)
    hw.i2c_transfer([ADDR_W, 0x00, 0x08] + [0xFF] * 8, read_bytes=0)
    await asyncio.sleep(0.050)
    v0 = hw.i2c_transfer([ADDR_W, 0x00], read_bytes=8)
    v8 = hw.i2c_transfer([ADDR_W, 0x00, 0x08], read_bytes=8)
    out["restore"] = {
        "page0x0000": v0.hex() if v0 else "NACK",
        "page0x0008": v8.hex() if v8 else "NACK",
    }
    print("RESTORE:", json.dumps(out["restore"], indent=1))

    await call("close_i2c", {"session_id": sess})

    ts = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    out_path = os.path.join(OUT_DIR, f"wprobe-{ts}.json")
    with open(out_path, "w") as f:
        json.dump(out, f, indent=2)
    print(f"Saved: {out_path}")
    try:
        hw.disconnect()
    except Exception:
        pass


if __name__ == "__main__":
    asyncio.run(main())
