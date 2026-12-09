"""Firmware-capability detection + graceful degradation (phases 1+2).

Design: /home/christian/.hermes/plans/2026-12-09_mcp-firmware-capability.md

Covers: in-band "Unknown command" detection for optional roots (xfer,
wizreport, logiccap, freqms), per-session caching + fast-fail with zero wire
traffic, the v1.8 uread->read autocorrect trap (detect + ENTER recovery),
the blocking-receive IR capture fallback (start/read/stop + frame
normalization), bench-path regressions, and the exception hierarchy.

FakeSerial is a protocol-mock copy of the one in test_bitpirate_hardware.py
(a write() matching a registered line releases the scripted response after
RESPONSE_DELAY; read() returns b"" after READ_IDLE when drained, so
prompt-less transcripts make _read_until_prompt spin its full timeout).
"""

from __future__ import annotations

import time

import pytest

import buspirate_mcp.bitpirate_hardware as bh
from buspirate_mcp.bitpirate_hardware import (
    BitPirateCLIError,
    BitPirateHardware,
    FirmwareCapabilityError,
    FW_CAP_GUIDANCE,
    FW_OPTIONAL_ROOTS,
    IR_FALLBACK_NOTE,
)


class FakeSerial:
    """Protocol-mock serial port (same semantics as test_bitpirate_hardware)."""

    RESPONSE_DELAY = 0.05
    READ_IDLE = 0.05

    def __init__(self) -> None:
        self.tx: list[bytes] = []
        self._rx: list[bytes] = []
        self._responses: list[tuple[str, bytes]] = []
        self._pending_release = False
        self.timeout = 0.2
        self.closed = False

    def expect(self, line: str, response: str | bytes) -> None:
        resp = response if isinstance(response, bytes) else response.encode()
        self._responses.append((line, resp))

    def write(self, data: bytes) -> int:
        self.tx.append(data)
        line = data.decode("ascii", "replace").rstrip("\r\n")
        for i, (key, resp) in enumerate(self._responses):
            if key == line:
                self._rx.append(resp)
                del self._responses[i]
                self._pending_release = True
                break
        return len(data)

    def read(self, n: int) -> bytes:
        if self._pending_release:
            time.sleep(self.RESPONSE_DELAY)
            self._pending_release = False
        if not self._rx:
            time.sleep(self.READ_IDLE)
            return b""
        chunk, self._rx[0] = self._rx[0][:n], self._rx[0][n:]
        if not self._rx[0]:
            self._rx.pop(0)
        return chunk

    def reset_input_buffer(self) -> None:
        self._rx = []

    def close(self) -> None:
        self.closed = True

    @property
    def lines_sent(self) -> list[str]:
        out = []
        for b in self.tx:
            for part in b.split(b"\r"):
                if part:
                    out.append(part.decode("ascii", "replace"))
        return out


# Scripted "Unknown command" transcripts as printed by the v1.8 controllers.
UNKNOWN_1WIRE = (b"\nUnknown command. Available 1Wire commands:\n"
                 b"  ping   - Reset and check presence\n1WIRE> ")
UNKNOWN_DIO = (b"\nUnknown command. Available DIO commands:\n"
               b"  set <pin> H/L\nDIO> ")
UNKNOWN_I2C = (b"\nUnknown command. Available I2C commands:\n"
               b"  scan\nI2C> ")
UNKNOWN_IR = (b"\nUnknown command. Available INFRARED commands:\n"
              b"  send <dev> sub <cmd>\nINFRARED> ")


def make_hw(mode: str | None = None) -> tuple[BitPirateHardware, FakeSerial]:
    hw = BitPirateHardware()
    fake = FakeSerial()
    hw.serial = fake  # type: ignore[assignment]
    if mode is not None:
        hw._active_mode = mode
    return hw, fake


# --- phase 1: in-band detection for safe optional roots ------------------


def test_xfer_unknown_raises_capability_error():
    hw, fake = make_hw("1wire")
    fake.expect("xfer 8 0x33", UNKNOWN_1WIRE)
    with pytest.raises(FirmwareCapabilityError) as ei:
        hw.onewire_transfer([0x33], 8)
    err = ei.value
    assert err.command == "xfer"
    assert err.guidance == FW_CAP_GUIDANCE["xfer"]
    assert str(err) == "Firmware lacks 'xfer' - " + FW_CAP_GUIDANCE["xfer"]
    assert err.transcript  # transcript carried for diagnostics
    assert "xfer" in hw._fw_missing
    assert "xfer 8 0x33" in fake.lines_sent


def test_capability_fast_fail_no_wire():
    hw, fake = make_hw("1wire")
    fake.expect("xfer 8 0x33", UNKNOWN_1WIRE)
    with pytest.raises(FirmwareCapabilityError):
        hw.onewire_transfer([0x33], 8)
    writes_before = len(fake.tx)
    with pytest.raises(FirmwareCapabilityError):
        hw.onewire_transfer([0x33], 8)
    assert len(fake.tx) == writes_before  # cached: zero wire traffic


def test_wizreport_unknown():
    hw, fake = make_hw("dio")
    fake.expect("wizreport 4 2000", UNKNOWN_DIO)
    with pytest.raises(FirmwareCapabilityError) as ei:
        hw.analyze_pin(4, 2000)
    assert ei.value.command == "wizreport"
    assert "wizreport" in hw._fw_missing


def test_logiccap_unknown():
    hw, fake = make_hw("dio")
    fake.expect("logiccap 4 256 100", UNKNOWN_DIO)
    with pytest.raises(FirmwareCapabilityError) as ei:
        hw.capture_logic(4, 256, 100)
    assert ei.value.command == "logiccap"
    assert "logiccap" in hw._fw_missing


def test_freqms_unknown():
    hw, fake = make_hw("i2c")
    fake.expect("freqms 2000", UNKNOWN_I2C)
    with pytest.raises(FirmwareCapabilityError) as ei:
        hw.i2c_frequency(2000)
    assert ei.value.command == "freqms"
    assert "freqms" in hw._fw_missing


def test_unknown_nonoptional_root_still_generic():
    # A typo'd/unknown root outside FW_OPTIONAL_ROOTS keeps the plain
    # BitPirateCLIError path - capability detection must not over-reach.
    hw, fake = make_hw("dio")
    fake.expect("zzzqx 1", UNKNOWN_DIO)
    with pytest.raises(BitPirateCLIError) as ei:
        hw._cmd("zzzqx 1")
    assert not isinstance(ei.value, FirmwareCapabilityError)
    assert hw._fw_missing == set()


# --- phase 1: the v1.8 uread autocorrect trap -----------------------------
#
# v1.8's autoCorrectRoot rewrites the unknown root `uread` to `read`
# (scoreTightEditDistance 1, unique match), whose UART-mode handler streams
# until ENTER and flushes RX. Detection is via the stream banner; recovery is
# one ENTER ("UART Read: Stopped by user." tail). The prompt-less banner makes
# _read_until_prompt spin its full 5 s timeout, so this test takes ~7 s.


def test_uread_trap_detected_and_recovered():
    hw, fake = make_hw("uart")
    fake.expect("uread 256 150",
                b"UART Read: Streaming until [ENTER] is pressed...\r\n")
    fake.expect("", b"UART Read: Stopped by user.\r\nUART> ")
    with pytest.raises(FirmwareCapabilityError) as ei:
        hw.read()
    assert ei.value.command == "uread"
    assert "uread" in hw._fw_missing
    assert "Stopped by user." in ei.value.transcript
    # ENTER recovery line was written (console unstuck, not parked mid-stream)
    assert b"\r" in fake.tx
    # subsequent read() fast-fails without wire traffic
    writes = len(fake.tx)
    with pytest.raises(FirmwareCapabilityError):
        hw.read()
    assert len(fake.tx) == writes


def test_uread_present_parses():
    hw, fake = make_hw("uart")
    fake.expect("uread 256 150", b"UART READ: 48656C6C6F\r\nUART> ")
    assert hw.read() == b"Hello"
    fake.expect("uread 256 150", b"UART READ: none\r\nUART> ")
    assert hw.read() == b""
    assert hw._fw_missing == set()  # no false positive on capable firmware


# --- phase 2: blocking-receive IR capture fallback ------------------------


def test_ir_capture_start_fallback():
    hw, fake = make_hw("infrared")
    fake.expect("recvarm", UNKNOWN_IR)
    out = hw.ir_capture_start()
    assert out["ok"] is True
    assert out["fallback"] == "blocking-receive"
    assert out["note"] == IR_FALLBACK_NOTE
    assert hw._ir_cap_mode == "fallback"
    assert hw._ir_fallback_armed is True
    assert {"recvarm", "recvread", "recvstop"} <= hw._fw_missing
    assert "recvarm" in fake.lines_sent


def _script_window(fake: FakeSerial, frame_text: str) -> None:
    fake.expect("receive", b"Decode infrared signal? [Y/n] ")
    fake.expect("y", b"INFRARED Receive: Waiting for signal...\r\n"
                     b"Waiting for next signal\r\n")
    fake.expect("", frame_text.encode() + b"Stopped by user.\r\nINFRARED> ")


# Real firmware decode-block shape: padded labels, decimal Device, hex Raw code
# (InfraredController.cpp; v1.8 prints the first four lines only).
FRAME_NEC_65 = ("Infrared signal received:\r\n  Protocol : NEC\r\n"
                "  Device   : 36\r\n  SubDev   : 0\r\n  Command  : 65\r\n"
                "  Bits     : 32\r\n  Raw code : 0x45\r\n")
FRAME_NEC_66 = ("Infrared signal received:\r\n  Protocol : NEC\r\n"
                "  Device   : 36\r\n  SubDev   : 0\r\n  Command  : 66\r\n"
                "  Bits     : 32\r\n  Raw code : 0x46\r\n")


def test_ir_capture_read_fallback_accumulates(monkeypatch):
    monkeypatch.setattr(bh, "T_IR_FALLBACK_WINDOW", 0.1)
    hw, fake = make_hw("infrared")
    hw._ir_cap_mode = "fallback"
    hw._ir_fallback_armed = True

    _script_window(fake, FRAME_NEC_65)
    out1 = hw.ir_capture_read()
    assert out1["ok"] is True
    assert out1["fallback"] == "blocking-receive"
    assert out1["count"] == 1
    assert out1["window_s"] == 0.1
    f = out1["frames"][0]
    assert f["index"] == 0
    assert f["protocol"] == "NEC"
    assert f["address"] == 36  # decimal device string, hex-aware int()
    assert f["subaddress"] == 0
    assert f["command"] == 65
    assert f["value"] == 0x45
    assert f["timestamp_ms"] is None  # receive blocks carry no timestamps
    assert f["repeat"] is False
    assert f["truncated"] is False
    assert f["raw_fields"] == {"address": "36", "subaddress": "0",
                               "command": "65", "bits": "32",
                               "raw_code": "0x45"}

    _script_window(fake, FRAME_NEC_66)
    out2 = hw.ir_capture_read()
    assert out2["count"] == 2  # session-wide accumulation
    assert out2["frames"][1]["index"] == 1
    assert out2["frames"][1]["command"] == 66
    assert out2["frames"][1]["value"] == 0x46


def test_ir_capture_read_and_stop_fallback_not_armed():
    hw, fake = make_hw("infrared")
    hw._ir_cap_mode = "fallback"
    hw._ir_fallback_armed = False
    out = hw.ir_capture_read()
    assert out == {"ok": False, "error": "not-armed",
                   "fallback": "blocking-receive", "raw": ""}
    out = hw.ir_capture_stop()
    assert out["ok"] is False and out["error"] == "not-armed"
    assert fake.tx == []  # no wire traffic when not armed


def test_ir_capture_stop_fallback_reports_and_drops():
    hw, fake = make_hw("infrared")
    hw._ir_cap_mode = "fallback"
    hw._ir_fallback_armed = True
    hw._ir_fallback_frames = [{"index": 0}, {"index": 1}]
    out = hw.ir_capture_stop()
    assert out == {"ok": True, "count": 2,
                   "fallback": "blocking-receive", "raw": ""}
    assert hw._ir_fallback_armed is False
    assert hw._ir_fallback_frames == []  # recvstop semantics: frames dropped


def test_ir_capture_start_fallback_rearms():
    hw, fake = make_hw("infrared")
    hw._ir_cap_mode = "fallback"
    hw._ir_fallback_armed = True
    hw._ir_fallback_frames = [{"index": 0}]
    out = hw.ir_capture_start()
    assert out["ok"] is True
    assert out["fallback"] == "blocking-receive"
    assert hw._ir_fallback_armed is True
    assert hw._ir_fallback_frames == []  # fresh session
    assert fake.tx == []  # re-arm needs no wire traffic


# --- bench-path regression + hierarchy ------------------------------------


def test_ir_capture_bench_regression():
    # recvarm present (bench firmware 70eb3ed7): native path unchanged.
    hw, fake = make_hw("infrared")
    fake.expect("recvarm", b"INFRARED Capture: armed on GPIO 1\r\nINFRARED> ")
    out = hw.ir_capture_start()
    assert out["ok"] is True and out["armed"] is True
    assert out["rx_gpio"] == 1
    assert "fallback" not in out
    assert hw._ir_cap_mode == "bench"
    assert hw._fw_missing == set()


def test_error_hierarchy_and_message():
    err = FirmwareCapabilityError("xfer", FW_CAP_GUIDANCE["xfer"], "some transcript")
    assert isinstance(err, BitPirateCLIError)
    assert isinstance(err, RuntimeError)
    assert err.command == "xfer"
    assert err.guidance == FW_CAP_GUIDANCE["xfer"]
    assert str(err) == "Firmware lacks 'xfer' - " + FW_CAP_GUIDANCE["xfer"]
    assert err.transcript == "some transcript"
    # every optional root has fixed guidance text
    assert set(FW_CAP_GUIDANCE) == set(FW_OPTIONAL_ROOTS)
