"""Three-tier safety model for BusPirate MCP tools.

Tiers:
  read-only       -- full autonomy, no side effects
  allowed-write   -- autonomous, all calls logged
  approval-write  -- blocks until human confirms
"""

from __future__ import annotations

from enum import Enum


class SafetyTier(Enum):
    READ_ONLY = "read-only"
    ALLOWED_WRITE = "allowed-write"
    APPROVAL_WRITE = "approval-write"


_TOOL_TIERS: dict[str, SafetyTier] = {
    "list_devices": SafetyTier.READ_ONLY,
    "verify_connection": SafetyTier.READ_ONLY,
    "scan_baud": SafetyTier.READ_ONLY,
    "read_output": SafetyTier.READ_ONLY,
    "open_uart": SafetyTier.ALLOWED_WRITE,
    "send_command": SafetyTier.ALLOWED_WRITE,
    "close_uart": SafetyTier.ALLOWED_WRITE,
    "uart_ping": SafetyTier.ALLOWED_WRITE,
    "set_voltage": SafetyTier.APPROVAL_WRITE,
    "set_power": SafetyTier.APPROVAL_WRITE,
    "enter_download_mode": SafetyTier.ALLOWED_WRITE,
    "read_flash": SafetyTier.ALLOWED_WRITE,
    # SPI
    "open_spi": SafetyTier.ALLOWED_WRITE,
    "spi_probe": SafetyTier.READ_ONLY,
    "spi_read": SafetyTier.READ_ONLY,
    "spi_dump": SafetyTier.READ_ONLY,
    "spi_write": SafetyTier.APPROVAL_WRITE,
    "spi_transfer": SafetyTier.READ_ONLY,
    "close_spi": SafetyTier.ALLOWED_WRITE,
    "spi_config": SafetyTier.ALLOWED_WRITE,
    "spi_flash_analyze": SafetyTier.READ_ONLY,
    "spi_flash_search": SafetyTier.READ_ONLY,
    "spi_flash_strings": SafetyTier.READ_ONLY,
    "spi_flash_erase": SafetyTier.APPROVAL_WRITE,
    # I2C
    "open_i2c": SafetyTier.ALLOWED_WRITE,
    "i2c_scan": SafetyTier.READ_ONLY,
    "i2c_read": SafetyTier.READ_ONLY,
    "i2c_write": SafetyTier.APPROVAL_WRITE,
    "i2c_dump": SafetyTier.READ_ONLY,
    "close_i2c": SafetyTier.ALLOWED_WRITE,
    # 1-Wire
    "open_1wire": SafetyTier.ALLOWED_WRITE,
    "onewire_search": SafetyTier.READ_ONLY,
    "onewire_read": SafetyTier.READ_ONLY,
    "onewire_ping": SafetyTier.READ_ONLY,
    "onewire_temp": SafetyTier.READ_ONLY,
    "onewire_write_spad": SafetyTier.ALLOWED_WRITE,
    "close_1wire": SafetyTier.ALLOWED_WRITE,
    # Scope / Measure (Phase 5)
    "measure_pin": SafetyTier.READ_ONLY,
    "measure_frequency": SafetyTier.READ_ONLY,
    "capture": SafetyTier.READ_ONLY,
    # DIO digital + PWM (Tier 3)
    "set_pin": SafetyTier.ALLOWED_WRITE,
    "read_pin": SafetyTier.READ_ONLY,
    "pulse": SafetyTier.ALLOWED_WRITE,
    "dio_toggle": SafetyTier.ALLOWED_WRITE,
    "pull_up": SafetyTier.ALLOWED_WRITE,
    "pull_down": SafetyTier.ALLOWED_WRITE,
    "pwm_set": SafetyTier.ALLOWED_WRITE,
    "pwm_stop": SafetyTier.ALLOWED_WRITE,
    # I2C bidirectional + servo (Tier 4)
    "servo_set": SafetyTier.ALLOWED_WRITE,
    "i2c_ping": SafetyTier.READ_ONLY,
    "open_i2c_slave": SafetyTier.ALLOWED_WRITE,
    "i2c_slave_log": SafetyTier.READ_ONLY,
    "close_i2c_slave": SafetyTier.ALLOWED_WRITE,
    # Radio (Wi-Fi / Bluetooth) -- plan 2026-12-05_radio-tier-design.md §3.
    # Policy §1.2: offensive/capture/identity/remote-access verbs (deauth,
    # flood, spam, spoof, sniff, probe, waterfall, repeater, nmap, ssh-class,
    # HID injection...) are NEVER exposed as tools; tests/test_radio_tiers.py
    # asserts their absence from every radio tool name.
    "open_wifi": SafetyTier.ALLOWED_WRITE,
    "close_wifi": SafetyTier.ALLOWED_WRITE,
    "wifi_status": SafetyTier.READ_ONLY,
    "wifi_scan": SafetyTier.READ_ONLY,
    # APPROVAL_WRITE: carries credentials, persists them to the board's NVS,
    # and changes network state (plan §3 row 5).
    "wifi_connect": SafetyTier.APPROVAL_WRITE,
    "wifi_disconnect": SafetyTier.ALLOWED_WRITE,
    "wifi_ap_start": SafetyTier.ALLOWED_WRITE,
    "wifi_ap_stop": SafetyTier.ALLOWED_WRITE,
    # READ_ONLY but target-validated: private/loopback/link-local IPv4 only
    # (plan §10 R7, consistent with spi_transfer/measure_* precedent).
    "wifi_ping": SafetyTier.READ_ONLY,
    "wifi_hostname": SafetyTier.READ_ONLY,
    "wifi_hostname_set": SafetyTier.ALLOWED_WRITE,
    "open_bt": SafetyTier.ALLOWED_WRITE,
    "close_bt": SafetyTier.ALLOWED_WRITE,
    "bt_status": SafetyTier.READ_ONLY,
    "bt_scan": SafetyTier.READ_ONLY,
    "bt_server_start": SafetyTier.ALLOWED_WRITE,
    "bt_reset": SafetyTier.ALLOWED_WRITE,
    # Cardputer-Adv peripheral tier (LoRa / GNSS / IR / IMU) -- plan
    # 2026-12-07_cardputer-peripheral-tier-design.md §4. Policy mirrors the
    # radio tier §1.2: emission verbs (jam, spam, cw/ear, waterfall, replay,
    # record/load, devicebgone, meshtastic, remote) are NEVER exposed as
    # tools; tests/test_cardputer_tiers.py asserts their absence from every
    # cardputer tool name. RF/IR transmission tools are APPROVAL_WRITE.
    # READ_ONLY: passive monitors + register peeks.
    "lora_status": SafetyTier.READ_ONLY,
    "lora_rssi": SafetyTier.READ_ONLY,
    "lora_cad": SafetyTier.READ_ONLY,
    "lora_scan": SafetyTier.READ_ONLY,
    "lora_receive": SafetyTier.READ_ONLY,
    "gnss_read": SafetyTier.READ_ONLY,
    "ir_receive": SafetyTier.READ_ONLY,
    "ir_capture_read": SafetyTier.READ_ONLY,
    "imu_read": SafetyTier.READ_ONLY,
    # ALLOWED_WRITE: board configuration / mode state, no emission.
    "lora_setfreq": SafetyTier.ALLOWED_WRITE,
    "lora_config": SafetyTier.ALLOWED_WRITE,
    "gnss_open": SafetyTier.ALLOWED_WRITE,
    "gnss_close": SafetyTier.ALLOWED_WRITE,
    "ir_config": SafetyTier.ALLOWED_WRITE,
    "ir_setprotocol": SafetyTier.ALLOWED_WRITE,
    "ir_capture_start": SafetyTier.ALLOWED_WRITE,
    "ir_capture_stop": SafetyTier.ALLOWED_WRITE,
    "ir_close": SafetyTier.ALLOWED_WRITE,
    # APPROVAL_WRITE: RF / IR emission (antenna-mandatory + emission gate).
    "lora_send": SafetyTier.APPROVAL_WRITE,
    "ir_send": SafetyTier.APPROVAL_WRITE,
    # Logic Analyzer (FALA)
    # (Logic analyzer tools removed -- no FALA on the ESP32-Bit-Pirate)
}


def classify_tool(tool_name: str) -> SafetyTier:
    """Return the safety tier for a tool name."""
    tier = _TOOL_TIERS.get(tool_name)
    if tier is None:
        raise ValueError(f"Unknown tool: {tool_name}")
    return tier


def validate_voltage_range(voltage_v: float, current_limit_ma: int) -> None:
    """Raise ValueError if voltage/current params are out of safe range.

    BusPirate 6 supports 0.8-5.0V and 0-500mA.
    """
    if voltage_v < 0.8 or voltage_v > 5.0:
        raise ValueError(
            f"Voltage {voltage_v}V out of range. "
            f"BusPirate 6 supports 0.8V to 5.0V."
        )
    if current_limit_ma < 0:
        raise ValueError(
            f"Current limit must be >= 0, got {current_limit_ma}mA."
        )
    if current_limit_ma > 500:
        raise ValueError(
            f"Current limit {current_limit_ma}mA exceeds max 500mA."
        )
