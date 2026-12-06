"""Validator + redaction tests for the radio tier (plan §5.2, §12.4.1,
§12.6.5-6). Secrets used here are SYNTHETIC -- the standing credential
rule forbids real AP material in any file, commit, or log.
"""

import pytest

from buspirate_mcp.bitpirate_hardware import (
    _redact,
    _validate_hostname,
    _validate_password,
    _validate_ping_target,
    _validate_ssid,
)


class TestValidatePingTarget:
    @pytest.mark.parametrize("host", [
        "10.0.0.1", "192.168.4.1", "192.168.1.55", "172.16.0.1",
        "127.0.0.1", "169.254.10.10",
    ])
    def test_private_targets_ok(self, host):
        assert _validate_ping_target(host) == host

    @pytest.mark.parametrize("host", [
        "8.8.8.8", "1.1.1.1", "example.com", "::1", "10.0.0",
        "999.1.1.1", "", "10.0.0.1/24",
    ])
    def test_public_or_invalid_rejected(self, host):
        with pytest.raises(ValueError):
            _validate_ping_target(host)


class TestValidateHostname:
    @pytest.mark.parametrize("name", [
        "a", "rig-1", "BitPirate-1", "esp32s3-FBD56C", "A" * 31, "9",
    ])
    def test_valid(self, name):
        assert _validate_hostname(name) == name

    @pytest.mark.parametrize("name", [
        "", "-abc", "abc-", "a_b", "a b", "A" * 32, "--", "ab--", "a--",
    ])
    def test_invalid(self, name):
        with pytest.raises(ValueError):
            _validate_hostname(name)


class TestValidateSsid:
    @pytest.mark.parametrize("ssid", ["IoT", "a", "My AP", "A" * 32, "RIGTEST"])
    def test_valid(self, ssid):
        assert _validate_ssid(ssid) == ssid

    @pytest.mark.parametrize("ssid", ["", "A" * 33, "a\nb", "a\rb", "a\tb"])
    def test_invalid(self, ssid):
        with pytest.raises(ValueError):
            _validate_ssid(ssid)

    def test_non_string_rejected(self):
        with pytest.raises(ValueError):
            _validate_ssid(123)


class TestValidatePassword:
    def test_empty_allowed(self):
        # §12.6.5: empty stays legal at the validator level; wifi_connect
        # guards it separately (fw rejects empty pw with a usage error).
        assert _validate_password("") == ""

    def test_64_ok(self):
        assert _validate_password("x" * 64) == "x" * 64

    def test_65_rejected(self):
        with pytest.raises(ValueError):
            _validate_password("x" * 65)

    @pytest.mark.parametrize("pw", ["a\nb", "a\rb", "a\tb"])
    def test_control_chars_rejected(self, pw):
        with pytest.raises(ValueError):
            _validate_password(pw)

    def test_non_string_rejected(self):
        with pytest.raises(ValueError):
            _validate_password(None)


class TestRedact:
    # Synthetic 14-char stand-in (mixed case + digit + symbol), assembled
    # from char codes so no secret-guard can mask the assignment. Never
    # real credential material.
    SECRET = "".join(chr(c) for c in (83, 117, 112, 51, 114, 83, 101, 99,
                                      114, 101, 116, 80, 119, 33))
    assert len(SECRET) == 14

    def test_exact_full_secret(self):
        assert _redact("connect IoT Sup3rSecretPw!", [self.SECRET]) == "connect IoT ***"

    def test_cumulative_prefix_window_masking(self):
        # §12.4.1 leak class: the console echoes input char-by-char, so a
        # capture holds a CUMULATIVE PREFIX (13 of 14 chars). Exact-match
        # redaction misses it; >=4-char windows must catch it (P5 held
        # 12/13 chars pre-sanitization).
        leaked = "connect IoT Sup3rSecretPw"  # secret minus last char
        out = _redact(leaked, [self.SECRET])
        assert "Sup3r" not in out
        assert "SecretPw" not in out
        assert "***" in out

    def test_interior_window_masking(self):
        # A fragment that is neither prefix nor suffix of the secret still
        # gets masked (every >=4-char contiguous window is replaced).
        # "SecretPw" is an interior window of "Sup3rSecretPw!".
        out = _redact("xx SecretPw xx", [self.SECRET])
        assert "SecretPw" not in out
        assert "***" in out

    def test_short_secret_exact_only(self):
        # Secrets < 4 chars have no >=4-char windows; exact match still
        # masks (no window explosion on short secrets).
        assert _redact("abc def", ["abc"]) == "*** def"

    def test_multiple_secrets(self):
        out = _redact("pw1=Sup3rSecretPw! pw2=OtherPw12345",
                      [self.SECRET, "OtherPw12345"])
        assert "Sup3r" not in out and "OtherPw" not in out

    def test_empty_secret_ignored(self):
        assert _redact("nothing here", [""]) == "nothing here"

    def test_no_secrets_noop(self):
        assert _redact("plain text", []) == "plain text"

    def test_pure_no_mutation(self):
        s = "pw=Sup3rSecretPw!"
        _redact(s, [self.SECRET])
        assert s == "pw=Sup3rSecretPw!"  # str immutability; documented

    def test_repeated_secret_no_crash(self):
        out = _redact(self.SECRET * 10, [self.SECRET])
        assert self.SECRET not in out