#!/usr/bin/env python3
"""Longer captures on GPIO17 + UART framing decode at candidate bauds."""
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


def decode_uart(levels: list[int], sample_us: int, baud: int) -> list[int]:
    """Try to frame UART bytes: falling edge = start bit, sample at baud."""
    bit_us = 1_000_000.0 / baud
    # sample grid: bit n of a byte (after start) sampled at (n+1.5)*bit_us
    # from the start edge (standard: bit0 at 1.5 bits after start)
    out: list[int] = []
    i = 0
    n = len(levels)
    while i < n - 1:
        if levels[i] == 1 and levels[i + 1] == 0:  # falling edge = start
            start_sample = i
            byte = 0
            ok = True
            for bit in range(8):
                pos = int(round(start_sample + (bit + 1.5) * bit_us / sample_us))
                if pos >= n:
                    ok = False
                    break
                # majority vote over +/- half sample
                lo = max(0, pos - 1)
                hi = min(n, pos + 2)
                if sum(levels[lo:hi]) * 2 >= (hi - lo):
                    byte |= 1 << bit
            # stop bit check: high at +10.5 bits
            stop_pos = int(round(start_sample + 10.5 * bit_us / sample_us))
            if ok and stop_pos < n and sum(levels[stop_pos:stop_pos + 2]) * 2 < 2:
                ok = False
            if ok:
                out.append(byte)
            # advance past this byte
            i = int(start_sample + 10 * bit_us / sample_us) + 1
        else:
            i += 1
    return out


async def main() -> None:
    os.makedirs(OUT_DIR, exist_ok=True)
    hw = BitPirateHardware.connect(PORT)
    server._hardware = hw
    server._hardware_port = PORT

    ts = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    all_levels: list[tuple[int, list[int]]] = []
    for delay in (100, 200):
        d = await call("capture", {"pin": 17, "samples": 1024, "delay_us": delay})
        levels = d.get("levels")
        print(f"capture delay={delay}us: samples={d.get('samples')} "
              f"edges={sum(1 for a, b in zip(levels, levels[1:]) if a != b)}")
        all_levels.append((delay, levels))
        with open(os.path.join(OUT_DIR, f"capture17-{ts}-d{delay}.json"), "w") as f:
            json.dump(d, f, indent=2)
        await asyncio.sleep(0.3)

    # decode each capture at candidate bauds
    for delay, levels in all_levels:
        sample_us = delay
        print(f"\n=== decode window {delay * 1024} us (sample {delay}us) ===")
        for baud in (115200, 57600, 38400, 19200, 9600, 4800, 2400):
            if baud * sample_us / 1_000_000 < 4:
                continue  # need >=4 samples per bit
            b = decode_uart(levels, sample_us, baud)
            printable = sum(1 for x in b if 0x20 <= x <= 0x7E)
            ratio = printable / len(b) if b else 0
            preview = "".join(chr(x) for x in b[:48] if 0x20 <= x <= 0x7E)
            print(f"  {baud:>6}: bytes={len(b):<4} printable_ratio={ratio:.2f} "
                  f"'{preview[:60]}'")
    try:
        hw.disconnect()
    except Exception:
        pass


if __name__ == "__main__":
    asyncio.run(main())
