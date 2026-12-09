"""BusPirate MCP server -- stdio transport.

Registers all tools from tools.py with the MCP SDK and runs the
server. Claude Code spawns this process and communicates over stdin/stdout.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path

from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import Tool, TextContent

from buspirate_mcp.bitpirate_hardware import BitPirateHardware, _redact
from buspirate_mcp.safety import classify_tool, SafetyTier
from buspirate_mcp.session import SessionManager
from buspirate_mcp import tools

logger = logging.getLogger("buspirate-mcp")

# Engagements dir: env var overrides, fallback to package root.
# In standalone mode: defaults to <repo>/engagements/
# When submoduled: parent repo sets PIDEV_ENGAGEMENTS_DIR via .mcp.json env.
_PACKAGE_ROOT = Path(__file__).resolve().parents[2]
ENGAGEMENTS_DIR = Path(
    os.environ.get("PIDEV_ENGAGEMENTS_DIR", str(_PACKAGE_ROOT / "engagements"))
)

app = Server("bitpirate-mcp")
session_manager = SessionManager(engagements_dir=ENGAGEMENTS_DIR)

# Hardware connection -- initialized lazily on first tool call that needs it
_hardware: BitPirateHardware | None = None
_hardware_port: str = ""


def _get_hardware(port: str | None = None) -> BitPirateHardware:
    global _hardware, _hardware_port
    # Detect dead connection (serial set to None by disconnect or stale state)
    if _hardware is not None and _hardware.serial is None:
        _hardware = None
    if _hardware is None:
        if port is None:
            devices = BitPirateHardware.list_devices()
            if not devices:
                raise RuntimeError("No ESP32-Bit-Pirate console port found on USB")
            port = devices[0]["path"]
        # Board pin overrides via env (Cardputer-Adv: BITPIRATE_I2C_SDA=8
        # BITPIRATE_I2C_SCL=9 BITPIRATE_UART_RX=13 BITPIRATE_UART_TX=15).
        # Defaults are the XIAO rig pins; unset env keeps prior behavior.
        kw: dict = {}
        for env, attr in (("BITPIRATE_I2C_SDA", "i2c_sda"),
                          ("BITPIRATE_I2C_SCL", "i2c_scl"),
                          ("BITPIRATE_I2C_SPEED", "i2c_speed"),
                          ("BITPIRATE_UART_RX", "uart_rx"),
                          ("BITPIRATE_UART_TX", "uart_tx"),
                          ("BITPIRATE_UART_BAUD", "uart_baud")):
            raw = os.environ.get(env)
            if raw:
                kw[attr] = int(raw)
        _hardware = BitPirateHardware.connect(port, **kw)
        _hardware_port = port
    return _hardware


# Duration class convention (consistent across pidev-sec tool MCPs):
#   instant    -- <1 s wall clock, foregroundable always
#   fast       -- 1-10 s, foregroundable
#   slow       -- 10 s-2 min, background-dispatch recommended
#   very-slow  -- >2 min, background-dispatch effectively required

TOOL_DEFINITIONS = [
    Tool(
        name="list_devices",
        description="Find ESP32-Bit-Pirate console ports on USB CDC serial. [read-only] [Duration: instant.]",
        inputSchema={"type": "object", "properties": {}, "required": []},
    ),
    Tool(
        name="verify_connection",
        description=(
            "Check for signal activity on specified pins. "
            "User must provide pin mapping. "
            "[read-only] [Duration: fast (~2 s -- samples for sample_duration_ms, default 2000).]"
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "tx_pin": {"type": "integer", "description": "ESP32 GPIO for TX (e.g., 4)"},
                "rx_pin": {"type": "integer", "description": "ESP32 GPIO for RX (e.g., 5)"},
                "sample_duration_ms": {
                    "type": "integer", "default": 2000,
                    "description": "How long to sample for activity (ms)",
                },
            },
            "required": ["tx_pin", "rx_pin"],
        },
    ),
    Tool(
        name="scan_baud",
        description=(
            "Scan common baud rates and score by readable ASCII output. "
            "Returns candidates sorted by confidence. "
            "[read-only] [Duration: slow (~15-60 s -- cycles through common baud rates, "
            "samples each for a short window). Background-dispatch recommended.]"
        ),
        inputSchema={
            "type": "object",
            "properties": {},
            "required": [],
        },
    ),
    Tool(
        name="open_uart",
        description=(
            "Open a persistent UART connection and start an engagement. "
            "Creates engagement folder and raw logging. "
            "[allowed-write] [Duration: fast (~0.5-2 s -- mode switch + folder creation).]"
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "baud": {"type": "integer", "description": "Baud rate"},
                "tx_pin": {"type": "integer", "description": "ESP32 GPIO for TX (rig default 43; falls back to the driver's configured pin)", "default": 43},
                "rx_pin": {"type": "integer", "description": "ESP32 GPIO for RX (rig default 44; falls back to the driver's configured pin)", "default": 44},
                "engagement_name": {"type": "string", "description": "Target device name"},
                "engagement_path": {
                    "type": "string",
                    "description": "Path to an engagement folder (from project-mcp). If provided, writes to <engagement_path>/uart/ instead of creating a standalone engagement.",
                },
            },
            "required": ["baud", "engagement_name"],
        },
    ),
    Tool(
        name="read_output",
        description=(
            "Read available data from an open UART session. "
            "Blocks up to timeout. "
            "[read-only] [Duration: fast (~timeout_ms; default 5 s). "
            "Returns earlier if data is available.]"
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "session_id": {"type": "string"},
                "timeout_ms": {"type": "integer", "default": 5000},
            },
            "required": ["session_id"],
        },
    ),
    Tool(
        name="send_command",
        description=(
            "Send a command over UART and capture the response. "
            "[allowed-write] [Duration: fast (~timeout_ms; default 3 s). "
            "Returns earlier when response is received.]"
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "session_id": {"type": "string"},
                "command": {"type": "string"},
                "timeout_ms": {"type": "integer", "default": 3000},
            },
            "required": ["session_id", "command"],
        },
    ),
    Tool(
        name="close_uart",
        description="Close a UART session and finalize logs. [allowed-write] [Duration: instant.]",
        inputSchema={
            "type": "object",
            "properties": {
                "session_id": {"type": "string"},
            },
            "required": ["session_id"],
        },
    ),
    Tool(
        name="uart_ping",
        description=(
            "Send a UART probe burst and capture the response. Sends message "
            "x repeats over the active UART session, then reads (no-flush) for "
            "window_ms and returns the captured bytes and echo count. "
            "[allowed-write] [Duration: ~window_ms plus console round-trips.]"
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "message": {"type": "string", "default": "PING\n", "description": "Probe text to send"},
                "repeats": {"type": "integer", "default": 3, "minimum": 1, "maximum": 50},
                "window_ms": {"type": "integer", "default": 5000, "minimum": 100, "maximum": 10000},
            },
            "required": [],
        },
    ),
    Tool(
        name="set_voltage",
        description=(
            "Set power supply voltage (0.8-5.0V) and current limit (0-500mA). "
            "DANGEROUS: wrong voltage can damage target hardware. "
            "[approval-write] [Duration: instant.]"
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "voltage_v": {"type": "number", "minimum": 0.8, "maximum": 5.0},
                "current_limit_ma": {"type": "integer", "minimum": 0, "maximum": 500},
                "_confirmed": {"type": "boolean", "default": False, "description": "Set true to confirm execution"},
            },
            "required": ["voltage_v", "current_limit_ma"],
        },
        annotations={"destructiveHint": True, "readOnlyHint": False},
    ),
    Tool(
        name="set_power",
        description=(
            "Enable or disable the power supply. "
            "DANGEROUS: affects power to target device. "
            "[approval-write] [Duration: instant.]"
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "enable": {"type": "boolean"},
                "_confirmed": {"type": "boolean", "default": False, "description": "Set true to confirm execution"},
            },
            "required": ["enable"],
        },
        annotations={"destructiveHint": True, "readOnlyHint": False},
    ),
    Tool(
        name="enter_download_mode",
        description=(
            "Put target into UART download mode by toggling GPIO pins. "
            "Holds boot pin LOW, pulses reset pin, releases. "
            "Works for ESP32, ESP8266, and similar chips. "
            "[allowed-write] [Duration: fast (~1-2 s -- GPIO toggle sequence).]"
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "boot_pin": {
                    "type": "integer",
                    "description": "ESP32 GPIO connected to target boot select (e.g., target GPIO0)",
                },
                "reset_pin": {
                    "type": "integer",
                    "description": "ESP32 GPIO connected to target EN/RST",
                },
            },
            "required": ["boot_pin", "reset_pin"],
        },
    ),
    Tool(
        name="read_flash",
        description=(
            "Read flash memory from target via esptool through the Bit-Pirate UART bridge. "
            "Optionally enters download mode first. Requires esptool installed. "
            "[allowed-write] [Duration: very-slow (~3-5 min for 1-2 MiB at 460800 baud; "
            "larger images proportionally longer). Background-dispatch required. "
            "Bridge mode persists after dump -- press the Bit-Pirate button or USB-replug to exit.]"
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "offset": {
                    "type": "integer", "default": 0,
                    "description": "Flash offset to start reading from",
                },
                "size": {
                    "type": "integer",
                    "description": "Number of bytes to read (e.g., 0x400000 for 4MB)",
                },
                "output_path": {
                    "type": "string",
                    "description": "Path to save the flash dump",
                },
                "boot_pin": {
                    "type": "integer", "default": -1,
                    "description": "ESP32 GPIO for boot select (-1 to skip download mode entry)",
                },
                "reset_pin": {
                    "type": "integer", "default": -1,
                    "description": "ESP32 GPIO for reset (-1 to skip download mode entry)",
                },
                "baud": {
                    "type": "integer", "default": 115200,
                    "description": "Baud rate for flash read (115200 or 460800 recommended)",
                },
            },
            "required": ["size", "output_path"],
        },
    ),
    # --- SPI tools (ESP32-Bit-Pirate: native flash shell + instruction syntax) ---
    Tool(
        name="open_spi",
        description=(
            "Enter SPI mode on the ESP32-Bit-Pirate and start an engagement. "
            "Pin map comes from NVS (change with spi_config). "
            "[allowed-write] [Duration: fast (~1-2 s -- mode switch).]"
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "engagement_name": {"type": "string", "description": "Target device name"},
                "engagement_path": {
                    "type": "string",
                    "description": "Path to an engagement folder (optional).",
                },
            },
            "required": ["engagement_name"],
        },
    ),
    Tool(
        name="spi_probe",
        description=(
            "Detect the SPI flash chip via the firmware flash shell. "
            "Returns JEDEC ID, manufacturer, model, capacity, and capability notes. "
            "[read-only] [Duration: fast (~2-5 s).]"
        ),
        inputSchema={"type": "object", "properties": {}},
    ),
    Tool(
        name="spi_read",
        description=(
            "Read a region of SPI flash memory as a hexdump (firmware menu 5). "
            "[read-only] [Duration: fast - slow (serial-bottlenecked ~11.5 KB/s "
            "-- ~8 s per 100 KiB).]"
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "address": {"type": "integer", "description": "Flash address to start reading from"},
                "length": {"type": "integer", "description": "Number of bytes to read (max 65536)"},
                "timeout": {"type": "integer", "default": 120, "description": "Timeout seconds"},
            },
            "required": ["address", "length"],
        },
    ),
    Tool(
        name="spi_dump",
        description=(
            "Dump the entire SPI flash to a file (firmware raw mode, menu 8). "
            "Serial-bottlenecked (~91 s per MiB at 115200 baud). "
            "[read-only] [Duration: slow - very-slow (4 MiB flash ~ 7 min). "
            "Background-dispatch required.] Returns {path, size}."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "output_path": {"type": "string", "description": "Destination file path (e.g. /home/christian/re-lab/<target>/flash.bin)"},
                "timeout": {"type": "integer", "description": "Timeout seconds (auto from capacity if omitted)"},
            },
            "required": ["output_path"],
        },
    ),
    Tool(
        name="spi_write",
        description=(
            "Write data to SPI flash (firmware menu 6): from a file, hex string, "
            "or ASCII string. DANGEROUS: overwrites flash. "
            "[approval-write] [Duration: fast - slow (depends on size).]"
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "address": {"type": "integer", "description": "Target flash address"},
                "input_path": {"type": "string", "description": "Path to binary file to write"},
                "data_hex": {"type": "string", "description": "Hex string (e.g. 'DEADBEEF')"},
                "ascii_string": {"type": "string", "description": "ASCII string to write"},
                "auto_erase": {"type": "boolean", "default": True, "description": "Automatically erase affected blocks"},
                "_confirmed": {"type": "boolean", "default": False, "description": "Set true to confirm execution"},
            },
            "required": ["address", "_confirmed"],
        },
        annotations={"destructiveHint": True, "readOnlyHint": False},
    ),
    Tool(
        name="spi_transfer",
        description=(
            "Run a BP6-style SPI instruction, e.g. '[0x9F r:3]' (JEDEC read), "
            "'[0x05 r:1]' (status), '[0x06] [0xC7]' (enable + chip erase). "
            "Dispatched to the firmware's instruction parser in SPI mode. "
            "[read-only for read-only instructions] [Duration: instant - fast.]"
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "instruction": {"type": "string", "description": "Instruction in [0x.. r:N d:ms] syntax"},
                "timeout": {"type": "integer", "default": 15, "description": "Timeout seconds"},
            },
            "required": ["instruction"],
        },
    ),
    Tool(
        name="spi_config",
        description=(
            "Set the SPI pin map (MOSI/MISO/SCLK/CS GPIO, frequency 1-80 MHz, "
            "optional WP/HOLD pins). NVS-persisted by the firmware. "
            "[allowed-write] [Duration: fast (~2-4 s).]"
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "mosi": {"type": "integer", "description": "MOSI GPIO"},
                "miso": {"type": "integer", "description": "MISO GPIO"},
                "sclk": {"type": "integer", "description": "SCLK GPIO"},
                "cs": {"type": "integer", "description": "CS GPIO"},
                "freq_mhz": {"type": "integer", "description": "SPI clock 1-80 MHz"},
                "wp": {"type": "integer", "default": -1, "description": "WP GPIO or -1"},
                "hold": {"type": "integer", "default": -1, "description": "HOLD GPIO or -1"},
            },
            "required": ["mosi", "miso", "sclk", "cs", "freq_mhz"],
        },
    ),
    Tool(
        name="spi_flash_analyze",
        description=(
            "Run the on-device BinaryAnalyzer over the whole flash: file "
            "signatures, sensitive patterns (keys, hashes, URLs), entropy "
            "summary. [read-only] [Duration: slow - very-slow (full-chip read "
            "~91 s/MiB + analysis). Background-dispatch recommended.]"
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "timeout": {"type": "integer", "default": 600, "description": "Timeout seconds"},
            },
        },
    ),
    Tool(
        name="spi_flash_search",
        description=(
            "Search the flash for a string pattern (1-32 bytes). Returns match "
            "addresses with printable context. [read-only] [Duration: slow "
            "(full-chip read ~91 s/MiB). Background-dispatch recommended.]"
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "pattern": {"type": "string", "description": "String to search for (1-32 bytes)"},
                "timeout": {"type": "integer", "default": 600, "description": "Timeout seconds"},
            },
            "required": ["pattern"],
        },
    ),
    Tool(
        name="spi_flash_strings",
        description=(
            "Extract printable strings from the whole flash (min length "
            "parameter). [read-only] [Duration: slow - very-slow (full-chip "
            "read). Background-dispatch recommended.]"
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "min_length": {"type": "integer", "default": 10, "description": "Minimum string length"},
                "timeout": {"type": "integer", "default": 600, "description": "Timeout seconds"},
            },
        },
    ),
    Tool(
        name="spi_flash_erase",
        description=(
            "Erase the ENTIRE flash chip (firmware menu 9). DANGEROUS: all "
            "contents destroyed. [approval-write] [Duration: slow - very-slow "
            "(seconds to minutes depending on chip).]"
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "_confirmed": {"type": "boolean", "default": False, "description": "Set true to confirm execution"},
                "timeout": {"type": "integer", "default": 1800, "description": "Timeout seconds"},
            },
            "required": ["_confirmed"],
        },
        annotations={"destructiveHint": True, "readOnlyHint": False},
    ),
    Tool(
        name="close_spi",
        description="Exit the flash shell and reset the ESP32-Bit-Pirate to HiZ mode. [allowed-write] [Duration: instant.]",
        inputSchema={
            "type": "object",
            "properties": {
                "session_id": {"type": "string"},
            },
            "required": ["session_id"],
        },
    ),
    # --- I2C tools ---
    Tool(
        name="open_i2c",
        description=(
            "Open an I2C connection and start an engagement. "
            "Configures I2C mode with pullups enabled. "
            "[allowed-write] [Duration: fast (~0.5-2 s -- mode switch + folder creation).]"
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "engagement_name": {"type": "string", "description": "Target device name"},
                "speed": {"type": "integer", "default": 400000, "description": "I2C clock speed in Hz"},
                "clock_stretch": {"type": "boolean", "default": False, "description": "Enable clock stretching"},
                "voltage_mv": {"type": "integer", "description": "Target voltage in mV (optional, enables PSU)"},
                "current_ma": {"type": "integer", "description": "Current limit in mA"},
                "engagement_path": {
                    "type": "string",
                    "description": "Path to an engagement folder (from project-mcp). If provided, writes to <engagement_path>/i2c/ instead of creating a standalone engagement.",
                },
            },
            "required": ["engagement_name"],
        },
    ),
    Tool(
        name="i2c_scan",
        description=(
            "Scan the I2C bus for devices. Returns 7-bit addresses with device hints. "
            "[read-only] [Duration: slow (~3-10 s -- sweeps all 128 7-bit addresses). "
            "Background-dispatch recommended.]"
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "session_id": {"type": "string"},
            },
            "required": ["session_id"],
        },
    ),
    Tool(
        name="i2c_read",
        description=(
            "Read bytes from an I2C device, optionally from a specific register. "
            "[read-only] [Duration: instant.]"
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "session_id": {"type": "string"},
                "device_addr": {
                    "type": ["string", "integer"],
                    "description": "7-bit device address (hex string like '0x50' or integer)",
                },
                "register_addr": {"type": "integer", "description": "Register address to read from (optional)"},
                "length": {"type": "integer", "default": 1, "description": "Number of bytes to read"},
            },
            "required": ["session_id", "device_addr"],
        },
    ),
    Tool(
        name="i2c_write",
        description=(
            "Write bytes to an I2C device register. "
            "DANGEROUS: may alter device configuration or EEPROM contents. "
            "[approval-write] [Duration: instant.]"
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "session_id": {"type": "string"},
                "device_addr": {
                    "type": ["string", "integer"],
                    "description": "7-bit device address (hex string like '0x50' or integer)",
                },
                "register_addr": {"type": "integer", "description": "Register address to write to"},
                "data_hex": {"type": "string", "description": "Hex string of data bytes to write"},
                "_confirmed": {"type": "boolean", "default": False, "description": "Set true to confirm execution"},
            },
            "required": ["session_id", "device_addr", "register_addr", "data_hex"],
        },
        annotations={"destructiveHint": True, "readOnlyHint": False},
    ),
    Tool(
        name="i2c_dump",
        description=(
            "Dump memory from an I2C device by reading all registers sequentially. "
            "Saves to artifacts. "
            "[read-only] [Duration: slow for large sizes (~1-2 min for 64 KB EEPROM). "
            "Fast for small sizes (256 bytes ~2-5 s). Parameterized by size. "
            "Background-dispatch recommended for large dumps.]"
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "session_id": {"type": "string"},
                "device_addr": {
                    "type": ["string", "integer"],
                    "description": "7-bit device address (hex string like '0x50' or integer)",
                },
                "size": {"type": "integer", "default": 256, "description": "Number of bytes to dump"},
                "register_bytes": {
                    "type": "integer",
                    "enum": [1, 2],
                    "default": 1,
                    "description": (
                        "Register/memory address width. 1 for most small EEPROMs "
                        "and sensors (up to 256 bytes). 2 for 24C32+ and larger "
                        "EEPROMs (up to 64KB)."
                    ),
                },
            },
            "required": ["session_id", "device_addr"],
        },
    ),
    Tool(
        name="close_i2c",
        description="Close an I2C session and reset the ESP32-Bit-Pirate to HiZ mode. [allowed-write] [Duration: instant.]",
        inputSchema={
            "type": "object",
            "properties": {
                "session_id": {"type": "string"},
            },
            "required": ["session_id"],
        },
    ),
    # --- 1-Wire tools ---
    Tool(
        name="open_1wire",
        description=(
            "Open a 1-Wire connection and start an engagement. "
            "Configures 1-Wire mode with pullup enabled. "
            "[allowed-write] [Duration: fast (~0.5-2 s -- mode switch + folder creation).]"
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "engagement_name": {"type": "string", "description": "Target device name"},
                "voltage_mv": {"type": "integer", "description": "Target voltage in mV (optional, enables PSU)"},
                "current_ma": {"type": "integer", "description": "Current limit in mA"},
                "engagement_path": {
                    "type": "string",
                    "description": "Path to an engagement folder (from project-mcp). If provided, writes to <engagement_path>/onewire/ instead of creating a standalone engagement.",
                },
            },
            "required": ["engagement_name"],
        },
    ),
    Tool(
        name="onewire_search",
        description=(
            "Search for a device on the 1-Wire bus using Read ROM (0x33). "
            "Returns family code, serial number, and CRC validity. "
            "Works when exactly one device is present. "
            "[read-only] [Duration: fast (~1-3 s -- Read ROM sequence).]"
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "session_id": {"type": "string"},
            },
            "required": ["session_id"],
        },
    ),
    Tool(
        name="onewire_read",
        description=(
            "Send arbitrary bytes on the 1-Wire bus and read back a response. "
            "[read-only] [Duration: instant.]"
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "session_id": {"type": "string"},
                "write_hex": {"type": "string", "description": "Hex string of bytes to send (e.g. 'CC44')"},
                "read_bytes": {"type": "integer", "description": "Number of bytes to read back"},
            },
            "required": ["session_id", "write_hex", "read_bytes"],
        },
    ),
    Tool(
        name="onewire_ping",
        description=(
            "Perform a 1-Wire bus reset and report device presence. "
            "[read-only] [Duration: fast (~1 s).]"
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "session_id": {"type": "string"},
            },
            "required": ["session_id"],
        },
    ),
    Tool(
        name="onewire_temp",
        description=(
            "Find a DS18B20 (family 0x28) on the 1-Wire bus, trigger a "
            "temperature conversion (0x44) and read the 9-byte scratchpad "
            "(0xBE) with CRC check. Returns ROM code and temperature in "
            "degrees C. [read-only] [Duration: ~1.5-2.5 s (includes 750 ms "
            "conversion).]"
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "session_id": {"type": "string"},
            },
            "required": ["session_id"],
        },
    ),
    Tool(
        name="onewire_write_spad",
        description=(
            "Write an 8-byte scratchpad to the 1-Wire device (command 0x0F) "
            "with readback + CRC verification (up to 8 attempts). spad_hex: "
            "16-character hex string (8 bytes). [allowed-write] [Duration: "
            "~1-5 s depending on verification retries.]"
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "session_id": {"type": "string"},
                "spad_hex": {"type": "string", "description": "16-character hex string, 8 bytes (e.g. '90010FFFFFFF0000')"},
            },
            "required": ["session_id", "spad_hex"],
        },
    ),
    Tool(
        name="close_1wire",
        description="Close a 1-Wire session and reset the ESP32-Bit-Pirate to HiZ mode. [allowed-write] [Duration: instant.]",
        inputSchema={
            "type": "object",
            "properties": {
                "session_id": {"type": "string"},
            },
            "required": ["session_id"],
        },
    ),
    Tool(
        name="measure_pin",
        description=(
            "Full signal analysis of a GPIO pin: edge rate, duty cycle, "
            "approximate frequency, jitter, and a classified signal guess "
            "(Idle/Noise/Clock/PWM/Servo/DataLike/Burst) from the firmware "
            "PinAnalyzer. [read-only] [Duration: fast (samples for duration_ms, default 2000).]"
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "pin": {"type": "integer", "description": "ESP32 GPIO to analyze (0-48)"},
                "duration_ms": {
                    "type": "integer",
                    "default": 2000,
                    "description": "Sample window (ms, max 8000)",
                },
            },
            "required": ["pin"],
        },
    ),
    Tool(
        name="measure_frequency",
        description=(
            "Measure the SCL clock frequency of an I2C bus (or any clock on a "
            "pin) using the hardware RMT analyzer. Returns frequency, period, "
            "LOW/HIGH times, and cycle counts. [read-only] [Duration: fast (measures for duration_ms, default 2000).]"
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "duration_ms": {
                    "type": "integer",
                    "default": 2000,
                    "description": "Measurement window (ms, max 10000)",
                },
                "scl_pin": {
                    "type": "integer",
                    "description": "Optional GPIO to measure as SCL (reconfigures I2C SCL, then restores)",
                },
            },
            "required": [],
        },
    ),
    Tool(
        name="capture",
        description=(
            "Capture a logic waveform on a GPIO pin as a compact hex stream "
            "(one hex char per 4 samples) plus the expanded level list. "
            "[read-only] [Duration: fast (samples * delay_us).]"
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "pin": {"type": "integer", "description": "ESP32 GPIO to capture (0-48)"},
                "samples": {
                    "type": "integer",
                    "default": 256,
                    "description": "Number of samples (max 1024)",
                },
                "delay_us": {
                    "type": "integer",
                    "default": 100,
                    "description": "Sample interval (us, max 10000)",
                },
            },
            "required": ["pin"],
        },
    ),
    Tool(
        name="set_pin",
        description=(
            "Drive a GPIO pin HIGH (level=true) or LOW (level=false). "
            "[write] [Duration: fast.]"
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "pin": {"type": "integer", "description": "ESP32 GPIO (0-48)"},
                "level": {"type": "boolean", "description": "true=HIGH, false=LOW"},
            },
            "required": ["pin", "level"],
        },
    ),
    Tool(
        name="read_pin",
        description=(
            "Read a GPIO pin and return its level (0=LOW, 1=HIGH). "
            "[read-only] [Duration: fast.]"
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "pin": {"type": "integer", "description": "ESP32 GPIO (0-48)"},
            },
            "required": ["pin"],
        },
    ),
    Tool(
        name="pulse",
        description=(
            "Generate an inverse pulse on a GPIO pin for duration_us microseconds "
            "(drives the opposite of the current level, then restores). "
            "[write] [Duration: fast (duration_us).]"
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "pin": {"type": "integer", "description": "ESP32 GPIO (0-48)"},
                "duration_us": {"type": "integer", "description": "Pulse width (us)"},
            },
            "required": ["pin", "duration_us"],
        },
    ),
    Tool(
        name="dio_toggle",
        description=(
            "Toggle a GPIO pin: read the current level and drive the opposite. "
            "Leaves the pin as an output. [write] [Duration: fast.]"
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "pin": {"type": "integer", "description": "ESP32 GPIO (0-48)"},
            },
            "required": ["pin"],
        },
    ),
    Tool(
        name="pull_up",
        description=(
            "Enable the internal pull-up resistor on a GPIO pin. "
            "[write] [Duration: fast.]"
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "pin": {"type": "integer", "description": "ESP32 GPIO (0-48)"},
            },
            "required": ["pin"],
        },
    ),
    Tool(
        name="pull_down",
        description=(
            "Enable the internal pull-down resistor on a GPIO pin. "
            "[write] [Duration: fast.]"
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "pin": {"type": "integer", "description": "ESP32 GPIO (0-48)"},
            },
            "required": ["pin"],
        },
    ),
    Tool(
        name="pwm_set",
        description=(
            "Start PWM output on a GPIO pin at freq_hz with duty_pct percent duty. "
            "Use pwm_stop to stop it. [write] [Duration: fast.]"
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "pin": {"type": "integer", "description": "ESP32 GPIO (0-48)"},
                "freq_hz": {"type": "integer", "description": "PWM frequency (Hz)"},
                "duty_pct": {"type": "integer", "description": "Duty cycle (1-100 %)"},
            },
            "required": ["pin", "freq_hz", "duty_pct"],
        },
    ),
    Tool(
        name="pwm_stop",
        description=(
            "Stop PWM on a GPIO pin and reset it to a plain input (no pull). "
            "[write] [Duration: fast.]"
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "pin": {"type": "integer", "description": "ESP32 GPIO (0-48)"},
            },
            "required": ["pin"],
        },
    ),
    Tool(
        name="servo_set",
        description=(
            "Drive an RC servo on a GPIO pin: 50 Hz PWM, angle 0-180 maps to a "
            "1-2 ms pulse. Stop with pwm_stop. [write] [Duration: fast.]"
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "pin": {"type": "integer", "description": "ESP32 GPIO (0-48)"},
                "angle": {"type": "integer", "description": "Servo angle (0-180)"},
            },
            "required": ["pin", "angle"],
        },
    ),
    Tool(
        name="i2c_ping",
        description=(
            "Ping a 7-bit I2C address with a single probe transaction; reports "
            "ACK (device present) or NACK (no response). "
            "[read-only] [Duration: fast.]"
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "addr": {"type": "integer", "description": "7-bit I2C address (8-119)"},
            },
            "required": ["addr"],
        },
    ),
    Tool(
        name="open_i2c_slave",
        description=(
            "Put A into I2C SLAVE mode at a 7-bit address: it ACKs and logs "
            "master traffic on the shared SDA/SCL until close_i2c_slave. No "
            "other A commands run while active. [write] [Duration: fast to arm; "
            "session lasts until close.]"
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "addr": {"type": "integer", "description": "7-bit I2C address (8-119)"},
            },
            "required": ["addr"],
        },
    ),
    Tool(
        name="i2c_slave_log",
        description=(
            "Snapshot A's I2C slave traffic log (master writes + read requests) "
            "while the slave session is active. [read-only] [Duration: ~2 s.]"
        ),
        inputSchema={"type": "object", "properties": {}, "required": []},
    ),
    Tool(
        name="close_i2c_slave",
        description=(
            "Exit A's I2C slave mode and return the buffered slave traffic log. "
            "[write] [Duration: fast.]"
        ),
        inputSchema={"type": "object", "properties": {}, "required": []},
    ),
    # --- Radio tier: Wi-Fi / Bluetooth console surface ---------------------
    # Plan 2026-12-05_radio-tier-design.md §3. Strings live-verified against
    # firmware e82db2a2. Offensive/capture/identity verbs are intentionally
    # absent (policy §1.2): deauth/flood/spam/probe/sniff/waterfall/repeater/
    # nmap/ssh-class/bt pair/spoof/keyboard/mouse.
    Tool(
        name="open_wifi",
        description=(
            "Enter WIFI mode on the board: enables the Wi-Fi console surface "
            "(status/scan/connect/AP/hostname/ping). Idempotent. "
            "[allowed-write] [Duration: fast (~1 s -- mode change).]"
        ),
        inputSchema={"type": "object", "properties": {}, "required": []},
    ),
    Tool(
        name="close_wifi",
        description=(
            "Tear down the Wi-Fi interface: disconnect -> ap stop -> reset -> "
            "HIZ mode, each step tolerated. Wi-Fi has no auto-release on mode "
            "exit, so this is the explicit cleanup. "
            "[allowed-write] [Duration: ~5 s (4-step teardown).]"
        ),
        inputSchema={"type": "object", "properties": {}, "required": []},
    ),
    Tool(
        name="wifi_status",
        description=(
            "Wi-Fi status block: IP/gateway/SSID/BSSID, RSSI/channel, crude + "
            "wifi-layer modes, connection status. "
            "[read-only] [Duration: ~2 s.]"
        ),
        inputSchema={"type": "object", "properties": {}, "required": []},
    ),
    Tool(
        name="wifi_scan",
        description=(
            "Passive Wi-Fi scan (beacon reception only -- no active probing): "
            "SSID, security, BSSID, channel, RSSI, hidden/open/vulnerable "
            "flags. "
            "[read-only] [Duration: ~5 s (blocking scan).]"
        ),
        inputSchema={"type": "object", "properties": {}, "required": []},
    ),
    Tool(
        name="wifi_connect",
        description=(
            "Connect the board's Wi-Fi station interface to an SSID. "
            "APPROVAL REQUIRED: changes network state and the firmware "
            "persists ssid+password to the board NVS on success. "
            "[approval-write] [Duration: ~5-20 s (association or fw timeout).]"
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "ssid": {"type": "string", "minLength": 1, "maxLength": 32,
                         "description": "Network SSID (1-32 printable chars)"},
                "password": {
                    "type": "string", "minLength": 1, "maxLength": 64,
                    "description": (
                        "Wi-Fi password (>= 1 char; the firmware saves it to "
                        "board NVS on success)"
                    ),
                },
                "_confirmed": {"type": "boolean", "default": False,
                               "description": "Set true to confirm execution"},
            },
            "required": ["ssid", "password"],
        },
        annotations={"destructiveHint": True, "readOnlyHint": False},
    ),
    Tool(
        name="wifi_disconnect",
        description=(
            "Disconnect the Wi-Fi station interface (a running AP is "
            "untouched). "
            "[allowed-write] [Duration: fast.]"
        ),
        inputSchema={"type": "object", "properties": {}, "required": []},
    ),
    Tool(
        name="wifi_ap_start",
        description=(
            "Start the board's own access point (SSID + password >= 1 char; "
            "use a runtime throwaway password in tests). Refuses while the "
            "STA is connected -- the firmware would block on an interactive "
            "forwarding prompt. "
            "[allowed-write] [Duration: ~3 s.]"
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "ssid": {"type": "string", "minLength": 1, "maxLength": 32,
                         "description": "AP SSID; 'spam'/'stop' are reserved fw tokens"},
                "password": {"type": "string", "minLength": 1, "maxLength": 64,
                             "description": "AP password (>= 1 char)"},
            },
            "required": ["ssid", "password"],
        },
    ),
    Tool(
        name="wifi_ap_stop",
        description=(
            "Stop the board's access point. "
            "[allowed-write] [Duration: fast.]"
        ),
        inputSchema={"type": "object", "properties": {}, "required": []},
    ),
    Tool(
        name="wifi_ping",
        description=(
            "ICMP ping from the board. Targets restricted to private/"
            "loopback/link-local IPv4 addresses only (no DNS resolution, no "
            "third-party infrastructure). Returns tx/rx/loss/median stats. "
            "[read-only] [Duration: ~2-8 s.]"
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "host": {"type": "string",
                         "description": (
                             "Literal IPv4 target: private (10/8, 172.16/12, "
                             "192.168/16), loopback, or link-local only"
                         )},
                "count": {"type": "integer", "minimum": 1, "maximum": 10,
                          "default": 3, "description": "Echo count (1-10)"},
            },
            "required": ["host"],
        },
    ),
    Tool(
        name="wifi_hostname",
        description=(
            "Read the saved and active Wi-Fi hostname (get-only; leaves the "
            "setting unchanged). "
            "[read-only] [Duration: ~3 s.]"
        ),
        inputSchema={"type": "object", "properties": {}, "required": []},
    ),
    Tool(
        name="wifi_hostname_set",
        description=(
            "Set the Wi-Fi hostname (1-31 ASCII letters/digits/hyphens, no "
            "leading/trailing hyphen). The firmware applies it on next boot; "
            "the current connection is unchanged. "
            "[allowed-write] [Duration: ~3 s.]"
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "name": {"type": "string",
                         "description": "New hostname (1-31 chars)"},
            },
            "required": ["name"],
        },
    ),
    Tool(
        name="open_bt",
        description=(
            "Enter BLUETOOTH mode on the board (BLE init happens inside the "
            "mode change). Idempotent. "
            "[allowed-write] [Duration: ~3 s (mode change + BLE init).]"
        ),
        inputSchema={"type": "object", "properties": {}, "required": []},
    ),
    Tool(
        name="close_bt",
        description=(
            "Leave BLUETOOTH mode; the firmware auto-deinits BLE on exit. "
            "No-op when not currently in BT mode. "
            "[allowed-write] [Duration: fast.]"
        ),
        inputSchema={"type": "object", "properties": {}, "required": []},
    ),
    Tool(
        name="bt_status",
        description=(
            "BLE status: mode (Not initialized/Client/Server), connection "
            "state, MAC address. "
            "[read-only] [Duration: ~2 s.]"
        ),
        inputSchema={"type": "object", "properties": {}, "required": []},
    ),
    Tool(
        name="bt_scan",
        description=(
            "BLE scan (NimBLE active scan -- standard discovery): MAC, name, "
            "RSSI, connectability. "
            "[read-only] [Duration: ~11 s (10 s blocking scan).]"
        ),
        inputSchema={"type": "object", "properties": {}, "required": []},
    ),
    Tool(
        name="bt_server_start",
        description=(
            "Start the BLE HID advertise server (advertising lifecycle only "
            "-- this tool never pairs or sends HID input). "
            "[allowed-write] [Duration: ~2 s.]"
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "name": {"type": "string", "default": "RIG-BLE-TEST",
                         "description": "BLE advertise name (1-32 printable chars)"},
            },
            "required": [],
        },
    ),
    Tool(
        name="bt_reset",
        description=(
            "Deinitialize BLE on the board. "
            "[allowed-write] [Duration: fast.]"
        ),
        inputSchema={"type": "object", "properties": {}, "required": []},
    ),
    # -- Cardputer-Adv peripheral tier (LoRa / GNSS / IR / IMU) -----------
    # Plan: ~/.hermes/plans/2026-12-07_cardputer-peripheral-tier-design.md
    # Pin defaults are the Cardputer-Adv cap-bus map; tools work on any
    # board but are *tuned* for Cardputer-Adv + Cap LoRa-1262/GNSS.
    Tool(
        name="lora_status",
        description=(
            "LoRa radio status: state, profile (freq/BW/SF/CR/power), SPI + "
            "control pins, TX/RX counters, last RX. "
            "[read-only] [Duration: fast.]"
        ),
        inputSchema={"type": "object", "properties": {}, "required": []},
    ),
    Tool(
        name="lora_send",
        description=(
            "Transmit a LoRa packet (printable ASCII, 1-64 chars; firmware "
            "sends 3 repeats). RF EMISSION -- the RP-SMA antenna must be "
            "fitted first. Requires _confirmed: true. "
            "[approval-write] [Duration: medium.]"
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "payload": {"type": "string", "maxLength": 64,
                            "description": "Printable-ASCII payload (1-64 chars)"},
                "_confirmed": {"type": "boolean", "default": False,
                               "description": "Set true to confirm execution"},
            },
            "required": ["payload"],
        },
        annotations={"destructiveHint": True, "readOnlyHint": False},
    ),
    Tool(
        name="lora_setfreq",
        description=(
            "Set + persist the LoRa center frequency (860.0-930.0 MHz cap "
            "band). "
            "[allowed-write] [Duration: fast.]"
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "mhz": {"type": "number", "minimum": 860.0, "maximum": 930.0,
                        "description": "Center frequency in MHz"},
            },
            "required": ["mhz"],
        },
    ),
    Tool(
        name="lora_rssi",
        description=(
            "Passive RSSI monitor: samples the channel for duration_s and "
            "reports Min/Avg/Max dBm. "
            "[read-only] [Duration: medium.]"
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "interval_ms": {"type": "integer", "minimum": 20,
                                "maximum": 5000, "default": 250},
                "duration_s": {"type": "number", "minimum": 0.2,
                               "maximum": 120.0, "default": 2.0},
            },
            "required": [],
        },
    ),
    Tool(
        name="lora_cad",
        description=(
            "Passive channel-activity detection: Checks/Detected over "
            "duration_s. "
            "[read-only] [Duration: medium.]"
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "interval_ms": {"type": "integer", "minimum": 20,
                                "maximum": 5000, "default": 250},
                "duration_s": {"type": "number", "minimum": 0.2,
                               "maximum": 120.0, "default": 2.0},
            },
            "required": [],
        },
    ),
    Tool(
        name="lora_scan",
        description=(
            "Passive RSSI scan across a frequency window (default: firmware "
            "±1 MHz around the current freq). Reports Passes/Samples/Hit "
            "events. "
            "[read-only] [Duration: slow.]"
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "start_mhz": {"type": "number", "minimum": 860.0,
                              "maximum": 930.0},
                "end_mhz": {"type": "number", "minimum": 860.0,
                            "maximum": 930.0},
                "duration_s": {"type": "number", "minimum": 1.0,
                               "maximum": 120.0, "default": 20.0},
            },
            "required": [],
        },
    ),
    Tool(
        name="lora_receive",
        description=(
            "Passive LoRa packet capture for duration_s (Packets/Errors/"
            "Dropped + per-packet RSSI/SNR). A single board sees no traffic "
            "without a second radio on the same profile. "
            "[read-only] [Duration: medium.]"
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "duration_s": {"type": "number", "minimum": 0.5,
                               "maximum": 120.0, "default": 5.0},
            },
            "required": [],
        },
    ),
    Tool(
        name="lora_config",
        description=(
            "(Re)configure the SX1262 pin map; None pins keep the "
            "Cardputer-Adv cap defaults (40/39/14/5/3/6/4). Custom radio "
            "profile is phase 2. "
            "[allowed-write] [Duration: medium.]"
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "sck": {"type": "integer", "minimum": 0, "maximum": 48},
                "miso": {"type": "integer", "minimum": 0, "maximum": 48},
                "mosi": {"type": "integer", "minimum": 0, "maximum": 48},
                "cs": {"type": "integer", "minimum": 0, "maximum": 48},
                "rst": {"type": "integer", "minimum": 0, "maximum": 48},
                "busy": {"type": "integer", "minimum": 0, "maximum": 48},
                "dio1": {"type": "integer", "minimum": 0, "maximum": 48},
                "custom_profile": {"type": "boolean", "default": False},
            },
            "required": [],
        },
    ),
    Tool(
        name="gnss_open",
        description=(
            "Configure the UART for the cap GNSS receiver (ATGM336H-6N; "
            "defaults RX=13 TX=15 115200 8N1). Idempotent. "
            "[allowed-write] [Duration: medium.]"
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "rx_pin": {"type": "integer", "minimum": 0, "maximum": 48},
                "tx_pin": {"type": "integer", "minimum": 0, "maximum": 48},
                "baud": {"type": "integer", "minimum": 1200,
                         "maximum": 921600},
            },
            "required": [],
        },
    ),
    Tool(
        name="gnss_read",
        description=(
            "Sniff + parse the GNSS NMEA stream for duration_s: fix state, "
            "lat/lon/alt, sats, HDOP, antenna status. Indoor runs may show "
            "no fix (report-only). "
            "[read-only] [Duration: medium.]"
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "duration_s": {"type": "number", "minimum": 0.5,
                               "maximum": 60.0, "default": 5.0},
            },
            "required": [],
        },
    ),
    Tool(
        name="gnss_close",
        description=(
            "Leave UART mode so the GNSS pins are released. "
            "[allowed-write] [Duration: fast.]"
        ),
        inputSchema={"type": "object", "properties": {}, "required": []},
    ),
    Tool(
        name="ir_config",
        description=(
            "(Re)configure IR TX/RX pins (defaults TX=44 onboard emitter, "
            "RX=1 Port B receiver). Always forces the config walk. "
            "[allowed-write] [Duration: fast.]"
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "tx_pin": {"type": "integer", "minimum": 0, "maximum": 48},
                "rx_pin": {"type": "integer", "minimum": 0, "maximum": 48},
            },
            "required": [],
        },
    ),
    Tool(
        name="ir_setprotocol",
        description=(
            "Select the IR protocol by name (e.g. 'nec1') or menu number "
            "(1-86). Exactly one of protocol/number. "
            "[allowed-write] [Duration: fast.]"
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "protocol": {"type": "string",
                             "description": "Protocol name (case-insensitive)"},
                "number": {"type": "integer", "minimum": 1, "maximum": 200,
                           "description": "Menu number from the protocol list"},
            },
            "required": [],
        },
    ),
    Tool(
        name="ir_send",
        description=(
            "Transmit one IR command (firmware sends 3 repeats). IR "
            "EMISSION; with the Port B receiver in range this is the "
            "emitter->receiver loopback path. Requires _confirmed: true. "
            "[approval-write] [Duration: fast.]"
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "address": {"type": "integer", "minimum": 0, "maximum": 32767},
                "subaddress": {"type": "integer", "minimum": -1,
                               "maximum": 32767},
                "command": {"type": "integer", "minimum": 0, "maximum": 32767},
                "protocol": {"type": "string",
                             "description": "Optional protocol to set first"},
                "_confirmed": {"type": "boolean", "default": False,
                               "description": "Set true to confirm execution"},
            },
            "required": ["address", "subaddress", "command"],
        },
        annotations={"destructiveHint": True, "readOnlyHint": False},
    ),
    Tool(
        name="ir_receive",
        description=(
            "One-shot IR decode monitor for duration_s: protocol/device/"
            "command/raw-code blocks for any signal seen. "
            "[read-only] [Duration: medium.]"
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "duration_s": {"type": "number", "minimum": 0.5,
                               "maximum": 60.0, "default": 5.0},
            },
            "required": [],
        },
    ),
    Tool(
        name="ir_capture_start",
        description=(
            "Arm the background IR capture task (non-blocking; idempotent "
            "-- re-arming reports already_armed). "
            "[allowed-write] [Duration: fast.]"
        ),
        inputSchema={"type": "object", "properties": {}, "required": []},
    ),
    Tool(
        name="ir_capture_read",
        description=(
            "Read captured IR frames without stopping the capture: "
            "#N proto addr/sub/cmd val t(ms) + [REPEAT]/[TRUNC] flags. "
            "[read-only] [Duration: fast.]"
        ),
        inputSchema={"type": "object", "properties": {}, "required": []},
    ),
    Tool(
        name="ir_capture_stop",
        description=(
            "Stop the background IR capture and report the frame count. "
            "[allowed-write] [Duration: fast.]"
        ),
        inputSchema={"type": "object", "properties": {}, "required": []},
    ),
    Tool(
        name="ir_close",
        description=(
            "Leave INFRARED mode so the IR pins are released. "
            "[allowed-write] [Duration: fast.]"
        ),
        inputSchema={"type": "object", "properties": {}, "required": []},
    ),
    Tool(
        name="imu_read",
        description=(
            "Read one I2C register on the cap bus (SDA=8/SCL=9). Default "
            "0x69 reg 0x00 = BMI270 WHO_AM_I (expects 0x24). Also works "
            "for 0x18 ES8311 / 0x34 TCA8418 / 0x43 PI4IOE5V6408. "
            "[read-only] [Duration: fast.]"
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "address": {"type": "integer", "minimum": 8, "maximum": 119,
                            "default": 105,
                            "description": "7-bit I2C address (0x69=105 default)"},
                "register": {"type": "integer", "minimum": 0, "maximum": 255,
                             "default": 0},
            },
            "required": [],
        },
    ),
]


@app.list_tools()
async def list_tools():
    return TOOL_DEFINITIONS


@app.call_tool()
async def call_tool(name: str, arguments: dict) -> list[TextContent]:
    if name in {"open_uart", "open_spi", "open_i2c", "open_1wire"} and "project_path" in arguments:
        return [TextContent(type="text", text=json.dumps(
            {"error": "project_path was renamed to engagement_path in v0.3; "
                      "pass engagement_path instead.", "tool": name}, indent=2))]
    tier = classify_tool(name)
    # Call-log masking (plan §12.6.8): window-mask "password" argument
    # values before they reach the log -- one redaction rule everywhere
    # (driver-side console echoes are masked by _redact too).
    log_args = _redact(
        json.dumps(arguments, default=str),
        [v for k, v in arguments.items()
         if k == "password" and isinstance(v, str)],
    )
    logger.info("tool=%s tier=%s args=%s", name, tier.value, log_args)

    # Approval-write tools require explicit confirmation token.
    # MCP clients that respect destructiveHint will prompt the user,
    # but we enforce server-side too for clients that don't.
    if tier == SafetyTier.APPROVAL_WRITE:
        # Strict: _confirmed must be the literal boolean True. Truthy values
        # like 1, "true", or "yes" do NOT satisfy the gate -- they often leak
        # in from loose JSON decoders or mistakes in client code.
        if arguments.get("_confirmed") is not True:
            desc = f"{name}({', '.join(f'{k}={v}' for k, v in arguments.items())})"
            return [TextContent(
                type="text",
                text=json.dumps({
                    "confirmation_required": True,
                    "tool": name,
                    "arguments": arguments,
                    "message": f"APPROVAL REQUIRED: {desc}. "
                    f"Re-call with _confirmed=true (boolean) to execute.",
                }),
            )]
        # Remove the confirmation token before passing to the tool
        arguments = {k: v for k, v in arguments.items() if k != "_confirmed"}

    try:
        if name == "list_devices":
            result = await tools.tool_list_devices()

        elif name == "verify_connection":
            hw = _get_hardware()
            result = await tools.tool_verify_connection(
                hardware=hw,
                pins={"tx": arguments["tx_pin"], "rx": arguments["rx_pin"]},
                sample_duration_ms=arguments.get("sample_duration_ms", 2000),
            )

        elif name == "scan_baud":
            hw = _get_hardware()
            result = await tools.tool_scan_baud(hardware=hw)

        elif name == "open_uart":
            hw = _get_hardware()
            result = await tools.tool_open_uart(
                session_manager=session_manager,
                hardware=hw,
                baud=arguments["baud"],
                pins={
                    # default to the driver's configured pins so the response
                    # always reports what the session actually uses (the old
                    # hardcoded 4/5 mislabeled engagement metadata on this rig)
                    "tx": arguments.get("tx_pin", hw.uart_tx),
                    "rx": arguments.get("rx_pin", hw.uart_rx),
                },
                engagement_name=arguments["engagement_name"],
                device_path=_hardware_port,
                engagement_path=arguments.get("engagement_path"),
            )

        elif name == "read_output":
            result = await tools.tool_read_output(
                session_manager=session_manager,
                session_id=arguments["session_id"],
                timeout_ms=arguments.get("timeout_ms", 5000),
            )

        elif name == "send_command":
            result = await tools.tool_send_command(
                session_manager=session_manager,
                session_id=arguments["session_id"],
                command=arguments["command"],
                timeout_ms=arguments.get("timeout_ms", 3000),
            )

        elif name == "close_uart":
            result = await tools.tool_close_uart(
                session_manager=session_manager,
                session_id=arguments["session_id"],
            )

        elif name == "uart_ping":
            hw = _get_hardware()
            result = await tools.tool_uart_ping(
                hardware=hw,
                message=arguments.get("message", "PING\n"),
                repeats=arguments.get("repeats", 3),
                window_ms=arguments.get("window_ms", 5000),
            )

        elif name == "set_voltage":
            hw = _get_hardware()
            result = await tools.tool_set_voltage(
                hardware=hw,
                voltage_v=arguments["voltage_v"],
                current_limit_ma=arguments["current_limit_ma"],
            )

        elif name == "set_power":
            hw = _get_hardware()
            result = await tools.tool_set_power(
                hardware=hw,
                enable=arguments["enable"],
            )

        elif name == "enter_download_mode":
            hw = _get_hardware()
            result = await tools.tool_enter_download_mode(
                hardware=hw,
                boot_pin=arguments["boot_pin"],
                reset_pin=arguments["reset_pin"],
            )

        elif name == "read_flash":
            hw = _get_hardware()
            terminal_port = BitPirateHardware.find_terminal_port()
            if not terminal_port:
                result = {"error": "Cannot find Bit-Pirate console port for bridge mode"}
            else:
                result = await tools.tool_read_flash(
                    hardware=hw,
                    terminal_port=terminal_port,
                    offset=arguments.get("offset", 0),
                    size=arguments["size"],
                    output_path=arguments["output_path"],
                    boot_pin=arguments.get("boot_pin", -1),
                    reset_pin=arguments.get("reset_pin", -1),
                    baud=arguments.get("baud", 115200),
                )

        # --- SPI ---
        elif name == "open_spi":
            hw = _get_hardware()
            result = await tools.tool_open_spi(
                session_manager=session_manager,
                hardware=hw,
                engagement_name=arguments["engagement_name"],
                engagement_path=arguments.get("engagement_path"),
            )

        elif name == "spi_probe":
            result = await tools.tool_spi_probe(hardware=_get_hardware())

        elif name == "spi_read":
            result = await tools.tool_spi_read(
                hardware=_get_hardware(),
                address=arguments["address"],
                length=arguments["length"],
                timeout=arguments.get("timeout", 120),
            )

        elif name == "spi_dump":
            result = await tools.tool_spi_dump(
                hardware=_get_hardware(),
                output_path=arguments["output_path"],
                timeout=arguments.get("timeout"),
            )

        elif name == "spi_write":
            result = await tools.tool_spi_write(
                hardware=_get_hardware(),
                address=arguments["address"],
                input_path=arguments.get("input_path"),
                data_hex=arguments.get("data_hex"),
                ascii_string=arguments.get("ascii_string"),
                auto_erase=arguments.get("auto_erase", True),
                timeout=arguments.get("timeout", 120),
            )

        elif name == "spi_transfer":
            result = await tools.tool_spi_transfer(
                hardware=_get_hardware(),
                instruction=arguments["instruction"],
                timeout=arguments.get("timeout", 15),
            )

        elif name == "spi_config":
            result = await tools.tool_spi_config(
                hardware=_get_hardware(),
                mosi=arguments["mosi"],
                miso=arguments["miso"],
                sclk=arguments["sclk"],
                cs=arguments["cs"],
                freq_mhz=arguments["freq_mhz"],
                wp=arguments.get("wp", -1),
                hold=arguments.get("hold", -1),
            )

        elif name == "spi_flash_analyze":
            result = await tools.tool_spi_flash_analyze(
                hardware=_get_hardware(),
                timeout=arguments.get("timeout", 600),
            )

        elif name == "spi_flash_search":
            result = await tools.tool_spi_flash_search(
                hardware=_get_hardware(),
                pattern=arguments["pattern"],
                timeout=arguments.get("timeout", 600),
            )

        elif name == "spi_flash_strings":
            result = await tools.tool_spi_flash_strings(
                hardware=_get_hardware(),
                min_length=arguments.get("min_length", 10),
                timeout=arguments.get("timeout", 600),
            )

        elif name == "spi_flash_erase":
            result = await tools.tool_spi_flash_erase(
                hardware=_get_hardware(),
                timeout=arguments.get("timeout", 1800),
            )

        elif name == "close_spi":
            result = await tools.tool_close_spi(
                session_manager=session_manager,
                session_id=arguments["session_id"],
                hardware=_get_hardware(),
            )

        # --- I2C ---
        elif name == "open_i2c":
            hw = _get_hardware()
            result = await tools.tool_open_i2c(
                session_manager=session_manager,
                hardware=hw,
                engagement_name=arguments["engagement_name"],
                speed=arguments.get("speed", 400_000),
                clock_stretch=arguments.get("clock_stretch", False),
                voltage_mv=arguments.get("voltage_mv"),
                current_ma=arguments.get("current_ma"),
                engagement_path=arguments.get("engagement_path"),
            )

        elif name == "i2c_scan":
            result = await tools.tool_i2c_scan(
                session_manager=session_manager,
                session_id=arguments["session_id"],
            )

        elif name == "i2c_read":
            result = await tools.tool_i2c_read(
                session_manager=session_manager,
                session_id=arguments["session_id"],
                device_addr=arguments["device_addr"],
                register_addr=arguments.get("register_addr"),
                length=arguments.get("length", 1),
            )

        elif name == "i2c_write":
            result = await tools.tool_i2c_write(
                session_manager=session_manager,
                session_id=arguments["session_id"],
                device_addr=arguments["device_addr"],
                register_addr=arguments["register_addr"],
                data_hex=arguments["data_hex"],
            )

        elif name == "i2c_dump":
            result = await tools.tool_i2c_dump(
                session_manager=session_manager,
                session_id=arguments["session_id"],
                device_addr=arguments["device_addr"],
                size=arguments.get("size", 256),
                register_bytes=arguments.get("register_bytes", 1),
            )

        elif name == "close_i2c":
            result = await tools.tool_close_i2c(
                session_manager=session_manager,
                session_id=arguments["session_id"],
                hardware=_get_hardware(),
            )

        # --- scope / measure (Phase 5) ---
        elif name == "measure_pin":
            hw = _get_hardware()
            result = await tools.tool_measure_pin(
                hardware=hw,
                pin=arguments["pin"],
                duration_ms=arguments.get("duration_ms", 2000),
            )

        elif name == "measure_frequency":
            hw = _get_hardware()
            result = await tools.tool_measure_frequency(
                hardware=hw,
                duration_ms=arguments.get("duration_ms", 2000),
                scl_pin=arguments.get("scl_pin"),
            )

        elif name == "capture":
            hw = _get_hardware()
            result = await tools.tool_capture(
                hardware=hw,
                pin=arguments["pin"],
                samples=arguments.get("samples", 256),
                delay_us=arguments.get("delay_us", 100),
            )

        # --- Tier 3: DIO digital + PWM ---
        elif name == "set_pin":
            hw = _get_hardware()
            result = await tools.tool_set_pin(
                hardware=hw,
                pin=arguments["pin"],
                level=arguments["level"],
            )

        elif name == "read_pin":
            hw = _get_hardware()
            result = await tools.tool_read_pin(
                hardware=hw,
                pin=arguments["pin"],
            )

        elif name == "pulse":
            hw = _get_hardware()
            result = await tools.tool_pulse(
                hardware=hw,
                pin=arguments["pin"],
                duration_us=arguments["duration_us"],
            )

        elif name == "dio_toggle":
            hw = _get_hardware()
            result = await tools.tool_dio_toggle(
                hardware=hw,
                pin=arguments["pin"],
            )

        elif name == "pull_up":
            hw = _get_hardware()
            result = await tools.tool_pull_up(
                hardware=hw,
                pin=arguments["pin"],
            )

        elif name == "pull_down":
            hw = _get_hardware()
            result = await tools.tool_pull_down(
                hardware=hw,
                pin=arguments["pin"],
            )

        elif name == "pwm_set":
            hw = _get_hardware()
            result = await tools.tool_pwm_set(
                hardware=hw,
                pin=arguments["pin"],
                freq_hz=arguments["freq_hz"],
                duty_pct=arguments["duty_pct"],
            )

        elif name == "pwm_stop":
            hw = _get_hardware()
            result = await tools.tool_pwm_stop(
                hardware=hw,
                pin=arguments["pin"],
            )

        # --- Tier 4: I2C bidirectional + servo ---
        elif name == "servo_set":
            hw = _get_hardware()
            result = await tools.tool_servo_set(
                hardware=hw,
                pin=arguments["pin"],
                angle=arguments["angle"],
            )

        elif name == "i2c_ping":
            hw = _get_hardware()
            result = await tools.tool_i2c_ping(
                hardware=hw,
                addr=arguments["addr"],
            )

        elif name == "open_i2c_slave":
            hw = _get_hardware()
            result = await tools.tool_open_i2c_slave(
                hardware=hw,
                addr=arguments["addr"],
            )

        elif name == "i2c_slave_log":
            hw = _get_hardware()
            result = await tools.tool_i2c_slave_log(hardware=hw)

        elif name == "close_i2c_slave":
            hw = _get_hardware()
            result = await tools.tool_close_i2c_slave(hardware=hw)

        # --- 1-Wire ---
        elif name == "open_1wire":
            hw = _get_hardware()
            result = await tools.tool_open_1wire(
                session_manager=session_manager,
                hardware=hw,
                engagement_name=arguments["engagement_name"],
                voltage_mv=arguments.get("voltage_mv"),
                current_ma=arguments.get("current_ma"),
                engagement_path=arguments.get("engagement_path"),
            )

        elif name == "onewire_search":
            result = await tools.tool_onewire_search(
                session_manager=session_manager,
                session_id=arguments["session_id"],
            )

        elif name == "onewire_read":
            result = await tools.tool_onewire_read(
                session_manager=session_manager,
                session_id=arguments["session_id"],
                write_hex=arguments["write_hex"],
                read_bytes=arguments["read_bytes"],
            )

        elif name == "onewire_ping":
            result = await tools.tool_onewire_ping(
                session_manager=session_manager,
                session_id=arguments["session_id"],
            )

        elif name == "onewire_temp":
            result = await tools.tool_onewire_temp(
                session_manager=session_manager,
                session_id=arguments["session_id"],
            )

        elif name == "onewire_write_spad":
            result = await tools.tool_onewire_write_spad(
                session_manager=session_manager,
                session_id=arguments["session_id"],
                spad_hex=arguments["spad_hex"],
            )

        elif name == "close_1wire":
            result = await tools.tool_close_1wire(
                session_manager=session_manager,
                session_id=arguments["session_id"],
                hardware=_get_hardware(),
            )

        # --- Radio: Wi-Fi / Bluetooth (plan 2026-12-05_radio-tier-design) ---
        elif name == "open_wifi":
            hw = _get_hardware()
            result = await tools.tool_open_wifi(hardware=hw)

        elif name == "close_wifi":
            hw = _get_hardware()
            result = await tools.tool_close_wifi(hardware=hw)

        elif name == "wifi_status":
            hw = _get_hardware()
            result = await tools.tool_wifi_status(hardware=hw)

        elif name == "wifi_scan":
            hw = _get_hardware()
            result = await tools.tool_wifi_scan(hardware=hw)

        elif name == "wifi_connect":
            # The APPROVAL_WRITE gate above already required literal
            # _confirmed=true and stripped the parameter from `arguments`.
            hw = _get_hardware()
            args = {"ssid": arguments["ssid"], "password": arguments["password"]}
            result = await tools.tool_wifi_connect(hardware=hw, **args)

        elif name == "wifi_disconnect":
            hw = _get_hardware()
            result = await tools.tool_wifi_disconnect(hardware=hw)

        elif name == "wifi_ap_start":
            hw = _get_hardware()
            args = {"ssid": arguments["ssid"], "password": arguments["password"]}
            result = await tools.tool_wifi_ap_start(hardware=hw, **args)

        elif name == "wifi_ap_stop":
            hw = _get_hardware()
            result = await tools.tool_wifi_ap_stop(hardware=hw)

        elif name == "wifi_ping":
            hw = _get_hardware()
            result = await tools.tool_wifi_ping(
                hardware=hw,
                host=arguments["host"],
                count=arguments.get("count", 3),
            )

        elif name == "wifi_hostname":
            hw = _get_hardware()
            result = await tools.tool_wifi_hostname(hardware=hw)

        elif name == "wifi_hostname_set":
            hw = _get_hardware()
            result = await tools.tool_wifi_hostname_set(
                hardware=hw,
                name=arguments["name"],
            )

        elif name == "open_bt":
            hw = _get_hardware()
            result = await tools.tool_open_bt(hardware=hw)

        elif name == "close_bt":
            hw = _get_hardware()
            result = await tools.tool_close_bt(hardware=hw)

        elif name == "bt_status":
            hw = _get_hardware()
            result = await tools.tool_bt_status(hardware=hw)

        elif name == "bt_scan":
            hw = _get_hardware()
            result = await tools.tool_bt_scan(hardware=hw)

        elif name == "bt_server_start":
            hw = _get_hardware()
            result = await tools.tool_bt_server_start(
                hardware=hw,
                name=arguments.get("name", "RIG-BLE-TEST"),
            )

        elif name == "bt_reset":
            hw = _get_hardware()
            result = await tools.tool_bt_reset(hardware=hw)

        # -- Cardputer-Adv peripheral tier dispatch -----------------------
        elif name == "lora_status":
            hw = _get_hardware()
            result = await tools.tool_lora_status(hardware=hw)

        elif name == "lora_send":
            # The APPROVAL_WRITE gate above already required literal
            # _confirmed=true and stripped the parameter from `arguments`.
            hw = _get_hardware()
            result = await tools.tool_lora_send(
                hardware=hw, payload=arguments["payload"])

        elif name == "lora_setfreq":
            hw = _get_hardware()
            result = await tools.tool_lora_setfreq(
                hardware=hw, mhz=arguments["mhz"])

        elif name == "lora_rssi":
            hw = _get_hardware()
            result = await tools.tool_lora_rssi(
                hardware=hw,
                interval_ms=arguments.get("interval_ms", 250),
                duration_s=arguments.get("duration_s", 2.0),
            )

        elif name == "lora_cad":
            hw = _get_hardware()
            result = await tools.tool_lora_cad(
                hardware=hw,
                interval_ms=arguments.get("interval_ms", 250),
                duration_s=arguments.get("duration_s", 2.0),
            )

        elif name == "lora_scan":
            hw = _get_hardware()
            result = await tools.tool_lora_scan(
                hardware=hw,
                start_mhz=arguments.get("start_mhz"),
                end_mhz=arguments.get("end_mhz"),
                duration_s=arguments.get("duration_s", 20.0),
            )

        elif name == "lora_receive":
            hw = _get_hardware()
            result = await tools.tool_lora_receive(
                hardware=hw, duration_s=arguments.get("duration_s", 5.0))

        elif name == "lora_config":
            hw = _get_hardware()
            result = await tools.tool_lora_config(
                hardware=hw,
                sck=arguments.get("sck"),
                miso=arguments.get("miso"),
                mosi=arguments.get("mosi"),
                cs=arguments.get("cs"),
                rst=arguments.get("rst"),
                busy=arguments.get("busy"),
                dio1=arguments.get("dio1"),
                custom_profile=arguments.get("custom_profile", False),
            )

        elif name == "gnss_open":
            hw = _get_hardware()
            result = await tools.tool_gnss_open(
                hardware=hw,
                rx_pin=arguments.get("rx_pin"),
                tx_pin=arguments.get("tx_pin"),
                baud=arguments.get("baud"),
            )

        elif name == "gnss_read":
            hw = _get_hardware()
            result = await tools.tool_gnss_read(
                hardware=hw, duration_s=arguments.get("duration_s", 5.0))

        elif name == "gnss_close":
            hw = _get_hardware()
            result = await tools.tool_gnss_close(hardware=hw)

        elif name == "ir_config":
            hw = _get_hardware()
            result = await tools.tool_ir_config(
                hardware=hw,
                tx_pin=arguments.get("tx_pin"),
                rx_pin=arguments.get("rx_pin"),
            )

        elif name == "ir_setprotocol":
            hw = _get_hardware()
            result = await tools.tool_ir_setprotocol(
                hardware=hw,
                protocol=arguments.get("protocol"),
                number=arguments.get("number"),
            )

        elif name == "ir_send":
            # The APPROVAL_WRITE gate above already required literal
            # _confirmed=true and stripped the parameter from `arguments`.
            hw = _get_hardware()
            result = await tools.tool_ir_send(
                hardware=hw,
                address=arguments["address"],
                subaddress=arguments["subaddress"],
                command=arguments["command"],
                protocol=arguments.get("protocol"),
            )

        elif name == "ir_receive":
            hw = _get_hardware()
            result = await tools.tool_ir_receive(
                hardware=hw, duration_s=arguments.get("duration_s", 5.0))

        elif name == "ir_capture_start":
            hw = _get_hardware()
            result = await tools.tool_ir_capture_start(hardware=hw)

        elif name == "ir_capture_read":
            hw = _get_hardware()
            result = await tools.tool_ir_capture_read(hardware=hw)

        elif name == "ir_capture_stop":
            hw = _get_hardware()
            result = await tools.tool_ir_capture_stop(hardware=hw)

        elif name == "ir_close":
            hw = _get_hardware()
            result = await tools.tool_ir_close(hardware=hw)

        elif name == "imu_read":
            hw = _get_hardware()
            result = await tools.tool_imu_read(
                hardware=hw,
                address=arguments.get("address", 0x69),
                register=arguments.get("register", 0x00),
            )

        else:
            result = {"error": f"Unknown tool: {name}"}

    except Exception as exc:
        logger.error("tool=%s error=%s", name, exc)
        result = {"error": str(exc), "tool": name}

    return [TextContent(type="text", text=json.dumps(result, indent=2))]


async def main():
    async with stdio_server() as (read_stream, write_stream):
        await app.run(read_stream, write_stream, app.create_initialization_options())


if __name__ == "__main__":
    import asyncio
    asyncio.run(main())
