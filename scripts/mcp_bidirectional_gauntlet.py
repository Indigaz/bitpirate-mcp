#!/usr/bin/env python3
"""Two-board bidirectional MCP gauntlet.

Drives the *real* bitpirate-mcp dispatcher (server.call_tool) against board A
(XIAO ESP32S3 running BitPirate, /dev/ttyACM1) while board B (ESP32-S3-DevKitC-1
running rig-responder v1.25+) sits on the wired SPI link. B's console-activated
SPI slave role is toggled over B's CH340 console (/dev/ttyACM0): "SPI on"
before the A-side transfers, "SPI off" after. Proves real bidirectional data
(host -> MCP -> A -> wire -> B -> wire -> A -> MCP -> host).
The Phase 3/4 tools are now real cycles (the Nov-2026 stub-report steps are
retired); the spi-slave v3.0 prototype firmware is retired (its always-on role
is replaced by rig-responder's console-activated one). Port mapping can swap
after a re-plug - verify via sysfs before running (303a:1002 = XIAO A,
1a86:55d3 = DevKitC B).

Usage:
    .venv/bin/python scripts/mcp_bidirectional_gauntlet.py
"""
from __future__ import annotations

import asyncio
import json
import sys
import time

import serial

import buspirate_mcp.server as server
from buspirate_mcp.bitpirate_hardware import BitPirateHardware

# Board A = XIAO ESP32S3 (native USB CDC) = /dev/ttyACM1 on this box (2026-12);
# board B = DevKitC-1 (CH340) = /dev/ttyACM0. Re-verify after any re-plug.
A_PORT = "/dev/ttyACM1"
# Board B console (rig-responder, CH340 UART0) = /dev/ttyACM0. Used only for
# the "SPI on"/"SPI off" role fixture (b_cmd); B's console does not echo.
B_PORT = "/dev/ttyACM0"

# Board A SPI pin map (matches the wired link + xiao-esp32s3 env):
#   D10=GPIO9 MOSI, D9=GPIO8 MISO, D8=GPIO7 SCK, D3=GPIO4 CS
SPI_PINS = {"mosi": 9, "miso": 8, "sclk": 7, "cs": 4}


async def call(name: str, args: dict) -> dict:
    try:
        contents = await server.call_tool(name, args)
        return json.loads(contents[0].text)
    except Exception as exc:  # defensive: dispatcher already catches, but be safe
        return {"error": f"{type(exc).__name__}: {exc}", "tool": name}


def b_cmd(bser, text: str, marker: str, timeout_s: float = 5.0) -> bool:
    """Send a console line to board B; wait for `marker` in its output.

    rig-responder's console does not echo input; confirms are plain prints.
    Returns True when the marker appears within timeout_s. Blocking by design
    (the gauntlet has no other concurrency); called from the async main
    between A-side steps.
    """
    bser.reset_input_buffer()
    bser.write((text + "\n").encode())
    bser.flush()
    end = time.monotonic() + timeout_s
    acc = b""
    while time.monotonic() < end:
        chunk = bser.read(256)
        if chunk:
            acc += chunk
            if marker.encode() in acc:
                return True
    return False


async def main() -> int:
    hw = BitPirateHardware.connect(A_PORT)
    server._hardware = hw
    server._hardware_port = A_PORT
    # B console fixture (opened early: any open-time line toggling lands well
    # before the first b_cmd; B boots dormant, so nothing depends on prior
    # role state). Closed before the summary -- a close-time reset would leave
    # B at a fresh v1.25 boot, which is the desired end state.
    bser = serial.Serial(B_PORT, 115200, timeout=0.2)

    out: dict = {"port": A_PORT, "b_port": B_PORT, "steps": [],
                 "bidirectional_ok": False}

    def record(step: str, name: str, data: dict, ok: bool, note: str = "") -> None:
        entry = {"step": step, "tool": name, "ok": ok, "note": note, "result": data}
        out["steps"].append(entry)
        marker = "PASS" if ok else "FAIL"
        print(f"[{marker}] {step}: {name}" + (f"  -- {note}" if note else ""))
        print(json.dumps(data, indent=2)[:900])
        print()

    # 1. Discovery
    d = await call("list_devices", {})
    record("discover", "list_devices", d, "devices" in d and len(d["devices"]) >= 1,
           f"{len(d.get('devices', []))} console port(s)")

    # 2. DIO activity on the SPI data lines (B is idle -> expect low/no edges)
    d = await call("verify_connection",
                   {"tx_pin": SPI_PINS["mosi"], "rx_pin": SPI_PINS["miso"],
                    "sample_duration_ms": 2000})
    record("dio-activity", "verify_connection", d,
           "activity_detected" in d,
           f"activity={d.get('activity_detected')} transitions={d.get('transitions')}")

    # 2b. Activate B's SPI slave role (rig-responder v1.25 console fixture).
    #     If this fails the SPI steps below fail individually (no cascade --
    #     gauntlet style); the failure detail points here.
    on_ok = b_cmd(bser, "SPI on", "SPI: on", timeout_s=8.0)
    record("b-spi-on", "B console: SPI on", {"confirm_seen": on_ok}, on_ok,
           "confirm 'SPI: on cs=10 sck=12 miso=13 mosi=11'" if on_ok
           else "no 'SPI: on' confirm within 8 s")

    # 3. Open SPI
    d = await call("open_spi", {"engagement_name": "boardB-spi"})
    session = d.get("session_id")
    record("open-spi", "open_spi", d, session is not None, f"session={session}")

    # 4. Configure SPI pin map + clock
    d = await call("spi_config", {**SPI_PINS, "freq_mhz": 2})
    record("spi-config", "spi_config", d, d.get("configured") is True,
           f"{SPI_PINS} @2MHz")

    # 5. RDID warm-up. The ESP32 slave emits the response PRESET from the
    #    PREVIOUS command (1-round lag), so the FIRST transfer's value is
    #    whatever the preset chain carried in - not deterministically 123456
    #    (phantom words while CS floats, e.g. A parked at hiz, reset the
    #    preset to 000000). Assert 3 bytes flow; the value proof is step 6.
    d = await call("spi_transfer", {"instruction": "[0x9F D:2 r:3]"})
    rx = d.get("rx_hex", "")
    record("bidirectional-rdid", "spi_transfer [0x9F D:2 r:3]", d,
           len(rx) == 6, f"rx_hex={rx!r} (3 bytes flow; value = inherited preset)")

    # 6. BIDIRECTIONAL PROOF: same RDID again -> the response is now the
    #    preset set by step 5's 0x9F command -> deterministically 123456.
    #    Lag-exact wire-level proof; this gates bidirectional_ok.
    d = await call("spi_transfer", {"instruction": "[0x9F D:2 r:3]"})
    bid = d.get("rx_hex") == "123456"
    out["bidirectional_ok"] = bid
    record("bidirectional-rdid-repeat", "spi_transfer [0x9F D:2 r:3]", d,
           bid, f"rx_hex={d.get('rx_hex')!r} (expect '123456' - preset set by step 5)")

    # 7. BIDIRECTIONAL flow: a default command. NOTE: the ESP32 slave emits its
    #    response in the SAME 4-byte word it receives the command, so the
    #    response lags the command by one round (off-by-one). We only assert
    #    that 3 bytes flow back, not their value.
    d = await call("spi_transfer", {"instruction": "[0xAB D:2 r:3]"})
    flow_ok = (d.get("rx_hex") is not None and len(d.get("rx_hex", "")) == 6)
    record("bidirectional-flow", "spi_transfer [0xAB D:2 r:3]", d, flow_ok,
           f"rx_hex={d.get('rx_hex')!r} (3 bytes flow back; value is the prior preset due to 1-round lag)")

    # 8. Flash-shell probe (back-to-back bytes; bonus, may be flaky vs a non-flash slave)
    d = await call("spi_probe", {})
    record("flash-probe", "spi_probe", d, "present" in d,
           f"present={d.get('present')} id={d.get('id')}")

    # 9. Close SPI
    d = await call("close_spi", {"session_id": session}) if session else {"error": "no session"}
    record("close-spi", "close_spi", d, d.get("closed") is True)

    # 9b. Deactivate B's SPI role. The cycles below (uart/i2c/1wire) run
    #     after this -- they double as the DW/mirror restore regression
    #     (console alive, sessions open/close cleanly with the role off).
    off_ok = b_cmd(bser, "SPI off", "SPI: off", timeout_s=5.0)
    record("b-spi-off", "B console: SPI off", {"confirm_seen": off_ok}, off_ok,
           "confirm 'SPI: off'" if off_ok else "no 'SPI: off' confirm within 5 s")

    # --- Phase 3/4 tools: real open/close cycles. The Nov-2026 version of
    #     these steps asserted the tools ERROR (they were stubs then); they
    #     are implemented now, so the gauntlet exercises them for real. ---
    d = await call("open_uart", {"baud": 115200, "engagement_name": "uart-cycle"})
    s = d.get("session_id")
    record("uart-open", "open_uart", d, s is not None, f"session={s}")
    if s is not None:
        d = await call("close_uart", {"session_id": s})
        record("uart-close", "close_uart", d, d.get("closed") is True)

    d = await call("open_i2c", {"engagement_name": "i2c-cycle"})
    s = d.get("session_id")
    record("i2c-open", "open_i2c", d, s is not None, f"session={s}")
    if s is not None:
        d = await call("close_i2c", {"session_id": s})
        record("i2c-close", "close_i2c", d, d.get("closed") is True)

    d = await call("open_1wire", {"engagement_name": "ow-cycle"})
    s = d.get("session_id")
    record("1wire-open", "open_1wire", d, s is not None, f"session={s}")
    if s is not None:
        d = await call("close_1wire", {"session_id": s})
        record("1wire-close", "close_1wire", d, d.get("closed") is True)

    # 10. Safety gate: APPROVAL_WRITE tools require _confirmed
    d = await call("set_voltage", {"voltage_v": 3.3, "current_limit_ma": 100})
    record("safety-gate", "set_voltage (no _confirmed)", d,
           d.get("confirmation_required") is True,
           "approval gate held as expected")

    # 11. With confirmation -> board has no PSU
    d = await call("set_voltage", {"voltage_v": 3.3, "current_limit_ma": 100,
                                   "_confirmed": True})
    record("psu-absent", "set_voltage (_confirmed=True)", d, "error" in d,
           f"{d.get('error', 'no error')}")

    bser.close()

    passed = sum(1 for s in out["steps"] if s["ok"])
    out["summary"] = {"passed": passed, "total": len(out["steps"]),
                      "bidirectional_ok": out["bidirectional_ok"]}
    print("=" * 60)
    print(f"SUMMARY: {passed}/{len(out['steps'])} steps passed; "
          f"BIDIRECTIONAL={'OK' if out['bidirectional_ok'] else 'FAILED'}")
    print(json.dumps(out["summary"], indent=2))
    with open("/home/christian/.hermes/cache/scratch/mcp_gauntlet_result.json", "w") as f:
        json.dump(out, f, indent=2)
    return 0 if (out["bidirectional_ok"] and passed == len(out["steps"])) else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
