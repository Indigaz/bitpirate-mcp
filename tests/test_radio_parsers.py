"""Parser tests for the radio tier (plan §5.2 + §12.6.11).

Fixtures are VERBATIM captures from the phase-0 probe logs (2026-12-05,
firmware e82db2a2, sanitized: zero credential material). Source:
~/.hermes/cache/scratch/radio_phase0_probe.log lines 40-57 (disconnected
status), 98-105 (scan rows), 187-204 (AP-only status), 494-511 (connected
status), 615-627 (BT scan rows); radio_phase0_probe_p7.log lines 132-133
(ping report).
"""

from buspirate_mcp.bitpirate_hardware import (
    _parse_bt_scan,
    _parse_ping,
    _parse_scan,
    _parse_wifi_status,
)

# --- Verbatim fixtures ------------------------------------------------------

STATUS_CONNECTED = """\
=== Wi-Fi Status ===
Mode         : Station
AP MAC       : E2:72:A1:FB:D5:6C
STA MAC      : E0:72:A1:FB:D5:6C
IP           : 10.0.0.220
Subnet       : 255.255.255.0
Gateway      : 10.0.0.1
DNS1         : 10.0.0.1
DNS2         : 0.0.0.0
Hostname     : esp32s3-FBD56C
SSID         : IoT
BSSID        : 6A:CF:84:01:16:F2
Prov enabled : No
RSSI         : -66 dBm
Channel      : 2
Mode         : AP+STA
Status       : CONNECTED
===================="""

STATUS_DISCONNECTED = """\
=== Wi-Fi Status ===
Mode         : Station
AP MAC       : E2:72:A1:FB:D5:6C
STA MAC      : E0:72:A1:FB:D5:6C
IP           : 0.0.0.0
Subnet       : 0.0.0.0
Gateway      : 0.0.0.0
DNS1         : 0.0.0.0
DNS2         : 0.0.0.0
Hostname     : esp32s3-FBD56C
SSID         : N/A
BSSID        : N/A
Prov enabled : No
RSSI         : N/A
Channel      : N/A
Mode         : STA
Status       : DISCONNECTED
===================="""

STATUS_AP_ONLY = """\
=== Wi-Fi Status ===
Mode         : Access Point
AP MAC       : E2:72:A1:FB:D5:6C
STA MAC      : E0:72:A1:FB:D5:6C
IP           : 0.0.0.0
Subnet       : 0.0.0.0
Gateway      : 0.0.0.0
DNS1         : 0.0.0.0
DNS2         : 0.0.0.0
Hostname     : esp32s3-FBD56C
SSID         : N/A
BSSID        : N/A
Prov enabled : No
RSSI         : N/A
Channel      : N/A
Mode         : AP
Status       : ?
===================="""

SCAN_ROWS = """\
WiFi: Scanning for networks...
  SSID: DIRECT-F1-HP Color LJ 3301 | Sec: WPA2 | BSSID: BA:87:88:0D:E5:F1 | CH: 6 | RSSI: -61 dBm
  SSID: SOL | Sec: WPA2_WPA3 | BSSID: 6A:CF:84:01:16:F1 | CH: 2 | RSSI: -65 dBm
  SSID: IoT | Sec: WPA2_WPA3 | BSSID: 6A:CF:84:01:16:F2 | CH: 2 | RSSI: -65 dBm
  SSID: Hidden SSID | Sec: WPA2 | BSSID: B0:A7:37:70:10:F7 | CH: 2 | RSSI: -65 dBm [hidden]
  SSID: Hidden SSID | Sec: WPA2_WPA3 | BSSID: 60:CF:84:01:16:F0 | CH: 2 | RSSI: -65 dBm [hidden]
  SSID: Hidden SSID | Sec: WPA2 | BSSID: DA:31:34:F7:1E:40 | CH: 2 | RSSI: -75 dBm [hidden]
  SSID: Orbital | Sec: WPA2_WPA3 | BSSID: 94:83:C4:7A:D1:39 | CH: 8 | RSSI: -92 dBm
WIFI> """

BT_SCAN_ROWS = """\
Bluetooth Scan: In progress for 10 sec...

  14:15:ae:62:57:a2 | (unknown) | RSSI: -94 | Type: Non-Connectable

  39:b6:cb:a0:54:15 | (unknown) | RSSI: -84 | Type: Connectable

  62:1c:ab:c2:f6:65 | (unknown) | RSSI: -88 | Type: Connectable

  6b:cb:20:87:fb:77 | (unknown) | RSSI: -93 | Type: Connectable

  78:e5:9a:68:78:b9 | (unknown) | RSSI: -70 | Type: Connectable

  ba:87:88:0d:e5:f1 | (unknown) | RSSI: -84 | Type: Connectable

  c3:d0:57:78:be:fe | (unknown) | RSSI: -70 | Type: Non-Connectable
"""

PING_REPORT = """\
WIFI> ping 10.0.0.1 -c 3
--- 10.0.0.1 ping statistics ---
3 packets transmitted, 3 received, 0% packet loss, time 19 ms
WIFI> """

PING_GUARD = """\
WIFI> ping 192.168.4.1 -c 1
Ping: You must be connected to Wi-Fi or Ethernet. Use 'connect' first.
WIFI> """


class TestParseWifiStatus:
    def test_connected_block(self):
        s = _parse_wifi_status(STATUS_CONNECTED)
        assert s["mode_crude"] == "Station"
        # AP+STA is the NORMAL connected state (fw setModeApSta) -- §12.4.3
        assert s["wl_mode"] == "AP+STA"
        assert s["status"] == "CONNECTED"
        assert s["ip"] == "10.0.0.220"
        assert s["gateway"] == "10.0.0.1"
        assert s["ssid"] == "IoT"
        assert s["bssid"] == "6A:CF:84:01:16:F2"
        assert s["rssi"] == -66
        assert s["channel"] == 2
        assert s["prov_enabled"] is False
        assert s["hostname"] == "esp32s3-FBD56C"

    def test_ap_mac_sta_mac_exact_anchoring(self):
        # §12.4.2: a 'MAC' substring would hit 'AP MAC' first; the two
        # fields differ by exactly one hex digit and must not collide.
        s = _parse_wifi_status(STATUS_CONNECTED)
        assert s["ap_mac"] == "E2:72:A1:FB:D5:6C"
        assert s["sta_mac"] == "E0:72:A1:FB:D5:6C"
        assert s["ap_mac"] != s["sta_mac"]

    def test_disconnected_block(self):
        s = _parse_wifi_status(STATUS_DISCONNECTED)
        assert s["wl_mode"] == "STA"
        assert s["status"] == "DISCONNECTED"
        assert s["ip"] == "0.0.0.0"
        assert s["ssid"] == "N/A"
        assert s["rssi"] is None      # "N/A" -> no leading digits
        assert s["channel"] is None

    def test_ap_only_block(self):
        s = _parse_wifi_status(STATUS_AP_ONLY)
        assert s["mode_crude"] == "Access Point"
        assert s["wl_mode"] == "AP"
        assert s["status"] == "?"

    def test_rssi_positive_and_null(self):
        s = _parse_wifi_status(STATUS_CONNECTED.replace("RSSI         : -66 dBm",
                                                       "RSSI         : 0 dBm"))
        assert s["rssi"] == 0

    def test_empty_text(self):
        s = _parse_wifi_status("")
        assert s["mode_crude"] == ""
        assert s["wl_mode"] == ""
        assert s["status"] == ""
        assert s["rssi"] is None
        assert s["channel"] is None

    def test_garbage_text(self):
        # WebUI warning blocks / echo fragments must not crash the parser.
        s = _parse_wifi_status("WIFI> status\n [WARNING] You are connected via the Web CLI,\nWIFI> ")
        assert s["ip"] == ""
        assert s["status"] == ""

    def test_prov_enabled_yes(self):
        s = _parse_wifi_status(STATUS_CONNECTED.replace("Prov enabled : No",
                                                        "Prov enabled : Yes"))
        assert s["prov_enabled"] is True


class TestParseScan:
    def test_live_rows(self):
        nets = _parse_scan(SCAN_ROWS)
        assert len(nets) == 7
        iot = next(n for n in nets if n["ssid"] == "IoT")
        assert iot["sec"] == "WPA2_WPA3"
        assert iot["bssid"] == "6A:CF:84:01:16:F2"
        assert iot["ch"] == 2
        assert iot["rssi"] == -65
        assert iot["open"] is False
        assert iot["hidden"] is False
        assert iot["vulnerable"] is False

    def test_hidden_flag(self):
        nets = _parse_scan(SCAN_ROWS)
        hidden = [n for n in nets if n["hidden"]]
        assert len(hidden) == 3
        assert all(n["ssid"] == "Hidden SSID" for n in hidden)

    def test_ssid_with_spaces_preserved(self):
        nets = _parse_scan(SCAN_ROWS)
        assert any(n["ssid"] == "DIRECT-F1-HP Color LJ 3301" for n in nets)

    def test_banner_and_prompt_ignored(self):
        # Only rows match; the scan banner / empty-scan / prompt lines do not.
        assert _parse_scan("WiFi: Scanning for networks...\nWIFI> ") == []
        assert _parse_scan("WiFi: No networks found.\nWIFI> ") == []

    def test_open_and_vulnerable_flags(self):
        row = ("  SSID: TestOpen | Sec: OPEN | BSSID: AA:BB:CC:DD:EE:FF "
               "| CH: 1 | RSSI: -30 dBm [open] [vulnerable]")
        n = _parse_scan(row)[0]
        assert n["open"] is True
        assert n["vulnerable"] is True
        assert n["sec"] == "OPEN"

    def test_empty_text(self):
        assert _parse_scan("") == []


class TestParseBtScan:
    def test_live_rows(self):
        devs = _parse_bt_scan(BT_SCAN_ROWS)
        assert len(devs) == 7
        first = devs[0]
        assert first["mac"] == "14:15:ae:62:57:a2"
        assert first["name"] == "(unknown)"
        assert first["rssi"] == -94
        assert first["type"] == "Non-Connectable"
        assert sum(1 for d in devs if d["type"] == "Connectable") == 5

    def test_banner_ignored(self):
        assert _parse_bt_scan("Bluetooth Scan: In progress for 10 sec...\n") == []
        assert _parse_bt_scan("Bluetooth Scan: No devices\nBLUETOOTH> ") == []

    def test_uppercase_mac(self):
        # §12.1: scan rows are lowercase live, status MACs uppercase; the
        # regex accepts both.
        row = "  AA:BB:CC:DD:EE:FF | TestDev | RSSI: -50 | Type: Connectable"
        d = _parse_bt_scan(row)[0]
        assert d["mac"] == "AA:BB:CC:DD:EE:FF"
        assert d["name"] == "TestDev"

    def test_empty_text(self):
        assert _parse_bt_scan("") == []


class TestParsePing:
    def test_live_report(self):
        p = _parse_ping(PING_REPORT)
        assert p["ok"] is True
        assert p["tx"] == 3
        assert p["rx"] == 3
        assert p["loss_pct"] == 0
        assert p["median_ms"] == 19
        assert p["error"] == ""

    def test_guard_not_connected(self):
        p = _parse_ping(PING_GUARD)
        assert p["ok"] is False
        assert p["tx"] is None
        assert p["error"] == "You must be connected to Wi-Fi or Ethernet"

    def test_partial_loss(self):
        p = _parse_ping("2 packets transmitted, 1 received, 50% packet loss, time 210 ms")
        assert p["ok"] is True
        assert p["tx"] == 2 and p["rx"] == 1 and p["loss_pct"] == 50

    def test_resolve_failure(self):
        p = _parse_ping('Ping: Failed to resolve "nonexistent.local"')
        assert p["ok"] is False
        assert p["error"] == "Failed to resolve"

    def test_session_failure(self):
        p = _parse_ping("Ping: Failed to create session")
        assert p["ok"] is False
        assert p["error"] == "Failed to create session"

    def test_empty_text(self):
        p = _parse_ping("")
        assert p["ok"] is False
        assert p["error"] == ""
        assert p["median_ms"] is None