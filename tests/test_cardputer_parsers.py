"""Cardputer-tier parser tests -- pure functions, offline fixtures.

Fixtures follow the live console formats verified 2026-12-07 (plan §2/§12);
NMEA fixtures use computed checksums. LoRa status/monitor fixtures use the
firmware's block labels; the live battery run is the ground truth for any
label drift (correction-log process).
"""
import pytest

from buspirate_mcp.bitpirate_hardware import (
    parse_ir_capture,
    parse_ir_protocols,
    parse_ir_receive,
    parse_lora_cad,
    parse_lora_rssi,
    parse_lora_rx,
    parse_lora_scan,
    parse_lora_status,
    parse_lora_tx,
    parse_nmea,
)


def nmea(body: str) -> str:
    """Build a checksum-valid NMEA sentence from 'TTTT,field,...' body."""
    cks = 0
    for ch in body:
        cks ^= ord(ch)
    return f"${body}*{cks:02X}"


# Live-captured values (2026-12-07 probe): fix 3950.56323 N / 08549.72577 W,
# 15 sats, HDOP 1.1, alt 245.50 M, geoid -33.51 M, date 07/12/2026.
RMC_FIX = nmea("GNRMC,123456.00,A,3950.56323,N,08549.72577,W,0.10,85.0,071226,,N")
GGA_FIX = nmea("GNGGA,123456.00,3950.56323,N,08549.72577,W,1,15,1.1,245.50,M,-33.51,M,,0")
GSA_FIX = nmea("GNGSA,A,3,01,02,03,04,05,06,07,08,09,10,11,12,1.5,1.1,1.0")
ZDA_FIX = nmea("GNZDA,123456.00,07,12,2026,00,00")
GPTXT_ANT = nmea("GPTXT,01,01,02,ANTENNA OPEN")
RMC_NOFIX = nmea("GNRMC,123456.00,V,,,,,,,071226,,N")
GGA_NOFIX = nmea("GNGGA,123456.00,,,,,0,00,99.99,9999.99,M,-33.51,M,,0")


class TestParseNmea:
    def test_full_stream_with_console_noise(self):
        text = (
            "UART Sniff Text: Monitoring both lines... Press [ENTER] to stop\r\n"
            " [ℹ️  INFORMATION]\r\n"
            "[TX] " + RMC_FIX + "\r\n"
            "\x1b[K[TX] " + GGA_FIX + "\r\n"
            + GSA_FIX + "\r\n"
            + ZDA_FIX + "\r\n"
            + GPTXT_ANT + "\r\n"
        )
        out = parse_nmea(text)
        assert out["sentence_count"] == 5
        assert out["sentence_types"] == ["GGA", "GPTXT", "GSA", "RMC", "ZDA"]
        assert out["fix"] is True
        assert out["fix_quality"] == 1.0
        assert out["lat"] == pytest.approx(39.84272050, abs=1e-6)
        # 08549.72577 W = 085 deg + 49.72577 min (DDDMM) = -85.82876 deg
        assert out["lon"] == pytest.approx(-85.82876283, abs=1e-6)
        assert out["alt_m"] == pytest.approx(245.50)
        assert out["geoid_m"] == pytest.approx(-33.51)
        assert out["sats_used"] == 15
        assert out["hdop"] == pytest.approx(1.1)
        assert out["pdop"] == pytest.approx(1.5)
        assert out["vdop"] == pytest.approx(1.0)
        assert out["speed_knots"] == pytest.approx(0.10)
        assert out["track_deg"] == pytest.approx(85.0)
        assert out["time_utc"] == "123456.00"
        assert out["date_utc"] == "071226"
        assert out["date_utc_iso"] == "2026-12-07"
        assert out["antenna_open"] is True
        assert out["antenna_short"] is False

    def test_bad_checksum_skipped(self):
        broken = RMC_FIX[:-2] + ("00" if not RMC_FIX.endswith("*00") else "01")
        out = parse_nmea(broken)
        assert out["sentence_count"] == 0
        assert out["fix"] is False

    def test_no_fix_indoor(self):
        out = parse_nmea(RMC_NOFIX + "\r\n" + GGA_NOFIX)
        assert out["sentence_count"] == 2
        assert out["fix"] is False
        assert out["lat"] is None
        assert out["antenna_open"] is False

    def test_gsa_only_sats_fallback(self):
        # No GGA in the window (live 3s capture): sats counted from the
        # GSA used-SV slots, DOP from GSA. fix stays False without RMC/GGA.
        out = parse_nmea(GSA_FIX + "\r\n")
        assert out["sats_used"] == 12
        assert out["hdop"] == pytest.approx(1.1)
        assert out["pdop"] == pytest.approx(1.5)
        assert out["vdop"] == pytest.approx(1.0)
        assert out["fix"] is False

    def test_gptxt_antenna_short(self):
        out = parse_nmea(nmea("GPTXT,01,01,02,ANTENNA SHORT DETECTED"))
        assert out["antenna_short"] is True
        assert out["antenna_open"] is False

    def test_empty_text(self):
        out = parse_nmea("no sentences here\r\nHIZ> ")
        assert out["sentence_count"] == 0
        assert out["sentence_types"] == []


class TestParseLoraStatus:
    FIXTURE = """
[LoRa SX1262]
State: ready
RX active: no

[Radio profile]
Freq: 868.000 MHz
BW: 125.00 kHz
SF: 9
CR: 4/7
Power: 14 dBm
Preamble: 8
Sync: 0x1424
CRC: on
IQ: standard

[SPI pins]
SCK: 40
MISO: 39
MOSI: 14
CS: 5

[Control pins]
RESET: 3
BUSY: 6
DIO1: 4
TCXO: 1.8 V

[Counters]
TX: 3
TX errors: 0
RX: 0
RX errors: 0
RX timeouts: 0
RX dropped: 0

[Last RX]
None
"""

    def test_sections(self):
        out = parse_lora_status(self.FIXTURE)
        assert out["state"] == "ready"
        assert out["rx_active"] == "no"
        p = out["profile"]
        assert p["freq_mhz"] == pytest.approx(868.0)
        assert p["bandwidth"] == pytest.approx(125.0)
        assert p["sf"] == 9
        assert p["cr_denominator"] == 7
        assert p["power_dbm"] == 14
        assert p["preamble"] == 8
        assert p["sync_word"] == "1424"
        assert p["crc"] == "on"
        assert p["iq"] == "standard"
        assert p["tcxo_v"] == pytest.approx(1.8)
        pins = out["pins"]
        assert (pins["sck"], pins["miso"], pins["mosi"], pins["cs"]) == (40, 39, 14, 5)
        assert (pins["rst"], pins["busy"], pins["dio1"]) == (3, 6, 4)
        c = out["counters"]
        assert c["tx"] == 3 and c["tx_errors"] == 0
        assert c["rx"] == 0 and c["rx_errors"] == 0
        assert c["rx_timeouts"] == 0 and c["rx_dropped"] == 0
        assert out["last_rx"] == "None"

    def test_missing_sections_give_nones(self):
        out = parse_lora_status("garbage without marks")
        assert out["state"] is None
        assert out["profile"]["freq_mhz"] is None
        assert out["pins"]["sck"] is None


class TestParseLoraMonitors:
    def test_tx_block(self):
        out = parse_lora_tx(
            "[LoRa TX]\n Length  : 13 bytes\n Airtime : 198.4 ms\n"
            "42 43 20 54 58\nLoRa TX: sent.\nTime: 12345.6 ms\n")
        assert out["length"] == 13
        assert out["airtime_ms"] == pytest.approx(198.4)
        assert out["time_ms"] == pytest.approx(12345.6)

    def test_rssi_summary(self):
        text = (
            "[LoRa RSSI]\n"
            "[RSSI #1]\nMin: -115.2 dBm\nAvg: -114.4 dBm\nMax: -113.1 dBm\n"
            "[RSSI #2]\nMin: -116.0 dBm\nAvg: -114.9 dBm\nMax: -113.8 dBm\n"
            "[RSSI summary]\nMin: -116.0 dBm\nAvg: -114.6 dBm\nMax: -113.1 dBm\n"
        )
        out = parse_lora_rssi(text)
        assert out["samples"] == 2
        assert out["min_dbm"] == pytest.approx(-116.0)
        assert out["avg_dbm"] == pytest.approx(-114.6)
        assert out["max_dbm"] == pytest.approx(-113.1)

    def test_cad_summary(self):
        out = parse_lora_cad("[CAD summary]\nChecks: 3\nDetected: 0\n")
        assert out["checks"] == 3
        assert out["detected"] == 0

    def test_scan_summary(self):
        out = parse_lora_scan(
            "[Scan summary]\nPasses: 24\nSamples: 258\nHit events: 0\n")
        assert out["passes"] == 24
        assert out["samples"] == 258
        assert out["hit_events"] == 0

    def test_rx_summary_and_packets(self):
        text = (
            "[LoRa RX]\nFreq: 868.000 MHz\n"
            "[RX #1]\nTime: 100.5 ms\nGap: 100.5 ms\nLength: 13\n"
            "RSSI: -110.2 dBm\nSNR: 5.1 dB\n00 01 02 03 04 05 06 07\n"
            "[RX summary]\nPackets: 1\nErrors: 0\nDropped: 0\n"
        )
        out = parse_lora_rx(text)
        assert out["packets"] == 1
        assert out["errors"] == 0
        assert out["dropped"] == 0
        assert len(out["received"]) == 1
        pkt = out["received"][0]
        assert pkt["index"] == 1
        assert pkt["length"] == 13
        assert pkt["rssi_dbm"] == pytest.approx(-110.2)
        assert pkt["snr_db"] == pytest.approx(5.1)


class TestParseIr:
    MENU = """Select Infrared Protocol:
  1. nec1
  2. sanyo
  3. rc5
  4. raw

Protocol Number > """

    def test_protocol_menu(self):
        table = parse_ir_protocols(self.MENU)
        assert table == {"nec1": 1, "sanyo": 2, "rc5": 3, "raw": 4}
        assert "Protocol Number >" not in " ".join(table)

    def test_capture_frames_live_format(self):
        # Exact line shape from firmware 70eb3ed7 recvread (verified live).
        text = (
            "INFRARED Capture: 4 frame(s).\n"
            "  #0 nec1 addr=0 sub=-1 cmd=64 val=0xFF02FD t=147280\n"
            "  #1 nec1 addr=0 sub=-1 cmd=64 val=0xFF02FD t=147488 [REPEAT]\n"
            "  #2 nec1 addr=0 sub=-1 cmd=65 val=0xFF827D t=155294\n"
            "  #3 nec1 addr=0 sub=-1 cmd=65 val=0xFF827D t=155502 [REPEAT] [TRUNC]\n"
        )
        out = parse_ir_capture(text)
        assert out["count"] == 4
        assert out["overflow"] is False
        f0, f1 = out["frames"][0], out["frames"][1]
        assert f0["protocol"] == "nec1"
        assert f0["address"] == 0 and f0["subaddress"] == -1
        assert f0["command"] == 64
        assert f0["value"] == 0xFF02FD
        assert f0["timestamp_ms"] == 147280
        assert f0["repeat"] is False and f0["truncated"] is False
        assert f1["repeat"] is True
        assert out["frames"][3]["repeat"] is True
        assert out["frames"][3]["truncated"] is True

    def test_capture_overflow_flag(self):
        out = parse_ir_capture(
            "INFRARED Capture: OVERFLOW (buffer full, frames dropped).")
        assert out["overflow"] is True
        assert out["count"] == 0

    def test_receive_decode_blocks(self):
        # REAL firmware format (InfraredController.cpp, v1.8 + fork): labels
        # are padded, colon separated ("  Protocol : nec1"). v1.8 prints only
        # Protocol/Device/SubDev/Command; the fork adds native-decode lines.
        text = (
            "Infrared signal received:\n"
            "  Protocol : nec1\n  Device   : 0\n  SubDev   : 0\n"
            "  Command  : 64\n"
            "  Bits     : 32\n  Repeat   : no\n"
            "  Raw code : 0xFF02FD\n"
            "Infrared signal received:\n"
            "  Protocol : nec1\n  Device   : 0\n  SubDev   : 0\n"
            "  Command  : 65\n"
            "  Bits     : 32\n  Repeat   : yes\n"
            "  Raw code : 0xFF827D\n"
        )
        frames = parse_ir_receive(text)
        assert len(frames) == 2
        assert frames[0]["protocol"] == "nec1"
        assert frames[0]["command"] == "64"
        assert frames[0]["raw_code"] == "0xFF02FD"
        assert frames[0]["repeat"] is False
        assert frames[1]["repeat"] is True

    def test_receive_v18_minimal_block(self):
        # Official v1.8 prints no Bits/Repeat/Raw code lines; values decimal.
        text = ("Infrared signal received:\n"
                "  Protocol : NEC\n  Device   : 36\n  SubDev   : 0\n"
                "  Command  : 66\n")
        frames = parse_ir_receive(text)
        assert len(frames) == 1
        assert frames[0] == {"protocol": "NEC", "address": "36",
                             "subaddress": "0", "command": "66",
                             "repeat": False}

    def test_receive_unpadded_still_parses(self):
        # Back-compat: unpadded transcripts (older scripts) keep parsing.
        text = ("Infrared signal received:\n"
                "Protocol: nec1\nDevice: 0\nCommand: 64\nRaw code: 0xFF\n")
        frames = parse_ir_receive(text)
        assert frames[0]["protocol"] == "nec1"
        assert frames[0]["raw_code"] == "0xFF"

    def test_receive_no_blocks(self):
        assert parse_ir_receive("nothing decoded here") == []