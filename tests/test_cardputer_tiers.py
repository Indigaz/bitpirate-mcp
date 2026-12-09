"""Cardputer-Adv peripheral tier tests: tier-map completeness + policy
exclusion absence + driver surface (offline; no hardware, no serial).

Plan: ~/.hermes/plans/2026-12-07_cardputer-peripheral-tier-design.md §4.
Mirrors tests/test_radio_tiers.py.
"""
import re
from pathlib import Path

import pytest

from buspirate_mcp.bitpirate_hardware import BitPirateHardware
from buspirate_mcp.safety import SafetyTier, classify_tool, _TOOL_TIERS

SERVER_PY = Path(__file__).resolve().parents[1] / "src" / "buspirate_mcp" / "server.py"

# §4 tool inventory -- the 20 cardputer tools and their fixed tiers.
CARDPUTER_TOOLS = {
    # READ_ONLY (9): passive monitors + register peeks
    "lora_status": SafetyTier.READ_ONLY,
    "lora_rssi": SafetyTier.READ_ONLY,
    "lora_cad": SafetyTier.READ_ONLY,
    "lora_scan": SafetyTier.READ_ONLY,
    "lora_receive": SafetyTier.READ_ONLY,
    "gnss_read": SafetyTier.READ_ONLY,
    "ir_receive": SafetyTier.READ_ONLY,
    "ir_capture_read": SafetyTier.READ_ONLY,
    "imu_read": SafetyTier.READ_ONLY,
    # ALLOWED_WRITE (9): board configuration / mode state, no emission
    "lora_setfreq": SafetyTier.ALLOWED_WRITE,
    "lora_config": SafetyTier.ALLOWED_WRITE,
    "gnss_open": SafetyTier.ALLOWED_WRITE,
    "gnss_close": SafetyTier.ALLOWED_WRITE,
    "ir_config": SafetyTier.ALLOWED_WRITE,
    "ir_setprotocol": SafetyTier.ALLOWED_WRITE,
    "ir_capture_start": SafetyTier.ALLOWED_WRITE,
    "ir_capture_stop": SafetyTier.ALLOWED_WRITE,
    "ir_close": SafetyTier.ALLOWED_WRITE,
    # APPROVAL_WRITE (2): RF / IR emission
    "lora_send": SafetyTier.APPROVAL_WRITE,
    "ir_send": SafetyTier.APPROVAL_WRITE,
}

# Firmware emission/attack verbs that must NEVER become MCP tool names
# (policy mirrors radio tier §1.2): jam/spam/cw/ear, waterfall, replay,
# record/load, devicebgone, meshtastic, remote, plus the generic offensive
# roots. Scoped to the 20 CARDPUTER tool names only.
EXCLUDED_ROOTS = (
    "jam", "spam", "flood", "spoof", "deauth", "waterfall", "replay",
    "record", "load", "remote", "devicebgone", "meshtastic", "ear",
    "airtime", "cw", "sniff", "probe", "discovery",
)


class TestCardputerTiers:
    def test_cardputer_tool_count(self):
        assert len(CARDPUTER_TOOLS) == 20

    def test_all_cardputer_tools_classified(self):
        for name, tier in CARDPUTER_TOOLS.items():
            assert classify_tool(name) == tier, f"{name} wrong/missing tier"

    def test_policy_exclusions_absent_from_cardputer_names(self):
        for name in CARDPUTER_TOOLS:
            for root in EXCLUDED_ROOTS:
                assert root not in name, f"{name} contains excluded root {root!r}"

    def test_every_server_tool_has_a_tier(self):
        # Registry <-> tier-map sync: every Tool(name=...) and dispatch name
        # in server.py must exist in _TOOL_TIERS (same contract as radio).
        src = SERVER_PY.read_text()
        registry = set(re.findall(r'name="([a-z0-9_]+)"', src))
        dispatch = set(re.findall(r'elif name == "([a-z0-9_]+)"', src))
        assert registry, "no Tool(name=...) entries found in server.py"
        assert dispatch, "no dispatch branches found in server.py"
        for name in registry | dispatch:
            assert name in _TOOL_TIERS, (
                f"{name} referenced by server.py but missing from _TOOL_TIERS")

    def test_cardputer_tools_registered_and_dispatched(self):
        src = SERVER_PY.read_text()
        for name in CARDPUTER_TOOLS:
            assert f'name="{name}"' in src, f"{name} missing from TOOL_DEFINITIONS"
            assert f'elif name == "{name}"' in src, f"{name} missing from dispatch"

    def test_emission_tools_are_the_only_cardputer_approval_tools(self):
        approval = [n for n, t in CARDPUTER_TOOLS.items()
                    if t == SafetyTier.APPROVAL_WRITE]
        assert sorted(approval) == ["ir_send", "lora_send"]

    def test_approval_tools_have_confirmed_param_and_annotations(self):
        # lora_send / ir_send schemas must carry _confirmed + destructiveHint
        # (the server gate strips _confirmed; clients prompt on the hint).
        src = SERVER_PY.read_text()
        for name in ("lora_send", "ir_send"):
            i = src.index(f'name="{name}"')
            chunk = src[i:i + 1600]
            assert '"_confirmed"' in chunk, f"{name} schema missing _confirmed"
            assert "destructiveHint" in chunk, f"{name} missing annotations"


class TestCardputerDriverSurface:
    """Offline driver checks (constructor opens no serial)."""

    def _hw(self) -> BitPirateHardware:
        return BitPirateHardware()

    def test_all_cardputer_methods_exist(self):
        hw = self._hw()
        for name in CARDPUTER_TOOLS:
            assert callable(getattr(hw, name, None)), f"missing method {name}"

    def test_cardputer_pin_validation(self):
        hw = self._hw()
        # LoRa RST=3 must be ACCEPTED (rig PROTECTED_PINS would reject it).
        assert hw._validate_cardputer_pin(3) == 3
        assert hw._validate_cardputer_pin(40) == 40
        # Board strapping pins rejected.
        for bad in (19, 20, 38):
            try:
                hw._validate_cardputer_pin(bad)
                raise AssertionError(f"pin {bad} should be protected")
            except ValueError:
                pass
        # Range + type guards.
        for bad in (-1, 49, "8", True):
            try:
                hw._validate_cardputer_pin(bad)
                raise AssertionError(f"pin {bad!r} should be rejected")
            except ValueError:
                pass

    def test_lora_send_validators(self):
        hw = self._hw()
        with pytest.raises(ValueError):
            hw.lora_send("")            # empty
        with pytest.raises(ValueError):
            hw.lora_send("x" * 65)      # too long
        with pytest.raises(ValueError):
            hw.lora_send("bad\nnewline")  # control char
        with pytest.raises(ValueError):
            hw.lora_send(None)          # wrong type

    def test_lora_setfreq_validators(self):
        hw = self._hw()
        with pytest.raises(ValueError):
            hw.lora_setfreq(859.0)      # below cap band
        with pytest.raises(ValueError):
            hw.lora_setfreq(931.0)      # above cap band
        with pytest.raises(ValueError):
            hw.lora_setfreq("868")      # wrong type

    def test_imu_read_validators(self):
        hw = self._hw()
        with pytest.raises(ValueError):
            hw.imu_read(address=0x07)   # reserved range
        with pytest.raises(ValueError):
            hw.imu_read(register=0x100)  # out of byte range

    def test_ir_send_validators(self):
        hw = self._hw()
        with pytest.raises(ValueError):
            hw.ir_send(address=-1, subaddress=0, command=0)
        with pytest.raises(ValueError):
            hw.ir_send(address=0, subaddress=-2, command=0)
        with pytest.raises(ValueError):
            hw.ir_send(address=0, subaddress=0, command=40000)

    def test_ir_setprotocol_requires_exactly_one(self):
        hw = self._hw()
        with pytest.raises(ValueError):
            hw.ir_setprotocol()                       # neither
        with pytest.raises(ValueError):
            hw.ir_setprotocol(protocol="nec1", number=1)  # both

    def test_monitor_duration_validators(self):
        hw = self._hw()
        with pytest.raises(ValueError):
            hw.lora_rssi(interval_ms=5)      # below 20
        with pytest.raises(ValueError):
            hw.lora_rssi(duration_s=0.1)     # below 0.2
        with pytest.raises(ValueError):
            hw.gnss_read(duration_s=100.0)   # above 60
        with pytest.raises(ValueError):
            hw.lora_scan(duration_s=0.5)     # below 1