"""Radio tier tests: tier-map completeness + policy-exclusion absence.

Plan: ~/.hermes/plans/2026-12-05_radio-tier-design.md §3, §5.5, §12.6.1.
No hardware, no server import (source-scanned) -- offline by design.
"""
import re
from pathlib import Path

from buspirate_mcp.safety import SafetyTier, classify_tool, _TOOL_TIERS

SERVER_PY = Path(__file__).resolve().parents[1] / "src" / "buspirate_mcp" / "server.py"

# §3 tool inventory -- the 17 radio tools and their fixed tiers.
RADIO_TOOLS = {
    # READ_ONLY (6)
    "wifi_status": SafetyTier.READ_ONLY,
    "wifi_scan": SafetyTier.READ_ONLY,
    "wifi_ping": SafetyTier.READ_ONLY,
    "wifi_hostname": SafetyTier.READ_ONLY,
    "bt_status": SafetyTier.READ_ONLY,
    "bt_scan": SafetyTier.READ_ONLY,
    # ALLOWED_WRITE (10)
    "open_wifi": SafetyTier.ALLOWED_WRITE,
    "close_wifi": SafetyTier.ALLOWED_WRITE,
    "wifi_disconnect": SafetyTier.ALLOWED_WRITE,
    "wifi_ap_start": SafetyTier.ALLOWED_WRITE,
    "wifi_ap_stop": SafetyTier.ALLOWED_WRITE,
    "wifi_hostname_set": SafetyTier.ALLOWED_WRITE,
    "open_bt": SafetyTier.ALLOWED_WRITE,
    "close_bt": SafetyTier.ALLOWED_WRITE,
    "bt_server_start": SafetyTier.ALLOWED_WRITE,
    "bt_reset": SafetyTier.ALLOWED_WRITE,
    # APPROVAL_WRITE (1) -- credentials + NVS persistence + network-state change
    "wifi_connect": SafetyTier.APPROVAL_WRITE,
}

# §1.2 excluded command roots: offensive (deauth/flood/spam), passive capture
# (sniff/waterfall), external-infra probing (probe/repeater/extender/nmap/
# discovery), identity (spoof), remote-access clients (ssh/telnet/nc/modbus/
# http/lookup), HID injection (pair/keyboard/mouse). Per §12.6.1 the substring
# check is scoped to the 17 RADIO tool names -- existing legitimate tools
# (spi_probe) contain some roots and are untouched by this policy.
EXCLUDED_ROOTS = (
    "deauth", "flood", "spam", "spoof", "probe", "sniff", "waterfall",
    "repeater", "extender", "nmap", "discovery", "ssh", "telnet", "nc",
    "modbus", "http", "lookup", "pair", "keyboard", "mouse",
)


class TestRadioTiers:
    def test_radio_tool_count(self):
        assert len(RADIO_TOOLS) == 17

    def test_all_radio_tools_classified(self):
        for name, tier in RADIO_TOOLS.items():
            assert classify_tool(name) == tier, f"{name} wrong/missing tier"

    def test_policy_exclusions_absent_from_radio_names(self):
        for name in RADIO_TOOLS:
            for root in EXCLUDED_ROOTS:
                assert root not in name, f"{name} contains excluded root {root!r}"

    def test_every_server_tool_has_a_tier(self):
        # Registry <-> tier-map sync (§12.6.1): every Tool(name=...) and every
        # dispatch-branch name in server.py must exist in _TOOL_TIERS, else
        # classify_tool() raises at call time (the gauntlet failure mode).
        src = SERVER_PY.read_text()
        registry = set(re.findall(r'name="([a-z0-9_]+)"', src))
        dispatch = set(re.findall(r'elif name == "([a-z0-9_]+)"', src))
        assert registry, "no Tool(name=...) entries found in server.py"
        assert dispatch, "no dispatch branches found in server.py"
        for name in registry | dispatch:
            assert name in _TOOL_TIERS, (
                f"{name} referenced by server.py but missing from _TOOL_TIERS")

    def test_radio_tools_registered_and_dispatched(self):
        src = SERVER_PY.read_text()
        for name in RADIO_TOOLS:
            assert f'name="{name}"' in src, f"{name} missing from TOOL_DEFINITIONS"
            assert f'elif name == "{name}"' in src, f"{name} missing from dispatch"

    def test_wifi_connect_is_the_only_radio_approval_tool(self):
        approval = [n for n, t in RADIO_TOOLS.items()
                    if t == SafetyTier.APPROVAL_WRITE]
        assert approval == ["wifi_connect"]
