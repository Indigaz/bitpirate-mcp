#!/usr/bin/env python3
"""Capture the raw waveform on GPIO17 (GPS TX line) and decode it."""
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

    # 1024 samples @ 50us = 51.2 ms window
    d = await call("capture", {"pin": 17, "samples": 1024, "delay_us": 50})
    levels = d.get("levels")
    if levels is None:
        print(json.dumps(d, indent=1)[:2000])
        return

    # Run-length encode
    runs = []
    cur = levels[0]
    n = 1
    for b in levels[1:]:
        if b == cur:
            n += 1
        else:
            runs.append((cur, n))
            cur = b
            n = 1
    runs.append((cur, n))
    bit_us = 50  # sampling period
    print(f"total samples: {len(levels)}, run count: {len(runs)}")
    print("first 40 runs (level, ns):")
    for lvl, n in runs[:40]:
        print(f"  {'HIGH' if lvl else 'LOW '} {n * bit_us:8d} ns")

    # Estimate period: distance between consecutive falling edges
    falls = [i for i, (lvl, _) in enumerate(runs) if lvl == 0 and i > 0]
    if len(falls) > 3:
        periods_ns = [
            (falls[i + 1] - falls[i]) * bit_us
            for i in range(len(falls) - 1)
        ]
        print(f"\nfalling-edge period: n={len(periods_ns)}, "
              f"mean={sum(periods_ns) / len(periods_ns):.0f} ns, "
              f"min={min(periods_ns)}, max={max(periods_ns)}")

    ts = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    out_path = os.path.join(OUT_DIR, f"capture17-{ts}.json")
    with open(out_path, "w") as f:
        json.dump(d, f, indent=2)
    print(f"\nSaved: {out_path}")
    try:
        hw.disconnect()
    except Exception:
        pass


if __name__ == "__main__":
    asyncio.run(main())
