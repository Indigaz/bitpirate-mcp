"""Hardware driver for the ESP32-Bit-Pirate (v1.8) text CLI.

Replaces the upstream BPIO2-SDK hardware layer (see
/home/christian/.hermes/plans/2026-11-10_183841-bitpirate-mcp-port.md,
section 4). Talks to the firmware's UART0 console (default /dev/ttyACM0
@115200) with prompt-aware reads.

Phase 1 scope: core CLI primitives, DIO/GPIO, signal measurement
(`measure` edge/frequency detector), device discovery, PSU-unavailable
stubs. Protocol sessions (SPI/I2C/1-Wire/UART) land in later phases and
raise NotImplementedError until then.

Command grammar grounded in the v1.8 source:
  DioController.cpp    read/set/measure/pulse/toggle handlers
  UtilityController.cpp mode change, logic analyzer
  UserInputManager.cpp  menu/choice parsing (1-indexed)
"""

from __future__ import annotations

import ipaddress
import re
import time
from glob import glob

import serial

DEFAULT_PORT: str = "/dev/ttyACM0"
CONSOLE_BAUD: int = 115200
SETTLE: float = 0.25
MAX_LINE_CHARS: int = 250
WAKE_TIMEOUT: float = 6.0
WAKE_QUIET: float = 0.6
PROMPT_TAIL_CHARS: int = 120

# S3 strapping/reserved pins (matches firmware's protected-pin list;
# verified against 99-Pinout wiki + skill notes).
PROTECTED_PINS: frozenset[int] = frozenset(
    {3, 19, 20, 22, 23, 24, 25, 26, 27, 28, 29, 30, 31, 32, 33, 34, 35, 36, 37, 45, 46}
)

# Mode prompt ends a transcript: "HIZ> ", "DIO> ", "SPI> ", "I2C> " (digits!)
# Must match at the very END of the tail window (no multiline): a mid-text
# "X>" line is not a prompt.
PROMPT_RE: re.Pattern = re.compile(r"[A-Z0-9]{2,10}>[ \t]*\r?\s*$")

# Firmware error markers (DioController / I2cController / UserInputManager)
ERROR_MARKERS: tuple[bytes, ...] = (
    b"Invalid",
    b"Error:",
    b"Usage:",
    b"Unknown command",
    b"Missing mode",
    b"not allowed",
    b"protected",
)

RE_DIO_READ: re.Pattern = re.compile(rb"GPIO (\d+) = ([01]) \((?:HIGH|LOW)\)")
RE_MEASURE_RISING: re.Pattern = re.compile(rb"Rising edges:\s+(\d+)")
RE_MEASURE_FALLING: re.Pattern = re.compile(rb"Falling edges:\s+(\d+)")
RE_MEASURE_FREQ: re.Pattern = re.compile(rb"Approx\. frequency: ([\d.]+) Hz")

# -- Phase 5: scope/measure (PinAnalyzer `wizreport`, I2C `freqms`, `logiccap`) --
RE_WIZ_TOP: re.Pattern = re.compile(rb"Top guess: (\w+) \((\d+)%\)")
RE_WIZ_HZ: re.Pattern = re.compile(rb"~(\d+) Hz, (\d+)% HIGH")
RE_WIZ_TECH: re.Pattern = re.compile(rb"Report: edges/sec=(\d+) duty=(\d+)% jitter~(\d+)%")
RE_FREQ_KHZ: re.Pattern = re.compile(rb"Freq: ([\d.]+) kHz")
RE_FREQ_PERIOD: re.Pattern = re.compile(rb"Period: ([\d.]+) us")
RE_FREQ_LOW: re.Pattern = re.compile(rb"LOW: ([\d.]+) us")
RE_FREQ_HIGH: re.Pattern = re.compile(rb"HIGH: ([\d.]+) us")
RE_FREQ_CYCLES: re.Pattern = re.compile(rb"Cycles: (\d+)/(\d+)")
RE_LOGICCAP: re.Pattern = re.compile(rb"LogicCap: (\d+) samples: ([0-9A-Fa-f]+)")

# -- Tier 3: DIO digital + PWM (DioController: set/pulse/pullup/pulldown/pwm/reset) --
RE_DIO_SET: re.Pattern = re.compile(rb"DIO Set: (?:Pin|GPIO) (\d+) set to (HIGH|LOW|INPUT|OUTPUT)")
RE_DIO_PULSE: re.Pattern = re.compile(rb"DIO Pulse: GPIO (\d+) pulsed (HIGH|LOW) for (\d+) us")
RE_DIO_PULLUP: re.Pattern = re.compile(rb"DIO Pullup: Set on GPIO (\d+)")
RE_DIO_PULLDOWN: re.Pattern = re.compile(rb"DIO Pulldown: Set on GPIO (\d+)")
RE_DIO_PWM: re.Pattern = re.compile(rb"DIO PWM: GPIO (\d+) \((\d+)Hz, (\d+)% duty\)")
RE_DIO_RESET: re.Pattern = re.compile(rb"DIO Reset: GPIO (\d+) to INPUT")
RE_DIO_SERVO: re.Pattern = re.compile(rb"DIO Servo: Set GPIO (\d+) to angle (\d+)")
# --- Tier 4: I2C bidirectional (ping + slave) ---
RE_I2C_PING: re.Pattern = re.compile(rb"Ping 0x([0-9A-F]{2}): I2C Ping: (ACK received|No response)")
RE_I2C_SLAVE_LISTEN: re.Pattern = re.compile(rb"I2C Slave: Listening on address 0x([0-9A-F]{2})")
RE_I2C_SLAVE_STOP: re.Pattern = re.compile(rb"I2C Slave: Stopped by user")
RE_I2C_SLAVE_WROTE: re.Pattern = re.compile(rb"Master wrote: 0x((?: [0-9A-F]{2})+)")
RE_I2C_SLAVE_REQ: re.Pattern = re.compile(rb"Master requested read")


def _parse_slave_log(t: bytes) -> list[str]:
    """Extract A's I2C slave-log entries from a console capture."""
    entries: list[str] = []
    for m in RE_I2C_SLAVE_WROTE.finditer(t):
        entries.append("Master wrote: 0x" + m.group(1).decode())
    for _m in RE_I2C_SLAVE_REQ.finditer(t):
        entries.append("Master requested read")
    return entries

# -- Radio tier: Wi-Fi / Bluetooth console surface ---------------------------
# Plan 2026-12-05_radio-tier-design.md §5.1 values, live-verified by the
# phase-0 probe (§12.1) against firmware e82db2a2; §12.6 additions included.
# Type is bytes (house style + §12.6.2 tuple[bytes, ...]); timeouts are
# probe-validated with >=2x margin (§12.4.4, §12.6.10).
WIFI_MODE_MARK: bytes = b"Mode changed to WIFI"
WIFI_PROMPT: bytes = b"WIFI>"
BT_MODE_MARK: bytes = b"Mode changed to BLUETOOTH"
BT_PROMPT: bytes = b"BLUETOOTH>"
WIFI_STATUS_BEGIN: bytes = b"=== Wi-Fi Status ==="
WIFI_STATUS_END: bytes = b"===================="
SCAN_BEGIN: bytes = b"WiFi: Scanning for networks..."
SCAN_EMPTY: bytes = b"WiFi: No networks found."
CONNECT_OK: bytes = b"Connected successfully."
CONNECT_FAIL: bytes = b"Connection failed."
AP_START_OK: bytes = b"Access Point is started"
AP_START_FAIL: bytes = b"Failed to start Access Point."
AP_STOP_OK: bytes = b"Access Point stopped."
AP_IP_MARK: bytes = b"Access point IP :"
DISCONNECT_MARK: bytes = b"WiFi: Disconnected."
WIFI_RESET_MARK: bytes = b"Interface reset. Disconnected."
PING_NOTCONN: bytes = b"You must be connected to Wi-Fi or Ethernet"
PING_STATS: bytes = b"ping statistics"
PING_TX: bytes = b"packets transmitted,"
PING_RESOLVE_FAIL: bytes = b"Failed to resolve"
PING_SESSION_FAIL: bytes = b"Failed to create session"
BT_STATUS_MARK: bytes = b"Bluetooth Status:"
BT_SCAN_BEGIN: bytes = b"Bluetooth Scan: In progress for 10 sec"
BT_SCAN_EMPTY: bytes = b"Bluetooth Scan: No devices"
BT_SERVER_MARK: bytes = b"Starting BLE HID server as"
BT_SERVER_ALREADY: bytes = b"Bluetooth Server: Already Started"
BT_RESET_MARK: bytes = b"Bluetooth: Reset complete."
BT_MODE_SERVER: bytes = b"Mode: Server"
BT_MODE_CLIENT: bytes = b"Mode: Client"
BT_MODE_NONE: bytes = b"Mode: Not initialized"
# hostname flow (§12.6.4; source-verified WifiController.cpp:877-916 +
# UserInputManager.cpp:139-153 -- empty input keeps the default, so the
# get-only "\n" flow is wedge-safe)
HOSTNAME_PROMPT: bytes = b"Hostname ["
HOSTNAME_SAVED: bytes = b"Hostname saved:"
HOSTNAME_UNCHANGED: bytes = b"Hostname unchanged."
HOSTNAME_INVALID: bytes = b"Invalid hostname"
# the forwarding yes/no prompt that wedges `ap` while STA-connected (§12.2)
AP_FORWARD_PROMPT: bytes = b"Enable internet access forwarding"

T_MODE_ENTER = 6.0
T_WIFI_STATUS = 5.0
T_WIFI_SCAN = 25.0
T_WIFI_CONNECT = 30.0
T_WIFI_AP = 15.0
T_WIFI_PING_BASE = 10.0
T_WIFI_PING_PER = 2.0
T_BT_INIT = 10.0
T_BT_SCAN = 25.0
T_BT_SERVER = 10.0
T_WIFI_HOSTNAME = 6.0


def _redact(text: str, secrets: list[str]) -> str:
    """Mask every >=4-char window of each secret found in *text* (§5.2 +
    §12.4.1). The firmware console echoes input char-by-char in plaintext,
    so a raw capture holds CUMULATIVE PREFIXES of the secret; exact
    full-match redaction leaks them (phase-0 P5 held 12 of 13 chars).
    Windows are replaced longest-first so partial prefixes cannot survive;
    secrets shorter than 4 chars use exact match only. Pure: *text* is not
    mutated (str immutability)."""
    for secret in secrets:
        if not secret:
            continue
        if len(secret) >= 4:
            for length in range(len(secret), 3, -1):
                for start in range(0, len(secret) - length + 1):
                    text = text.replace(secret[start:start + length], "***")
        else:
            text = text.replace(secret, "***")
    return text


def _validate_ping_target(host: str) -> str:
    """Restrict wifi_ping to private/loopback/link-local IPv4 (§5.2, §10
    R7). Hostnames and public IPs are rejected -- no DNS resolution and no
    third-party infrastructure from the tool tier."""
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        raise ValueError(
            f"ping target must be a literal IPv4 address, got: {host!r}"
        )
    if addr.version != 4:
        raise ValueError(f"ping target must be IPv4, got: {host!r}")
    if not (addr.is_private or addr.is_loopback or addr.is_link_local):
        raise ValueError(
            f"ping target must be private/loopback/link-local, got: {host!r}"
        )
    return host


def _validate_hostname(name: str) -> str:
    """Mirror the firmware hostname rule (§5.2): 1-31 ASCII letters, digits
    or hyphens; no leading or trailing hyphen."""
    if not re.fullmatch(r"[A-Za-z0-9]([A-Za-z0-9\-]{0,29}[A-Za-z0-9])?", name):
        raise ValueError(
            "Hostname must be 1-31 ASCII letters, digits or hyphens; "
            f"no leading or trailing hyphen, got: {name!r}"
        )
    return name


def _validate_ssid(ssid: str) -> str:
    """1-32 printable ASCII chars, no control chars (§5.2; the printable-
    ASCII range is the console-safe superset of "printable, no \\n\\r")."""
    if not isinstance(ssid, str) or not 1 <= len(ssid) <= 32:
        raise ValueError(f"SSID must be 1-32 chars, got: {ssid!r}")
    if any(ord(c) < 0x20 or ord(c) > 0x7E for c in ssid):
        raise ValueError(
            f"SSID must be printable ASCII (no control chars), got: {ssid!r}"
        )
    return ssid


def _validate_password(pw: str) -> str:
    """0-64 printable ASCII chars, no control chars (§5.2 + §12.6.5: empty
    stays legal HERE -- open-network attempt; wifi_connect guards it
    separately because the firmware rejects an empty password with a usage
    error rather than connecting)."""
    if not isinstance(pw, str):
        raise ValueError(f"Password must be a string, got: {type(pw).__name__}")
    if len(pw) > 64:
        raise ValueError(f"Password must be 0-64 chars, got {len(pw)}")
    if any(ord(c) < 0x20 or ord(c) > 0x7E for c in pw):
        raise ValueError("Password must be printable ASCII (no control chars)")
    return pw


def _parse_wifi_status(text: str) -> dict:
    """Parse the `status` block into a flat dict (§5.2 + §12.4.2).

    Two `Mode` lines exist and BOTH are kept: the crude interface mode
    (first) and the wifi-layer mode (second). AP+STA is the NORMAL connected
    state after a plain STA connect (fw calls setModeApSta) -- it does NOT
    mean an AP is running. AP MAC / STA MAC are anchored on the exact field
    names (a 'MAC' substring would hit 'AP MAC' first). Whitespace-tolerant
    `Name : value` matching; missing/garbage fields degrade to "" / None.
    Assumes a single status block per input (the driver resets the serial
    buffer before each exchange)."""
    found: dict[str, str] = {}
    for m in re.finditer(r"(?m)^([A-Za-z][A-Za-z0-9 ]*?)\s*:\s*(.*?)\s*$", text):
        found.setdefault(m.group(1).strip(), m.group(2))
    modes = re.findall(r"(?m)^Mode\s*:\s*(.*?)\s*$", text)
    rssi = re.match(r"(-?\d+)", found.get("RSSI", ""))
    chan = re.match(r"(\d+)", found.get("Channel", ""))
    return {
        "mode_crude": modes[0] if modes else "",
        "ap_mac": found.get("AP MAC", ""),
        "sta_mac": found.get("STA MAC", ""),
        "ip": found.get("IP", ""),
        "subnet": found.get("Subnet", ""),
        "gateway": found.get("Gateway", ""),
        "dns1": found.get("DNS1", ""),
        "dns2": found.get("DNS2", ""),
        "hostname": found.get("Hostname", ""),
        "ssid": found.get("SSID", ""),
        "bssid": found.get("BSSID", ""),
        "prov_enabled": found.get("Prov enabled", "").strip().lower() == "yes",
        "rssi": int(rssi.group(1)) if rssi else None,
        "channel": int(chan.group(1)) if chan else None,
        "wl_mode": modes[1] if len(modes) > 1 else "",
        "status": found.get("Status", ""),
    }


def _parse_scan(text: str) -> list[dict]:
    """Parse passive-scan rows (§5.2 + §12.1 live format incl. the
    `[hidden]` flag tail). Non-row lines (scan banner, prompt, warnings)
    are ignored by the anchored regex."""
    nets: list[dict] = []
    for m in re.finditer(
        r"(?m)^\s*SSID: (.*?) \| Sec: (\S+) \| BSSID: (\S+) \| CH: (\d+) "
        r"\| RSSI: (-?\d+) dBm(.*$)",
        text,
    ):
        tail = m.group(6)
        nets.append({
            "ssid": m.group(1),
            "sec": m.group(2),
            "bssid": m.group(3),
            "ch": int(m.group(4)),
            "rssi": int(m.group(5)),
            "open": "[open]" in tail,
            "vulnerable": "[vulnerable]" in tail,
            "hidden": "[hidden]" in tail,
        })
    return nets


def _parse_bt_scan(text: str) -> list[dict]:
    """Parse BLE scan rows (§5.2 + §12.6.11 indent fix; §12.1 rows are
    two-space indented, names typically '(unknown)')."""
    devs: list[dict] = []
    for m in re.finditer(
        r"(?m)^\s*([0-9A-Fa-f:]{17}) \| (.*?) \| RSSI: (-?\d+) "
        r"\| Type: (Connectable|Non-Connectable)\s*$",
        text,
    ):
        devs.append({
            "mac": m.group(1),
            "name": m.group(2),
            "rssi": int(m.group(3)),
            "type": m.group(4),
        })
    return devs


def _parse_ping(text: str) -> dict:
    """Parse the ICMP statistics report (§5.2 + §12.6.11). On a missing
    stats line, classify the failure via the guard markers (§5.1); the
    firmware prints both report lines together, so the caller's quiescent
    drain guarantees the stats line is present when ok."""
    out: dict = {
        "ok": False, "tx": None, "rx": None, "loss_pct": None,
        "median_ms": None, "error": "",
    }
    m = re.search(
        r"(\d+) packets transmitted,\s*(\d+) received,\s*(\d+)% packet loss, "
        r"time (\d+)\s*ms",
        text,
    )
    if m:
        out["ok"] = True
        out["tx"] = int(m.group(1))
        out["rx"] = int(m.group(2))
        out["loss_pct"] = int(m.group(3))
        out["median_ms"] = int(m.group(4))
    else:
        for marker in (PING_NOTCONN, PING_RESOLVE_FAIL, PING_SESSION_FAIL):
            if marker.decode() in text:
                out["error"] = marker.decode()
                break
    return out


# -- SPI flash (v1.8 source: SpiFlashShell.cpp, UserInputManager.cpp) --
SPI_MENU_MARK = b"=== SPI Flash Shell ==="
DUMP_DONE_MARK = b"SPI Flash Dump: Done."
NO_FLASH = b"No SPI flash detected"
RAW_BYTES_PER_SECOND = 11520.0  # 115200 baud / 8, raw dump bottleneck

RE_FLASH_ID = re.compile(rb"SPI Flash ID: ([0-9A-Fa-f]{2}) ([0-9A-Fa-f]{2}) ([0-9A-Fa-f]{2})")
RE_FLASH_MFR = re.compile(rb"Manufacturer: (.+)")
RE_FLASH_MODEL = re.compile(rb"Model: (.+)")
RE_FLASH_CAP = re.compile(rb"Capacity: (\d+) bytes")
RE_FLASH_MATCH = re.compile(rb"^(0x[0-9A-Fa-f]{1,6}): (.+)$", re.MULTILINE)
RE_SPI_READ = re.compile(rb"SPI Read:\s*\n([0-9A-Fa-f ]+)")

# -- I2C / 1-Wire (v1.8 source: I2cController.cpp, OneWireController.cpp) --
I2C_MARK_CONFIGURED: bytes = b"I2C configured."
# Instruction path prints "I2C Read:\n<hex bytes>" (I2cService::executeByteCode)
I2C_RE_INSTR_READ: re.Pattern = re.compile(rb"I2C Read:\s*\n([0-9A-Fa-f ]+)")
# std::hex without setw: "Found device at 0x5" for sub-0x10 addresses
I2C_MARK_SCAN: re.Pattern = re.compile(rb"Found device at 0x([0-9A-Fa-f]{1,3})")
OW_MARK_CONFIGURED: bytes = b"OneWire configured."
OW_MARK_PRESENT: bytes = b"Device present"
# UART console (Phase 4): 7-prompt config walk + uread/write markers.
UART_MARK_RX_PROMPT: bytes = b"RX GPIO"
UART_MARK_TX_PROMPT: bytes = b"TX GPIO"
UART_MARK_BAUD_PROMPT: bytes = b"Baud rate"
UART_MARK_DATA_PROMPT: bytes = b"Data bits"
UART_MARK_PARITY_PROMPT: bytes = b"Parity"
UART_MARK_STOP_PROMPT: bytes = b"Stop bits"
UART_MARK_INV_PROMPT: bytes = b"Inverted"
UART_MARK_CONFIGURED: bytes = b"UART configured."
UART_MARK_SENT: bytes = b"UART Write: sent"
# uread output: "UART READ: none" or "UART READ: <contiguous hex>".
UART_RE_READ: re.Pattern = re.compile(rb"UART READ: (none|(?:[0-9A-Fa-f]{2})+)")
OW_RE_XFER: re.Pattern = re.compile(rb"1WIRE XFER: ((?:[0-9A-Fa-f]{2} ?)+)")
# temp output: "DS18B20 ROM: 28 11 ... 56 " and "Temperature: 25.00 °C".
OW_RE_TEMP_ROM: re.Pattern = re.compile(
    rb"DS18B20 ROM: ((?:[0-9A-Fa-f]{2} ?)+)"
)
OW_RE_TEMP_VALUE: re.Pattern = re.compile(
    rb"Temperature: (-?[0-9]+(?:\.[0-9]+)?)"
)
OW_RE_TEMP_FAIL: re.Pattern = re.compile(
    rb"OneWire Temp: (No DS18B20 device found|Reset failed(?: before scratchpad read)?|CRC error in scratchpad)"
)

from pathlib import Path



class PSUUnavailableError(RuntimeError):
    """Raised for PSU calls -- this board has no onboard power supply."""


class BitPirateCLIError(RuntimeError):
    """A CLI command returned an error transcript."""

    def __init__(self, message: str, transcript: str = "") -> None:
        super().__init__(message)
        self.transcript = transcript


class BitPirateHardware:
    """Wraps a single ESP32-Bit-Pirate console connection.

    Public API mirrors the upstream BusPirateHardware so the tool/dispatch
    layers compile unchanged; Bit-Pirate-specific methods are marked +.
    """

    def __init__(self, port: str = DEFAULT_PORT, baud: int = CONSOLE_BAUD,
                 i2c_sda: int = 5, i2c_scl: int = 6, i2c_speed: int = 100000,
                 onewire_pin: int = 9, uart_rx: int = 44, uart_tx: int = 43,
                 uart_baud: int = 115200) -> None:
        self.port: str = port
        self.baud: int = baud
        self.serial: serial.Serial | None = None
        self._active_mode: str | None = None
        self._flash_shell_open: bool = False
        # Tier 4: A-side I2C slave session (firmware `slave <addr>` loop).
        self._slave_active: bool = False
        self._slave_addr: int = 0
        self._last_voltage_mv: int = 0
        self._last_current_ma: int = 0
        # Protocol pins/speeds (XIAO env / current rig wiring defaults).
        self.i2c_sda: int = i2c_sda
        self.i2c_scl: int = i2c_scl
        self.i2c_speed: int = i2c_speed
        self.onewire_pin: int = onewire_pin
        self.uart_rx: int = uart_rx
        self.uart_tx: int = uart_tx
        self.uart_baud: int = uart_baud

    # -- lifecycle --

    @classmethod
    def connect(cls, port: str = DEFAULT_PORT) -> "BitPirateHardware":
        obj = cls(port)
        s = serial.Serial(port, CONSOLE_BAUD, timeout=0.2)
        s.reset_input_buffer()
        obj.serial = s
        obj._wake()
        return obj

    @staticmethod
    def list_devices() -> list[dict[str, str]]:
        paths = sorted(glob("/dev/ttyACM*"))
        return [{"path": p, "role": "console"} for p in paths]

    @staticmethod
    def find_terminal_port() -> str | None:
        """Console port (for Phase 4 esptool bridge)."""
        paths = sorted(glob("/dev/ttyACM*"))
        return paths[0] if paths else None

    def _require_serial(self) -> serial.Serial:
        if self.serial is None:
            raise ConnectionError("Not connected. Call connect() first.")
        return self.serial

    def _wake(self) -> bytes:
        """Un-park 'Press any key to start' if present; drain the banner.

        If the firmware is parked inside the SPI flash shell menu (e.g. a
        previously crashed session left the shell open), line commands are
        eaten by the menu prompt, so exit the shell. Note the wake byte
        itself may run the shell's default action (Probe) first."""
        s = self._require_serial()
        s.write(b" \r")
        t = self._read_quiescent(timeout=WAKE_TIMEOUT, quiet=WAKE_QUIET)
        if b"=== SPI Flash Shell ===" in t or b"Enter index (default" in t:
            self._send_line("10")
            t += self._wait_marker(b"Exiting SPI Flash Shell", 10.0)
            self._flash_shell_open = False
        return t

    def _read_quiescent(self, timeout: float, quiet: float) -> bytes:
        s = self._require_serial()
        buf = b""
        deadline = time.monotonic() + timeout
        last = time.monotonic()
        while time.monotonic() < deadline:
            chunk = s.read(4096)
            if chunk:
                buf += chunk
                last = time.monotonic()
            elif not buf:
                break  # nothing arrived at all -- already quiescent
            elif time.monotonic() - last >= quiet:
                break
        return buf

    def _send_line(self, text: str) -> None:
        if len(text) > MAX_LINE_CHARS:
            raise ValueError(
                f"Command line exceeds {MAX_LINE_CHARS} chars (quadratic echo "
                f"limit): {len(text)}"
            )
        self._require_serial().write(text.encode("ascii") + b"\r")

    def _read_until_prompt(self, timeout: float) -> bytes:
        s = self._require_serial()
        buf = b""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            chunk = s.read(4096)
            if chunk:
                buf += chunk
                tail = buf[-PROMPT_TAIL_CHARS:].decode("utf-8", "replace")
                if PROMPT_RE.search(tail):
                    time.sleep(SETTLE)
                    buf += s.read(4096)
                    break
        return buf

    def _wait_text(self, marker: bytes, timeout: float = 8.0) -> bytes:
        """Read console until `marker` appears; return accumulated bytes.

        Same loop shape as _read_until_prompt but keyed on a content marker
        instead of the mode prompt (for config walks that end at the prompt
        only after the answers are sent).
        """
        s = self._require_serial()
        buf = b""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            chunk = s.read(4096)
            if chunk:
                buf += chunk
                if marker in buf:
                    return buf
        return buf

    def _cmd(self, text: str, timeout: float = 6.0) -> bytes:
        self._send_line(text)
        t = self._read_until_prompt(timeout)
        decoded = t.decode("utf-8", "replace")
        for marker in ERROR_MARKERS:
            if marker in t:
                raise BitPirateCLIError(
                    f"CLI error for '{text}': {marker.decode()}", decoded
                )
        return t

    def _set_mode(self, name: str) -> bytes:
        t = self._cmd("mode " + name, timeout=8.0)
        self._active_mode = name
        return t

    def reset_mode(self) -> None:
        self._active_mode = None
        self._flash_shell_open = False

    def _validate_pin(self, pin: int) -> None:
        if not isinstance(pin, int) or isinstance(pin, bool):
            raise ValueError(f"Pin must be an int, got: {pin!r}")
        if pin < 0 or pin > 48:
            raise ValueError(f"Pin must be 0-48, got: {pin}")
        if pin in PROTECTED_PINS:
            raise ValueError(f"Pin {pin} is strapping-protected on this board")

    # -- DIO / GPIO (Phase 1) --

    def _dio(self, subcmd: str, *args: str) -> bytes:
        if self._active_mode != "dio":
            self._set_mode("dio")
        return self._cmd(" ".join([subcmd, *args]))

    def dio_set(self, pin: int, state: str) -> bytes:
        """+  DIO set: state in {I, O, H, L} (input/output/high/low)."""
        self._validate_pin(pin)
        if state not in ("I", "O", "H", "L"):
            raise ValueError(f"state must be I/O/H/L, got: {state}")
        return self._dio("set", str(pin), state)

    def read_pin(self, pin: int) -> int:
        self._validate_pin(pin)
        t = self._dio("read", str(pin))
        m = RE_DIO_READ.search(t)
        if not m:
            raise BitPirateCLIError(
                f"Cannot parse read result for pin {pin}", t.decode("utf-8", "replace")
            )
        return int(m.group(2))

    def set_pin_output(self, pin: int, high: bool) -> None:
        self._validate_pin(pin)
        self._dio("set", str(pin), "H" if high else "L")

    def configure_pin_input(self, pin: int) -> None:
        self._validate_pin(pin)
        self._dio("set", str(pin), "I")

    def release_pin(self, pin: int) -> None:
        self._validate_pin(pin)
        self._dio("set", str(pin), "I")

    def pulse_pin(self, pin: int, duration_us: int) -> None:
        """+  DIO pulse: inverse pulse (drives opposite level) for duration_us."""
        self._validate_pin(pin)
        self._dio("pulse", str(pin), str(int(duration_us)))

    def toggle_pin(self, pin: int, duration_ms: int) -> None:
        """+  DIO toggle: repeat H/L for duration_ms."""
        self._validate_pin(pin)
        self._dio("toggle", str(pin), str(int(duration_ms)))

    def pull_up(self, pin: int) -> dict:
        """+  DIO pullup: enable pull-up on pin (Tier 3)."""
        self._validate_pin(pin)
        t = self._dio("pullup", str(pin))
        m = RE_DIO_PULLUP.search(t)
        if not m:
            raise BitPirateCLIError(
                f"Cannot parse pullup result for pin {pin}", t.decode("utf-8", "replace")
            )
        return {"pin": int(m.group(1))}

    def pull_down(self, pin: int) -> dict:
        """+  DIO pulldown: enable pull-down on pin (Tier 3)."""
        self._validate_pin(pin)
        t = self._dio("pulldown", str(pin))
        m = RE_DIO_PULLDOWN.search(t)
        if not m:
            raise BitPirateCLIError(
                f"Cannot parse pulldown result for pin {pin}", t.decode("utf-8", "replace")
            )
        return {"pin": int(m.group(1))}

    def pwm(self, pin: int, freq_hz: int, duty_pct: int) -> dict:
        """+  DIO pwm: start PWM on pin (freq Hz, duty %). Bounded when all
        args are supplied (else the firmware prompts interactively)."""
        self._validate_pin(pin)
        freq = int(freq_hz)
        duty = int(duty_pct)
        if freq < 1:
            raise ValueError(f"freq_hz must be >= 1, got: {freq}")
        if not 1 <= duty <= 100:
            raise ValueError(f"duty_pct must be 1..100, got: {duty}")
        t = self._dio("pwm", str(pin), str(freq), str(duty))
        m = RE_DIO_PWM.search(t)
        if not m:
            raise BitPirateCLIError(
                f"Cannot parse pwm result for pin {pin}", t.decode("utf-8", "replace")
            )
        return {"pin": int(m.group(1)), "freq_hz": int(m.group(2)), "duty_pct": int(m.group(3))}

    def pwm_stop(self, pin: int) -> dict:
        """+  DIO reset: stop any PWM on pin + set to INPUT (no pull)."""
        self._validate_pin(pin)
        t = self._dio("reset", str(pin))
        m = RE_DIO_RESET.search(t)
        if not m:
            raise BitPirateCLIError(
                f"Cannot parse pwm_stop result for pin {pin}", t.decode("utf-8", "replace")
            )
        return {"pin": int(m.group(1))}

    def servo(self, pin: int, angle: int) -> dict:
        """+  DIO servo: 50 Hz servo PWM (angle 0-180 -> 1-2 ms pulse).
        Stop with pwm_stop() (firmware `reset <pin>`)."""
        self._validate_pin(pin)
        a = int(angle)
        if not 0 <= a <= 180:
            raise ValueError(f"angle must be 0-180, got: {angle!r}")
        t = self._dio("servo", str(pin), str(a))
        m = RE_DIO_SERVO.search(t)
        if not m:
            raise BitPirateCLIError(
                f"Cannot parse servo result for pin {pin}", t.decode("utf-8", "replace")
            )
        return {"pin": int(m.group(1)), "angle": int(m.group(2))}

    def i2c_ping(self, addr: int) -> dict:
        """Ping a 7-bit I2C address (single ACK/NACK probe, read-only)."""
        if not isinstance(addr, int) or isinstance(addr, bool) or not 0x08 <= addr <= 0x77:
            raise ValueError(f"addr must be 0x08-0x77, got: {addr!r}")
        self._ensure_i2c()
        t = self._cmd(f"ping 0x{addr:02X}")
        m = RE_I2C_PING.search(t)
        if not m:
            raise BitPirateCLIError(
                f"Cannot parse ping result for 0x{addr:02X}", t.decode("utf-8", "replace")
            )
        return {"addr": addr, "ack": m.group(2) == b"ACK received"}

    def open_i2c_slave(self, addr: int) -> dict:
        """Enter A-side I2C slave mode at 7-bit `addr` (firmware `slave <addr>`).

        The firmware blocks in a slave loop until ENTER, so this does NOT
        use _cmd(): it sends the command, waits for the 'Listening' line,
        and marks the session active. Use close_i2c_slave() to exit (it
        returns the buffered slave log). No other A commands may run while
        the slave loop is active.
        """
        if not isinstance(addr, int) or isinstance(addr, bool) or not 0x08 <= addr <= 0x77:
            raise ValueError(f"addr must be 0x08-0x77, got: {addr!r}")
        if self._slave_active:
            raise BitPirateCLIError("I2C slave already active")
        self._ensure_i2c()
        self._send_line(f"slave 0x{addr:02X}")
        t = self._wait_text(b"I2C Slave: Listening", 5.0)
        if not RE_I2C_SLAVE_LISTEN.search(t):
            raise BitPirateCLIError(
                "Cannot parse slave listen line", t.decode("utf-8", "replace")
            )
        self._slave_active = True
        self._slave_addr = addr
        return {"addr": addr}

    def i2c_slave_log(self) -> dict:
        """Snapshot A's I2C slave log while the slave session is active.

        Sends a probe char (A echoes it) and returns the slave-loop output
        captured in the window (log lines appear on the console as they
        happen; nothing else is sent to A).
        """
        if not self._slave_active:
            raise BitPirateCLIError("No I2C slave session active")
        s = self._require_serial()
        s.write(b" ")
        t = self._read_until_prompt(2.0)
        return {"entries": _parse_slave_log(t)}

    def close_i2c_slave(self) -> dict:
        """Exit A's I2C slave mode (ENTER) and return the buffered slave log."""
        if not self._slave_active:
            raise BitPirateCLIError("No I2C slave session active")
        s = self._require_serial()
        s.write(b"\r")
        t = self._read_until_prompt(5.0)
        if not RE_I2C_SLAVE_STOP.search(t):
            raise BitPirateCLIError(
                "Slave loop did not stop (no 'Stopped by user')",
                t.decode("utf-8", "replace"),
            )
        entries = _parse_slave_log(t)
        addr = self._slave_addr
        self._slave_active = False
        self._slave_addr = 0
        return {"addr": addr, "entries": entries}

    def measure_pin(self, pin: int, duration_ms: int = 2000) -> dict:
        """+  DIO measure: edge counter + approximate frequency (signal
        activity detector -- the verify_connection backend)."""
        self._validate_pin(pin)
        dur = min(int(duration_ms), 5000)
        t = self._dio("measure", str(pin), str(dur))
        r = RE_MEASURE_RISING.search(t)
        f = RE_MEASURE_FALLING.search(t)
        q = RE_MEASURE_FREQ.search(t)
        if not (r and f and q):
            raise BitPirateCLIError(
                f"Cannot parse measure result for pin {pin}",
                t.decode("utf-8", "replace"),
            )
        return {
            "rising": int(r.group(1)),
            "falling": int(f.group(1)),
            "frequency_hz": float(q.group(1)),
        }

    def get_pin_voltages(self) -> list[int] | None:
        """No per-pin ADC voltage on this board (DIO measure is an edge
        detector). Return None per upstream contract."""
        return None

    # -- Phase 5: scope / measure (PinAnalyzer, I2C SCL freq, logic capture) --

    def _util(self, text: str, timeout: float) -> bytes:
        """Global utility command (wizreport/logiccap). These are global roots
        (handled by UtilityController in any mode); ensure a clean DIO base
        mode first so the pin is not mid-protocol."""
        if self._active_mode != "dio":
            self._set_mode("dio")
        return self._cmd(text, timeout)

    def analyze_pin(self, pin: int, duration_ms: int = 2000) -> dict:
        """Full PinAnalyzer report (edges, duty, freq, jitter, classified
        guess) via the bounded `wizreport <gpio> [ms]` command."""
        self._validate_pin(pin)
        dur = max(100, min(int(duration_ms), 8000))
        t = self._util(f"wizreport {pin} {dur}", timeout=(dur / 1000.0) + 6.0)
        txt = t.decode("utf-8", "replace")
        top = RE_WIZ_TOP.search(t)
        if not top:
            raise BitPirateCLIError(f"Cannot parse wizreport for pin {pin}", txt)
        hz = RE_WIZ_HZ.search(t)
        tech = RE_WIZ_TECH.search(t)
        return {
            "pin": pin,
            "duration_ms": dur,
            "top1_kind": top.group(1).decode("utf-8", "replace"),
            "top1_confidence_pct": int(top.group(2)),
            "approx_hz": float(hz.group(1)) if hz else 0.0,
            "duty_pct": int(hz.group(2)) if hz else (int(tech.group(2)) if tech else 0),
            "edges_per_sec": int(tech.group(1)) if tech else 0,
            "jitter_pct": int(tech.group(3)) if tech else 0,
            "raw": txt,
        }

    def capture_logic(self, pin: int, samples: int = 256, delay_us: int = 100) -> dict:
        """Logic waveform capture as hex levels via
        `logiccap <gpio> <samples> [delay_us]` (one hex char per 4 samples)."""
        self._validate_pin(pin)
        n = max(8, min(int(samples), 1024))
        d = max(1, min(int(delay_us), 10000))
        t = self._util(f"logiccap {pin} {n} {d}", timeout=8.0)
        m = RE_LOGICCAP.search(t)
        if not m:
            raise BitPirateCLIError(
                f"Cannot parse logiccap for pin {pin}", t.decode("utf-8", "replace")
            )
        hexstr = m.group(2).decode("ascii")
        levels: list[int] = []
        for ch in hexstr:
            v = int(ch, 16)
            levels += [(v >> 3) & 1, (v >> 2) & 1, (v >> 1) & 1, v & 1]
        return {
            "pin": pin,
            "samples": int(m.group(1)),
            "delay_us": d,
            "hex": hexstr,
            "levels": levels,
            "raw": t.decode("utf-8", "replace"),
        }

    def i2c_frequency(self, duration_ms: int = 2000, scl_pin: int | None = None) -> dict:
        """I2C SCL clock frequency via the bounded `freqms <ms>` command.

        scl_pin: optionally reconfigure the I2C SCL pin before measuring (e.g.
        to a pin carrying an external clock), then restore the prior SCL pin.
        """
        dur = max(50, min(int(duration_ms), 10000))
        prev_scl = self.i2c_scl
        try:
            if scl_pin is not None:
                self._validate_pin(scl_pin)
                self.i2c_scl = scl_pin
                self.configure_i2c(self.i2c_speed)
            else:
                self._ensure_i2c()
            t = self._cmd(f"freqms {dur}", timeout=(dur / 1000.0) + 8.0)
        finally:
            if scl_pin is not None:
                self.i2c_scl = prev_scl
                self.configure_i2c(self.i2c_speed)
        freq = RE_FREQ_KHZ.search(t)
        if not freq:
            raise BitPirateCLIError(
                "Cannot parse freqms result", t.decode("utf-8", "replace")
            )
        period = RE_FREQ_PERIOD.search(t)
        low = RE_FREQ_LOW.search(t)
        high = RE_FREQ_HIGH.search(t)
        cycles = RE_FREQ_CYCLES.search(t)
        return {
            "frequency_hz": float(freq.group(1)) * 1000.0,
            "period_us": float(period.group(1)) if period else 0.0,
            "low_us": float(low.group(1)) if low else 0.0,
            "high_us": float(high.group(1)) if high else 0.0,
            "accepted_cycles": int(cycles.group(1)) if cycles else 0,
            "captured_cycles": int(cycles.group(2)) if cycles else 0,
            "reliable": True,
            "raw": t.decode("utf-8", "replace"),
        }

    # -- SPI / flash (Phase 2) --

    def _wait_marker(self, marker: bytes, timeout: float) -> bytes:
        """Read console until `marker` appears; return all bytes read.

        Shell flows do not end at a mode prompt, so marker-based reads are
        used instead of _read_until_prompt.
        """
        s = self._require_serial()
        buf = b""
        window = b""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            chunk = s.read(4096)
            if not chunk:
                continue
            buf += chunk
            window += chunk
            if marker in window:
                return buf
            if len(window) > len(marker) - 1:
                window = window[-(len(marker) - 1):]
        raise BitPirateCLIError(
            f"Timed out after {timeout:.0f}s waiting for {marker[:40]!r}",
            buf.decode("utf-8", "replace")[-4000:],
        )

    def _spi(self, subcmd: str, *args: str) -> bytes:
        if self._flash_shell_open:
            # Instruction lines dispatch in SPI mode, NOT inside the shell's
            # menu loop (the menu would eat the line: "Invalid number").
            self._flash_exit()
        if self._active_mode != "spi":
            self._set_mode("spi")
        return self._cmd(" ".join([subcmd, *args]))

    def _flash_enter(self, timeout: float = 10.0) -> None:
        if self._flash_shell_open:
            return
        if self._active_mode != "spi":
            self._set_mode("spi")
        self._send_line("flash")
        self._wait_marker(SPI_MENU_MARK, timeout)
        self._flash_shell_open = True

    def _flash_exit(self, timeout: float = 10.0) -> bytes:
        if not self._flash_shell_open:
            return b""
        self._send_line("10")
        t = self._wait_marker(b"Exiting SPI Flash Shell", timeout)
        self._flash_shell_open = False
        return t

    def _flash_menu(self, idx: int, timeout: float) -> bytes:
        """Pick a shell action; read until the shell reprints its menu."""
        self._send_line(str(idx))
        return self._wait_marker(SPI_MENU_MARK, timeout)

    def spi_config(
        self,
        mosi: int,
        miso: int,
        sclk: int,
        cs: int,
        freq_mhz: int,
        wp: int = -1,
        hold: int = -1,
        timeout: float = 15.0,
    ) -> bytes:
        """Drive the 7-prompt config sequence (NVS-persisted by firmware)."""
        for p in (mosi, miso, sclk, cs):
            self._validate_pin(p)
        for p in (wp, hold):
            if p >= 0:
                self._validate_pin(p)
        if not 1 <= int(freq_mhz) <= 80:
            raise ValueError(f"freq_mhz must be 1-80, got: {freq_mhz}")
        if self._active_mode != "spi":
            self._set_mode("spi")
        self._send_line("config")
        for label, val in (("MOSI", mosi), ("MISO", miso), ("SCLK", sclk), ("CS", cs)):
            self._wait_marker((label + " GPIO [").encode(), timeout)
            self._send_line(str(int(val)))
        self._wait_marker(b"Frequency (MHz) [", timeout)
        self._send_line(str(int(freq_mhz)))
        self._wait_marker(b"Use WP or HOLD ? [", timeout)
        if wp >= 0 or hold >= 0:
            self._send_line("y")
            self._wait_marker(b"WP GPIO [", timeout)
            self._send_line(str(wp))
            self._wait_marker(b"HOLD GPIO [", timeout)
            self._send_line(str(hold))
        else:
            self._send_line("n")
        return self._wait_marker(b"SPI configured.", timeout)

    def spi_flash_probe(self, timeout: float = 15.0) -> dict:
        self._flash_enter()
        t = self._flash_menu(1, timeout)
        out: dict = {
            "present": False, "id": None, "manufacturer": None,
            "model": None, "capacity_bytes": None,
        }
        m = RE_FLASH_ID.search(t)
        if m:
            out["id"] = " ".join(g.decode().upper() for g in m.groups())
            out["present"] = m.group(1) not in (b"00", b"FF")
        if NO_FLASH in t:
            out["present"] = False
        mm = RE_FLASH_MFR.search(t)
        if mm:
            out["manufacturer"] = mm.group(1).decode().strip()
        mm = RE_FLASH_MODEL.search(t)
        if mm:
            out["model"] = mm.group(1).decode().strip()
        c = RE_FLASH_CAP.search(t)
        if c:
            out["capacity_bytes"] = int(c.group(1))
        return out

    def spi_flash_analyze(self, timeout: float = 600.0) -> str:
        """On-device BinaryAnalyzer: secrets, file signatures, summary."""
        self._flash_enter()
        t = self._flash_menu(2, timeout)
        return t.decode("utf-8", "replace")

    def spi_flash_search(self, pattern: str, timeout: float = 600.0) -> dict:
        if not 1 <= len(pattern) <= 32:
            raise ValueError(f"pattern must be 1-32 bytes, got {len(pattern)}")
        self._flash_enter()
        self._send_line("3")
        self._wait_marker(b"Enter string search pattern: ", timeout)
        self._send_line(pattern)
        t = self._wait_marker(b"Search complete.", timeout)
        matches = [
            {"address": a.decode(), "context": c.decode()}
            for a, c in RE_FLASH_MATCH.findall(t)
        ]
        return {
            "pattern": pattern,
            "matches": matches,
            "transcript": t.decode("utf-8", "replace"),
        }

    def spi_flash_strings(self, min_length: int = 10, timeout: float = 600.0) -> str:
        if not 2 <= int(min_length) <= 255:
            raise ValueError(f"min_length must be 2-255, got: {min_length}")
        self._flash_enter()
        self._send_line("4")
        self._wait_marker(b"Min. length of the strings: [", timeout)
        self._send_line(str(int(min_length)))
        t = self._wait_marker(b"SPI Flash: String extraction complete.", timeout)
        return t.decode("utf-8", "replace")

    def spi_flash_read(self, address: int, length: int, timeout: float = 120.0) -> str:
        if not (0 <= address < 0x10000000):
            raise ValueError(f"address must be 0-0xFFFFFF, got: {address:#x}")
        if not (0 < length <= 0x10000):
            raise ValueError(f"length must be 1-0x10000, got: {length}")
        self._flash_enter()
        self._send_line("5")
        self._wait_marker(b"Start address (dec or 0x hex) [", timeout)
        self._send_line(f"0x{address:X}")
        self._wait_marker(b"Number of bytes to read (dec or 0x hex) [", timeout)
        self._send_line(f"0x{length:X}")
        t = self._wait_marker(SPI_MENU_MARK, timeout)
        return t.decode("utf-8", "replace")

    @staticmethod
    def _dump_timeout(capacity_bytes: int) -> float:
        """Raw dump is serial-bottlenecked (~11520 B/s at 115200 baud)."""
        if capacity_bytes > 0:
            return max(120.0, capacity_bytes / RAW_BYTES_PER_SECOND + 120.0)
        return 1800.0

    def spi_flash_dump_raw(
        self,
        output_path: str,
        capacity_bytes: int = 0,
        timeout: float | None = None,
    ) -> dict:
        """Dump RAW (menu 8): raw bytes streamed over the console."""
        if timeout is None:
            timeout = self._dump_timeout(capacity_bytes)
        self._flash_enter()
        self._send_line("8")
        self._wait_marker(b"The raw mode is for python scripting, Continue? [", timeout)
        self._send_line("y")
        t = self._wait_marker(DUMP_DONE_MARK, timeout)
        raw = t[: t.rfind(DUMP_DONE_MARK)]
        if raw.endswith(b"\n"):
            raw = raw[:-1]
        out = Path(output_path)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(raw)
        return {"path": str(out), "size": len(raw)}

    def spi_flash_write(
        self,
        address: int,
        data_hex: str | None = None,
        ascii_string: str | None = None,
        auto_erase: bool = True,
        timeout: float = 60.0,
    ) -> str:
        if (data_hex is None) == (ascii_string is None):
            raise ValueError("Provide exactly one of data_hex or ascii_string")
        if data_hex is not None and not data_hex.replace(" ", "").strip():
            raise ValueError("data_hex is empty")
        if data_hex is None:
            assert ascii_string is not None
            data = ascii_string.encode()
        else:
            data = bytes.fromhex(data_hex.replace(" ", ""))
        if not data:
            raise ValueError("empty write data")
        if not (0 <= address < 0x10000000):
            raise ValueError(f"address must be 0-0xFFFFFF, got: {address:#x}")
        self._flash_enter()
        self._send_line("6")
        self._wait_marker(b"Start address (dec or 0x hex) [", timeout)
        self._send_line(f"0x{address:X}")
        self._wait_marker(b"Write an ASCII string? [", timeout)
        if ascii_string is not None:
            self._send_line("y")
            self._wait_marker(b"Enter ASCII string (supports", timeout)
            self._send_line(ascii_string)
        else:
            self._send_line("n")
            self._wait_marker(b"Enter byte values (e.g., 01 A5 FF", timeout)
            self._send_line(" ".join(f"{b:02X}" for b in data))
        self._wait_marker(b"Automatically erase affected blocks", timeout)
        self._send_line("y" if auto_erase else "n")
        self._wait_marker(b"SPI Flash Write: Confirm write operation? [", timeout)
        self._send_line("y")
        t = self._wait_marker(b"SPI Flash Write: Complete.", timeout)
        return t.decode("utf-8", "replace")

    def spi_flash_erase(self, timeout: float = 1800.0) -> str:
        """Erase ENTIRE chip (menu 9). Destructive."""
        self._flash_enter()
        self._send_line("9")
        self._wait_marker(b"SPI Flash Erase: Erase entire flash memory? [", timeout)
        self._send_line("y")
        t = self._wait_marker(b"SPI Flash Erase: Complete.", timeout)
        return t.decode("utf-8", "replace")

    def spi_instruction(self, instruction: str, timeout: float = 15.0) -> bytes:
        """BP6-style instruction syntax, e.g. '[0x9F r:3]' (JEDEC read)."""
        if not 3 <= len(instruction) <= MAX_LINE_CHARS:
            raise ValueError(
                f"instruction must be 3-{MAX_LINE_CHARS} chars, got {len(instruction)}"
            )
        t = self._spi(instruction)
        m = RE_SPI_READ.search(t)
        if not m:
            return b""  # write-only / no read-back
        return bytes.fromhex(" ".join(m.group(1).decode().split()))

    # -- PSU (absent on this board) --

    def set_voltage(self, voltage_v: float, current_limit_ma: int) -> bool:
        raise PSUUnavailableError(
            "This board has no onboard power supply (bare ESP32-S3 devkit). "
            "Power the target from the bench supply."
        )

    def set_power(self, enable: bool) -> bool:
        raise PSUUnavailableError(
            "This board has no onboard power supply (bare ESP32-S3 devkit). "
            "Power the target from the bench supply."
        )

    # -- UART (Phase 4) --

    def _ensure_uart(self) -> None:
        """Ensure UART console mode is live; never re-walk an active session.

        Unlike _ensure_i2c (which re-walks on every transfer), a UART
        reconfigure (UartService::configure -> _serial->end()) flushes the
        RX buffer, so read() would lose the very bytes it is polling for.
        The mode-entry walk already left the UART service configured.
        """
        if self._active_mode != "uart":
            self.configure_uart(self.uart_baud)

    def configure_uart(self, speed: int = 115200, data_bits: int = 8,
                       parity: bool = False, stop_bits: int = 1,
                       rx_pin: int | None = None, tx_pin: int | None = None) -> None:
        """Enter (or reconfigure) UART console mode.

        The firmware auto-walks a 7-prompt config walk (RX GPIO, TX GPIO,
        Baud rate, Data bits, Parity, Stop bits, Inverted) on every mode
        entry and on every explicit `config`. The rig wiring is 8N1, so
        other combinations are rejected instead of walked.
        """
        if not isinstance(speed, int) or isinstance(speed, bool) or not 100 <= speed <= 921600:
            raise ValueError(f"speed must be 100-921600 baud, got: {speed}")
        if data_bits != 8 or parity or stop_bits != 1:
            raise ValueError("console-backed UART is 8N1 only (rig wiring)")
        if rx_pin is not None:
            self._validate_pin(rx_pin)
            self.uart_rx = rx_pin
        if tx_pin is not None:
            self._validate_pin(tx_pin)
            self.uart_tx = tx_pin
        self.uart_baud = speed
        if self._active_mode == "uart":
            self._send_line("config")
        else:
            self._send_line("mode uart")
        t = self._wait_text(UART_MARK_RX_PROMPT, 6.0)
        if UART_MARK_RX_PROMPT in t:
            self._send_line(str(self.uart_rx))
            t += self._wait_text(UART_MARK_TX_PROMPT, 4.0)
            self._send_line(str(self.uart_tx))
            t += self._wait_text(UART_MARK_BAUD_PROMPT, 4.0)
            self._send_line(str(self.uart_baud))
            t += self._wait_text(UART_MARK_DATA_PROMPT, 4.0)
            self._send_line("8")
            t += self._wait_text(UART_MARK_PARITY_PROMPT, 4.0)
            self._send_line("N")
            t += self._wait_text(UART_MARK_STOP_PROMPT, 4.0)
            self._send_line("1")
            t += self._wait_text(UART_MARK_INV_PROMPT, 4.0)
            self._send_line("n")
            t += self._wait_text(UART_MARK_CONFIGURED, 10.0)
        else:
            # Walk skipped (re-entering a mode already configured): resync
            # on the mode prompt and confirm the mode is live.
            t += self._read_until_prompt(6.0)
        if UART_MARK_CONFIGURED not in t and not PROMPT_RE.search(
            t[-PROMPT_TAIL_CHARS:].decode("utf-8", "replace")
        ):
            raise BitPirateCLIError(
                "UART mode entry not confirmed (no config walk, no prompt)",
                t.decode("utf-8", "replace"),
            )
        self._active_mode = "uart"

    def read(self) -> bytes:
        """Drain UART RX bytes received since the previous read().

        Console-backed via the `uread` command (UartController::handleUread):
        a bounded read (up to 256 bytes within 150 ms) printed as contiguous
        hex ("UART READ: <hex>" or "UART READ: none"). `uread` deliberately
        skips ensureConfigured(): a reconfigure (_serial->end()) would
        flush the RX buffer and drop the very bytes being read.
        """
        self._ensure_uart()
        t = self._cmd("uread 256 150", timeout=5.0)
        m = UART_RE_READ.search(t)
        if not m:
            raise BitPirateCLIError(
                "Cannot parse uread result", t.decode("utf-8", "replace")
            )
        g = m.group(1)
        if g == b"none":
            return b""
        return bytes.fromhex(g.decode("ascii"))

    def write(self, data: bytes) -> None:
        """Send raw bytes over the UART port via `write hex{...}`.

        The payload is hex-encoded (binary-safe, no text-escape ambiguity).
        Console lines are capped at MAX_LINE_CHARS, so payloads are sent in
        ~75-byte chunks; each chunk's handleWrite reconfigures first
        (flushing stale RX) and confirms "UART Write: sent N bytes".
        """
        if not isinstance(data, (bytes, bytearray)):
            raise ValueError(f"write() requires bytes, got: {type(data).__name__}")
        payload = bytes(data)
        if len(payload) == 0:
            raise ValueError("write() requires a non-empty payload")
        self._ensure_uart()
        # "write hex{" + N*3 + "}" must stay <= MAX_LINE_CHARS.
        chunk = max(1, (MAX_LINE_CHARS - len("write hex{}")) // 3)
        for i in range(0, len(payload), chunk):
            part = payload[i:i + chunk]
            line = "write hex{" + " ".join(f"{b:02X}" for b in part) + "}"
            t = self._cmd(line, timeout=10.0)
            if UART_MARK_SENT not in t:
                raise BitPirateCLIError(
                    "UART write did not confirm", t.decode("utf-8", "replace")
                )

    # -- I2C (Phase 3) --

    def _ensure_i2c(self) -> None:
        """Enter I2C console mode (with config walk) if not already in it."""
        if self._active_mode != "i2c":
            self.configure_i2c(self.i2c_speed)

    def configure_i2c(self, speed: int = 400000, clock_stretch: bool = False,
                      voltage_mv: int | None = None,
                      current_ma: int | None = None) -> None:
        """Enter (or reconfigure) I2C console mode.

        voltage_mv/current_ma: no-op (this board has no PSU). clock_stretch:
        no-op (no console knob). Pins come from the constructor defaults
        (rig wiring); the firmware auto-walks the SDA/SCL/Frequency prompts
        on every mode entry (releaseMode -> ensureReleased resets its
        configured flag) or on an explicit `config`.
        """
        if not isinstance(speed, int) or isinstance(speed, bool) or not 1000 <= speed <= 4000000:
            raise ValueError(f"speed must be 1000-4000000 Hz, got: {speed}")
        self.i2c_speed = speed
        if self._active_mode == "i2c":
            self._send_line("config")
        else:
            self._send_line("mode i2c")
        t = self._wait_text(b"SDA GPIO", 6.0)
        if b"SDA GPIO" in t:
            self._send_line(str(self.i2c_sda))
            t += self._wait_text(b"SCL GPIO", 6.0)
            self._send_line(str(self.i2c_scl))
            t += self._wait_text(b"Frequency", 6.0)
            self._send_line(str(speed))
            t += self._wait_text(I2C_MARK_CONFIGURED, 10.0)
        else:
            # Walk skipped: firmware re-entry returns the prompt immediately
            # when NVS already holds an I2C config (owner refactor; the
            # pre-refactor firmware walked on EVERY entry). The driver's pins
            # may differ from the NVS values (e.g. measure_frequency with
            # scl_pin=44) — force an explicit `config` walk so the applied
            # config is deterministic (same escalation as the in-mode
            # reconfigure path above). If the forced walk still doesn't
            # appear, fall through to the prompt check below.
            # NOTE: configure_uart() has the same latent skip for mismatched
            # pins; UART NVS currently matches the driver defaults, so it is
            # left alone until a failure proves the need.
            t += self._read_until_prompt(6.0)
            self._send_line("config")
            t += self._wait_text(b"SDA GPIO", 6.0)
            if b"SDA GPIO" in t:
                self._send_line(str(self.i2c_sda))
                t += self._wait_text(b"SCL GPIO", 6.0)
                self._send_line(str(self.i2c_scl))
                t += self._wait_text(b"Frequency", 6.0)
                self._send_line(str(speed))
                t += self._wait_text(I2C_MARK_CONFIGURED, 10.0)
        if I2C_MARK_CONFIGURED not in t and not PROMPT_RE.search(
            t[-PROMPT_TAIL_CHARS:].decode("utf-8", "replace")
        ):
            raise BitPirateCLIError(
                "I2C mode entry not confirmed (no config walk, no prompt)",
                t.decode("utf-8", "replace"),
            )
        self._active_mode = "i2c"

    def i2c_transfer(self, write_data: list[int], read_bytes: int = 0) -> bytes:
        """One I2C transaction: write bytes, then (optionally) read.

        write_data[0] is the raw 8-bit slave address (tools send
        (addr_7bit << 1) & 0xFE); the remaining bytes are written as one
        register-pointer + payload stream. read_bytes > 0 performs a
        repeated-start burst read of that many bytes.

        Console-backed via the bracket-instruction syntax
        (I2cController::handleInstruction -> I2cService::executeByteCode):
        [0x<addr7> <w1> ... <wN> r:<count>] = START, writes, READ count,
        STOP. One console round-trip per transaction; the read result is
        printed as "I2C Read:\\n<hex bytes>" (empty on NACK).
        """
        if not isinstance(read_bytes, int) or isinstance(read_bytes, bool) or read_bytes < 0:
            raise ValueError(f"read_bytes must be an int >= 0, got: {read_bytes!r}")
        if not write_data:
            raise ValueError("write_data must contain at least the slave address byte")
        for b in write_data:
            if not isinstance(b, int) or isinstance(b, bool) or not 0 <= b <= 0xFF:
                raise ValueError(f"write_data bytes must be ints 0-255, got: {b!r}")
        if read_bytes == 0 and len(write_data) < 2:
            return b""  # address only: nothing to write
        self._ensure_i2c()
        tokens = [f"0x{write_data[0] >> 1:02X}"]
        tokens += [f"0x{b:02X}" for b in write_data[1:]]
        if read_bytes > 0:
            tokens.append(f"r:{read_bytes}")
        t = self._cmd("[" + " ".join(tokens) + "]", 8.0)
        if read_bytes == 0:
            return b""
        m = I2C_RE_INSTR_READ.search(t)
        if not m:
            return b""  # device NACKed: no result line printed
        return bytes.fromhex(" ".join(m.group(1).decode().split()))

    def i2c_scan(self, start_addr: int = 0x00, end_addr: int = 0x7F) -> list[int]:
        """Scan 7-bit addresses; returns RAW 8-bit addresses (<<1 shifted).

        The console `scan` probes every address without needing input
        (SerialTerminalInput::readChar is non-blocking: empty input
        continues the sweep), so it runs to completion on its own.
        """
        self._ensure_i2c()
        t = self._cmd("scan", timeout=30.0)
        found = [int(m, 16) for m in I2C_MARK_SCAN.findall(t)]
        return sorted(a << 1 for a in found if start_addr <= a <= end_addr)

    # -- 1-Wire (Phase 3) --

    def _ensure_1wire(self) -> None:
        """Enter 1-Wire console mode (with config walk) if not already in it."""
        if self._active_mode != "1wire":
            self.configure_1wire()

    def configure_1wire(self, voltage_mv: int | None = None,
                        current_ma: int | None = None) -> None:
        """Enter (or reconfigure) 1-Wire console mode.

        voltage_mv/current_ma: no-op (no PSU). The firmware walks the
        "Data GPIO" prompt only on the FIRST entry after boot (the OneWire
        controller is not released on mode exit, so its configured flag
        persists); later entries skip straight to the prompt.
        """
        if self._active_mode == "1wire":
            self._send_line("config")
        else:
            self._send_line("mode 1wire")
        t = self._wait_text(b"Data GPIO", 6.0)
        if b"Data GPIO" in t:
            self._send_line(str(self.onewire_pin))
            t += self._wait_text(OW_MARK_CONFIGURED, 10.0)
        else:
            # Walk skipped: resync on the mode prompt.
            t += self._read_until_prompt(6.0)
        if OW_MARK_CONFIGURED not in t and not PROMPT_RE.search(
            t[-PROMPT_TAIL_CHARS:].decode("utf-8", "replace")
        ):
            raise BitPirateCLIError(
                "1-Wire mode entry not confirmed (no config walk, no prompt)",
                t.decode("utf-8", "replace"),
            )
        self._active_mode = "1wire"

    def onewire_reset(self) -> bool:
        """Reset the 1-Wire bus and report presence (console `ping`)."""
        self._ensure_1wire()
        t = self._cmd("ping", 8.0)
        return OW_MARK_PRESENT in t

    def onewire_transfer(self, write_data: list[int], read_bytes: int = 0) -> bytes:
        """One 1-Wire transaction: reset, write bytes, read (console `xfer`).

        write_data: command bytes to master-write after the reset (e.g.
        [0x33] for read-ROM); read_bytes: bytes to read after the writes.
        """
        if not isinstance(read_bytes, int) or isinstance(read_bytes, bool) or read_bytes < 0:
            raise ValueError(f"read_bytes must be an int >= 0, got: {read_bytes!r}")
        for b in write_data:
            if not isinstance(b, int) or isinstance(b, bool) or not 0 <= b <= 0xFF:
                raise ValueError(f"write_data bytes must be ints 0-255, got: {b!r}")
        self._ensure_1wire()
        hex_part = " ".join(f"0x{b:02X}" for b in write_data)
        cmd = f"xfer {read_bytes}" + (f" {hex_part}" if hex_part else "")
        t = self._cmd(cmd, 15.0)
        if b"no device" in t or read_bytes == 0:
            return b""
        m = OW_RE_XFER.search(t)
        if not m:
            raise BitPirateCLIError(
                "Cannot parse 1-Wire xfer result", t.decode("utf-8", "replace")
            )
        return bytes.fromhex(" ".join(m.group(1).decode().split()))

    def onewire_temp(self) -> dict:
        """Run the console `temp`: ROM search for a 0x28 (DS18B20) family
        device, trigger a conversion (0x44), read the 9-byte scratchpad
        (0xBE) and verify its CRC.

        Returns {"rom": <compact hex, e.g. "2811223344556656">,
        "temp_c": float}. Raises BitPirateCLIError with A's failure line
        when no device answers or the CRC check fails.
        """
        self._ensure_1wire()
        t = self._cmd("temp", 15.0)
        m_t = OW_RE_TEMP_VALUE.search(t)
        if not m_t:
            m_e = OW_RE_TEMP_FAIL.search(t)
            reason = (
                m_e.group(1).decode() if m_e else "no Temperature: line"
            )
            raise BitPirateCLIError(
                f"OneWire temp failed: {reason}",
                t.decode("utf-8", "replace"),
            )
        m_rom = OW_RE_TEMP_ROM.search(t)
        rom = (
            m_rom.group(1).decode().replace(" ", "").upper()
            if m_rom
            else None
        )
        return {"rom": rom, "temp_c": float(m_t.group(1))}

    def onewire_write_spad(self, data: bytes) -> bool:
        """Run the console `write sp <8 bytes>`: 0x0F + 8 write slots, then
        readback + CRC verification (up to 8 firmware attempts).

        Returns True on "Scratchpad write successful.", raises
        BitPirateCLIError otherwise.
        """
        if len(data) != 8:
            raise ValueError(
                f"spad must be exactly 8 bytes, got {len(data)}"
            )
        self._ensure_1wire()
        hex_part = " ".join(f"0x{b:02X}" for b in data)
        t = self._cmd(f"write sp {hex_part}", 30.0)
        if b"Scratchpad write successful" in t:
            return True
        raise BitPirateCLIError(
            "OneWire scratchpad write failed",
            t.decode("utf-8", "replace"),
        )

    # -- Radio: Wi-Fi / Bluetooth console surface ---------------------------
    # Plan 2026-12-05_radio-tier-design.md §5.3 + §12.6 corrections. Strings
    # live-verified by the phase-0 probe against firmware e82db2a2. Policy
    # §1.2: offensive/capture/identity/remote-access verbs are never sent
    # from this layer (deauth/flood/spam/probe/sniff/waterfall/repeater/
    # nmap/ssh-class/bt pair/spoof/sniff/keyboard/mouse).

    def _radio_wait(self, markers: tuple[bytes, ...], timeout: float) -> bytes:
        """Read console until ANY marker appears; return accumulated bytes.

        Same shape as _wait_text but multi-terminal and never raises: radio
        flows have ok/fail/guard outcomes the caller inspects. Matches
        against the FULL accumulated buffer because echo + ESC[K redraws
        interleave markers with fragments (§12.4.6)."""
        s = self._require_serial()
        buf = b""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            chunk = s.read(4096)
            if chunk:
                buf += chunk
                for marker in markers:
                    if marker in buf:
                        return buf
        return buf

    def _radio_cmd(self, line: str, markers: tuple[bytes, ...],
                   timeout: float) -> bytes:
        """One radio exchange: reset buffer -> send -> wait any marker ->
        quiescent-drain the tail (§12.6.2/§12.6.14). The reset is the
        stale-prompt race guard; the drain consumes the trailing WebUI
        block/prompt into `raw` and leaves the buffer clean. Never raises
        on timeout."""
        self._require_serial().reset_input_buffer()
        self._send_line(line)
        t = self._radio_wait(markers, timeout)
        t += self._read_quiescent(1.0, 0.35)
        return t

    def _ensure_wifi(self) -> bytes:
        """Enter WIFI mode (idempotent). Returns the mode-entry transcript
        (b"" when already there); raises BitPirateCLIError when the mode
        mark never appears (§12.6.3/§12.6.15)."""
        if self._active_mode == "wifi":
            return b""
        t = self._set_mode("wifi")
        if WIFI_MODE_MARK not in t:
            self.reset_mode()
            raise BitPirateCLIError(
                "mode wifi did not confirm (no 'Mode changed to WIFI')",
                t.decode("utf-8", "replace")[-2000:],
            )
        return t

    def _ensure_bt(self) -> bytes:
        """Enter BLUETOOTH mode (idempotent; BLE init ~1-3 s happens inside
        the mode change, §2.1). Raises BitPirateCLIError on missing mark."""
        if self._active_mode == "bluetooth":
            return b""
        t = self._set_mode("bluetooth")
        if BT_MODE_MARK not in t:
            self.reset_mode()
            raise BitPirateCLIError(
                "mode bluetooth did not confirm (no 'Mode changed to BLUETOOTH')",
                t.decode("utf-8", "replace")[-2000:],
            )
        return t

    def wifi_status(self) -> dict:
        """`status` block -> flat dict (§5.2). raw is NOT redacted: status
        output carries no secrets (the fw masks the AP password itself)."""
        self._ensure_wifi()
        self._require_serial().reset_input_buffer()
        self._send_line("status")
        t = self._read_until_prompt(T_WIFI_STATUS)
        text = t.decode("utf-8", "replace")
        return {
            "ok": WIFI_STATUS_BEGIN.decode() in text,
            "status": _parse_wifi_status(text),
            "raw": text,
        }

    def wifi_scan(self) -> list[dict]:
        """Passive scan rows (§2.2). The banner prints first, rows follow
        the ~4 s blocking scan, then the prompt -- one prompt-keyed wait
        captures the whole exchange (§12.6.14). [] on empty/timeout."""
        self._ensure_wifi()
        self._require_serial().reset_input_buffer()
        self._send_line("scan")
        t = self._read_until_prompt(T_WIFI_SCAN)
        return _parse_scan(t.decode("utf-8", "replace"))

    def wifi_connect(self, ssid: str, password: str) -> dict:
        """STA connect (§2.2). NEVER send bare `connect` (interactive Y/n +
        scan-selection menu trap). Empty password is rejected here: the fw
        splits ssid/password at the LAST space and answers
        `Usage: connect <ssid> <password>` (§12.6.5). raw is window-masked
        (§12.4.1). Success persists creds to the board NVS -- device-side fw
        behavior, documented §1.3/R2."""
        _validate_ssid(ssid)
        _validate_password(password)
        if not password:
            raise ValueError(
                "password must be >= 1 char for STA connect "
                "(firmware rejects empty passwords with a usage error)"
            )
        self._ensure_wifi()
        t = self._radio_cmd(
            f"connect {ssid} {password}", (CONNECT_OK, CONNECT_FAIL),
            T_WIFI_CONNECT,
        )
        text = _redact(t.decode("utf-8", "replace"), [password])
        return {"ok": CONNECT_OK in t, "ssid": ssid, "raw": text}

    def wifi_disconnect(self) -> dict:
        """`disconnect` -- unconditional `WiFi: Disconnected.` (§2.2)."""
        self._ensure_wifi()
        t = self._radio_cmd("disconnect", (DISCONNECT_MARK,), 5.0)
        return {"ok": DISCONNECT_MARK in t}

    def wifi_ap_start(self, ssid: str, password: str) -> dict:
        """Start the board's own AP (§2.2 + guards).

        - reserved first tokens `spam`/`stop` route to other firmware
          handlers (§12.6.6) -> ValueError;
        - empty password -> fw usage error; >= 1 enforced here (§3 row 7);
        - STA CONNECTED -> the fw blocks on `Enable internet access
          forwarding ? [y]:` (repeater trap, §12.2) -> refuse with
          {"ok": False, "error": "sta-connected"};
        - race: if neither terminal marker arrives and the forwarding prompt
          is in the transcript, answer `n` ONCE and re-wait (§12.6.7;
          never `y`).
        raw is window-masked with the (throwaway in tests) password."""
        _validate_ssid(ssid)
        _validate_password(password)
        if not password:
            raise ValueError("AP password must be >= 1 char (fw rejects empty)")
        if ssid.lower() in ("spam", "stop"):
            raise ValueError(
                f"ssid {ssid!r} is a reserved firmware command token "
                "(ap spam / ap stop)"
            )
        self._ensure_wifi()
        st = self.wifi_status()
        if st["ok"] and st["status"]["status"] == "CONNECTED":
            return {"ok": False, "error": "sta-connected", "raw": st["raw"]}
        self._require_serial().reset_input_buffer()
        self._send_line(f"ap {ssid} {password}")
        t = self._radio_wait((AP_START_OK, AP_START_FAIL), T_WIFI_AP)
        if (AP_FORWARD_PROMPT in t
                and AP_START_OK not in t and AP_START_FAIL not in t):
            self._send_line("n")  # unstick the wedge; NEVER 'y' (repeater)
            t += self._radio_wait((AP_START_OK, AP_START_FAIL), T_WIFI_AP)
        t += self._read_quiescent(1.0, 0.35)
        text = _redact(t.decode("utf-8", "replace"), [password])
        ok = AP_START_OK in t
        ap_ip = ""
        if ok:
            idx = t.find(AP_IP_MARK)
            if idx != -1:
                parts = t[idx + len(AP_IP_MARK):].split()
                ap_ip = parts[0].decode() if parts else ""
        return {"ok": ok, "ssid": ssid, "ap_ip": ap_ip, "raw": text}

    def wifi_ap_stop(self) -> dict:
        """`ap stop` -- unconditional `Access Point stopped.` (§2.2)."""
        self._ensure_wifi()
        t = self._radio_cmd("ap stop", (AP_STOP_OK,), 5.0)
        return {"ok": AP_STOP_OK in t}

    def wifi_ping(self, host: str, count: int = 3) -> dict:
        """ICMP ping (§2.2). Targets restricted to private/loopback/link-
        local IPv4 (§10 R7). ok = stats parsed AND rx >= 1 AND tx == count
        (the computed ok wins over _parse_ping's stats-presence flag). The
        guard/resolve/session failure markers terminate the wait early."""
        _validate_ping_target(host)
        if (not isinstance(count, int) or isinstance(count, bool)
                or not 1 <= count <= 10):
            raise ValueError(f"count must be 1-10, got: {count!r}")
        self._ensure_wifi()
        timeout = T_WIFI_PING_BASE + T_WIFI_PING_PER * count
        t = self._radio_cmd(
            f"ping {host} -c {count}",
            (PING_STATS, PING_NOTCONN, PING_RESOLVE_FAIL, PING_SESSION_FAIL),
            timeout,
        )
        text = t.decode("utf-8", "replace")
        parsed = _parse_ping(text)
        ok = bool(
            parsed["ok"] and parsed["rx"] is not None
            and parsed["tx"] is not None
            and parsed["rx"] >= 1 and parsed["tx"] == count
        )
        return {**parsed, "ok": ok, "raw": text}

    def wifi_hostname(self) -> dict:
        """Get-only flow (§12.6.4, wedge-safe): `hostname` prints the
        Saved/Active lines then blocks on `Hostname [<current>]: `; the
        empty line keeps the default -> `WiFi: Hostname unchanged.` ->
        clean return. If the prompt does not appear within 2 s the empty
        line is sent anyway (firmware buffers it)."""
        self._ensure_wifi()
        self._require_serial().reset_input_buffer()
        self._send_line("hostname")
        t = self._radio_wait((HOSTNAME_PROMPT,), 2.0)
        self._send_line("")
        t += self._radio_wait(
            (HOSTNAME_UNCHANGED, HOSTNAME_INVALID), T_WIFI_HOSTNAME
        )
        t += self._read_quiescent(1.0, 0.35)
        text = t.decode("utf-8", "replace")
        saved_m = re.search(r"(?m)^Saved hostname:\s*(.*?)\s*$", text)
        active_m = re.search(r"(?m)^Active hostname:\s*(.*?)\s*$", text)
        return {
            "ok": HOSTNAME_UNCHANGED in t,
            "saved": saved_m.group(1) if saved_m else "",
            "active": active_m.group(1) if active_m else "",
            "raw": text,
        }

    def wifi_hostname_set(self, name: str) -> dict:
        """Set flow (§12.6.4): prompt -> send the validated name -> wait
        saved/unchanged/invalid. ok = saved OR unchanged (unchanged means
        the name already was current). The fw persists the new hostname
        for the NEXT boot; the current connection is unchanged."""
        _validate_hostname(name)
        self._ensure_wifi()
        self._require_serial().reset_input_buffer()
        self._send_line("hostname")
        # Proceed on prompt-wait timeout: the firmware buffers the next line.
        t = self._radio_wait((HOSTNAME_PROMPT,), 2.0)
        self._send_line(name)
        t += self._radio_wait(
            (HOSTNAME_SAVED, HOSTNAME_UNCHANGED, HOSTNAME_INVALID),
            T_WIFI_HOSTNAME,
        )
        t += self._read_quiescent(1.0, 0.35)
        text = t.decode("utf-8", "replace")
        ok = HOSTNAME_SAVED in t or HOSTNAME_UNCHANGED in t
        saved_name = ""
        m = re.search(rb"Hostname saved:\s*(\S+)", t)
        if m:
            saved_name = m.group(1).decode()
        return {"ok": ok, "saved_name": saved_name, "raw": text}

    def close_wifi(self) -> dict:
        """Cleanup sequence, each step tolerated (§5.3): disconnect ->
        ap stop -> reset -> mode hiz. Wi-Fi has NO auto-release on mode
        exit (§2.1: releaseMode hits `default: break`) so STA/AP stay
        active until explicitly torn down. ok = ended at the HIZ prompt."""
        self._ensure_wifi()
        raw = b""
        for line, marker in (
            ("disconnect", DISCONNECT_MARK),
            ("ap stop", AP_STOP_OK),
            ("reset", WIFI_RESET_MARK),
        ):
            raw += self._radio_cmd(line, (marker,), 5.0)
        raw += self._set_mode("hiz")
        text = raw.decode("utf-8", "replace")
        return {"ok": bool(PROMPT_RE.search(text)), "raw": text[-4000:]}

    def open_bt(self) -> dict:
        """Enter BLUETOOTH mode; raw = mode-entry transcript (§12.6.15)."""
        t = self._ensure_bt()
        return {"ok": True, "raw": t.decode("utf-8", "replace")}

    def close_bt(self) -> dict:
        """Leave BLUETOOTH mode; ensureReleased() auto-deinits BLE (§2.1).
        No-op transcript when not currently in BT mode."""
        t = self._set_mode("hiz") if self._active_mode == "bluetooth" else b""
        return {"ok": True, "raw": t.decode("utf-8", "replace")}

    def bt_status(self) -> dict:
        """`status` block: Mode / Connected / MAC Address (§2.3)."""
        self._ensure_bt()
        t = self._radio_cmd("status", (BT_STATUS_MARK,), 5.0)
        text = t.decode("utf-8", "replace")
        if BT_MODE_SERVER in t:
            mode = "Server"
        elif BT_MODE_CLIENT in t:
            mode = "Client"
        elif BT_MODE_NONE in t:
            mode = "Not initialized"
        else:
            mode = ""
        mac = ""
        m = re.search(r"MAC Address:\s*(\S+)", text)
        if m:
            mac = m.group(1)
        return {
            "ok": BT_STATUS_MARK in t,
            "mode": mode,
            "connected": "Connected: Yes" in text,
            "mac": mac,
            "raw": text,
        }

    def bt_scan(self) -> list[dict]:
        """BLE active scan (§2.3, §1.2 note: standard discovery, policy-
        compatible). 10 s blocking; rows print after the scan completes,
        so the wait is prompt-keyed (§12.6.14). [] on empty/timeout --
        an empty RF environment is tolerated (§6 R6)."""
        self._ensure_bt()
        self._require_serial().reset_input_buffer()
        self._send_line("scan")
        t = self._read_until_prompt(T_BT_SCAN)
        return _parse_bt_scan(t.decode("utf-8", "replace"))

    def bt_server_start(self, name: str = "RIG-BLE-TEST") -> dict:
        """BLE HID advertise lifecycle (§2.3). We never pair or send HID
        (§1.2). ok covers BOTH terminals: fresh start (BT_SERVER_MARK) and
        already-running (BT_SERVER_ALREADY, §12.6.2)."""
        if not isinstance(name, str) or not 1 <= len(name) <= 32:
            raise ValueError(f"server name must be 1-32 chars, got: {name!r}")
        if any(ord(c) < 0x20 or ord(c) > 0x7E for c in name):
            raise ValueError("server name must be printable ASCII")
        self._ensure_bt()
        t = self._radio_cmd(
            f"server {name}", (BT_SERVER_MARK, BT_SERVER_ALREADY), T_BT_SERVER
        )
        text = t.decode("utf-8", "replace")
        ok = BT_SERVER_MARK in t or BT_SERVER_ALREADY in t
        return {"ok": ok, "name": name, "raw": text}

    def bt_reset(self) -> dict:
        """BLE deinit: `Bluetooth: Reset complete.` (§2.3)."""
        self._ensure_bt()
        t = self._radio_cmd("reset", (BT_RESET_MARK,), 6.0)
        return {"ok": BT_RESET_MARK in t, "raw": t.decode("utf-8", "replace")}

    # -- teardown --

    def disconnect(self) -> None:
        if self.serial is not None:
            try:
                self._flash_exit(timeout=3.0)
            except Exception:
                pass  # best effort -- board may already be unresponsive
            try:
                self._cmd("mode hiz", timeout=3.0)
            except Exception:
                pass  # best effort -- board may already be unresponsive
            try:
                self.serial.close()
            finally:
                self.serial = None
        self._active_mode = None
