#!/usr/bin/env python3
"""Multi-protocol battery for the two-board rig.

Boards:
  A = XIAO ESP32S3 (BitPirate v1.8), console /dev/ttyACM0 @115200 (USB-CDC, HIZ> prompt)
  B = ESP32-S3-DevKitC-1 (rig-responder v1.3), console /dev/ttyACM1 @115200 (UART0 via CH340)

Wired links (all 3.3 V):
  A43(TX)  -> B4   (UART1 RX)
  A44(RX)  <- B15  (UART1 TX / GPIO mirror out)
  A5(SDA)  <-> B8  (I2C slave SDA)
  A6(SCL)  <-> B9  (I2C slave SCL)
  A9(D10)  <-> B11 (1-Wire DQ)
  A4(D3)   <-> B10 (DIO / GPIO mirror in)
  GND <-> GND

Tiers:
  CONSOLE  - drives A's real firmware console (mode uart / dio / i2c / 1wire).
             The MCP stubs these protocols, so the console is where the real
             firmware-level test happens.
  MCP      - drives the real bitpirate-mcp dispatcher (server.call_tool):
             DIO (real), download-mode sequence (real DIO path), PSU tools
             (hardware absent), and the 12 UART/I2C/1-Wire stub tools.
  RADIO    - Wi-Fi/BLE steps (w1-w5 console-flavored, r1-r7 MCP-flavored),
             LAST so RF/BLE activity never disturbs the timing-critical
             tiers. r4/r5 prefer the B-AP fixture (RIGAP, credential-free,
             rig-responder v1.23+); env RIG_WIFI_SSID/RIG_WIFI_PASS remain
             an optional fallback; neither -> known-skip, never guessed.
             The BATTERY_LOG_A tee masks TEE_SECRETS on the log side
             (§12.6.9, §13.3).
  CARDPUTER - M5Stack Cardputer-Adv + Cap LoRa-1262/GNSS bench board
              (c1-c16): I2C cap bus, BMI270, GNSS NMEA, LoRa, IR
              emitter->receiver loopback, I2S speaker -- all through the
              real MCP call_tool path (c15 is raw console: no MCP i2s
              tool). Self-contained: pins the board by USB serial
              (D885ACA3D684) and builds its own hardware instance, so it
              runs standalone while the rig tiers need board B.

Usage:
  .venv/bin/python scripts/protocol_battery.py                 # all tiers
  .venv/bin/python scripts/protocol_battery.py --tiers cardputer
  BATTERY_TIERS=cardputer .venv/bin/python scripts/protocol_battery.py
"""
from __future__ import annotations

import asyncio
import glob
import json
import os
import re
import secrets
import sys
import threading
import time
from pathlib import Path

import serial

import buspirate_mcp.server as server
from buspirate_mcp.bitpirate_hardware import (
    BitPirateHardware, _parse_scan, _redact,
)

A_PORT = "/dev/ttyACM1"
B_PORT = "/dev/ttyACM0"
BAUD = 115200

# Board A pin map (wired links)
UART_RX, UART_TX = 44, 43
I2C_SDA, I2C_SCL = 5, 6
DW_PIN = 9
DIO_DRIVE, DIO_READ = 4, 44

RESULT_PATH = "/home/christian/.hermes/cache/scratch/protocol_battery_result.json"

# hex line payloads for A's `write hex{...}` (byte value -> hex)
PING_NL = "50 49 4E 47 0A"     # "PING\n"
HELLO_NL = "48 45 4C 4C 4F 0A"  # "HELLO\n"
GPIO_NL = "47 50 49 4F 0A"      # "GPIO\n"
SQUARE_NL = "53 51 55 41 52 45 0A"  # "SQUARE\n"
STOP_NL = "53 54 4F 50 0A"      # "STOP\n"

ROM_EXPECTED = "28 11 22 33 44 55 66"  # B's 1-Wire ROM (last byte = CRC, any value)

# r4/r5 uplink fixture (§13.3): B hosts this softAP via the rig-responder
# RIGAP console command (v1.23+). Distinct from r3's A-side AP SSID
# BITPIRATE-RIG so status parsing never confuses the two.
RIGAP_SSID = "RIG-UPLINK"

# Radio-tier secret registry (plan §12.6.9): passwords that must never
# reach a log file or record string. The radio tiers append their throwaway
# AP passwords and RIG_WIFI_PASS at run time; _TeeSerial masks its log side
# and radio-step records pass through _redact(..., TEE_SECRETS).
TEE_SECRETS: list[str] = []  # radio-tier secret registry (§12.6.9)


class Console:
    """Tiny driver for A's serial console (command -> marker wait)."""

    def __init__(self, port: str) -> None:
        self.ser = serial.Serial(port, BAUD, timeout=1)
        self.ser.reset_input_buffer()

    def send(self, text: str) -> None:
        self.ser.write((text + "\r").encode("ascii"))

    def drain(self, secs: float) -> str:
        t0 = time.time()
        out = b""
        while time.time() - t0 < secs:
            d = self.ser.read(self.ser.in_waiting or 0)
            if d:
                out += d
            else:
                time.sleep(0.01)
        return out.decode("utf-8", "replace")

    def wait(self, marker: str, timeout: float = 12.0, settle: float = 0.35) -> tuple[bool, str]:
        t0 = time.time()
        out = b""
        while time.time() - t0 < timeout:
            out += self.ser.read(self.ser.in_waiting or 0)
            if marker in out.decode("utf-8", "replace"):
                out += self.drain(settle).encode("utf-8")
                return True, out.decode("utf-8", "replace")
            else:
                time.sleep(0.01)
        return False, out.decode("utf-8", "replace")

    def cmd(self, text: str, marker: str | None = None, timeout: float = 12.0,
            settle: float = 0.35) -> tuple[bool, str]:
        self.ser.reset_input_buffer()
        self.send(text)
        if marker is None:
            return True, self.drain(timeout)
        return self.wait(marker, timeout, settle)

    def close(self) -> None:
        try:
            self.ser.close()
        except Exception:
            pass


class BLog:
    """Background capture of B's console (evidence of B-side activity)."""

    def __init__(self, port: str, do_reset: bool = True) -> None:
        self.ser = serial.Serial(port, BAUD, timeout=0.5)
        self.buf: list[str] = []
        self.lock = threading.Lock()
        self.alive = True
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()
        if do_reset:
            self.reset_board()
            # CH340 RX can be dead right after rapid re-resets (flash +
            # manual checks + this reset): verify the console answers a MODE
            # probe; a dead B console fails every later B-side step (run 5).
            if not self.wait_for("RIG-RESPONDER", 5.0):
                self.reset_board()
                self.wait_for("RIG-RESPONDER", 5.0)
            self.write("AUDIT 0")
            if not self.wait_for("AUDIT end:", 5.0):
                self.reset_board()
                self.wait_for("RIG-RESPONDER", 5.0)
                self.write("AUDIT 0")
                self.wait_for("AUDIT end:", 5.0)

    def reset_board(self) -> None:
        """esptool-style reset: B boots fresh (u1 up, mirror off, banner captured)."""
        self.ser.dtr = False
        self.ser.rts = False
        time.sleep(0.05)
        self.ser.dtr = True
        time.sleep(0.1)
        self.ser.rts = True
        time.sleep(1.5)  # banner + ROM/SPAD lines land in the reader thread

    def write(self, text: str) -> None:
        with self.lock:
            self.ser.write((text + "\r").encode("ascii"))

    def _run(self) -> None:
        while self.alive:
            try:
                d = self.ser.read(64)
            except Exception:
                break  # port closed during read (teardown)
            if d:
                with self.lock:
                    self.buf.append(d.decode("utf-8", "replace"))
                    if sum(len(x) for x in self.buf) > 50000:
                        del self.buf[: max(1, len(self.buf) // 2)]

    def snapshot(self) -> str:
        with self.lock:
            return "".join(self.buf)

    def wait_for(self, text: str, timeout: float = 5.0) -> bool:
        """Poll the captured B console until `text` appears (True) or timeout."""
        end = time.time() + timeout
        while time.time() < end:
            if text in self.snapshot():
                return True
            time.sleep(0.1)
        return False

    def wait_new(self, text: str, timeout: float = 6.0) -> str:
        """Text appended after this call; wait until `text` appears in it."""
        start = len(self.snapshot())
        end = time.time() + timeout
        while time.time() < end:
            cur = self.snapshot()
            fresh = cur[start:] if len(cur) >= start else cur
            if text in fresh:
                return fresh
            time.sleep(0.1)
        cur = self.snapshot()
        return cur[start:] if len(cur) >= start else cur

    def wait_new_re(self, pattern: str, timeout: float = 6.0) -> str:
        """Like wait_new but `pattern` is a regex (re.search). Needed for
        B's split logs: logAppend() ends with a newline, so 'MIRROR in='
        and the number land on separate lines ('MIRROR in=\\n0')."""
        rx = re.compile(pattern)
        start = len(self.snapshot())
        end = time.time() + timeout
        while time.time() < end:
            cur = self.snapshot()
            fresh = cur[start:] if len(cur) >= start else cur
            if rx.search(fresh):
                return fresh
            time.sleep(0.1)
        cur = self.snapshot()
        return cur[start:] if len(cur) >= start else cur

    def close(self) -> None:
        self.alive = False
        try:
            self.ser.close()
        except Exception:
            pass
        try:
            self.thread.join(timeout=2.0)
        except Exception:
            pass


class _TeeSerial:
    """Diagnostic wrapper: tee a Serial's traffic to a log file (BATTERY_LOG_A).

    Radio-tier addition (plan §12.6.9): the LOG side is window-masked with
    TEE_SECRETS -- the firmware echoes input char-by-char in plaintext, so
    an unmasked tee would capture `connect <ssid> <password>` verbatim.
    The WIRE side stays unmasked (the firmware needs the real credential)."""

    def __init__(self, inner, logpath: str) -> None:
        self.inner = inner
        self.logfile = open(logpath, "ab")

    def write(self, data) -> int:
        masked = _redact((b"<< " + data).decode("utf-8", "replace"), TEE_SECRETS)
        self.logfile.write(masked.encode("utf-8"))
        self.logfile.flush()
        return self.inner.write(data)

    def read(self, size: int = 1):
        d = self.inner.read(size)
        if d:
            masked = _redact((b">> " + d).decode("utf-8", "replace"), TEE_SECRETS)
            self.logfile.write(masked.encode("utf-8"))
            self.logfile.flush()
        return d

    def close(self) -> None:
        try:
            self.inner.close()
        finally:
            self.logfile.close()

    def __getattr__(self, name):
        return getattr(self.inner, name)


async def mcp_call(name: str, args: dict) -> dict:
    try:
        contents = await server.call_tool(name, args)
        return json.loads(contents[0].text)
    except Exception as exc:  # defensive; dispatcher already catches
        return {"error": f"{type(exc).__name__}: {exc}", "tool": name}


class Battery:
    def __init__(self) -> None:
        self.steps: list[dict] = []

    def record(self, step: str, tier: str, ok: bool, detail: str = "", raw: str = "",
               known: bool = False) -> None:
        entry = {"step": step, "tier": tier, "ok": ok, "detail": detail,
                 "raw": raw[-600:], "known": known}
        self.steps.append(entry)
        marker = "KNOWN" if known else ("PASS" if ok else "FAIL")
        print(f"[{marker}] {step} ({tier})" + (f"  -- {detail}" if detail else ""))

    def summary(self) -> dict:
        # "known" steps (documented limitations) are reported but excluded
        # from the pass/total score.
        counted = [s for s in self.steps if not s.get("known")]
        known = [s for s in self.steps if s.get("known")]
        passed = sum(1 for s in counted if s["ok"])
        by_tier: dict[str, dict[str, int]] = {}
        for s in counted:
            t = by_tier.setdefault(s["tier"], {"pass": 0, "total": 0, "known": 0})
            t["total"] += 1
            if s["ok"]:
                t["pass"] += 1
        for s in known:
            by_tier.setdefault(s["tier"], {"pass": 0, "total": 0, "known": 0})["known"] += 1
        return {"passed": passed, "total": len(counted), "known": len(known),
                "by_tier": by_tier}


def run_console_tier(bat: Battery, con: Console, blog: BLog) -> None:
    T = "console"

    # ---------- preflight (forced HIZ + prompt recovery) ----------
    # A may be left mid-prompt from a prior run (an interactive [y]: or an
    # I2C/UART config prompt). Flush pending input, then force HIZ. Retry a
    # couple of times so a clean prompt is guaranteed before the battery.
    ok = False
    txt = ""
    for _attempt in range(3):
        con.ser.reset_input_buffer()
        con.send("")               # newline: settle/abort any pending prompt
        con.drain(0.4)
        ok, txt = con.cmd("mode hiz", "HIZ>", 6)
        if ok:
            break
    bat.record("pre-a-console-live", T, ok,
               "A answers at HIZ>" if ok else "no HIZ> prompt after recovery", txt)

    # ---------- wiring audit (ground truth from B's pin monitor) ----------
    # A toggles each wired pin H/L/H/L (250 ms each) while B logs levels of
    # pins 4/8/9/10/11/15; B reports per-pin transition counts.
    blog.write("AUDIT 8")
    time.sleep(0.3)
    con.cmd("mode dio", "DIO>", 4)
    for pin in (43, 5, 6, 4, 9):
        for lvl in ("H", "L", "H", "L"):
            con.send(f"set {pin} {lvl}")
            time.sleep(0.25)
            con.drain(0.02)
    # A's 'hiz' releases DIO pins for real since PR #204 (verified by
    # r1-r5 in the MCP tier). The 'set 9 H' before 'mode hiz' is kept as
    # belt-and-braces: it guarantees DQ goes HIGH before release either
    # way (B's DQ pull-up also holds the line).
    con.send("set 9 H")
    time.sleep(0.1)
    con.drain(0.05)
    con.cmd("mode hiz", "HIZ>", 4)
    # wait for the FRESH AUDIT end (the boot liveness probe already logged one)
    audit_txt = blog.wait_new("AUDIT end:", 15.0)
    m = re.search(r"AUDIT end:.*", audit_txt)
    audit_line = m.group(0).strip() if m else ""
    bat.record("audit-wiring", T, bool(audit_line),
               audit_line or "no AUDIT end on B console", "")

    # ---------- UART tier ----------
    ok, txt = con.cmd("mode uart", "UART>", 4)
    # Fresh boot (or any full state reset) makes mode entry walk the config
    # prompts before the UART> banner — answer the walk if it appeared;
    # the explicit 'config' step below re-applies deterministically.
    if not ok and "RX GPIO number" in txt:
        for a in [str(UART_RX), str(UART_TX), "115200", "8", "N", "1", "n"]:
            time.sleep(0.15)
            con.send(a)
        ok, txt = con.wait("onfigured.", 15)
    bat.record("uart-mode", T, ok, "", txt)

    # config: RX, TX, baud, data bits, parity, stop bits, inverted?
    con.send("config")
    for a in [str(UART_RX), str(UART_TX), "115200", "8", "N", "1", "n"]:
        time.sleep(0.15)
        con.send(a)
    ok, txt = con.wait("onfigured.", 15)
    bat.record("uart-config", T, ok,
               f"RX={UART_RX} TX={UART_TX} 115200 8N1", txt)

    ok, txt = con.cmd(f"write hex{{{PING_NL}}}", "UART Write:", 4)
    bat.record("uart-write-ping", T, ok and "sent 5 bytes" in txt,
               "A sent PING\\n (5 bytes)" if ok else "no write confirmation", txt)

    # A's interactive `read` FLUSHES (discards) the RX buffer at start, but
    # B's PONG x10 burst (500 ms) usually finishes while A is still doing
    # the console round-trip — the flush swallows the PONGs and the stream
    # captures only B's echo-noise (the fresh-boot run showed exactly this).
    # `uread <max> <ms>` (PR #202) reads the pending buffer WITHOUT
    # discarding — deterministic capture of whatever B sent.
    # pioarduino-HEAD contract: max_bytes 1..4096, timeout_ms 1..1000
    # (validated in UartController::handleUread); 2000 is rejected outright.
    # B's PONG burst (~600 ms) still fits inside the 1000 ms window.
    ok, txt = con.cmd("uread 256 1000", "UART READ", 8)
    pong = "504F4E47" in txt.upper()   # "PONG" in the hex
    bat.record("uart-read-pong", T, ok and pong,
               f"PONG captured via uread ({txt[-80:]})" if pong
               else f"no PONG; {txt[-160:]!r}", txt)

    ok, txt = con.cmd(f"write hex{{{HELLO_NL}}}", "UART Write:", 4)
    ok2, txt2 = con.cmd("uread 256 1000", "UART READ", 8)
    # ECHO:HELLO in hex: 45 43 48 4F 3A 48 45 4C 4C 4F
    echo = "4543484F3A48454C4C4F" in txt2.upper()
    bat.record("uart-echo-hello", T, ok and ok2 and echo,
               "A sent HELLO\\n, B echoed ECHO:HELLO (captured via uread)"
               if echo else f"no echo; {txt2[-160:]!r}", txt2)

    ok, txt = con.cmd("ping", "Device detected", 12)
    bat.record("uart-ping-detect", T, ok,
               "A probed 5s, B's echo made >=5 printable chars", txt)

    # ---------- DIO tier ----------
    # SQUARE/STOP go via B's OWN console: pin 15 is owned by u1 (UART1 TX)
    # until u1.end(), so B cannot GPIO-drive it while UART1 is up (v1.3 bug:
    # digitalWrite(15) left the pin on the UART TX matrix, stuck idle HIGH).
    ok, txt = con.cmd("mode dio", "DIO>", 4)
    bat.record("dio-mode", T, ok, "", txt)

    blog.write("SQUARE")
    arm = blog.wait_for("SQUARE 1kHz", 5.0)
    bat.record("dio-square-arm", T, arm,
               "B square wave armed via B console (u1 ended)", "")

    b_before = blog.snapshot()
    ok, txt = con.cmd(f"measure {DIO_READ} 1000", "Rising edges", 6)
    m = re.search(r"Rising edges:\s+(\d+)", txt)
    rising = int(m.group(1)) if m else -1
    b_during = blog.snapshot()[len(b_before):]
    bat.record("dio-measure-edges", T, ok and rising >= 300,
               f"rising edges in 1s = {rising} (expect ~500 at 1 kHz); B logged {len(b_during)} chars in window",
               txt + "\n[B-console-during-measure] " + b_during[:500])

    blog.write("STOP")
    stopped = blog.wait_for("STOP (out=15 low", 5.0)
    bat.record("dio-square-stop", T, stopped,
               "B square wave stopped, u1 restored", "")

    # Arm B's GPIO mirror via A's UART (last: ends B's UART1 permanently;
    # mirror stays armed for the MCP tier).
    ok, txt = con.cmd("mode uart", "UART>", 4)
    ok2, txt2 = con.cmd(f"write hex{{{GPIO_NL}}}", "UART Write:", 4)
    arm = blog.wait_for("MODE=GPIO", 6.0)
    bat.record("dio-mirror-arm", T, ok and ok2 and arm,
               "B switched to GPIO mirror mode" if arm else "no MODE=GPIO on B console", txt2)

    ok, txt = con.cmd("mode dio", "DIO>", 4)
    ok2, txt2 = con.cmd(f"set {DIO_DRIVE} H", None, 0.5)
    ok3, txt3 = con.cmd(f"read {DIO_READ}", "GPIO 44", 4)
    hi = ok3 and "= 1" in txt3
    bat.record("dio-high", T, hi,
               f"set {DIO_DRIVE} H -> read {DIO_READ} (B mirror loopback)" if hi else txt3[-120:], txt3)

    ok, txt = con.cmd(f"set {DIO_DRIVE} L", None, 0.5)
    ok2, txt2 = con.cmd(f"read {DIO_READ}", "GPIO 44", 4)
    lo = ok2 and "= 0" in txt2
    bat.record("dio-low", T, lo,
               f"set {DIO_DRIVE} L -> read {DIO_READ}" if lo else txt2[-120:], txt2)

    ok, txt = con.cmd("mode hiz", "HIZ>", 4)
    bat.record("back-to-hiz", T, ok, "mirror armed for the dio loopback", txt)

    # Release the mirror before the I2C/1-Wire console tier: mirror mode
    # holds pin 15 (wired to A's UART RX, pin 44) LOW -> a continuous
    # 0x00 stream on A's UART1 RX. The mirror is re-armed right before
    # m3 (its last consumer) via the B console (m3a-arm-mirror).
    blog.write("UART")
    fresh = blog.wait_new("MODE=UART (pin15 restored", 5.0)
    released = "MODE=UART (pin15 restored" in fresh
    bat.record("dio-mirror-release", T, released,
               "B pin 15 back to UART1 TX (mirror released)"
               if released else "no MODE=UART log: " + fresh[-120:], fresh[-300:])

    # ---------- I2C tier ----------
    # A's I2C mode entry prints an interactive config prompt (unlike UART/DIO)
    # on a FRESH NVS; with a persisted config re-entry returns the prompt
    # immediately (owner refactor). Handle BOTH: walk -> answer it; no walk ->
    # force an explicit `config` so the applied pins are deterministic.
    ok, txt = con.cmd("mode i2c", "SDA GPIO", 4)
    if ok:
        for a in [str(I2C_SDA), str(I2C_SCL), "100000"]:
            time.sleep(0.15)
            con.send(a)
        note = f"SDA={I2C_SDA} SCL={I2C_SCL} 100 kHz (config at mode entry)"
    else:
        # Mode entry happened WITHOUT the walk (NVS-persisted config) — that
        # is the expected shape, so the first cmd's False is not a failure;
        # confirm the mode prompt instead, then force an explicit config walk.
        mode_ok = ("Mode changed to I2C" in txt) or ("I2C>" in txt)
        ok3, txt3 = con.cmd("config", "SDA GPIO", 4)
        for a in [str(I2C_SDA), str(I2C_SCL), "100000"]:
            time.sleep(0.15)
            con.send(a)
        ok = mode_ok and ok3
        note = f"SDA={I2C_SDA} SCL={I2C_SCL} 100 kHz (re-entry no walk; explicit config)"
    ok2, txt2 = con.wait("onfigured.", 15)
    bat.record("i2c-mode", T, ok and ok2, note, txt2[-200:])

    ok, txt = con.cmd("ping 0x50", "ACK received", 4)
    bat.record("i2c-ping", T, ok, "B I2C slave ACKed at 0x50", txt)

    ok, txt = con.cmd("scan", "Found device", 8)
    bat.record("i2c-scan", T, ok and "0x50" in txt,
               "scan found 0x50" if ok and "0x50" in txt else txt[-150:], txt)

    # A's `write` asks an interactive "[y]:" confirmation before executing.
    # NOTE: data byte needs a 0x prefix — A's console parser takes bare
    # numerics as DECIMAL, so "A5" is rejected (A prints its help text) and
    # the write never happens (reg 3 readback 0x00).
    con.send("write 0x50 3 0xA5")
    ok, txt = con.wait("[y]:", 4)
    con.send("y")
    ok2, txt2 = con.wait("I2C Write:", 4)
    ok = ok and ok2 and "Aborting" not in txt2 and "no response" not in txt2
    bat.record("i2c-write-03-a5", T, ok, "reg 3 <- A5", txt2)

    ok, txt = con.cmd("read 0x50 3", "I2C Read:", 4)
    bat.record("i2c-read-03-a5", T, ok and "A5" in txt.upper(),
               f"reg 3 read back: {txt[-80:]}" if ok else txt[-120:], txt)

    con.send("write 0x50 7 42")
    ok, txt = con.wait("[y]:", 4)
    con.send("y")
    ok2, txt2 = con.wait("I2C Write:", 4)
    ok = ok and ok2 and "Aborting" not in txt2
    bat.record("i2c-write-07-42", T, ok, "reg 7 <- 42", txt2)

    ok, txt = con.cmd("read 0x50 7", "I2C Read:", 4)
    bat.record("i2c-read-07-42", T, ok and "42" in txt.upper(),
               f"reg 7 read back: {txt[-80:]}" if ok else txt[-120:], txt)

    ok, txt = con.cmd("read 0x50 0", "I2C Read:", 4)
    bat.record("i2c-read-00-zero", T, ok and "00" in txt.upper(),
               "unwritten reg 0 reads 00", txt)

    # ---------- 1-Wire tier ----------
    # clean mode boundary: A may still be mid-prompt after the I2C tier
    con.cmd("mode hiz", "HIZ>", 4)
    ok, txt = con.cmd("mode 1wire", "1WIRE>", 4)
    # Fresh boot: mode entry walks the Data GPIO prompt — answer it if it
    # appeared; the explicit 'config' step below re-applies deterministically.
    if not ok and "Data GPIO" in txt:
        con.send(str(DW_PIN))
        ok, txt = con.wait("onfigured.", 15)
    bat.record("1wire-mode", T, ok, "", txt)

    con.send("config")
    time.sleep(0.15)
    con.send(str(DW_PIN))
    ok, txt = con.wait("onfigured.", 15)
    bat.record("1wire-config", T, ok, f"DQ={DW_PIN}", txt)

    ok, txt = con.cmd("ping", "Device present", 8)
    bat.record("1wire-ping", T, ok,
               "presence pulse from B" if ok else "no presence (add 4.7k pull-up?)", txt)

    # A's `read` does ONE ROM+scratchpad cycle per attempt; if B's engine is
    # mid stale-recovery when the cycle lands, the ROM reads as FF (B pulled
    # presence but not the ROM bits) while A still reports "Complete" (its
    # helpers return true on presence). Retry like 1wire-scan: B's 5 ms
    # stale->IDLE recovery guarantees a clean next cycle.
    ok, txt = con.cmd("read", "OneWire Read: Complete.", 10)
    rom_ok = ROM_EXPECTED in txt
    spad_ok = "Scratchpad:" in txt
    for _ in range(2):
        if ok and rom_ok and spad_ok:
            break
        time.sleep(0.5)
        ok, txt = con.cmd("read", "OneWire Read: Complete.", 10)
        rom_ok = ROM_EXPECTED in txt
        spad_ok = "Scratchpad:" in txt
    bat.record("1wire-read", T, ok and rom_ok and spad_ok,
               "ROM + scratchpad" if ok and rom_ok else f"ROM match={rom_ok}", txt)

    ok, txt = con.cmd("scan", "Device 1", 10)
    # 1-Wire ROM search (0xF5) is timing-sensitive and intermittently flaky in
    # the full-battery context (run 13: "no device found" though the slave is
    # always present and standalone scan is 6/6). A retry is a standard
    # robustness measure for 1-Wire search.
    if not ok:
        time.sleep(0.5)
        ok, txt = con.cmd("scan", "Device 1", 10)
    bat.record("1wire-scan", T, ok and ROM_EXPECTED[:2] in txt,
               "search found device" if ok else "no device found in search (after retry)", txt)

    # WRITE SP: fixed 2026-11-17 (rig-responder v1.10). Root cause was a
    # B-side firmware bug: dwDispatch() never cleared the s_cmd accumulator,
    # so each byte was ORed into the previous byte (0xCC|0x0F=0xCF -> 0xFF).
    # A-side payload bytes must carry a 0x prefix: A's parseByte() treats
    # bare numbers as DECIMAL, which would break A's own scratchpad-CRC
    # self-check (crc8(11 22 33 44 55 66 77)==0x52 only for hex parsing).
    con.send("write sp 0x11 0x22 0x33 0x44 0x55 0x66 0x77 0x52")
    ok, txt = con.wait("Scratchpad write successful.", 30)
    if not ok:
        ok, fail_txt = con.wait("Failed after", 8)
        txt = fail_txt
    bat.record("1wire-write-sp", T, ok,
               "write-sp passed (v1.10 s_cmd-accumulator fix)" if ok
               else "write-sp failed: " + txt[-200:], txt)


def run_radio_console_tier(bat: Battery, con: Console) -> None:
    """Console-flavored radio tier (plan §6.1, w1-w5). Runs after the
    existing console tier, before con.close(); radio is LAST so RF/BLE
    activity never disturbs the timing-critical DIO/I2C/1-Wire tiers.
    Markers are literals on purpose: this tier independently re-verifies
    the firmware strings the driver's marker constants depend on."""
    T = "radio"

    # ---- w1-wifi-mode: mode wifi -> status block -> mode hiz ----
    ok_m, txt_m = con.cmd("mode wifi", "Mode changed to WIFI", 6)
    ok_st = False
    st_txt = ""
    if ok_m:
        ok_s, st_txt = con.cmd("status", "=== Wi-Fi Status ===", 6)
        st_txt += con.drain(1.0)      # block tail lands after the begin marker
        ok_st = ok_s and "====================" in st_txt
    ok_hiz, hiz_txt = con.cmd("mode hiz", "Mode changed to HIZ", 6)
    w1_ok = ok_m and ok_st and ok_hiz
    bat.record("w1-wifi-mode", T, w1_ok,
               "WIFI mode + status begin/end + HIZ exit" if w1_ok
               else f"wifi={ok_m} status={ok_st} hiz={ok_hiz}",
               _redact(txt_m + st_txt + hiz_txt, TEE_SECRETS))

    # ---- w2-wifi-scan: passive scan, >=1 row (known if RF is quiet) ----
    ok_m, txt_m = con.cmd("mode wifi", "Mode changed to WIFI", 6)
    scan_started = False
    txt_s = ""
    rows = []
    if ok_m:
        ok_s, txt_s = con.cmd("scan", "WiFi: Scanning for networks...", 25)
        scan_started = ok_s
        txt_s += con.drain(6.0)       # rows print AFTER the blocking scan
        rows = _parse_scan(txt_s)
    hiz_txt = con.cmd("mode hiz", "Mode changed to HIZ", 6)[1]
    raw = _redact(txt_m + txt_s + hiz_txt, TEE_SECRETS)
    if rows:
        bat.record("w2-wifi-scan", T, True, f"{len(rows)} network(s) parsed", raw)
    elif scan_started:
        bat.record("w2-wifi-scan", T, False, "no APs visible (known limitation)",
                   raw, known=True)
    else:
        bat.record("w2-wifi-scan", T, False, "scan never started", raw)

    # ---- w3-ap-cycle: ap start/stop + reset (throwaway password) ----
    ap_pw = secrets.token_urlsafe(12)
    TEE_SECRETS.append(ap_pw)
    ok_m, txt_m = con.cmd("mode wifi", "Mode changed to WIFI", 6)
    ap_ip = ""
    ok_st = ok_rs = False
    txt_x = ""
    if ok_m:
        # Defensive (§12.6.18): NVS creds from a prior run may have
        # auto-associated; the disconnect marker is unconditional.
        con.cmd("disconnect", "WiFi: Disconnected.", 5)
        ok_s, txt_x = con.cmd(f"ap RIGTEST {ap_pw}",
                              "Access Point is started", 15)
        if not ok_s and "Enable internet access forwarding" in txt_x:
            con.send("n")             # unstick the wedge; NEVER 'y' (repeater)
            ok_s, more = con.wait("Access Point is started", 15)
            txt_x += more
        m = re.search(r"Access point IP\s*:\s*(\d+\.\d+\.\d+\.\d+)", txt_x)
        ap_ip = m.group(1) if m else ""
        ok_st, st_txt = con.cmd("ap stop", "Access Point stopped.", 5)
        ok_rs, rs_txt = con.cmd("reset", "Interface reset. Disconnected.", 5)
        txt_x += st_txt + rs_txt
    ok_hiz, hiz_txt = con.cmd("mode hiz", "Mode changed to HIZ", 6)
    w3_ok = ok_m and bool(ap_ip) and ok_st and ok_rs and ok_hiz
    bat.record("w3-ap-cycle", T, w3_ok,
               f"AP started ip={ap_ip}; stopped + reset ok" if w3_ok
               else f"ap={ok_m} ip={ap_ip!r} stop={ok_st} reset={ok_rs} "
                    f"hiz={ok_hiz}",
               _redact(txt_m + txt_x + hiz_txt, TEE_SECRETS))

    # ---- w4-bt-mode: mode bluetooth -> status -> reset -> hiz ----
    ok_m, txt_m = con.cmd("mode bluetooth", "Mode changed to BLUETOOTH", 10)
    ok_st = False
    st_txt = ""
    if ok_m:
        ok_s, st_txt = con.cmd("status", "Bluetooth Status:", 5)
        ok_st = ok_s
    ok_rs, rs_txt = con.cmd("reset", "Bluetooth: Reset complete.", 6)
    ok_hiz, hiz_txt = con.cmd("mode hiz", "Mode changed to HIZ", 6)
    w4_ok = ok_m and ok_st and ok_rs and ok_hiz
    bat.record("w4-bt-mode", T, w4_ok,
               "BLUETOOTH mode + status + reset + HIZ" if w4_ok
               else f"mode={ok_m} status={ok_st} reset={ok_rs} hiz={ok_hiz}",
               _redact(txt_m + st_txt + rs_txt + hiz_txt, TEE_SECRETS))

    # ---- w5-ping-guard: negative canary -- ping while disconnected ----
    ok_m, txt_m = con.cmd("mode wifi", "Mode changed to WIFI", 6)
    ok = ok_m
    if ok_m:
        con.cmd("disconnect", "WiFi: Disconnected.", 5)   # defensive (§12.6.18)
        ok, txt_m = con.cmd("ping 192.168.4.1 -c 1",
                            "You must be connected to Wi-Fi or Ethernet", 8)
    ok_hiz, hiz_txt = con.cmd("mode hiz", "Mode changed to HIZ", 6)
    bat.record("w5-ping-guard", T, ok,
               "ping guard fired while disconnected (negative canary)" if ok
               else "guard marker absent -- ping plumbing or guard changed",
               _redact(txt_m + hiz_txt, TEE_SECRETS))


async def run_mcp_tier(bat: Battery, blog: BLog) -> None:
    T = "mcp"

    d = await mcp_call("list_devices", {})
    devs = d.get("devices", [])
    bat.record("m1-list-devices", T, len(devs) >= 2,
               f"{len(devs)} console ports found", json.dumps(d)[:300])

    d = await mcp_call("verify_connection", {"tx_pin": 9, "rx_pin": 8,
                                             "sample_duration_ms": 2000})
    bat.record("m2-verify-connection", T, "activity_detected" in d,
               f"activity={d.get('activity_detected')} transitions={d.get('transitions')}",
               json.dumps(d)[:300])

    # Re-arm B's GPIO mirror via its console (it was released after the
    # dio tier): m3 observes the reset-pin pulse on the mirror.
    blog.write("GPIO")
    fresh = blog.wait_new("MODE=GPIO", 6.0)
    armed = "MODE=GPIO" in fresh
    bat.record("m3a-arm-mirror", T, armed,
               "B mirror armed (in=10 -> out=15)" if armed
               else "no MODE=GPIO log: " + fresh[-120:], fresh[-300:])

    d = await mcp_call("enter_download_mode", {"boot_pin": 2, "reset_pin": 4})
    seq_ok = (d.get("status") == "download_mode_entered")
    # The MCP tool releases pin 4 at the end of the sequence, so the drive
    # cannot be observed after the call. Verify the reset-pin DIO drive
    # directly via A's OWN readback (deterministic, no B involvement): drive
    # LOW (must overcome B v1.15's pull-up on the shared wire) and HIGH, then
    # release. This is the exact pin-level capability enter_download_mode
    # relies on. B's mirror is a secondary observer only: in the full-battery
    # context its static `last` state + B log timing make it flaky (fails
    # runs 7-11, passes every standalone repro), so it is recorded but not
    # gating the step.
    low_read = high_read = -1
    drive_err = ""
    try:
        hw = server._hardware
        hw.set_pin_output(4, False)
        low_read = hw.read_pin(4)
        hw.set_pin_output(4, True)
        high_read = hw.read_pin(4)
        hw.release_pin(4)
    except Exception as exc:
        drive_err = f"{type(exc).__name__}: {exc}"
    drive_ok = (low_read == 0) and (high_read == 1) and not drive_err
    bwin = blog.snapshot()[-300:]
    bat.record("m3-enter-download-mode", T, seq_ok and drive_ok,
               f"seq={seq_ok}; A readback pin4 L={low_read} H={high_read}"
               + (f" ({drive_err[:60]})" if drive_err else ""),
               json.dumps(d)[:200] + " | B-tail: " + bwin)

    # Release B's GPIO mirror NOW (m3 was its last consumer): mirror mode
    # holds pin 15 — wired to A's UART RX (GPIO 44) — LOW, so A's UART1
    # RX reads a continuous 0x00 stream and B cannot echo (u1 ended).
    # The remaining MCP tier (i2c / 1wire / uart) needs B's UART1 TX
    # restored. Without this, u9/u10 read NULs and 1-Wire times out.
    pre = blog.snapshot()
    blog.write("UART")
    fresh = blog.wait_new("MODE=UART (pin15 restored", 5.0)
    released = "MODE=UART (pin15 restored" in fresh
    bat.record("m3b-release-mirror", T, released,
               "B pin 15 back to UART1 TX (mirror released)"
               if released else "no MODE=UART log: " + fresh[-120:], fresh[-300:])

    d = await mcp_call("set_voltage", {"voltage_v": 3.3, "current_limit_ma": 100})
    bat.record("m4-psu-safety-gate", T, d.get("confirmation_required") is True,
               "APPROVAL_WRITE gate held without _confirmed", json.dumps(d)[:300])

    d = await mcp_call("set_voltage", {"voltage_v": 3.3, "current_limit_ma": 100,
                                       "_confirmed": True})
    bat.record("m5-psu-voltage-absent", T, "error" in d,
               d.get("error", "no error")[:120], json.dumps(d)[:300])

    d = await mcp_call("set_power", {"enable": True, "_confirmed": True})
    bat.record("m6-psu-power-absent", T, "error" in d,
               d.get("error", "no error")[:120], json.dumps(d)[:300])

    # --- Phase 3 (implemented 2026-11-17): real I2C + 1-Wire MCP sessions.
    # Console-backed driver: one bracket-instruction round-trip per transfer.
    # B's slave answers one byte per I2C request (onI2cRequest), so the
    # dump exercises the pipeline with size=1.
    d = await mcp_call("open_i2c", {"speed": 100000,
                                    "engagement_name": "battery-i2c"})
    i2c_sid = d.get("session_id")
    bat.record("m7-open-i2c", T, bool(i2c_sid),
               f"session {i2c_sid} (100 kHz)" if i2c_sid
               else "no session_id: " + str(d.get("error", ""))[:120],
               json.dumps(d)[:300])

    d = await mcp_call("i2c_scan", {"session_id": i2c_sid or "stub"})
    devs = [x.get("address") for x in d.get("devices", [])]
    bat.record("m8-i2c-scan", T, "0x50" in devs,
               f"devices={devs}" if devs else "no devices found",
               json.dumps(d)[:300])

    d = await mcp_call("i2c_write", {"session_id": i2c_sid or "stub",
                                     "device_addr": "0x50", "register_addr": 3,
                                     "data_hex": "A5", "_confirmed": True})
    bat.record("m9-i2c-write-03-a5", T,
               d.get("written") is True and d.get("bytes_written") == 1,
               f"write reg=0x03 A5 ({d.get('bytes_written')}B)"
               if d.get("written") else d.get("error", "no written flag"),
               json.dumps(d)[:300])

    d = await mcp_call("i2c_read", {"session_id": i2c_sid or "stub",
                                    "device_addr": "0x50", "register_addr": 3})
    bat.record("m10-i2c-read-03-a5", T, d.get("data_hex") == "a5",
               f"read reg=0x03 -> {d.get('data_hex')}", json.dumps(d)[:300])

    # Dump of size 1. Expected value is 0xA5, not 0x00: the B responder's
    # I2C slave only applies the pointer byte on WRITE (W+STOP) transfers;
    # on read (W+Sr+R) transfers the pointer byte is dropped and the stale
    # pointer is used (observed for both the console read-00-zero and this
    # dump). After m9 (write reg 3 <- A5) and m10 (read reg 3), the pointer
    # is 3, so the dump deterministically returns regs[3] = 0xA5. The step
    # still exercises the full MCP dump pipeline (transfer + artifact file).
    d = await mcp_call("i2c_dump", {"session_id": i2c_sid or "stub",
                                    "device_addr": "0x50", "size": 1})
    dump_file = d.get("file_path", "")
    dump_ok = (d.get("bytes_read") == 1 and bool(dump_file)
               and Path(dump_file).exists()
               and Path(dump_file).read_bytes() == b"\xa5")
    bat.record("m11-i2c-dump-01", T, dump_ok,
               f"dump 1B -> preview={d.get('hex_preview', '?')} "
               f"(stale-pointer read of reg 3 written by m9) "
               f"file={Path(dump_file).name if dump_file else 'missing'}",
               json.dumps(d)[:300])

    d = await mcp_call("close_i2c", {"session_id": i2c_sid or "stub"})
    bat.record("m12-close-i2c", T, d.get("closed") is True,
               "i2c session closed", json.dumps(d)[:300])

    d = await mcp_call("open_1wire", {"engagement_name": "battery-1wire"})
    ow_sid = d.get("session_id")
    bat.record("m13-open-1wire", T, bool(ow_sid),
               f"session {ow_sid}" if ow_sid
               else "no session_id: " + str(d.get("error", ""))[:120],
               json.dumps(d)[:300])

    d = await mcp_call("onewire_search", {"session_id": ow_sid or "stub"})
    bat.record("m14-1wire-search", T,
               d.get("present") is True and d.get("crc_valid") is True
               and d.get("rom_code") == "2811223344556656"
               and d.get("family_code") == "0x28",
               f"present={d.get('present')} rom={d.get('rom_code')} "
               f"crc={d.get('crc_valid')} fam={d.get('family_code')}",
               json.dumps(d)[:300])

    d = await mcp_call("onewire_read", {"session_id": ow_sid or "stub",
                                        "write_hex": "33", "read_bytes": 8})
    bat.record("m15-1wire-read-rom", T, d.get("rx") == "2811223344556656",
               f"ROM rx={d.get('rx')}", json.dumps(d)[:300])

    # scratchpad content: the console tier's write-sp step above stored
    # 11 22 33 44 55 66 77 52 verbatim (B keeps all 8 bytes; only the
    # 9th/0xBE byte is recomputed).
    d = await mcp_call("onewire_read", {"session_id": ow_sid or "stub",
                                        "write_hex": "AA", "read_bytes": 8})
    bat.record("m16-1wire-read-sp", T, d.get("rx") == "1122334455667752",
               f"SPAD rx={d.get('rx')} (post-write-sp)", json.dumps(d)[:300])

    d = await mcp_call("close_1wire", {"session_id": ow_sid or "stub"})
    bat.record("m17-close-1wire", T, d.get("closed") is True,
               "1-wire session closed", json.dumps(d)[:300])

    # --- Phase 4 (implemented 2026-11-18): real UART MCP sessions.
    # Console-backed driver: `uread` (bounded non-flushing read) +
    # `write hex{...}`. B is an echo-only responder: PING -> PONG x10
    # (50 ms apart), any other line -> ECHO:<line> x3.
    d = await mcp_call("open_uart", {"baud": 115200,
                                     "pins": {"rx": "44", "tx": "43"},
                                     "engagement_name": "battery-uart"})
    uart_sid = d.get("session_id")
    bat.record("u7-open-uart", T, bool(uart_sid),
               f"session {uart_sid} (115200 8N1)" if uart_sid
               else "no session_id: " + str(d.get("error", ""))[:120],
               json.dumps(d)[:300])

    # B is idle (echo-only): every rate scores ~0; the step exercises the
    # full scan pipeline (8 reconfigures + reads) and the baud restore.
    d = await mcp_call("scan_baud", {})
    n_cand = len(d.get("candidates", []))
    bat.record("u8-scan-baud", T, n_cand == 8,
               f"{n_cand} rates scored "
               f"(recommended={d.get('recommended')}, idle B target)",
               json.dumps(d)[:300])

    d = await mcp_call("send_command", {"session_id": uart_sid or "stub",
                                        "command": "PING"})
    n_pong = str(d.get("response", "")).count("PONG")
    bat.record("u9-send-ping", T, "PONG" in str(d.get("response", "")),
               f"PONG x{n_pong} ({d.get('bytes_received')}B)",
               json.dumps(d)[:300])

    d = await mcp_call("send_command", {"session_id": uart_sid or "stub",
                                        "command": "HELLO"})
    n_echo = str(d.get("response", "")).count("ECHO:HELLO")
    bat.record("u10-send-hello", T, "HELLO" in str(d.get("response", "")),
               f"ECHO:HELLO x{n_echo} ({d.get('bytes_received')}B)",
               json.dumps(d)[:300])

    d = await mcp_call("read_output", {"session_id": uart_sid or "stub",
                                       "timeout_ms": 800})
    bat.record("u11-read-idle", T,
               isinstance(d.get("bytes_received"), int),
               f"idle read: {d.get('bytes_received')} bytes (idle B)",
               json.dumps(d)[:300])

    d = await mcp_call("close_uart", {"session_id": uart_sid or "stub"})
    bat.record("u12-close-uart", T, d.get("closed") is True,
               "uart session closed", json.dumps(d)[:300])

    # --- Phase 5 (scope/measure): PinAnalyzer, I2C SCL freq, logic capture.
    # B's 1 kHz square (pin 15 -> A44) is the known signal source. SQUARE/STOP
    # go via B's OWN console (pin 15 is owned by u1 until u1.end(), so B cannot
    # GPIO-drive it while UART1 is up).
    blog.write("SQUARE")
    sq_arm = blog.wait_for("SQUARE 1kHz", 5.0)
    bat.record("p1-square-arm", T, sq_arm,
               "B 1 kHz square armed on pin 15 (-> A44)", "")

    d = await mcp_call("measure_pin", {"pin": 44, "duration_ms": 2000})
    kind = d.get("top1_kind")
    hz = d.get("approx_hz", 0)
    duty = d.get("duty_pct")
    analyze_ok = (sq_arm and kind in ("Clock", "PWM")
                  and 700 <= hz <= 1300 and 40 <= (duty or 0) <= 60)
    bat.record("p2-analyze-square", T, analyze_ok,
               f"top={kind}({d.get('top1_confidence_pct')}%) hz={hz} "
               f"duty={duty}% edges/s={d.get('edges_per_sec')}"
               if sq_arm else "B square not armed", json.dumps(d)[:300])

    d = await mcp_call("capture", {"pin": 44, "samples": 256, "delay_us": 100})
    levels = d.get("levels", [])
    highs = sum(levels)
    cap_ok = (sq_arm and len(levels) == 256 and 96 <= highs <= 160)
    bat.record("p3-capture-square", T, cap_ok,
               f"{highs}/256 HIGH (~{100 * highs // max(len(levels), 1)}% duty) "
               f"hex={d.get('hex', '')[:16]}..." if sq_arm
               else "B square not armed", json.dumps(d)[:300])

    blog.write("STOP")
    sq_stop = blog.wait_for("STOP (out=15 low", 5.0)
    bat.record("p4-square-stop", T, sq_stop,
               "B square stopped, u1 restored", "")

    # measure_frequency: point A's I2C SCL at the square pin (44). Re-arm the
    # square; the driver reconfigures I2C SCL->44, runs the bounded freqms, and
    # restores SCL; then stop the square (releases pin 44).
    blog.write("SQUARE")
    sq_arm2 = blog.wait_for("SQUARE 1kHz", 5.0)
    d = await mcp_call("measure_frequency", {"duration_ms": 2000, "scl_pin": 44})
    f_hz = d.get("frequency_hz", 0)
    freq_ok = (sq_arm2 and d.get("reliable") is True and 700 <= f_hz <= 1300)
    bat.record("p5-i2c-frequency", T, freq_ok,
               f"SCL(44) freq={f_hz} Hz period={d.get('period_us')}us "
               f"cycles={d.get('accepted_cycles')}/{d.get('captured_cycles')}"
               if sq_arm2 else "B square not armed", json.dumps(d)[:300])

    blog.write("STOP")
    sq_stop2 = blog.wait_for("STOP (out=15 low", 5.0)
    bat.record("p5b-square-stop", T, sq_stop2,
               "B square stopped, SCL pin 44 released", "")

    # --- Tier 3 (DIO digital + PWM).
    # DIO set/read use A4 (-> B10): A's driver dominates B10's pull-up (m3 pattern).
    # pull_up/pull_down use free internal GPIO1 (not wired to B -> clean).
    # PWM: A drives pin 4 (-> B10); B's new v1.16 `MEASURE 10 <ms>` counts the edges.
    hw = server._hardware

    d = await mcp_call("set_pin", {"pin": 4, "level": True})
    d2 = await mcp_call("read_pin", {"pin": 4})
    d1_ok = (d2.get("level") == 1)
    bat.record("d1-set-read-high", T, d1_ok,
               f"set HIGH -> read {d2.get('level')} (expect 1)", json.dumps(d2)[:200])

    d = await mcp_call("set_pin", {"pin": 4, "level": False})
    d2 = await mcp_call("read_pin", {"pin": 4})
    d2_ok = (d2.get("level") == 0)
    bat.record("d2-set-read-low", T, d2_ok,
               f"set LOW -> read {d2.get('level')} (expect 0)", json.dumps(d2)[:200])

    hw.configure_pin_input(1)
    d = await mcp_call("pull_up", {"pin": 1})
    d2 = await mcp_call("read_pin", {"pin": 1})
    d3_ok = (d2.get("level") == 1)
    bat.record("d3-pull-up", T, d3_ok,
               f"pull_up(1) -> read {d2.get('level')} (expect 1)", json.dumps(d2)[:200])

    hw.configure_pin_input(1)
    d = await mcp_call("pull_down", {"pin": 1})
    d2 = await mcp_call("read_pin", {"pin": 1})
    d4_ok = (d2.get("level") == 0)
    bat.record("d4-pull-down", T, d4_ok,
               f"pull_down(1) -> read {d2.get('level')} (expect 0)", json.dumps(d2)[:200])

    await mcp_call("set_pin", {"pin": 4, "level": False})
    d = await mcp_call("pulse", {"pin": 4, "duration_us": 500})
    d2 = await mcp_call("read_pin", {"pin": 4})
    d5_ok = ("error" not in d and d2.get("level") == 0)
    bat.record("d5-pulse", T, d5_ok,
               f"pulse(4,500us) -> read {d2.get('level')} (expect 0 = restored)",
               json.dumps(d)[:200])
    hw.release_pin(4)

    d = await mcp_call("pwm_set", {"pin": 4, "freq_hz": 1000, "duty_pct": 50})
    p6_ok = (d.get("freq_hz") == 1000 and d.get("duty_pct") == 50)
    bat.record("p6-pwm-arm", T, p6_ok,
               f"A PWM on 4 -> B10: {d.get('freq_hz')}Hz {d.get('duty_pct')}% duty",
               json.dumps(d)[:200])

    blog.write("MEASURE 10 2000")
    fresh = blog.wait_new("MEASURE pin=", 6.0)
    mp = re.search(
        r"MEASURE pin=(\d+) rising=(\d+) falling=(\d+) freq=(\d+)Hz duty=([\d.]+)%",
        fresh)
    bfreq = int(mp.group(4)) if mp else 0
    bduty = float(mp.group(5)) if mp else -1.0
    p7_ok = (900 <= bfreq <= 1100 and 40 <= bduty <= 60)
    bat.record("p7-pwm-measure", T, p7_ok,
               f"B MEASURE: {fresh.strip()[-90:]}" if fresh.strip()
               else "B MEASURE: (no output)", fresh.strip()[-200:])

    d = await mcp_call("pwm_stop", {"pin": 4})
    p8_ok = (d.get("pin") == 4)
    bat.record("p8-pwm-stop", T, p8_ok,
               f"A PWM stopped: pin {d.get('pin')} reset to INPUT", json.dumps(d)[:200])
    hw.release_pin(4)

    # --- Tier 6 (hiz pin release, firmware PR #204): B's GPIO mirror on
    # B10 (A4 wire, INPUT_PULLUP in mirror mode) witnesses A4's drive and
    # its release. Before the fix, 'mode' switches left A4 driving (DIO
    # release was a no-op), so r3's new in=1 never appeared.
    # Count-based waits: B can log the transition before the wait starts
    # (B's pollMirror runs concurrently with A's console round-trips), so
    # we compare regex-match counts before/after each action.
    async def blog_count_up(rx: str, before: int, timeout: float = 8.0) -> bool:
        pat = re.compile(rx)
        end = time.time() + timeout
        while time.time() < end:
            if len(pat.findall(blog.snapshot())) > before:
                return True
            await asyncio.sleep(0.1)
        return False

    n_g = len(re.findall(r"MODE=GPIO", blog.snapshot()))
    blog.write("GPIO")
    r1_ok = await blog_count_up(r"MODE=GPIO", n_g, 10.0)
    snap = blog.snapshot()
    bat.record("r1-mirror-arm", T, r1_ok,
               "B mirror armed (in=10 -> out=15); first poll logs in=1 "
               "(A4 INPUT after p8, B10 pull-up)" if r1_ok
               else "no MODE=GPIO log: " + snap[-120:], snap[-300:])
    await asyncio.sleep(0.5)  # let the arm-time in=1 poll settle

    n0 = len(re.findall(r"MIRROR in=\s*0", blog.snapshot()))
    d = await mcp_call("set_pin", {"pin": 4, "level": False})
    r2_ok = ("error" not in d
             and await blog_count_up(r"MIRROR in=\s*0", n0, 8.0))
    snap = blog.snapshot()
    bat.record("r2-drive-low", T, r2_ok,
               "A4 drives LOW -> B10 mirror sees in=0" if r2_ok
               else f"set={json.dumps(d)[:80]}", snap[-300:])

    n1 = len(re.findall(r"MIRROR in=\s*1", blog.snapshot()))
    d = await mcp_call("open_1wire", {"engagement_name": "battery-release-witness"})
    r3_sid = d.get("session_id")
    r3_ok = bool(r3_sid) and await blog_count_up(r"MIRROR in=\s*1", n1, 8.0)
    snap = blog.snapshot()
    bat.record("r3-mode-switch-releases-a4", T, r3_ok,
               "DIO->1wire switch released A4 -> B10 pull-up wins (in=1); "
               "old firmware: A4 kept driving LOW, no in=1" if r3_ok
               else f"sid={r3_sid}", snap[-300:])

    d = await mcp_call("close_1wire", {"session_id": r3_sid or "stub"})
    r4_ok = d.get("closed") is True
    bat.record("r4-close-witness-session", T, r4_ok,
               "witness 1-wire session closed (mode hiz also releases DQ)",
               json.dumps(d)[:200])

    n_u = len(re.findall(r"MODE=UART \(pin15 restored", blog.snapshot()))
    blog.write("UART")
    r5_ok = await blog_count_up(r"MODE=UART \(pin15 restored", n_u, 6.0)
    hw.release_pin(4)
    snap = blog.snapshot()
    bat.record("r5-mirror-release", T, r5_ok,
               "B mirror released, u1 restored; A4 back to INPUT" if r5_ok
               else "no MODE=UART log: " + snap[-120:], snap[-300:])

    # --- Tier 4 (I2C bidirectional + ping + servo).
    # A<->B I2C wires: A SDA=5->B8, SCL=6->B9. B's v1.17 IWRITE/IREAD make B
    # the master (temporarily re-ending its 0x50 slave); A-as-slave is driven
    # and logs the traffic. Servo uses A4->B10 (B MEASURE counts the 50 Hz).
    d = await mcp_call("i2c_ping", {"addr": 0x50})
    s1_ok = (d.get("ack") is True)
    bat.record("s1-i2c-ping-b", T, s1_ok,
               f"A ping 0x50 (B slave) -> ack={d.get('ack')} (expect True)", json.dumps(d)[:200])

    d = await mcp_call("i2c_ping", {"addr": 0x21})
    s2_ok = (d.get("ack") is False)
    bat.record("s2-i2c-ping-empty", T, s2_ok,
               f"A ping 0x21 (empty) -> ack={d.get('ack')} (expect False)", json.dumps(d)[:200])

    d = await mcp_call("open_i2c_slave", {"addr": 0x60})
    s3_ok = (d.get("addr") == 0x60)
    bat.record("s3-open-i2c-slave", T, s3_ok,
               f"A I2C slave armed at 0x60 (A blocks until close)", json.dumps(d)[:200])

    blog.write("IWRITE 0x60 0x01 0xA5 0xB6")
    iw = blog.wait_new("IWRITE 0x60:", 6.0)
    s4_ok = ("IWRITE 0x60: 3 bytes ACK" in iw)
    bat.record("s4-b-i2c-write-a", T, s4_ok,
               f"B IWRITE 0x60 <- 01 A5 B6 -> {iw.strip()[-40:]}", iw.strip()[-200:])

    blog.write("IREAD 0x60 4")
    ir = blog.wait_new("IREAD 0x60:", 6.0)
    s5_ok = ("IREAD 0x60:" in ir)
    bat.record("s5-b-i2c-read-a", T, s5_ok,
               f"B IREAD 0x60 (4) -> {ir.strip()[-40:]} (A slave saw the read request; "
               f"ESP32 slave sends residual bytes on empty request)", ir.strip()[-200:])

    d = await mcp_call("i2c_slave_log", {})
    entries = d.get("entries", [])
    s6_ok = any("Master wrote: 0x 01 A5 B6" in e for e in entries) and \
            any("Master requested read" in e for e in entries)
    bat.record("s6-a-slave-log", T, s6_ok,
               f"A slave log (mid-session): {entries}", json.dumps(entries)[:300])

    d = await mcp_call("close_i2c_slave", {})
    # s6 already consumed the buffered log lines (streaming console); the close
    # must exit the firmware slave loop cleanly (no exception) and return addr.
    s7_ok = (isinstance(d, dict) and d.get("addr") == 0x60 and "error" not in d)
    bat.record("s7-close-i2c-slave", T, s7_ok,
               f"A slave stopped cleanly; close returned {d.get('addr')}", json.dumps(d)[:300])

    d = await mcp_call("servo_set", {"pin": 4, "angle": 90})
    s8_ok = (d.get("pin") == 4 and d.get("angle") == 90)
    bat.record("s8-servo-arm", T, s8_ok,
               f"A servo on 4 -> B10: 50 Hz, angle {d.get('angle')} (1.5 ms pulse)", json.dumps(d)[:200])

    blog.write("MEASURE 10 2000")
    fresh = blog.wait_new("MEASURE pin=", 6.0)
    mp = re.search(
        r"MEASURE pin=(\d+) rising=(\d+) falling=(\d+) freq=(\d+)Hz duty=([\d.]+)%",
        fresh)
    bfreq = int(mp.group(4)) if mp else 0
    brise = int(mp.group(2)) if mp else 0
    bduty = float(mp.group(5)) if mp else -1.0
    s9_ok = (40 <= bfreq <= 60 and brise >= 80 and 4 <= bduty <= 11)
    bat.record("s9-servo-measure", T, s9_ok,
               f"B MEASURE: {fresh.strip()[-90:]}" if fresh.strip()
               else "B MEASURE: (no output)", fresh.strip()[-200:])

    d = await mcp_call("pwm_stop", {"pin": 4})
    s10_ok = (d.get("pin") == 4)
    bat.record("s10-servo-stop", T, s10_ok,
               f"A servo stopped: pin {d.get('pin')} reset to INPUT", json.dumps(d)[:200])
    hw.release_pin(4)

    # --- Tier 5 (1-Wire DS18B20 lifecycle): ping -> spad write -> readback
    # -> temp -> ping. B's scratchpad currently holds 11 22 33 44 55 66 77 52
    # (console-tier write-sp); t3 overwrites it with raw temp bytes 0x0190
    # (25.00 deg C) + config 0x0F + self-CRC-valid count bytes 02 02, so t5
    # is deterministic AND A's write-sp CRC self-check passes.
    d = await mcp_call("open_1wire", {"engagement_name": "battery-ow-lifecycle"})
    t1_sid = d.get("session_id")
    bat.record("t1-open-ow-lifecycle", T, bool(t1_sid),
               f"session {t1_sid}" if t1_sid
               else "no session_id: " + str(d.get("error", ""))[:120],
               json.dumps(d)[:300])

    d = await mcp_call("onewire_ping", {"session_id": t1_sid or "stub"})
    t2_ok = d.get("present") is True
    bat.record("t2-ow-ping", T, t2_ok,
               f"presence={d.get('present')}" if t2_ok
               else str(d.get("error", ""))[:120], json.dumps(d)[:300])

    d = await mcp_call("onewire_write_spad",
                       {"session_id": t1_sid or "stub",
                        "spad_hex": "90010FFFFFFF0202"})
    t3_ok = d.get("written") is True
    bat.record("t3-ow-write-sp-25c", T, t3_ok,
               f"spad <- 90 01 0F FF FF FF 02 02 (raw 25.00 C; self-CRC "
               f"byte 0x02 satisfies A's write-sp CRC check)" if t3_ok
               else str(d.get("error", ""))[:160], json.dumps(d)[:300])

    d = await mcp_call("onewire_read",
                       {"session_id": t1_sid or "stub",
                        "write_hex": "AA", "read_bytes": 8})
    t4_ok = d.get("rx") == "90010FFFFFFF0202"
    bat.record("t4-ow-spad-readback", T, t4_ok,
               f"0xAA readback rx={d.get('rx')}", json.dumps(d)[:300])

    d = await mcp_call("onewire_temp", {"session_id": t1_sid or "stub"})
    t5_ok = (abs(d.get("temp_c", -999.0) - 25.0) < 0.05
             and d.get("rom") == "2811223344556656")
    if not t5_ok:
        # 1-Wire 0xF5 ROM search is timing-sensitive in the full-battery
        # context (same flake class as console 1wire-scan): retry once.
        await asyncio.sleep(0.5)
        d = await mcp_call("onewire_temp", {"session_id": t1_sid or "stub"})
        t5_ok = (abs(d.get("temp_c", -999.0) - 25.0) < 0.05
                 and d.get("rom") == "2811223344556656")
    bat.record("t5-ow-temp-25c", T, t5_ok,
               f"temp={d.get('temp_c')} C rom={d.get('rom')} "
               "(0x44 convert + 0xBE 9B scratchpad, CRC checked by A)"
               if t5_ok else str(d.get("error", ""))[:160], json.dumps(d)[:300])

    d = await mcp_call("onewire_ping", {"session_id": t1_sid or "stub"})
    t6_ok = d.get("present") is True
    bat.record("t6-ow-ping-after", T, t6_ok,
               "bus healthy after convert cycle" if t6_ok
               else str(d.get("error", ""))[:120], json.dumps(d)[:300])

    d = await mcp_call("close_1wire", {"session_id": t1_sid or "stub"})
    t7_ok = d.get("closed") is True
    bat.record("t7-close-ow-lifecycle", T, t7_ok,
               "1-wire lifecycle session closed", json.dumps(d)[:300])


async def run_radio_mcp_tier(bat: Battery, blog: BLog) -> None:
    """MCP-flavored radio tier (plan §6.2, r1-r7) through the real
    dispatcher (server.call_tool). Board B participates solely for the
    r4/r5 uplink fixture (RIGAP softAP, §13.3); all other steps are A-only.
    Runs LAST so RF/BLE activity never disturbs the timing-critical tiers
    before it."""
    T = "radio"

    # ---- r1: open_wifi + wifi_status ----
    d = await mcp_call("open_wifi", {})
    s = await mcp_call("wifi_status", {})
    st = s.get("status") or {}
    r1_ok = d.get("ok") is True and s.get("ok") is True and "wl_mode" in st
    bat.record("r1-open-wifi-status", T, r1_ok,
               f"wl_mode={st.get('wl_mode')!r} status={st.get('status')!r}"
               if r1_ok else
               f"open={d.get('ok')} status={s.get('ok')} "
               f"err={str(d.get('error') or s.get('error') or '')[:100]}",
               _redact(json.dumps(s)[:300], TEE_SECRETS))

    # ---- r2: wifi_scan (>=1 network; known=True when RF is quiet) ----
    d = await mcp_call("wifi_scan", {})
    nets = d.get("networks")
    if "error" in d:
        bat.record("r2-wifi-scan", T, False, str(d["error"])[:120],
                   _redact(json.dumps(d)[:300], TEE_SECRETS))
    elif nets:
        bat.record("r2-wifi-scan", T, True, f"{len(nets)} network(s) parsed",
                   _redact(json.dumps(d)[:300], TEE_SECRETS))
    else:
        bat.record("r2-wifi-scan", T, False, "no APs visible (known limitation)",
                   _redact(json.dumps(d)[:300], TEE_SECRETS), known=True)

    # ---- r3: AP loopback -- throwaway password, never a user credential ----
    await mcp_call("wifi_disconnect", {})    # defensive (§12.6.18)
    ap_pw = secrets.token_urlsafe(12)
    TEE_SECRETS.append(ap_pw)
    d = await mcp_call("wifi_ap_start",
                       {"ssid": "BITPIRATE-RIG", "password": ap_pw})
    started = d.get("ok") is True and bool(d.get("ap_ip"))
    s = await mcp_call("wifi_status", {})
    wl = (s.get("status") or {}).get("wl_mode", "")
    mode_ok = wl in ("AP", "AP+STA")
    d2 = await mcp_call("wifi_ap_stop", {})
    stopped = d2.get("ok") is True
    r3_ok = started and mode_ok and stopped
    bat.record("r3-ap-loopback", T, r3_ok,
               f"ap_ip={d.get('ap_ip')} wl_mode={wl} stopped={stopped}"
               if r3_ok else
               f"started={started} ip={d.get('ap_ip')!r} wl={wl!r} "
               f"stop={stopped} err={str(d.get('error') or '')[:80]}",
               _redact(json.dumps(d)[:300], TEE_SECRETS))

    # ---- r4: STA connect -- B-AP fixture first, env fallback (§13.3).
    # Ladder: (1) B hosts a throwaway-password softAP via RIGAP
    # (rig-responder v1.23+; credential-free, deterministic, same-room);
    # (2) env RIG_WIFI_SSID/RIG_WIFI_PASS (phase-1 behavior; never guessed,
    # never logged); (3) known-skip when neither. Retries once on failure
    # -- probe-observed association flakiness 2/5 (§12.6.9; precedent: t5
    # retry-once above).
    rigap_pw = secrets.token_urlsafe(12)
    TEE_SECRETS.append(rigap_pw)
    blog.write(f"RIGAP on {RIGAP_SSID} {rigap_pw}")
    conf_rx = rf"RIGAP: on ssid={re.escape(RIGAP_SSID)} ip=(\d+\.\d+\.\d+\.\d+)"
    conf = blog.wait_new_re(conf_rx, timeout=10.0)
    cm = re.search(conf_rx, conf)
    rigap_ip = cm.group(1) if cm else ""
    rigap_started = bool(rigap_ip)  # D2: teardown keys off AP-started
    env_ssid = os.environ.get("RIG_WIFI_SSID", "")
    env_pass = os.environ.get("RIG_WIFI_PASS", "")
    via = ""
    ssid = env_ssid       # defaults = env values; B-AP branch overwrites
    uplink_pw = env_pass  # (skip path never reads them; keeps binding total)
    if rigap_ip:
        via = "B-AP"
        ssid = RIGAP_SSID
        uplink_pw = rigap_pw
    elif env_ssid and env_pass:
        via = "env"
    r4_ok = False
    gateway = ""
    if not via:
        bat.record("r4-sta-connect", T, False,
                   "skipped: no RIGAP confirm and RIG_WIFI_SSID/RIG_WIFI_PASS unset",
                   "", known=True)
    else:
        if via == "env":
            TEE_SECRETS.append(uplink_pw)
        # D4 (§13.8): full teardown before the join -- session hygiene.
        # The ghost root cause (A's ap cycle poisoning 192.168.4.0/24 when
        # B-AP shared that subnet) is fixed structurally by rig-responder
        # v1.24 (D5: B-AP on 192.168.5.0/24); close_wifi here is harmless
        # hygiene and supersedes the old defensive disconnect.
        await mcp_call("close_wifi", {})
        d = await mcp_call("wifi_connect",
                           {"ssid": ssid, "password": uplink_pw,
                            "_confirmed": True})
        if d.get("ok") is not True:
            await asyncio.sleep(0.5)
            d = await mcp_call("wifi_connect",
                               {"ssid": ssid, "password": uplink_pw,
                                "_confirmed": True})
        s = await mcp_call("wifi_status", {})
        st = s.get("status") or {}
        gateway = st.get("gateway", "")
        gw_ok = (gateway == rigap_ip) if via == "B-AP" else True  # D1
        r4_ok = (d.get("ok") is True and st.get("ssid", "") == ssid
                 and gw_ok)
        bat.record("r4-sta-connect", T, r4_ok,
                   f"via={via} ssid={ssid} gw={gateway}" if r4_ok else
                   f"via={via} connect={d.get('ok')} "
                   f"ssid_field={st.get('ssid')!r} gw={gateway!r} "
                   f"err={str(d.get('error') or '')[:80]}",
                   _redact(json.dumps(d)[:300], TEE_SECRETS))

    # ---- r5: ping the gateway r4 saw (requires r4) ----
    if not via:
        bat.record("r5-ping-gateway", T, False,
                   "skipped: r4 skipped (no uplink source)", "", known=True)
    elif not r4_ok or not gateway:
        bat.record("r5-ping-gateway", T, False,
                   "skipped: r4 did not yield a gateway", "", known=True)
    else:
        d = await mcp_call("wifi_ping", {"host": gateway, "count": 3})
        r5_ok = (d.get("ok") is True and d.get("tx") == 3
                 and (d.get("rx") or 0) >= 1
                 and d.get("loss_pct") is not None
                 and d.get("median_ms") is not None)
        bat.record("r5-ping-gateway", T, r5_ok,
                   f"tx={d.get('tx')} rx={d.get('rx')} "
                   f"loss={d.get('loss_pct')}% median={d.get('median_ms')}ms"
                   if r5_ok else
                   f"tx={d.get('tx')} rx={d.get('rx')} "
                   f"err={str(d.get('error') or '')[:100]}",
                   _redact(json.dumps(d)[:300], TEE_SECRETS))

    # ---- teardown: B's RIGAP softAP off (§13.3; not a battery step).
    # Best effort; a missed teardown self-heals via RIGAP on's idempotent
    # restart (§13.2). D2: keys off AP-started, not r4 success.
    if rigap_started:
        blog.write("RIGAP off")
        blog.wait_new_re(r"RIGAP: off", timeout=5.0)

    # ---- r6: BLE lifecycle -- advertise only, never pair or send HID ----
    d_open = await mcp_call("open_bt", {})
    s1 = await mcp_call("bt_status", {})
    mode1 = s1.get("mode", "")
    d_scan = await mcp_call("bt_scan", {})
    devs = d_scan.get("devices")
    d_srv = await mcp_call("bt_server_start", {"name": "RIG-BLE-TEST"})
    s2 = await mcp_call("bt_status", {})
    mode2 = s2.get("mode", "")
    d_rst = await mcp_call("bt_reset", {})
    d_close = await mcp_call("close_bt", {})
    scan_n = len(devs) if isinstance(devs, list) else "?"
    r6_ok = (d_open.get("ok") is True and mode1 == "Client"
             and isinstance(devs, list)
             and d_srv.get("ok") is True and mode2 == "Server"
             and d_rst.get("ok") is True and d_close.get("ok") is True)
    bat.record("r6-bt-lifecycle", T, r6_ok,
               (f"mode1={mode1} scan={scan_n} mode2={mode2} reset+close ok"
                + ("; scan empty (known note)"
                   if isinstance(devs, list) and not devs else ""))
               if r6_ok else
               f"open={d_open.get('ok')} mode1={mode1} scan={scan_n} "
               f"srv={d_srv.get('ok')} mode2={mode2} rst={d_rst.get('ok')} "
               f"close={d_close.get('ok')}",
               _redact(json.dumps({"open": d_open, "scan": d_scan,
                                   "srv": d_srv, "s2": s2})[:300],
                       TEE_SECRETS))

    # ---- r7: close_wifi -- A back at HIZ> (baseline for follow-on tiers) ----
    d = await mcp_call("close_wifi", {})
    bat.record("r7-close-wifi", T, d.get("ok") is True,
               "wifi torn down, A at HIZ" if d.get("ok") is True
               else str(d.get("error") or "")[:120],
               _redact(json.dumps(d)[:200], TEE_SECRETS))


async def run_spi_tier(bat: Battery, blog: BLog) -> None:
    """SPI slave tier (plan 2026-12-06_spi-tier-design §3, x1-x9) through the
    real dispatcher. Board B participates via its rig-responder v1.25
    console-activated SPI slave role ("SPI on"/"SPI off" BLog fixtures). Runs
    LAST: role activity never disturbs the timing-critical tiers before it
    (radio-last doctrine); A arrives at HIZ (r7) and leaves at HIZ (x9's
    close), B leaves with the role off + DW/mirror restored. x9's onewire
    presence is the DW-restore regression (the role window suspends B's
    1-Wire ISR + mirror-in). No credentials in this tier -> no TEE_SECRETS
    involvement (plan §3.2)."""
    T = "spi"
    SPI_PINS = {"mosi": 9, "miso": 8, "sclk": 7, "cs": 4}  # A-side GPIOs

    # ---- x1: activate B's SPI role (console fixture) ----
    blog.write("SPI on")
    conf = blog.wait_new_re(r"SPI: on cs=10 sck=12 miso=13 mosi=11", timeout=8.0)
    x1_ok = "SPI: on cs=10" in conf
    bat.record("x1-spi-on", T, x1_ok,
               "confirm seen (cs=10 sck=12 miso=13 mosi=11)" if x1_ok
               else f"no confirm within 8s; tail={conf[-80:]!r}",
               conf[-200:])
    if not x1_ok:
        # Cascade rule (§3.2): x2..x9 each record failed with the cascade
        # note; teardown is best effort and unrecorded.
        for step in ("x2-open-spi", "x3-spi-config", "x4-rdid-flow",
                     "x5-rdid-bidir", "x6-alt-flow", "x7-close-spi",
                     "x8-spi-off", "x9-dw-regression"):
            bat.record(step, T, False, "cascaded: x1 SPI-on confirm missing", "")
        blog.write("SPI off")
        blog.wait_new("SPI: off", timeout=3.0)
        return

    # ---- x2: open_spi (A master side) ----
    d = await mcp_call("open_spi", {"engagement_name": "battery-spi"})
    sid = d.get("session_id")
    x2_ok = sid is not None
    bat.record("x2-open-spi", T, x2_ok,
               f"session {sid}" if x2_ok else str(d.get("error", ""))[:120],
               json.dumps(d)[:300])

    # ---- x3: spi_config (A pin map + 2 MHz) ----
    d = await mcp_call("spi_config", {**SPI_PINS, "freq_mhz": 2})
    x3_ok = d.get("configured") is True
    bat.record("x3-spi-config", T, x3_ok,
               f"{SPI_PINS} @2MHz" if x3_ok else str(d.get("error", ""))[:120],
               json.dumps(d)[:300])

    # ---- x4: RDID flow. First transfer under the v1.25 role: the response
    # value is the preset seeded at role-arm time (RDID default) -- assert
    # 3 bytes flow; the deterministic value proof is x5. ----
    d = await mcp_call("spi_transfer", {"instruction": "[0x9F D:2 r:3]"})
    x4_ok = len(d.get("rx_hex", "")) == 6
    bat.record("x4-rdid-flow", T, x4_ok,
               f"rx_hex={d.get('rx_hex')!r} (3 bytes flow; value = inherited preset)"
               if x4_ok else str(d.get("error", ""))[:120],
               json.dumps(d)[:300])

    # ---- x5: THE deterministic bidirectional proof -- x4's 0x9F harvest set
    # the preset -> exact '123456' (1-round lag, gauntlet-verified). ----
    d = await mcp_call("spi_transfer", {"instruction": "[0x9F D:2 r:3]"})
    x5_ok = d.get("rx_hex") == "123456"
    bat.record("x5-rdid-bidir", T, x5_ok,
               f"rx_hex={d.get('rx_hex')!r} (expect '123456' - preset set by x4)"
               if x5_ok else str(d.get("error", ""))[:120],
               json.dumps(d)[:300])

    # ---- x6: alternate command flow (lag note: value = x5's preset) ----
    d = await mcp_call("spi_transfer", {"instruction": "[0xAB D:2 r:3]"})
    x6_ok = len(d.get("rx_hex", "")) == 6
    bat.record("x6-alt-flow", T, x6_ok,
               f"rx_hex={d.get('rx_hex')!r} (3 bytes flow; 1-round lag)"
               if x6_ok else str(d.get("error", ""))[:120],
               json.dumps(d)[:300])

    # ---- x7: close_spi ----
    d = await mcp_call("close_spi", {"session_id": sid} if sid else {})
    x7_ok = d.get("closed") is True
    bat.record("x7-close-spi", T, x7_ok,
               "closed" if x7_ok else str(d.get("error", ""))[:120],
               json.dumps(d)[:300])

    # ---- x8: deactivate B's SPI role (console fixture) ----
    blog.write("SPI off")
    conf = blog.wait_new_re(r"SPI: off", timeout=5.0)
    x8_ok = "SPI: off" in conf
    bat.record("x8-spi-off", T, x8_ok,
               "role teardown confirm seen" if x8_ok
               else f"no confirm within 5s; tail={conf[-80:]!r}",
               conf[-200:])

    # ---- x9: DW-restore regression -- presence after the role window proves
    # B's 1-Wire ISR came back (mirrors t1/t2's call shape; the combined raw
    # follows the r6 multi-call precedent). ----
    d_open = await mcp_call("open_1wire", {"engagement_name": "battery-spi-dw-check"})
    sid2 = d_open.get("session_id")
    d_ping = await mcp_call("onewire_ping", {"session_id": sid2 or "stub"})
    ping = d_ping.get("present") is True
    d_close = await mcp_call("close_1wire", {"session_id": sid2 or "stub"})
    closed = d_close.get("closed") is True
    x9_ok = bool(sid2) and ping and closed
    bat.record("x9-dw-regression", T, x9_ok,
               f"session {sid2} presence={ping} closed={closed}"
               if x9_ok else
               f"session={sid2!r} presence={ping} closed={closed} "
               f"err={str(d_close.get('error', ''))[:80]}",
               json.dumps({"open": d_open, "ping": d_ping,
                           "close": d_close})[:300])


# ---------------------------------------------------------------------------
# CARDPUTER tier -- M5Stack Cardputer-Adv + Cap LoRa-1262/GNSS bench board
# (plan 2026-12-07_cardputer-peripheral-tier-design.md §8, steps c1-c16).
# Self-contained: pins the Cardputer by its USB serial (D885ACA3D684), builds
# its own BitPirateHardware with cap pins, swaps server._hardware for the
# tier, restores afterwards. All steps go through the real MCP call_tool path
# (deviation: c15 i2s has no MCP tool -> raw-console step, documented in §12).
# ---------------------------------------------------------------------------
CARDPUTER_BY_ID_GLOB = "/dev/serial/by-id/*D885ACA3D684*"
CARDPUTER_I2C_EXPECTED = {0x18, 0x34, 0x43, 0x69}  # ES8311/TCA8418/PI4IOE/BMI270


def _find_cardputer_port() -> str | None:
    hits = sorted(glob.glob(CARDPUTER_BY_ID_GLOB))
    return os.path.realpath(hits[0]) if hits else None


async def run_cardputer_tier(bat: Battery) -> None:
    T = "cardputer"
    port = _find_cardputer_port()
    if port is None:
        bat.record("c0-cardputer-present", T, False,
                   "Cardputer-Adv (D885ACA3D684) not on USB -- tier skipped",
                   known=True)
        return

    saved_hw = server._hardware
    saved_port = getattr(server, "_hardware_port", None)
    hw = BitPirateHardware.connect(
        port, i2c_sda=8, i2c_scl=9, i2c_speed=100000,
        uart_rx=13, uart_tx=15, uart_baud=115200)
    server._hardware = hw
    server._hardware_port = port
    try:
        # c1 console wake -- generous: the connect() open can pulse the
        # board's reset lines; a post-pulse reboot needs ~4-5 s (boot +
        # selectTimed 3 s). A dead board ABORTS the tier here instead of
        # burning every later step's timeout (observed 2026-12-08: board
        # unresponsive from c2 on; record lines lost to stdout buffering).
        s = hw._require_serial()
        s.reset_input_buffer()
        txt = ""
        for _ in range(3):
            # normalize to HIZ first: a previous interrupted run may have
            # left the board in I2S/IR/LoRa mode (mode switching is global).
            hw._send_line("mode hiz")
            t = hw._read_until_prompt(6.0)
            txt = t.decode("utf-8", "replace")
            if t.strip() and ">" in txt[-40:]:
                break
            time.sleep(1.0)
        alive = bool(txt.strip()) and ">" in txt[-40:]
        bat.record("c1-console-wake", T, alive,
                   f"prompt={txt.strip()[-24:]!r}" if alive else
                   "BOARD UNRESPONSIVE -- power-cycle required "
                   "(boot hang or crash); remaining steps skipped",
                   txt[-300:])
        if not alive:
            return  # finally restores server._hardware

        # c2 I2C cap bus: imu_read first forces the _ensure_i2c_cardputer
        # walk (8/9/100k) -- the session open_i2c path is rig-era and does
        # not answer the Cardputer config walk. Scan then runs via the MCP
        # session tools when open_i2c cooperates, else hardware-level.
        # run1 (2026-12-08) audit: the FIRST imu_read triggers the
        # _ensure_i2c_cardputer config walk and its read response can
        # interleave with walk output -> ok=False although the bus is
        # fine (run1: scan found all 4 expected devices; c3's second
        # imu_read passed immediately). Retry once so the gate measures
        # bus health, not the first-call artifact; walk diagnostics are
        # recorded either way (lesson class of 8654e13: when raw shows
        # success but ok=False, audit the step's own boolean plumbing).
        d_walk = await mcp_call("imu_read", {})
        if d_walk.get("ok") is not True:
            d_walk = await mcp_call("imu_read", {})
        d = await mcp_call("open_i2c", {"speed": 100000,
                                        "engagement_name": "battery-cardputer-i2c"})
        sid = d.get("session_id")
        if sid is not None:
            d = await mcp_call("i2c_scan", {"session_id": sid})
            devs = {x.get("address_7bit") for x in d.get("devices", [])}
            scan_src = "mcp:i2c_scan"
            await mcp_call("close_i2c", {"session_id": sid})
        else:
            raw = hw.i2c_scan(0x00, 0x7F)  # raw 8-bit (<<1) addresses
            devs = {a >> 1 for a in raw}
            scan_src = "hw.i2c_scan (open_i2c fallback: " \
                       + str(d.get("error", "?"))[:60] + ")"
        missing = CARDPUTER_I2C_EXPECTED - devs
        bat.record("c2-i2c-scan", T, d_walk.get("ok") is True and not missing,
                   f"[{scan_src}] devices={[hex(x) for x in sorted(devs)]}"
                   + (f" MISSING={[hex(x) for x in sorted(missing)]}" if missing
                      else "")
                   + f" imu_walk={d_walk.get('ok')}/{d_walk.get('error', 'ok')}",
                   json.dumps(d_walk)[:300])

        # c3 BMI270 WHO_AM_I.
        d = await mcp_call("imu_read", {})
        bat.record("c3-imu-whoami", T,
                   d.get("who_am_i_valid") is True
                   and d.get("value_hex") == "0x24",
                   f"WHO_AM_I={d.get('value_hex')} @0x{int(d.get('address', 0)):02X}",
                   json.dumps(d)[:300])

        # c4/c5 GNSS.
        d = await mcp_call("gnss_open", {})
        bat.record("c4-gnss-open", T, d.get("ok") is True,
                   f"walk={d.get('walk_performed')} rx={d.get('rx_pin')} "
                   f"tx={d.get('tx_pin')} baud={d.get('baud')}",
                   json.dumps(d)[:300])
        d = await mcp_call("gnss_read", {"duration_s": 6})
        nofix = d.get("sentence_count", 0) >= 1 and not d.get("fix")
        bat.record("c5-gnss-read", T, d.get("sentence_count", 0) >= 1,
                   f"sentences={d.get('sentence_count')} fix={d.get('fix')} "
                   f"lat={d.get('lat')} lon={d.get('lon')} sats={d.get('sats_used')} "
                   f"hdop={d.get('hdop')} antenna_open={d.get('antenna_open')}"
                   + (" (no-fix: report-only, indoor/sky)" if nofix else ""),
                   json.dumps(d)[:300], known=nofix)
        d = await mcp_call("gnss_close", {})
        bat.record("c5b-gnss-close", T, d.get("ok") is True, "uart released",
                   json.dumps(d)[:300])

        # c6-c11 LoRa.
        d = await mcp_call("lora_config", {})
        bat.record("c6-lora-config", T, d.get("ok") is True,
                   f"walk={d.get('walk_performed')} pins={d.get('pins')}",
                   json.dumps(d)[:300])
        d = await mcp_call("lora_status", {})
        bat.record("c7-lora-status", T, d.get("state") == "ready",
                   f"state={d.get('state')} freq={(d.get('profile') or {}).get('freq_mhz')}",
                   json.dumps(d)[:300])
        d = await mcp_call("lora_rssi", {"interval_ms": 250, "duration_s": 2})
        bat.record("c8-lora-rssi", T,
                   d.get("ok") is True and d.get("avg_dbm") is not None,
                   f"avg={d.get('avg_dbm')} min={d.get('min_dbm')} "
                   f"max={d.get('max_dbm')} samples={d.get('samples')}",
                   json.dumps(d)[:300])
        d = await mcp_call("lora_cad", {"interval_ms": 250, "duration_s": 2})
        bat.record("c9-lora-cad", T,
                   d.get("ok") is True and d.get("checks") is not None,
                   f"checks={d.get('checks')} detected={d.get('detected')}",
                   json.dumps(d)[:300])
        d = await mcp_call("lora_scan", {"start_mhz": 867.0, "end_mhz": 869.0,
                                         "duration_s": 10})
        bat.record("c10-lora-scan", T,
                   d.get("ok") is True and d.get("passes") is not None,
                   f"passes={d.get('passes')} samples={d.get('samples')} "
                   f"hits={d.get('hit_events')}",
                   json.dumps(d)[:300])
        payload = f"BP-BATTERY-{int(time.time()) % 100000:05d}"
        d = await mcp_call("lora_send", {"payload": payload, "_confirmed": True})
        sent = d.get("ok") is True and "LoRa TX: sent." in d.get("raw", "")
        st = await mcp_call("lora_status", {})
        tx = (st.get("counters") or {}).get("tx")
        bat.record("c11-lora-send", T, sent and (tx or 0) >= 1,
                   f"{payload} sent={sent} tx_counter={tx} "
                   f"airtime={d.get('airtime_ms')}ms",
                   json.dumps(d)[:300])

        # c12-c14 IR (emitter -> Port B receiver loopback on GPIO1).
        d = await mcp_call("ir_config", {})
        bat.record("c12-ir-config", T, d.get("ok") is True,
                   f"tx={d.get('tx_pin')} rx={d.get('rx_pin')}",
                   json.dumps(d)[:300])
        d = await mcp_call("ir_send", {"address": 0, "subaddress": 0,
                                       "command": 64, "_confirmed": True})
        bat.record("c13-ir-send", T,
                   d.get("ok") is True and "IR command sent" in d.get("raw", ""),
                   f"proto={d.get('protocol')}", json.dumps(d)[:300])

        async def _loopback(command: int):
            a = await mcp_call("ir_capture_start", {})
            s2 = await mcp_call("ir_send", {"address": 0, "subaddress": 0,
                                            "command": command,
                                            "_confirmed": True})
            time.sleep(0.5)
            r = await mcp_call("ir_capture_read", {})
            await mcp_call("ir_capture_stop", {})
            return (a.get("ok") is True and s2.get("ok") is True,
                    r.get("frames", []))

        ok14, frames = await _loopback(65)
        detail14 = (f"loopback frames={len(frames)} "
                    f"cmds={[f.get('command') for f in frames][:8]}")
        if not (ok14 and frames):
            # c14b fallback: discovery sweep over candidate RX pins (§8).
            # GPIO1 is the confirmed pin; the sweep only runs if it failed.
            for pin in (2, 8, 9):
                await mcp_call("ir_config", {"rx_pin": pin})
                okb, frames = await _loopback(65)
                if okb and frames:
                    detail14 += f" | c14b: frames on GPIO{pin}"
                    ok14 = True
                    break
                detail14 += f" | c14b GPIO{pin}: 0 frames"
        bat.record("c14-ir-loopback", T, ok14 and bool(frames), detail14,
                   json.dumps(frames[:3])[:300],
                   known=not (ok14 and frames))

        # c15 I2S speaker (no MCP tool -- raw console, §12 deviation note).
        hw._send_line("mode i2s")
        buf = hw._config_walk(
            [(b"BCLK GPIO", ""), (b"LRCK/WS GPIO", ""), (b"DATA GPIO", ""),
             (b"Sample rate", ""), (b"Bits per sample", ""),
             (b"Audio level", "")],
            done=(b"I2S configured.",), timeout=15.0)
        hw._send_line("play 440 300")
        t = hw._wait_text(b"I2S Play: Done.", 10.0)
        i2s_walked = b"I2S configured." in buf
        i2s_played = b"I2S Play: Done." in t
        bat.record("c15-i2s-play", T, i2s_walked and i2s_played,
                   f"walk={i2s_walked} play_done={i2s_played}",
                   (buf + t).decode("utf-8", "replace")[-300:])

        # c16 teardown: leave via MCP, board ends at HIZ>.
        d = await mcp_call("ir_close", {})
        bat.record("c16-teardown", T,
                   d.get("ok") is True and "HIZ>" in d.get("raw", ""),
                   "board at HIZ>", json.dumps(d)[:300])
    finally:
        server._hardware = saved_hw
        server._hardware_port = saved_port


def _selected_tiers() -> set[str]:
    """Tier selection: --tiers a,b,c (or --tiers=a,b,c) else $BATTERY_TIERS.

    Default (nothing set): all tiers, original behaviour. Names: console,
    mcp, radio, spi, cardputer. 'radio' gates both the radio console and
    radio MCP tiers (they were always run together).
    """
    names = {"console", "mcp", "radio", "spi", "cardputer"}
    argv = sys.argv[1:]
    sel = None
    for i, a in enumerate(argv):
        if a == "--tiers" and i + 1 < len(argv):
            sel = argv[i + 1]
            break
        if a.startswith("--tiers="):
            sel = a.split("=", 1)[1]
            break
    if sel is None:
        sel = os.environ.get("BATTERY_TIERS", "")
    if not sel.strip():
        return names
    picked = {x.strip() for x in sel.split(",") if x.strip()}
    unknown = picked - names
    if unknown:
        print(f"unknown tier(s): {sorted(unknown)}; known: {sorted(names)}")
        sys.exit(2)
    return picked


def main() -> int:
    sel = _selected_tiers()
    bat = Battery()
    blog = None
    if sel & {"console", "radio"}:
        blog = BLog(B_PORT)
        con = Console(A_PORT)
        time.sleep(0.5)
        if "console" in sel:
            run_console_tier(bat, con, blog)
        if "radio" in sel:
            run_radio_console_tier(bat, con)
        con.close()
    if sel & {"mcp", "radio", "spi"}:
        if blog is None:
            blog = BLog(B_PORT)
        hw = BitPirateHardware.connect(A_PORT)
        if os.environ.get("BATTERY_LOG_A"):
            hw.serial = _TeeSerial(hw.serial, os.environ["BATTERY_LOG_A"])
        server._hardware = hw
        server._hardware_port = A_PORT
        if "mcp" in sel:
            asyncio.run(run_mcp_tier(bat, blog))
        if "radio" in sel:
            asyncio.run(run_radio_mcp_tier(bat, blog))
        if "spi" in sel:
            asyncio.run(run_spi_tier(bat, blog))
    if "cardputer" in sel:
        asyncio.run(run_cardputer_tier(bat))
    if blog is not None:
        blog.close()
        if os.environ.get("BATTERY_LOG_B"):
            with open(os.environ["BATTERY_LOG_B"], "w") as f:
                f.write(blog.snapshot())

    s = bat.summary()
    print("=" * 60)
    print(f"BATTERY SUMMARY: {s['passed']}/{s['total']} steps passed"
          + (f" (+{s['known']} known limitation)" if s["known"] else ""))
    for tier, t in s["by_tier"].items():
        known = f" (+{t['known']} known)" if t.get("known") else ""
        print(f"  {tier}: {t['pass']}/{t['total']}{known}")
    with open(RESULT_PATH, "w") as f:
        json.dump({"summary": s, "steps": bat.steps,
                   "b_console": (blog.snapshot()[-20000:]
                                 if blog is not None else "")}, f, indent=2)
    print(f"result -> {RESULT_PATH}")
    return 0 if s["passed"] == s["total"] else 1


if __name__ == "__main__":
    sys.exit(main())
