<p align="center">
  <img src="assets/banner.png" alt="Bit Pirate MCP — agent-driven multibus bench for the ESP32-Bit-Pirate" width="1200">
</p>

An [MCP](https://modelcontextprotocol.io/) server for the
[ESP32-Bit-Pirate](https://github.com/geo-tp/ESP32-Bit-Pirate) - an open-source,
ESP32-S3-based clone of the Bus Pirate multibus tool. It exposes the bench's
UART, SPI (incl. the on-device flash shell), I2C (master **and** slave),
1-Wire, GPIO, PWM, scope/measure, **Wi-Fi/BLE radio** and **Cardputer-Adv
peripherals** (IR, LoRa, GNSS, IMU) capabilities as MCP tools over stdio, so
an AI agent can probe, dump and analyze firmware on a target board
end-to-end: attach a device to the ESP32, let the agent drive the tools, and
get extracted binaries and analysis out the other end. It detects firmware
capability gaps in-band and degrades gracefully on the official v1.8 release -
clear per-command errors instead of timeouts, and a blocking-receive IR
capture fallback - proven on stock hardware.

A port of [buspirate-mcp](https://github.com/mplogas/buspirate-mcp)
(Marc Plogas, MIT) from the BusPirate 6's BPIO2 binary protocol to the
Bit-Pirate's text-console protocol. The tool/dispatch/session/safety layers are
largely kept verbatim; the device layer was replaced and re-grounded in the
Bit-Pirate v1.8 firmware source.

## What makes this different from the upstream

| | buspirate-mcp (BP6) | bitpirate-mcp (ESP32-Bit-Pirate) |
|---|---|---|
| Transport | BPIO2 flatbuffers over a 2nd CDC port | Plain text console at 115200 baud (single CDC port) |
| Device layer | `hardware.py` (BPIO2 SDK, submodule) | `bitpirate_hardware.py` (prompt/marker-aware console driver, no vendor deps) |
| Flash work | Manual JEDEC sequences + host-side page program/erase | **Native firmware flash shell**: probe, on-device analysis, search, strings, read, raw dump, patch write, full erase |
| On-device analysis | None | `BinaryAnalyzer` in firmware: file signatures, secret patterns (keys/hashes/URLs), entropy summary |
| Raw transactions | `spi_transfer` byte arrays | BP6-style instruction syntax `[0x9F r:3]` dispatched by the firmware |
| Logic analyzer | FALA (5 tools, 75 MHz, 8 ch) | Removed - no FALA; `verify_connection` uses the DIO `measure` edge/frequency detector; `measure_pin`/`measure_frequency`/`capture` cover DIO timing |
| Power supply | Hardware PSU (3 tools) | None on the bare devkit - tools report `psu: unavailable` gracefully |
| Signal timing | Fast binary protocol | ~2 s per menu round-trip (firmware main-loop latency); raw dump is serial-bottlenecked (~11.5 KB/s) |
| Radio | None | 17 Wi-Fi/BLE tools over the firmware's WIFI/BLUETOOTH console modes - scan, status, connect (approval-gated), AP role, ping, hostname, BLE scan/server |
| Cardputer peripherals | None | 20 tools for the M5Stack Cardputer-Adv add-on board - IR tx/rx + background capture, LoRa SX1262, GNSS ATGM336H (NMEA), BMI270 IMU; both emissions approval-gated |

Gains: the Bit-Pirate is *stronger* for RE than the BP6 in one key respect -
the firmware does binary analysis **on the device** (39 secret patterns, file
signature table, entropy), so `spi_flash_analyze` returns findings without
pulling the whole image first. It is also cheaper (~$15 board + devkit vs $100+).

## Architecture

```
MCP client (Claude Code, Hermes, any MCP host)
  |  stdio
  v
server.py            tool definitions + dispatch + safety tiers + session mgmt
  |
  v
tools.py             90 tool implementations (protocol-agnostic where possible)
  |
  v
bitpirate_hardware.py  THE device layer (the only firmware-specific module)
  |  pyserial, /dev/ttyACM0 @115200
  v
ESP32-S3 running ESP32-Bit-Pirate firmware (text console)
```

The console driver has two read modes, both grounded in the firmware's actual
output:

- **Prompt-aware reads** - command, then read until the trailing mode prompt
  (`DIO> `, `SPI> `, …) matches at the *end* of the transcript. Used for mode
  switches, DIO, and instruction-syntax transactions.
- **Marker-aware reads** - shell flows (flash shell, config wizard) don't end
  at a mode prompt; the driver reads until a known completion marker
  (`=== SPI Flash Shell ===`, `SPI Flash Dump: Done.`, `SPI configured.`, …)
  and answers intermediate prompts in the exact order the firmware asks them.

A quadratic-echo line-length guard (250 chars) protects the firmware's
`getLine` input path.

Every command string in the driver was taken from the v1.8 firmware source -
`SpiFlashShell.cpp`, `SpiController.cpp`, `DioController.cpp`,
`UserInputManager.cpp`, `ActionDispatcher.cpp` - not assumed.

## Tools (90)

Safety tiers: **read-only** (full autonomy), **allowed-write** (autonomous,
logged), **approval-write** (blocks until a human confirms with
`_confirmed: true` *and* the firmware's own confirmation prompts are driven -
double-gated for destructive operations).

### Session & UART
| Tool | Tier | Notes |
|---|---|---|
| `list_devices` | read-only | USB CDC console ports |
| `verify_connection` | read-only | DIO `measure` edge/frequency detector on TX/RX |
| `scan_baud` | read-only | baud probing over a UART session |
| `open_uart` / `send_command` / `close_uart` | allowed-write | console interaction with targets |
| `uart_ping` | allowed-write | probe burst (message x repeats) + bounded response capture with echo count |
| `read_output` | read-only | non-blocking capture of target output |
| `enter_download_mode` | allowed-write | boot/EN pin toggling (0-48 GPIO) |
| `read_flash` | allowed-write | esptool through the firmware UART **bridge** |

### SPI (incl. on-device flash shell)
| Tool | Tier | Notes |
|---|---|---|
| `open_spi` / `close_spi` | allowed-write | mode switch + engagement session; close exits the flash shell |
| `spi_probe` | read-only | firmware flash probe: JEDEC ID, manufacturer, model, capacity |
| `spi_read` | read-only | region read as hexdump |
| `spi_dump` | read-only | **raw full-chip dump to a file** - the workhorse for RE |
| `spi_write` | **approval-write** | patch write from file/hex/ASCII, auto-erase option |
| `spi_transfer` | read-only | BP6-style instruction `[0x9F r:3]` (JEDEC, status, custom sequences) |
| `spi_config` | allowed-write | MOSI/MISO/SCLK/CS pins + 1-80 MHz + WP/HOLD (NVS-persisted) |
| `spi_flash_analyze` | read-only | on-device BinaryAnalyzer: file signatures, secrets, entropy |
| `spi_flash_search` | read-only | string search (1-32 bytes) with context |
| `spi_flash_strings` | read-only | printable-string extraction |
| `spi_flash_erase` | **approval-write** | full-chip erase - destructive |

### I2C (master + slave)
| Tool | Tier | Notes |
|---|---|---|
| `open_i2c` / `close_i2c` | allowed-write | engagement session |
| `i2c_ping` | read-only | single-byte ping (ack/no-ack) |
| `i2c_scan` | read-only | bus scan |
| `i2c_read` / `i2c_dump` | read-only | register read / range dump |
| `i2c_write` | **approval-write** | register write |
| `open_i2c_slave` / `close_i2c_slave` | allowed-write | bench as **I2C slave**: a target master can write to / read from the bench |
| `i2c_slave_log` | read-only | mid-session capture of what a target master sent |

### 1-Wire (incl. DS18B20 lifecycle)
| Tool | Tier | Notes |
|---|---|---|
| `open_1wire` / `close_1wire` | allowed-write | engagement session |
| `onewire_search` | read-only | ROM search (multi-device aware) |
| `onewire_ping` | read-only | presence detect |
| `onewire_temp` | read-only | DS18B20 convert + read (CRC-checked by firmware) |
| `onewire_read` | read-only | scratchpad read-back |
| `onewire_write_spad` | allowed-write | scratchpad program (e.g. temperature-set for test emulators) |

### DIO, PWM & measurement
| Tool | Tier | Notes |
|---|---|---|
| `set_pin` / `read_pin` | allowed / read | GPIO drive and sample |
| `dio_toggle` | allowed-write | read a pin and drive the opposite level |
| `pulse` | allowed-write | timed pulse on a pin |
| `pull_up` / `pull_down` | allowed-write | weak-pull configuration |
| `pwm_set` / `pwm_stop` | allowed-write | hardware PWM (50 Hz-~100 kHz) |
| `servo_set` | allowed-write | 50 Hz pulse-width servo control |
| `measure_pin` | read-only | edge/level timing on a pin |
| `measure_frequency` | read-only | frequency measurement |
| `capture` | read-only | bounded logic capture (hex) |

### PSU (hardware-dependent)
| Tool | Tier | Notes |
|---|---|---|
| `set_voltage` / `set_power` | **approval-write** | report `psu: unavailable` (no PSU on the bare devkit) |

### Wi-Fi & BLE (radio tier)
| Tool | Tier | Notes |
|---|---|---|
| `open_wifi` / `close_wifi` | allowed-write | WIFI-mode engage/disengage session |
| `wifi_status` | read-only | mode, IP, MACs, connection state (parsed status block) |
| `wifi_scan` | read-only | AP scan: SSID/RSSI/channel/auth rows |
| `wifi_connect` | **approval-write** | join an AP - carries credentials, persists them to the board's NVS, changes network state |
| `wifi_disconnect` | allowed-write | leave the current AP |
| `wifi_ap_start` / `wifi_ap_stop` | allowed-write | firmware AP role (default gateway 192.168.4.1) |
| `wifi_ping` | read-only | ICMP ping - target-validated (private/loopback/link-local IPv4 only) |
| `wifi_hostname` / `wifi_hostname_set` | read / allowed-write | STA hostname get/set |
| `open_bt` / `close_bt` | allowed-write | BLUETOOTH-mode session |
| `bt_status` | read-only | controller status |
| `bt_scan` | read-only | Bluetooth device scan (~11 s window) |
| `bt_server_start` | allowed-write | GATT server bring-up |
| `bt_reset` | allowed-write | controller reset |

Console-driven over the firmware's existing WIFI/BLUETOOTH modes - zero
firmware changes, zero new wires. Credential hygiene: `wifi_connect` is the
tier's only approval-write; the call log and the battery's tee side-log mask
every >=4-char window of any registered secret, so passwords never reach
disk. Offensive verbs (deauth/flood/etc.) are policy-excluded and
test-asserted.

### Cardputer peripherals (IR · LoRa · GNSS · IMU)
| Tool | Tier | Notes |
|---|---|---|
| `lora_status` | read-only | radio state + profile (freq/BW/SF/CR/power), SPI/pin map |
| `lora_setfreq` | allowed-write | center frequency, validated + persisted (860.0-930.0 MHz cap band) |
| `lora_rssi` | read-only | passive RSSI monitor over a sampling window (avg/min/max dBm) |
| `lora_cad` | read-only | passive channel-activity detection (Checks/Detected) |
| `lora_scan` | read-only | passive RSSI scan across a frequency window with dwell |
| `lora_receive` | read-only | passive packet capture (Packets/Errors over duration) |
| `lora_config` | allowed-write | SX1262 pin-map (re)configuration; unset pins keep firmware defaults |
| `lora_send` | **approval-write** | LoRa TX (ASCII 1-64 chars) - RF emission, requires `_confirmed: true` |
| `gnss_open` / `gnss_close` | allowed-write | UART session for the ATGM336H-6N (RX 13 / TX 15, 115200); close releases the pins |
| `gnss_read` | read-only | sniff + parse the NMEA stream: fix, lat/lon, sats, HDOP, antenna status |
| `ir_config` | allowed-write | IR TX/RX pin (re)configuration (defaults TX=44 onboard emitter, RX=1) |
| `ir_setprotocol` | allowed-write | protocol by name ('nec1', ...) or menu number |
| `ir_send` | **approval-write** | IR TX (3 repeats) - emission, requires `_confirmed: true` |
| `ir_receive` | read-only | one-shot decode monitor over duration (protocol/device/command) |
| `ir_capture_start` / `ir_capture_stop` | allowed-write | arm/stop the **background capture task** (non-blocking, idempotent) |
| `ir_capture_read` | read-only | read captured frames without stopping the capture |
| `ir_close` | allowed-write | leave INFRARED mode, release the IR pins |
| `imu_read` | read-only | BMI270 over the cap I2C bus (SDA=8/SCL=9): WHO_AM_I default, any register read |

Console-driven over the firmware's existing modes; the background-capture
tools ride the fork's `recvarm`/`recvread`/`recvstop` FreeRTOS task (bench
patch, `Indigaz/ESP32-Bit-Pirate@pioarduino`). Emission verbs the firmware
knows but must never become tools (`jam`, `spam`, `cw`/`ear`, `waterfall`,
`replay`, `record`/`load`, `devicebgone`, `meshtastic`, `remote`) are
asserted absent by `tests/test_cardputer_tiers.py`; the `_confirmed` gate
parameter is stripped from `arguments` after the approval check.

## Firmware compatibility

The driver targets the official ESP32-Bit-Pirate console protocol, but some
console commands it uses post-date the **v1.8 release**. The driver detects
missing commands in-band on first use (the firmware answers
`Unknown command. Available X commands:`), caches the result per session, and
returns a clear `FirmwareCapabilityError` — e.g. `Firmware lacks 'xfer' - raw
1-Wire transfer (xfer) landed upstream after the v1.8 release (PR #201,
merged 2026-12-01); flash a post-v1.8 build` — instead of timing out. Repeat
calls fast-fail without touching the wire. Verified on official v1.8
hardware 2026-12-09: a 12/12-step on-device proof (see Testing &
verification) exercised every row below on a stock Cardputer-Adv.

| Tool group | Official v1.8 | Post-v1.8 upstream* | Bench fork** |
|---|---|---|---|
| DIO / PWM / servo, I2C (scan/read/write/config/slave), IMU, SPI/flash, 1-Wire (ping/read/scan/temp/write-sp), Wi-Fi/BLE, I2S play | ✅ | ✅ | ✅ |
| LoRa (status/send/rssi/cad/scan/receive/config) | ✅† | ✅ | ✅ |
| GNSS open/read/close (sniff-based NMEA) | ✅ | ✅ | ✅ |
| IR send / receive / setprotocol | ✅ | ✅ | ✅ |
| UART reads (read_output / scan_baud / uart_ping — `uread`) | ❌ clear error | ✅ | ✅ |
| 1-Wire raw transfer (onewire_search / onewire_read — `xfer`) | ❌ clear error | ✅ | ✅ |
| measure_pin / capture / measure_frequency (`wizreport` / `logiccap` / `freqms`) | ❌ clear error | ✅ | ✅ |
| ir_capture_start / read / stop | ⚠️ blocking-receive fallback | ⚠️ fallback | ✅ native task |

\* geo-tp `pioarduino` after 2026-12-01 (PRs #201–#203 merged upstream).
\*\* Indigaz/ESP32-Bit-Pirate `pioarduino` (adds background IR capture
`recvarm`/`recvread`/`recvstop` + timed terminal select for headless boots).

† LoRa on the **Cardputer-Adv** under official v1.8: `lora_status` verified
working 2026-12-09 (full profile + cap pins). The cap radio's PI4IOE
power/antenna bring-up (upstream `d5a16774`) postdates v1.8, so the transmit
path is unverified on stock builds - use a post-v1.8 build for Cardputer
LoRa send.

IR fallback note: without `recvarm` there is no background decode task — each
`ir_capture_read` opens a short blocking-receive window (the `receive`
monitor); frames arriving between windows are missed. Emitter→receiver
loopback still works when the signal is present inside a window.

## Install

```bash
# any Python 3.10+ (tested on 3.11)
git clone https://github.com/Indigaz/bitpirate-mcp
cd bitpirate-mcp
python3 -m venv .venv          # or: uv venv --python 3.11 .venv
.venv/bin/pip install -e .
```

Register with an MCP host (`.mcp.json`):

```json
{
  "mcpServers": {
    "bitpirate": {
      "command": "/absolute/path/to/bitpirate-mcp/bin/launch-bitpirate-mcp",
      "args": []
    }
  }
}
```

`bin/launch-bitpirate-mcp` (the `command` above) clears `PYTHONPATH` before
starting the server: agent-host environments often export their own
site-packages, which shadows the venv's `mcp` package and crashes the import.
From a clean shell, plain `.venv/bin/python -m buspirate_mcp` works too.

Board requirements: an ESP32-S3 devkit running
[ESP32-Bit-Pirate](https://github.com/geo-tp/ESP32-Bit-Pirate) firmware that
carries the MCP driver commands - the upstream `pioarduino` branch (Dec 2026+,
which merged #201-203: `xfer`, `uread`, `wizreport`/`freqms`/`logiccap`), or a
v1.8 build layered with those PRs - exposing a USB CDC console
(`/dev/ttyACM0` on Linux). No pin configuration needed for first use - the
firmware keeps its SPI pin map in NVS (compile-time env defaults for the
`s3-devkit-n16-r8` board: MOSI 13, MISO 11, SCLK 12, CS 10); `spi_config`
re-points any free GPIO.

## Typical RE workflow

1. Attach a target to the bench (SPI flash via clip, or I2C bus).
2. `spi_probe` - identify the chip (ID, manufacturer, capacity).
3. `spi_dump` → `~/re-lab/<target>/flash.bin` - raw image off the bus.
4. `spi_flash_analyze` / `spi_flash_strings` / `spi_flash_search` - on-device
   findings (what firmware, embedded keys, embedded binaries).
5. Hand the image to your static-analysis tooling (Ghidra, REA, etc.).

## Testing & verification

- **437 unit tests**, all passing. The device layer is tested with a
  **transcript-driven protocol mock** (`FakeSerial`): scripted firmware
  transcripts are released only after the triggering command is written,
  simulating real round-trip latency so command/response pairing cannot bleed
  across commands. The mock is a FIFO of (line → response) so repeated prompts
  (e.g. `y`/`y`) resolve in firmware order, and it accepts raw bytes for the
  dump path. Radio additions: safety-tier + policy tests for the 17 radio
  tools and parser/validator unit tests (incl. the `wifi_ping` private-IP
  guard). Cardputer additions: parser unit tests (LoRa status/profile, NMEA
  sentences, IR frames, BMI270 WHO_AM_I) and safety-tier/policy tests for
  the 20 peripherals tools (incl. the emission-verb absence assertion).
  Firmware-capability additions: `tests/test_firmware_capability.py` (15
  tests - in-band detection, `uread` trap recovery, IR fallback, fast-fail
  cache) and real-format padded-label IR parser tests.
- **Live-verified on hardware** (ESP32-S3 devkit + Bit-Pirate v1.8, no target
  attached - no-chip paths): DIO read, edge counter, drive-HIGH/LOW
  self-test; instruction syntax `[0x9F r:3]` (floating bus, correct);
  flash shell probe (no-chip detection), analyze short-circuit, clean shell
  exit. Reproduce: `scripts/smoke_live.py`, `scripts/smoke_live_spi.py`
  (read-only by design).
- **Protocol battery: 130 steps** (console tier 31 + radio tier 12 + mcp
  tier 61 + spi tier 9 on the two-board rig, plus the cardputer tier 17).
  A second ESP32-S3 running
  [rig-responder](https://github.com/Indigaz/rig-responder) firmware acts as
  the target side (I2C slave + master, 1-Wire DS18B20 emulator with
  scratchpad/RAM, UART echo/PONG responder, GPIO mirror witness, scope,
  since v1.23 a throwaway-password Wi-Fi softAP "RIGAP" bench uplink, and -
  since v1.25 - a console-activated SPI slave). Every checked value is
  derived from a known write - no flake-tolerant assertions. Rig runs
  (2026-12-07): **113/113 passed, 0 known**, including the r4/r5 uplink
  ladder over B's RIGAP softAP (join + gateway ping 3/3, 0% loss, 4 ms
  median) and the spi tier's wire-level bidirectional RDID proof (x1-x9:
  role fixtures, deterministic `123456` preset response, DW-restore
  regression). Cardputer run (2026-12-09): **17/17 passed, 0 known** on a
  real M5Stack Cardputer-Adv - I2C scan (ES8311/TCA8418/PI4IOE/BMI270),
  GNSS fix (lat/lon/sats/HDOP), LoRa status/RSSI/CAD/scan/send, IR send +
  3-frame loopback capture, I2S tone play, teardown to `HIZ>`;
  `--tiers cardputer` runs the tier standalone, pinned by USB by-id serial
  so the rig ports are never touched. With `RIG_WIFI_SSID`/`RIG_WIFI_PASS`
  set, r4/r5 join a real AP instead. The pre-radio baseline was 92/92.
  `scripts/protocol_battery.py`.
- **On-device capability proof (2026-12-09): 12/12 gated steps PASS on
  official v1.8** - M5Stack Cardputer-Adv on the stock release firmware, no
  bench patches, no flashing: console wake via the boot terminal-selection
  menu; BMI270 WHO_AM_I `0x24` + all 4 onboard I2C devices; clear
  `FirmwareCapabilityError` for `freqms`/`xfer`/`wizreport`/`logiccap`; the
  `uread` autocorrect trap fired and recovered in-band (streamer banner →
  ENTER → console alive → fast-fail from cache); IR blocking-receive
  fallback mechanics clean; capability map = exactly the 8 expected roots;
  teardown to `HIZ>`. `lora_status` verified working on v1.8.
- **Firmware baseline**: the bench flash tree runs a clone of the upstream
  `pioarduino` branch (native #201-203 plus the owner's refined pin-release
  fix) carrying five small local bench patches (CH340 UART console env,
  XIAO labeled-pad pin map, `h`/`l` -> WP-pin drive, 3 s timed terminal
  selection for headless boots, background IR capture
  `recvarm`/`recvread`/`recvstop`); both bench build environments compile
  clean and the fork branch is pushed (`Indigaz/ESP32-Bit-Pirate`). The
  wire-level battery was re-run against the owner's refactored build and is
  green (92/92 on 2026-12-05, after the rig's UART wires were completed and
  `rig-responder` v1.22b landed).

## Roadmap

### Shipped

| Phase / Tier | What landed |
|---|---|
| Phase 1–2 | Console driver (prompt/marker-aware), safety tiers, UART session tools |
| Phase 3 | I2C host tools + 1-Wire search/read |
| Phase 4 | `read_flash` via the firmware UART bridge (esptool) |
| Phase 5 | Scope/measure: `measure_pin`, `measure_frequency`, `capture` |
| Tier 3 | DIO digital + PWM: `set_pin`, `read_pin`, `pulse`, `pull_up`, `pull_down`, `pwm_set`, `pwm_stop` |
| Tier 4 | Bidirectional I2C (ping + bench-as-slave) + `servo_set` |
| Tier 5 | 1-Wire DS18B20 lifecycle: `onewire_ping`, `onewire_temp`, `onewire_write_spad` |
| Tier 6 | Deterministic end-to-end verification: the protocol battery on a real two-board rig |
| Dec 2026 | `uart_ping` (bounded burst capture + echo count), `dio_toggle` (read + invert); stdio launcher `bin/launch-bitpirate-mcp` |
| Radio tier (Dec 2026) | 17 Wi-Fi/BLE tools over the firmware's console modes - zero firmware changes (70 tools, 387 tests); credential masking in call log + battery tee |
| Radio phase 2 (Dec 2026) | credential-free r4/r5 uplink: B-AP `RIGAP` softAP ladder + `rig-responder` v1.23/v1.24 (192.168.5.0/24 subnet separation); battery grown to 104 steps |
| SPI tier (Dec 2026) | `rig-responder` v1.25 console-activated SPI-slave role (`SPI on`/`SPI off`, RDID preset protocol, mutually exclusive with 1-Wire + mirror-in); battery spi tier x1-x9 + gauntlet B-console fixture (19 steps) |
| Cardputer tier (Dec 2026) | 20 peripherals tools for the M5Stack Cardputer-Adv - IR (incl. background capture via fork bench patch), LoRa SX1262, GNSS ATGM336H, BMI270 IMU (90 tools, 420 tests); `lora_send`/`ir_send` approval-gated; battery cardputer tier c1-c16: 17/17 on hardware 2026-12-09 (130 steps total) |
| Firmware-capability tier (Dec 2026) | In-band capability detection + `FirmwareCapabilityError` with per-root guidance; `uread` autocorrect-trap recovery; blocking-receive IR capture fallback; padded-label IR parser fix (PRs #6/#7); on-device proof **12/12 PASS on official v1.8** (90 tools, 437 tests) |

### Upstream firmware PRs (geo-tp/ESP32-Bit-Pirate)

| PR | Fix | Status (2026-12-09) |
|---|---|---|
| [#201](https://github.com/geo-tp/ESP32-Bit-Pirate/pull/201) | onewire: add `xfer` command (raw 1-Wire transfer primitive) | merged 2026-12-01 |
| [#202](https://github.com/geo-tp/ESP32-Bit-Pirate/pull/202) | uart: add `uread` bounded read; stop redundant UART re-init | merged 2026-12-01 |
| [#203](https://github.com/geo-tp/ESP32-Bit-Pirate/pull/203) | scope/measure: bounded `wizreport`, `freqms`, `logiccap` commands for the MCP driver | merged 2026-12-01 |
| [#204](https://github.com/geo-tp/ESP32-Bit-Pirate/pull/204) | hiz: actually release DIO/OneWire/UART pins on mode exit | closed - integrated by the owner in refined form (`e090f22`) |

No open upstream PRs remain from this project; the firmware commands above
are part of upstream `pioarduino`.

### Next (MCP-side, small)

- `i2c_transfer` - bracket instruction syntax for raw I2C sequences
  (parity with `spi_transfer`).

### Proposed features (by effort)

- **XMODEM send/receive tools** - the firmware already implements xmodem;
  expose it as MCP tools for AT-style DUT firmware flashing.
- **`uart_read_lines`** - line-buffered reads (AT command shells, `OK`-gated
  targets).
- **`dio_shift`** - clock a byte out across N pins (shift-register DUTs).
- **1-Wire depth** - multi-device search results, DS2408 (8-channel I/O),
  DS2431/DS2433 EEPROM read/write.
- **`spi_slave`** - bench as SPI slave so a *target* master can drive the bench
  (completes the bidirectional matrix: I2C slave exists, SPI slave does not).
- **SPI EEPROM shell** - 24xx/25xx EEPROM read/write (matches common bench
  EEPROMs; carries over from the original Phase 3).
- **`capture` output modes** - save-to-file + ASCII waveform rendering so an
  agent can actually *see* the signal.
- **`analog_read`** - ESP32-S3 ADC path (upstream firmware PR; the S3 has ADCs
  the Bit Pirate firmware doesn't use yet).
- **`spi_flash_diff`** - compare two dumps (find what a patch changed).
- **Bluetooth GATT client** - the BLE console tools shipped (scan/status/
  server/reset); connecting to a target's GATT server and reading/writing
  characteristics is still unexposed (upstream firmware work, larger effort).

### Packaging (carried)

- Rename the `buspirate_mcp` package to `bitpirate_mcp`, PyPI publish, CI.

## Credits

- **Upstream**: [buspirate-mcp](https://github.com/mplogas/buspirate-mcp) by
  [Marc Plogas](https://github.com/mplogas) (MIT) - the tool/dispatch/session/
  safety architecture it builds on.
- **Hardware & firmware**: [ESP32-Bit-Pirate](https://github.com/geo-tp/ESP32-Bit-Pirate)
  by geo-tp (the console protocol, flash shell and analyzer this port drives).
- **Port to the ESP32-Bit-Pirate**: designed and implemented by
  [Hermes Agent](https://github.com/NousResearch/hermes-agent) (Nous Research)
  - the LLM agent driving this bench - under direction by
  [Christian Brooks](https://github.com/Indigaz) (Indigaz), who owns the
  hardware, set the goals, and reviews the work.
- **Method**: every firmware-facing string is grounded in v1.8 source; the
  whole port is test-first (437 unit tests) and verified end-to-end on a real
  two-board rig + Cardputer-Adv (130-step protocol battery), and against the
  stock official release (12/12 on-device capability proof), before each
  phase ships.

## License

MIT - see [LICENSE](LICENSE). Upstream copyright (c) Marc Plogas;
port copyright (c) 2026 Hermes Agent (Nous Research) / Christian Brooks.