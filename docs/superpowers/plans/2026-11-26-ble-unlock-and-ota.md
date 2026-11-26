# BLE Wireless Unlock & BLE OTA Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add a `mode=ble` wireless operating mode to tinyTouch (ESP32-S3 NimBLE HOGP HID keyboard + encrypted GATT console) and macOS BLE transport support across `tinytouch_helper.py` and `cli.py`, enabling wireless Mac unlock and wireless BLE OTA updates with automatic rollback protection.

**Architecture:** Both firmware and macOS introduce thin transport abstractions so the existing protocol-6 line console, `PW2` encrypted challenge-response, `SCREEN` password-field gate, and `firmware_update.c` signed OTA pipeline run unchanged over either USB or BLE. Firmware initializes NimBLE strictly in `DEVICE_MODE_BLE` (keeping radio off in `piv`/`hid` modes), exposes the same `TT-<12 hex MAC>` serial over BLE Device Information Service `0x2A25` so Keychain/pairing state is shared with USB, and only marks OTA images valid after `ble_transport_start()` succeeds.

**Tech Stack:** C11 / ESP-IDF 5.3.x / NimBLE / FreeRTOS / TinyUSB (`firmware/tiny_touch_unified`), Python 3.9+ / 3.13 / `bleak` / CoreBluetooth / `unittest` (`macos/`, `tests/`), PyInstaller (`release/build-standalone-macos.sh`).

**Spec:** [docs/superpowers/specs/2026-11-26-ble-unlock-and-ota-design.md](file:///Users/duynd/Data/Code/tinyTouch/docs/superpowers/specs/2026-11-26-ble-unlock-and-ota-design.md)

## Global Constraints

- Firmware requires ESP-IDF 5.3.x (`CMakeLists.txt` enforces `IDF_VERSION_MAJOR == 5 && IDF_VERSION_MINOR == 3`).
- NVS schema-6 blob `tt6/config` (`stored_config_t`) MUST remain unchanged in layout and validation; `ble_mode` is stored in a separate NVS key `tt6/ble_mode` (`uint8_t`, 0 or 1, default 0).
- NimBLE radio MUST remain completely disabled in `DEVICE_MODE_PIV` and `DEVICE_MODE_HID`; in `DEVICE_MODE_BLE`, `bootloader_random_disable()` MUST be called before starting NimBLE.
- Target signed firmware binary size `<= 983,040` bytes (960 KiB) to fit 1 MiB `ota_0`/`ota_1` slots; if exceeded, expand `partitions.csv` to 1.5 MiB OTA slots (`0x180000` each) within 4 MiB flash.
- BLE Console Service UUID: `74540001-544f-4543-8820-434f4e534f4c`; RX Characteristic: `74540002-544f-4543-8820-434f4e534f4c` (`WRITE | WRITE_NO_RSP | WRITE_ENC`); TX Characteristic: `74540003-544f-4543-8820-434f4e534f4c` (`NOTIFY`, firmware enforces `sec_state.encrypted == 1`).
- BLE HID Service (`0x1812`), Device Information (`0x180A`, Serial Number `0x2A25` = `TT-<12 hex MAC>`, PnP ID VID `0x303A` / PID `0x4001`), Battery Service (`0x180F`, level 100%). All HID characteristics require encryption (`ENC`).
- BLE HID typing applies a 10 ms minimum inter-report pacing floor without altering saved `typing_delay_ms`.
- BLE OTA uses 768-byte raw chunks per `OTA WRITE` command (1024 base64 chars) and `OTA REBOOT` (allowed strictly when `firmware_update_staged() == true`).
- `esp_ota_mark_app_valid_cancel_rollback()` MUST execute only after `ble_transport_start()` succeeds in `DEVICE_MODE_BLE`.
- Python code MUST keep `from __future__ import annotations` (Python 3.9+ compatibility) and lazy-import `bleak`/CoreBluetooth so 5 runs of `tinytouch --version` finish in `< 5` seconds (CI gate).
- Any commit touching `firmware/`, `macos/`, or `release/` must update `VERSION` before merging (CI gate).

## Review Focus

1. **Interleaved USB CDC + BLE GATT traffic while both are connected:** Partial command bytes arriving concurrently over USB and BLE must assemble in separate buffers without corrupting either line, and replies must route strictly to the originating channel. *(Pinned by `tests/host/ble_console_test.c` in Task 3.)*
2. **BLE disconnect mid-password typing or mid-OTA:** Dropping BLE after partial password keystrokes must abort typing immediately without sending Enter; dropping BLE mid-OTA must abort `firmware_update` and clear `ota_token` and `AUTH`. *(Pinned by `tests/host/ble_console_test.c` in Task 3 and `tests/host/ble_hid_test.c` in Task 4.)*
3. **Unencrypted BLE connection attempting Console TX/RX or HID typing:** A connected but unencrypted link (or encrypted link without CCCD notify enabled) must cause `ble_transport_console_ready()` and `ble_transport_hid_ready()` to return `false` and refuse to transmit notifications. *(Pinned by `tests/host/ble_transport_test.c` in Task 2.)*
4. **Already-connected macOS BLE HID keyboard stops advertising:** `discover_ble_devices()` must still discover a paired, OS-connected tinyTouch keyboard via CoreBluetooth `retrieveConnectedPeripheralsWithServices` / `ble-devices.json` cache even when active BLE scanning returns zero results. *(Pinned by `tests/test_ble_transport.py` in Task 5.)*
5. **CLI cold-start latency & Bluetooth-off / permission-denied isolation:** Importing `cli.py`, running `--version`, or operating USB devices must never eagerly import `bleak`/PyObjC and must still succeed cleanly when Bluetooth is off or permission is denied. *(Pinned by `tests/test_ble_transport.py` in Task 5 and `tests/test_ble_ota_cli.py` in Task 8.)*

---

### Task 1: Device Config `mode=ble` (`tt6/ble_mode`), Shared Serial Accessor & CCID Hiding

**Files:**
- Modify: `firmware/tiny_touch_unified/main/device_config.h:7-24`
- Modify: `firmware/tiny_touch_unified/main/device_config.c:50-255`
- Modify: `firmware/tiny_touch_unified/main/usb_descriptors.h:1-15`
- Modify: `firmware/tiny_touch_unified/main/usb_descriptors.c:111-128`
- Modify: `firmware/tiny_touch_unified/main/usb_ccid.c` (verify `DEVICE_MODE_BLE` hides CCID)
- Create: `tests/host/ble_config_test.c`
- Create: `tests/test_ble_firmware.py`

**Interfaces:**
- Consumes: Existing `stored_config_t` schema 6 in `device_config.c`, `tiny_touch_serial` in `usb_descriptors.c`.
- Produces:
  - `DEVICE_MODE_BLE = 2` in `device_mode_t` (`device_config.h`)
  - `device_config_mode()` returning `DEVICE_MODE_BLE` when `tt6/ble_mode == 1`, `device_config_mode_name()` returning `"ble" | "hid" | "piv"`, `device_config_set_mode(DEVICE_MODE_BLE)` persisting `tt6/ble_mode = 1` + `stored_config_t.mode = DEVICE_MODE_HID`
  - `const char *tiny_touch_serial_string(void)` in `usb_descriptors.h` returning `"TT-<12 hex MAC>"`

- [ ] **Step 1: Write the failing host C test and Python unittest wrapper**

Create `tests/host/ble_config_test.c`:
```c
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>

#include "led_stubs.h"
#include "device_config.c"

int main(void) {
  defaults(&disk_config);
  have_config = true;
  have_ble_mode = false;
  disk_ble_mode = 0;

  device_config_init();
  assert(device_config_mode() == DEVICE_MODE_PIV);
  assert(strcmp(device_config_mode_name(), "piv") == 0);

  // Switch to BLE mode: schema-6 blob keeps DEVICE_MODE_HID, separate key stores ble_mode=1.
  assert(device_config_set_mode(DEVICE_MODE_BLE));
  assert(device_config_mode() == DEVICE_MODE_BLE);
  assert(strcmp(device_config_mode_name(), "ble") == 0);
  assert(disk_config.mode == DEVICE_MODE_HID);
  assert(have_ble_mode && disk_ble_mode == 1);

  // Reboot reloads DEVICE_MODE_BLE while keeping schema-6 config valid.
  device_config_init();
  assert(device_config_mode() == DEVICE_MODE_BLE);
  assert(strcmp(device_config_mode_name(), "ble") == 0);

  // Add one HID host, then remove it in BLE mode -> falls back to PIV and clears ble_mode.
  uint8_t key[32];
  memset(key, 0x42, sizeof(key));
  uint8_t id[DEVICE_CONFIG_HID_KEY_ID_SIZE];
  derive_key_id(key, id);
  assert(device_config_add_hid_host(id, key));
  assert(device_config_mode() == DEVICE_MODE_BLE);
  assert(device_config_remove_hid_host(id));
  assert(device_config_mode() == DEVICE_MODE_PIV);
  assert(disk_ble_mode == 0);

  // Switch back to BLE, then to HID -> ble_mode cleared.
  assert(device_config_set_mode(DEVICE_MODE_BLE));
  assert(device_config_set_mode(DEVICE_MODE_HID));
  assert(device_config_mode() == DEVICE_MODE_HID);
  assert(disk_ble_mode == 0);

  // Factory reset clears ble_mode.
  assert(device_config_set_mode(DEVICE_MODE_BLE));
  assert(device_config_factory_reset());
  assert(device_config_mode() == DEVICE_MODE_PIV);
  assert(disk_ble_mode == 0);

  return 0;
}
```

Create `tests/test_ble_firmware.py`:
```python
"""Host C tests for BLE mode configuration, transport, console, and HID routing."""
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class BleFirmwareTests(unittest.TestCase):
    def _compile_and_run(self, source_file: str, extra_headers: dict[str, str] | None = None):
        with tempfile.TemporaryDirectory() as directory:
            build = Path(directory)
            for name in (
                "freertos/FreeRTOS.h", "freertos/semphr.h", "freertos/task.h",
                "driver/uart.h", "driver/gpio.h", "esp_log.h", "esp_system.h",
                "nvs.h", "mbedtls/sha256.h",
            ):
                header = build / name
                header.parent.mkdir(parents=True, exist_ok=True)
                header.write_text('#include "led_stubs.h"\n')
            for rel, content in (extra_headers or {}).items():
                target = build / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content)
            executable = build / "ble_host_test"
            flags = (
                ["-fsanitize=address,undefined", "-fno-omit-frame-pointer"]
                if os.environ.get("TINYTOUCH_TEST_SANITIZERS")
                else []
            )
            subprocess.run(
                [
                    os.environ.get("CC", "cc"), "-std=c11", "-Wall", "-Wextra", "-Werror",
                    "-Wno-sign-compare", "-Wno-misleading-indentation", *flags,
                    "-I", str(build), "-I", str(ROOT / "tests/host"),
                    "-I", str(ROOT / "firmware/tiny_touch_unified/main"),
                    str(ROOT / "tests/host" / source_file), "-o", str(executable),
                ],
                check=True,
                text=True,
            )
            subprocess.run([str(executable)], check=True, timeout=10)

    def test_ble_mode_persistence_and_schema6_compatibility(self):
        self._compile_and_run("ble_config_test.c")


if __name__ == "__main__":
    unittest.main()
```

Note: Read `tests/host/led_stubs.h` during implementation and add `ble_mode` NVS key support (`disk_ble_mode`, `have_ble_mode`) in `led_stubs.h` (just like `piv_touch` is mocked there) so `ble_config_test.c` includes `device_config.c` cleanly without redefining stubs.

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv/bin/python -m unittest tests/test_ble_firmware.py -v`
Expected: FAIL (`DEVICE_MODE_BLE` undeclared)

- [ ] **Step 3: Implement `DEVICE_MODE_BLE`, `tt6/ble_mode` NVS key, and `tiny_touch_serial_string()`**

1. In `firmware/tiny_touch_unified/main/device_config.h`:
```c
typedef enum {
  DEVICE_MODE_PIV = 0,
  DEVICE_MODE_HID = 1,
  DEVICE_MODE_BLE = 2,
} device_mode_t;
```

2. In `firmware/tiny_touch_unified/main/device_config.c`:
- Add static `static bool ble_mode_enabled;`.
- In `device_config_init()`, alongside `piv_touch`, read `"ble_mode"`:
```c
  uint8_t stored_ble_mode = 0;
  ble_mode_enabled = loaded_ok &&
      nvs_get_u8(handle, "ble_mode", &stored_ble_mode) == ESP_OK &&
      stored_ble_mode == 1;
```
- Add helper `save_ble_mode_locked(bool enabled)` writing `nvs_set_u8(handle, "ble_mode", enabled ? 1 : 0)` + `nvs_commit(handle)`.
- Update `device_config_mode()`, `device_config_mode_name()`, `device_config_set_mode()`:
```c
device_mode_t device_config_mode(void) {
  lock();
  device_mode_t value = ble_mode_enabled ? DEVICE_MODE_BLE : (device_mode_t)config.mode;
  unlock();
  return value;
}

const char *device_config_mode_name(void) {
  switch (device_config_mode()) {
    case DEVICE_MODE_BLE: return "ble";
    case DEVICE_MODE_HID: return "hid";
    default: return "piv";
  }
}

bool device_config_set_mode(device_mode_t mode) {
  if (mode != DEVICE_MODE_PIV && mode != DEVICE_MODE_HID && mode != DEVICE_MODE_BLE)
    return false;
  lock();
  stored_config_t candidate = config;
  bool next_ble = (mode == DEVICE_MODE_BLE);
  candidate.mode = next_ble ? DEVICE_MODE_HID : (uint8_t)mode;
  bool ok = replace_locked(&candidate) && save_ble_mode_locked(next_ble);
  if (ok) ble_mode_enabled = next_ble;
  unlock();
  return ok;
}
```
- In `device_config_remove_hid_host()`: if `(candidate.mode == DEVICE_MODE_HID || ble_mode_enabled) && candidate.hid_host_count == 0`, set `candidate.mode = DEVICE_MODE_PIV` and clear `ble_mode_enabled = false` via `save_ble_mode_locked(false)`.
- In `device_config_factory_reset()`: clear `ble_mode_enabled = false` via `save_ble_mode_locked(false)`.

3. In `firmware/tiny_touch_unified/main/usb_descriptors.h` and `usb_descriptors.c`:
Add `const char *tiny_touch_serial_string(void);` returning `tiny_touch_serial`.

4. Check `firmware/tiny_touch_unified/main/usb_ccid.c`: verify `usb_ccid_start()` exposes PIV descriptor only when `device_config_mode() == DEVICE_MODE_PIV` (so `DEVICE_MODE_BLE` automatically uses `idle_configuration` — hidden CCID, CDC active).

5. Update `tests/host/led_stubs.h` to persist `"ble_mode"` in its NVS mock (`disk_ble_mode`, `have_ble_mode`).

- [ ] **Step 4: Run tests to verify pass**

Run: `.venv/bin/python -m unittest tests/test_ble_firmware.py tests/test_led_firmware.py -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add firmware/tiny_touch_unified/main/device_config.h \
        firmware/tiny_touch_unified/main/device_config.c \
        firmware/tiny_touch_unified/main/usb_descriptors.h \
        firmware/tiny_touch_unified/main/usb_descriptors.c \
        tests/host/led_stubs.h \
        tests/host/ble_config_test.c \
        tests/test_ble_firmware.py
git commit -m "feat(firmware): add DEVICE_MODE_BLE with schema-6 compatible NVS key"
```

---

### Task 2: NimBLE Firmware Transport (`ble_transport.h/.c`), Boot Wiring & Build Size Gate

**Files:**
- Create: `firmware/tiny_touch_unified/main/ble_transport.h`
- Create: `firmware/tiny_touch_unified/main/ble_transport.c`
- Modify: `firmware/tiny_touch_unified/sdkconfig.defaults`
- Modify: `firmware/tiny_touch_unified/main/CMakeLists.txt`
- Modify: `firmware/tiny_touch_unified/main/main.c:51-82`
- Create: `tests/host/ble_transport_test.c`
- Modify: `tests/test_ble_firmware.py`

**Interfaces:**
- Consumes: `device_config_mode()`, `tiny_touch_serial_string()`, `host_pairing_usb_reset()`.
- Produces (`ble_transport.h`):
  ```c
  #pragma once
  #include <stdbool.h>
  #include <stddef.h>
  #include <stdint.h>

  typedef void (*ble_transport_rx_cb_t)(void);
  typedef void (*ble_transport_disconnect_cb_t)(void);

  bool ble_transport_start(ble_transport_rx_cb_t rx_cb,
                           ble_transport_disconnect_cb_t disconnect_cb);
  bool ble_transport_is_active(void);
  bool ble_transport_is_connected(void);
  bool ble_transport_is_encrypted(void);
  bool ble_transport_has_bonds(void);
  uint32_t ble_transport_session_id(void);
  bool ble_transport_clear_bonds(void);
  bool ble_transport_console_ready(void);
  size_t ble_transport_console_available(void);
  size_t ble_transport_console_read(char *out, size_t max_len);
  bool ble_transport_console_write(const char *data, size_t len, int64_t deadline_us);
  bool ble_transport_hid_ready(void);
  bool ble_transport_hid_send_report(uint8_t modifier, const uint8_t keys[6]);
  void ble_transport_disconnect_and_stop(void);
  ```

- [ ] **Step 1: Write failing host C unit test for BLE transport state machine, encryption gating & MTU chunking**

Create `tests/host/ble_transport_test.c` testing the pure transport logic (extracted/guarded in `ble_transport.c` via `#ifdef TINYTOUCH_BLE_HOST_TEST` or helper functions):
- Unencrypted link (`connected=true, encrypted=false, tx_notify=true, hid_notify=true`) MUST report `ble_transport_console_ready() == false` and `ble_transport_hid_ready() == false`, and `ble_transport_console_write()` / `ble_transport_hid_send_report()` MUST return `false` without emitting notifications. (Review Focus #3)
- Encrypted link without CCCD subscription (`tx_notify=false` / `hid_notify=false`) MUST return `false`.
- Encrypted + subscribed link with `mtu=23` (payload 20 bytes) writing a 55-byte line splits into 3 notify packets (`20 + 20 + 15` bytes) with exact byte reassembly.
- Disconnect increments `ble_transport_session_id()`, clears `connected`/`encrypted`/`tx_notify`/`hid_notify`, and invokes `disconnect_cb`.
- RX ring buffer stores arbitrary partial BLE writes and `ble_transport_console_read()` drains them in FIFO order without losing bytes.

Add `test_ble_transport_encryption_gating_and_chunking` to `tests/test_ble_firmware.py`.

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv/bin/python -m unittest tests/test_ble_firmware.py -v`
Expected: FAIL (`ble_transport.h` not found)

- [ ] **Step 3: Implement `ble_transport.h`, `ble_transport.c`, `sdkconfig.defaults`, `CMakeLists.txt`, and `main.c`**

1. Add minimal NimBLE Kconfig options to `firmware/tiny_touch_unified/sdkconfig.defaults`:
```ini
CONFIG_BT_ENABLED=y
CONFIG_BT_NIMBLE_ENABLED=y
CONFIG_BT_NIMBLE_ROLE_CENTRAL=n
CONFIG_BT_NIMBLE_ROLE_OBSERVER=n
CONFIG_BT_NIMBLE_ROLE_PERIPHERAL=y
CONFIG_BT_NIMBLE_ROLE_BROADCASTER=y
CONFIG_BT_NIMBLE_MAX_CONNECTIONS=1
CONFIG_BT_NIMBLE_MAX_BONDS=4
CONFIG_BT_NIMBLE_NVS_PERSIST=y
CONFIG_BT_NIMBLE_SECURITY_ENABLE=y
CONFIG_BT_NIMBLE_SM_LEGACY=n
CONFIG_BT_NIMBLE_SM_SC=y
CONFIG_BT_NIMBLE_ATT_PREFERRED_MTU=247
CONFIG_BT_NIMBLE_LOG_LEVEL_ERROR=y
CONFIG_BT_NIMBLE_HOST_TASK_STACK_SIZE=5120
```

2. Update `firmware/tiny_touch_unified/main/CMakeLists.txt`:
Add `"ble_transport.c"` to `SRCS` and `bt` to `REQUIRES`.

3. Implement `firmware/tiny_touch_unified/main/ble_transport.h` and `ble_transport.c`:
- Implement all 4 GATT services from Spec Section 4.1:
  - Device Information (`0x180A`): `0x2A29` `"tinyTouch"`, `0x2A25` `tiny_touch_serial_string()`, `0x2A26` `TINYTOUCH_FIRMWARE_VERSION`, `0x2A50` PnP ID `{0x02, 0x3A, 0x30, 0x01, 0x40, 0x00, 0x01}`.
  - Battery (`0x180F`): `0x2A19` fixed `100` (`0x64`), Read + Notify.
  - HID (`0x1812`, HOGP): `0x2A4A` HID Info `{0x11, 0x01, 0x00, 0x03}`, `0x2A4B` standard boot keyboard Report Map (Report ID 1: 1-byte modifier, 1-byte reserved, 6-byte keycodes + 1-byte LED output report), `0x2A4C` Control Point, `0x2A4E` Protocol Mode, `0x2A4D` Input Report (Read + Notify + `0x2908` Report Reference `{0x01, 0x01}`, `ENC`), `0x2A22` Boot Keyboard Input Report (Read + Notify, `ENC`).
  - Console Service (`74540001-544f-4543-8820-434f4e534f4c`, byte-reversed for NimBLE `BLE_UUID128_INIT`):
    - RX (`74540002-...`): `BLE_GATT_CHR_F_WRITE | BLE_GATT_CHR_F_WRITE_NO_RSP | BLE_GATT_CHR_F_WRITE_ENC` → pushes received bytes into a static 8192-byte lock-protected ring buffer and calls `rx_cb()`.
    - TX (`74540003-...`): `BLE_GATT_CHR_F_NOTIFY` → `ble_transport_console_write()` verifies `ble_transport_console_ready()` (connected && encrypted && `tx_notify_enabled`) on every chunk of `min(conn_mtu - 3, 244)` bytes, calling `ble_gatts_notify_custom()` with retry on `BLE_HS_ENOMEM` until `deadline_us`.
- GAP event handler:
  - `BLE_GAP_EVENT_CONNECT`: store `conn_handle`, bump `session_id`, initiate security (`ble_gap_security_initiate(conn_handle)`), request low-latency conn params (min 12 / max 24 units = 15–30 ms, latency 0, timeout 400).
  - `BLE_GAP_EVENT_ENC_CHANGE`: update `encrypted = (status == 0 && desc.sec_state.encrypted)`.
  - `BLE_GAP_EVENT_SUBSCRIBE`: update `hid_notify_enabled`, `boot_hid_notify_enabled`, `tx_notify_enabled` (refuse/ignore if unencrypted, and recheck `encrypted` on every send).
  - `BLE_GAP_EVENT_MTU`: update `conn_mtu`.
  - `BLE_GAP_EVENT_DISCONNECT`: clear connection state, bump `session_id`, call `disconnect_cb()`, restart advertising unless stopping for reboot.
- Guard NimBLE SDK calls with `#ifndef TINYTOUCH_BLE_HOST_TEST` and inject a small notify hook in host tests so `ble_transport_test.c` compiles and tests the real state machine, ring buffer, encryption gate, and MTU chunker on macOS host!

4. Update `firmware/tiny_touch_unified/main/main.c`:
```c
  device_config_init();
  bool ble_mode = (device_config_mode() == DEVICE_MODE_BLE);
  // Keep SAR entropy active only in USB-only modes; BT radio provides HW RNG in BLE mode.
  if (!ble_mode) {
    bootloader_random_enable();
  }
  ...
  usb_ccid_start(piv_handle_apdu);
  config_console_start();
  if (ble_mode) {
    if (!ble_transport_start(config_console_ble_rx_ready, config_console_ble_disconnected)) {
      ESP_LOGE("tiny_touch", "BLE transport startup failed; preserving rollback state");
      return;
    }
  }
  touch_pin_hid_start();
  (void)esp_ota_mark_app_valid_cancel_rollback();
```
(Note: ensure `bootloader_random_enable()` is NOT called before `nvs_flash_init()`/`device_config_init()`, OR call `bootloader_random_enable()` at start and explicitly call `bootloader_random_disable()` right before `ble_transport_start()` — calling `bootloader_random_enable()` early and `bootloader_random_disable()` before `ble_transport_start()` preserves exact startup RNG behavior for `nvs_flash_init()` and `piv_init()` in all modes!)

- [ ] **Step 4: Run host C tests AND ESP-IDF 5.3 build + binary size gate**

Run host tests:
```bash
.venv/bin/python -m unittest tests/test_ble_firmware.py -v
```
Expected: PASS.

Run ESP-IDF 5.3 build (source local ESP-IDF 5.3 export script, or build in `espressif/idf:release-v5.3` container) and measure binary size:
```bash
idf.py -C firmware/tiny_touch_unified build && ls -la firmware/tiny_touch_unified/build/tiny_touch_unified.bin
```
Check size against **983,040 bytes (960 KiB)**:
- If `<= 983,040`: keep `partitions.csv` unchanged (1 MiB slots).
- If `> 983,040`: update `firmware/tiny_touch_unified/partitions.csv` to 1.5 MiB OTA slots (`ota_0` `0x10000` `0x180000`, `ota_1` `0x190000` `0x180000`, `otadata` `0x310000` `0x2000`, `recovery` `0x312000` `0x1000`), rebuild, and note the one-time USB flash requirement in release/setup docs.

- [ ] **Step 5: Commit**

```bash
git add firmware/tiny_touch_unified/main/ble_transport.h \
        firmware/tiny_touch_unified/main/ble_transport.c \
        firmware/tiny_touch_unified/main/CMakeLists.txt \
        firmware/tiny_touch_unified/main/main.c \
        firmware/tiny_touch_unified/sdkconfig.defaults \
        tests/host/ble_transport_test.c \
        tests/test_ble_firmware.py
git commit -m "feat(firmware): add NimBLE HOGP HID and GATT console transport"
```

---

### Task 3: Dual-Channel Console, `SET MODE BLE`, `BLE CLEAR_BONDS` & `OTA REBOOT`

**Files:**
- Modify: `firmware/tiny_touch_unified/main/config_console.h`
- Modify: `firmware/tiny_touch_unified/main/config_console.c:32-620`
- Modify: `tests/test_protocol6_firmware.py:12-60`
- Create: `tests/host/ble_console_test.c`
- Modify: `tests/test_ble_firmware.py`

**Interfaces:**
- Consumes: `ble_transport_*` from Task 2, `device_config_set_mode(DEVICE_MODE_BLE)` from Task 1, `firmware_update_staged()`, `firmware_update_abort()`.
- Produces (`config_console.h`):
  - `void config_console_ble_rx_ready(void);`
  - `void config_console_ble_disconnected(void);`
  - `void config_console_send_event_line(const char *line);` (routes `EVENT FINGER` / `EV` / `EV2` to BLE in `DEVICE_MODE_BLE`, else USB CDC)
  - Wire commands: `SET MODE BLE`, `BLE CLEAR_BONDS`, `OTA REBOOT`, and `STATUS` fields `ble=<0|1> ble_connected=<yes|no> ble_bonded=<yes|no>`.

- [ ] **Step 1: Write failing host C test `tests/host/ble_console_test.c`**

Test all of the following in `tests/host/ble_console_test.c`:
1. **Interleaved USB + BLE partial lines (Review Focus #1):** Feed `"STA"` over USB, `"PI"` over BLE, `"NG\n"` over BLE, `"TUS\n"` over USB → verify BLE receives `"PONG 6"` and USB receives `"OK STATUS ..."` with zero corruption and zero cross-channel reply leakage.
2. **`SET MODE BLE`:** Rejected with `ERR LOCKED run=AUTH` when unauthorized; returns `OK SET MODE` when authorized and sets `device_config_mode() == DEVICE_MODE_BLE`.
3. **`BLE CLEAR_BONDS`:** Rejected with `ERR LOCKED run=AUTH` when unauthorized; returns `OK BLE CLEAR_BONDS` and invokes `ble_transport_clear_bonds()` when authorized.
4. **`OTA REBOOT`:** Rejected with `ERR OTA REBOOT` when `firmware_update_staged() == false`; when `firmware_update_staged() == true`, replies `OK OTA REBOOT`, calls `ble_transport_disconnect_and_stop()`, and triggers reboot hook.
5. **BLE disconnect cleanup (Review Focus #2):** Authorize over BLE, start `OTA BEGIN`, trigger `config_console_ble_disconnected()` → verify `host_pairing_epoch()` bumped (`authorized()` is now `false`), `firmware_update_abort()` was called, and `ota_token` cleared so subsequent `OTA WRITE` returns `ERR OTA WRITE`.
6. **`STATUS` output:** Includes `mode=ble`, `ble=1`, `ble_connected=yes`, `ble_bonded=yes` (or `no` when disconnected/unbonded).

Add `test_ble_console_dual_channel_and_ota_reboot` to `tests/test_ble_firmware.py`.

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv/bin/python -m unittest tests/test_ble_firmware.py tests/test_protocol6_firmware.py -v`
Expected: FAIL (`SET MODE BLE`, `BLE CLEAR_BONDS`, `OTA REBOOT`, dual-channel helpers missing).

- [ ] **Step 3: Implement dual-channel console and new BLE/OTA commands in `config_console.c`**

1. Define channel enum and independent line assemblers:
```c
typedef enum {
  CONSOLE_CHANNEL_USB = 0,
  CONSOLE_CHANNEL_BLE = 1,
} console_channel_t;

typedef struct {
  char line[5632];
  size_t length;
  bool overflow;
} console_rx_state_t;

static console_rx_state_t usb_rx;
static console_rx_state_t ble_rx;
static console_channel_t active_reply_channel = CONSOLE_CHANNEL_USB;
static console_channel_t ota_channel = CONSOLE_CHANNEL_USB;
static console_channel_t enrollment_channel = CONSOLE_CHANNEL_USB;
```
2. Route `config_console_send_line_on(console_channel_t channel, const char *line)` to `cdc_write_all()` for USB or `ble_transport_console_write()` for BLE (with `\r\n` appended), protected by `write_lock`.
   - `reply(text)` writes to `active_reply_channel`.
   - `config_console_send_line(line)` keeps compatibility (writes to `active_reply_channel` for `LOGS` or USB by default).
   - `config_console_send_event_line(line)` writes to `CONSOLE_CHANNEL_BLE` when `device_config_mode() == DEVICE_MODE_BLE`, else `CONSOLE_CHANNEL_USB`.
3. Add `config_console_ble_rx_ready(void)` (signals `rx_signal`) and `config_console_ble_disconnected(void)`:
   - Calls `host_pairing_usb_reset()` (bumping session epoch to invalidate `AUTH` & `PAIR OPEN`).
   - Sets atomic flag `ble_disconnected_event = true` and signals `rx_signal` so `console_task` safely aborts BLE-initiated OTA (`if (ota_token[0] && ota_channel == CONSOLE_CHANNEL_BLE) { firmware_update_abort(); clear_ota(); }`) on the console task without lock races.
   - Marks `enrollment_disconnected = true` if `enrollment_running && enrollment_channel == CONSOLE_CHANNEL_BLE`.
4. Update `set_mode()`: accept `"BLE"` → `device_config_set_mode(DEVICE_MODE_BLE)`.
5. Add `ble_clear_bonds()`: `if (!require_authorized()) return; bool ok = ble_transport_clear_bonds(); reply(ok ? "OK BLE CLEAR_BONDS" : "ERR BLE CLEAR_BONDS");`.
6. Add `ota_reboot()`:
```c
static void ota_reboot(void) {
  if (!firmware_update_staged()) {
    reply("ERR OTA REBOOT not_staged");
    return;
  }
  reply("OK OTA REBOOT");
  vTaskDelay(pdMS_TO_TICKS(300));
  ble_transport_disconnect_and_stop();
  esp_restart();
}
```
7. Update `status()` to append:
`ble=%u ble_connected=%s ble_bonded=%s` using `ble_transport_is_active() ? 1u : 0u`, `ble_transport_is_connected() ? "yes" : "no"`, `ble_transport_has_bonds() ? "yes" : "no"`.
8. Update `factory_reset()` to also call `if (ble_transport_is_active()) (void)ble_transport_clear_bonds();` after NVS erase/reinit.
9. Update `tests/test_protocol6_firmware.py`: replace `test_no_firmware_software_restart_path` with `test_software_restart_only_allowed_for_staged_ota_reboot` verifying `RTC_CNTL_FORCE_DOWNLOAD_BOOT` is absent everywhere and `esp_restart` appears strictly once inside `ota_reboot()` guarded by `if (!firmware_update_staged())`.

- [ ] **Step 4: Run tests to verify pass**

Run: `.venv/bin/python -m unittest tests/test_ble_firmware.py tests/test_protocol6_firmware.py tests/test_led_firmware.py -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add firmware/tiny_touch_unified/main/config_console.h \
        firmware/tiny_touch_unified/main/config_console.c \
        tests/host/ble_console_test.c \
        tests/test_ble_firmware.py \
        tests/test_protocol6_firmware.py
git commit -m "feat(firmware): add dual-channel USB/BLE console, BLE commands, and staged OTA reboot"
```

---

### Task 4: BLE HID Unlock Routing, 10 ms Pacing Floor & Wake Key (`touch_pin_hid.c`)

**Files:**
- Modify: `firmware/tiny_touch_unified/main/touch_pin_hid.c:145-215,480-760`
- Create: `tests/host/ble_hid_test.c`
- Modify: `tests/test_ble_firmware.py`

**Interfaces:**
- Consumes: `ble_transport_hid_ready()`, `ble_transport_hid_send_report()`, `ble_transport_console_ready()`, `ble_transport_session_id()`, `config_console_send_event_line()`, `device_config_mode()`.
- Produces: Seamless `DEVICE_MODE_BLE` unlock path inside `touch_pin_hid.c` (using BLE HID reports + BLE GATT `EV`/`EV2` → `PW2` / `PW_SKIP`).

- [ ] **Step 1: Write failing host C test `tests/host/ble_hid_test.c`**

Test in `tests/host/ble_hid_test.c`:
1. In `DEVICE_MODE_BLE` with `typing_delay_ms = 1`, typing `"Ab"` invokes `ble_transport_hid_send_report()` (NOT `tud_hid_keyboard_report()`), sends Shift+A press, release, b press, release, Enter press, release, and enforces `>= 10 ms` spacing between reports (10 ms BLE floor).
2. With `typing_delay_ms = 25`, spacing honors `25 ms` (> 10 ms floor).
3. **Disconnect mid-password (Review Focus #2):** Simulate `ble_session` increment after the 1st character is typed → `type_ascii_in_session()` returns `false`, **does NOT send Enter**, and stops immediately.
4. **Disconnected BLE touch:** When `ble_transport_hid_ready() == false` or `ble_transport_console_ready() == false`, touch does not send `EV`/`EV2`, returns failure, and logs `ble_disconnected`.
5. **Wake key on locked/stale screen:** When `mode == DEVICE_MODE_BLE` and `host_screen` is `HOST_SCREEN_PASSWORD` or stale (> 5 s), sends one Left Shift press + release wake report before `EV`/`EV2` exchange. When `host_screen == HOST_SCREEN_UNLOCKED` (fresh), helper's `PW_SKIP` suppresses typing.

Add `test_ble_hid_routing_pacing_and_disconnect_safety` to `tests/test_ble_firmware.py`.

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv/bin/python -m unittest tests/test_ble_firmware.py -v`
Expected: FAIL

- [ ] **Step 3: Implement BLE HID routing in `touch_pin_hid.c`**

1. Add transport dispatch helpers in `touch_pin_hid.c`:
```c
#define BLE_HID_MIN_TYPING_DELAY_MS 10

static bool active_ble_mode(void) {
  return device_config_mode() == DEVICE_MODE_BLE;
}

static uint32_t active_hid_session_id(void) {
  return active_ble_mode() ? ble_transport_session_id() : hid_session_id();
}

static uint16_t effective_typing_delay_ms(void) {
  uint16_t configured = device_config_typing_delay_ms();
  if (active_ble_mode() && configured < BLE_HID_MIN_TYPING_DELAY_MS) {
    return BLE_HID_MIN_TYPING_DELAY_MS;
  }
  return configured;
}
```
2. Update `send_hid_report()` so when `active_ble_mode()` is true:
   - Verifies `ble_transport_hid_ready()` and `ble_transport_session_id() == session`.
   - Calls `ble_transport_hid_send_report(modifier, keys ? keys : zero_keys)`.
   - Waits `effective_typing_delay_ms()` using `hid_pacing_timer` while checking `ble_transport_session_id() == session`.
3. Update `type_ascii_in_session()` failure cleanup to check `active_hid_session_id() == session` and call the active transport's ready check before releasing any held key — never sending Enter on failure.
4. Update `request_and_type_password()` to send `EV` / `EV2` via `config_console_send_event_line()` instead of `config_console_send_line()`.
5. Update `handle_fingerprint_match()` for `DEVICE_MODE_BLE`:
   - If `!ble_transport_hid_ready() || !ble_transport_console_ready()`: log `"ble_disconnected"`, show failure LED, return.
   - If screen state is not freshly `HOST_SCREEN_UNLOCKED`, send a single harmless Left Shift wake tap over BLE HID.
   - Call `request_and_type_password(match)` using the BLE session ID, and show success/failure LED identically to `DEVICE_MODE_HID`.

- [ ] **Step 4: Run all firmware host tests**

Run: `.venv/bin/python -m unittest tests/test_ble_firmware.py tests/test_latency_firmware.py tests/test_piv_touch_firmware.py tests/test_protocol6_firmware.py -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add firmware/tiny_touch_unified/main/touch_pin_hid.c \
        tests/host/ble_hid_test.c \
        tests/test_ble_firmware.py
git commit -m "feat(firmware): route HID unlock through BLE HOGP with pacing floor and disconnect safety"
```

---

### Task 5: macOS BLE CoreBluetooth Client (`macos/tinytouch_ble.py`)

**Files:**
- Create: `macos/tinytouch_ble.py`
- Create: `tests/test_ble_transport.py`

**Interfaces:**
- Consumes: `tinytouch_runtime.atomic_write_json`, `bleak` (lazy-imported only when BLE functions are invoked).
- Produces (`macos/tinytouch_ble.py`):
  - Constants: `BLE_CONSOLE_SERVICE_UUID = "74540001-544f-4543-8820-434f4e534f4c"`, `BLE_CONSOLE_RX_UUID = "74540002-544f-4543-8820-434f4e534f4c"`, `BLE_CONSOLE_TX_UUID = "74540003-544f-4543-8820-434f4e534f4c"`, `BLE_DIS_SERIAL_UUID = "00002a25-0000-1000-8000-00805f9b34fb"`, `BLE_PORT_PREFIX = "ble:"`.
  - Exceptions: `BleError(OSError)`, `BleUnavailableError(BleError)`, `BlePermissionError(BleError)`.
  - `class BleDeviceInfo(NamedTuple)`: `device_id: str`, `cb_uuid: str`, `name: str`, `connected: bool`.
  - `def discover_ble_devices(*, active_scan: bool = True, timeout: float = 2.5, cache_path: Path | None = None) -> list[BleDeviceInfo]`
  - `def remember_ble_device(device_id: str, cb_uuid: str, cache_path: Path | None = None) -> None`
  - `def forget_ble_device(device_id: str, cache_path: Path | None = None) -> None`
  - `class BleConsoleConnection`: sync file-like object with `.write(data: bytes) -> int`, `.readline() -> bytes`, `.read_available() -> bytes`, `.reset_input_buffer() -> None`, `.close() -> None`, `.is_open: bool`, `.timeout: float`, `.write_timeout: float`, `.device_id: str`, `.fileno() -> int` (backed by wakeup `os.pipe()` for `select`/helper compatibility).

- [ ] **Step 1: Write failing Python unit tests in `tests/test_ble_transport.py`**

Create `tests/test_ble_transport.py` testing (with mocked `bleak` and mocked CoreBluetooth helper):
1. **Lazy import check (Review Focus #5):** Importing `tinytouch_ble` does NOT load `bleak` or `CoreBluetooth` into `sys.modules`.
2. **MTU chunking on write:** Writing 550 bytes with `mtu_size=247` sends chunks of `<= 244` bytes (`244 + 244 + 62`) to `BLE_CONSOLE_RX_UUID` in order.
3. **Notification line reassembly:** Fragmented TX notifications (`b"OK STA"`, `b"TUS mode=ble\r\nPO"`, `b"NG 6\r\n"`) yield exact lines `b"OK STATUS mode=ble\r\n"` and `b"PONG 6\r\n"` via `readline()` and `read_available()`.
4. **Already-connected keyboard discovery when active scan is empty (Review Focus #4):** Mock active `BleakScanner.discover()` returning `[]` while `retrieveConnectedPeripheralsWithServices` returns a connected peripheral matching `BLE_CONSOLE_SERVICE_UUID` → `discover_ble_devices()` returns `[BleDeviceInfo(device_id="TT-AABBCCDDEEFF", ...)]` and caches it in `ble-devices.json`.
5. **Bluetooth off / permission denied errors:** Mock CoreBluetooth state `PoweredOff` → raises `BleUnavailableError` with clear guidance; `Unauthorized` → raises `BlePermissionError` pointing to System Settings → Privacy & Security → Bluetooth.

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv/bin/python -m unittest tests/test_ble_transport.py -v`
Expected: FAIL (`ModuleNotFoundError: No module named 'tinytouch_ble'`)

- [ ] **Step 3: Implement `macos/tinytouch_ble.py`**

Implement:
- `from __future__ import annotations` at top; **no top-level `import bleak` or `import CoreBluetooth`**.
- `_BleLoop`: singleton daemon thread running `asyncio.new_event_loop()`, exposing `run(coro, timeout)` via `asyncio.run_coroutine_threadsafe`.
- `_retrieve_connected_cb_uuids(service_uuid)` & `_retrieve_cached_cb_uuids(uuids)`: uses `CoreBluetooth.CBCentralManager` (via `pyobjc-framework-CoreBluetooth`, already pulled in by `bleak` on macOS) with explicit state check (`CBManagerStatePoweredOff` → `BleUnavailableError`, `CBManagerStateUnauthorized` → `BlePermissionError`).
- `discover_ble_devices()`: merges connected peripherals + `ble-devices.json` cached UUIDs + optional `BleakScanner.discover(service_uuids=[BLE_CONSOLE_SERVICE_UUID], timeout=timeout)`, resolves `TT-...` serial from cache or `BLE_DIS_SERIAL_UUID`, persists cache atomically via `atomic_write_json`.
- `BleConsoleConnection`:
  - Opens `BleakClient(address_or_ble_device, disconnected_callback=...)`, reads `BLE_DIS_SERIAL_UUID` to confirm `TT-[0-9A-F]{12}`, starts notifications on `BLE_CONSOLE_TX_UUID`.
  - Incoming notifications append to a lock-protected `bytearray` and write 1 byte to a non-blocking wakeup `os.pipe()` (`_wake_r`, `_wake_w`), so `readline()`, `read_available()`, and `select([conn.fileno()], ...)` wake instantaneously with zero polling.
  - `write(data)` chunks at `max(20, min(mtu - 3, 244))` bytes; uses `response=True` on the final chunk of each call (or every 4th chunk) to prevent CoreBluetooth write queue overrun during BLE OTA.
  - `close()` unsubscribes, disconnects cleanly, closes both pipe FDs.

- [ ] **Step 4: Run test to verify pass**

Run: `.venv/bin/python -m unittest tests/test_ble_transport.py -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add macos/tinytouch_ble.py tests/test_ble_transport.py
git commit -m "feat(macos): add CoreBluetooth/bleak BLE console transport client"
```

---

### Task 6: Unified macOS Transport Abstraction (`macos/tinytouch_transport.py`)

**Files:**
- Create: `macos/tinytouch_transport.py`
- Modify: `tests/test_ble_transport.py`

**Interfaces:**
- Consumes: `tinytouch_ports.comports()`, `tinytouch_ble.discover_ble_devices()`, `tinytouch_ble.BleConsoleConnection`, `tinytouch_ble.BLE_PORT_PREFIX`.
- Produces (`macos/tinytouch_transport.py`):
  - `def is_ble_port(port: str) -> bool`
  - `def ble_device_id_from_port(port: str) -> str`
  - `class TransportEndpoint(NamedTuple)`: `port: str`, `device_id: str`, `transport: str` (`"usb"` | `"ble"`), `cb_uuid: str | None = None`
  - `def list_endpoints(*, include_ble: bool = True, active_ble_scan: bool = False) -> list[TransportEndpoint]` (deduplicated by `device_id`, preferring USB when both exist)
  - `def open_transport(port: str, *, timeout: float = 0.25, write_timeout: float = 2.0)` (returns `serial.Serial` for USB or `BleConsoleConnection` for `ble:...`)

- [ ] **Step 1: Add failing unit tests for `tinytouch_transport` to `tests/test_ble_transport.py`**

Add tests covering:
1. `is_ble_port("ble:TT-112233445566")` is `True`; `is_ble_port("/dev/cu.usbmodem101")` is `False`.
2. Deduplication: when USB reports `TT-112233445566` on `/dev/cu.usbmodem101` AND BLE reports `TT-112233445566`, `list_endpoints(include_ble=True)` returns only the USB endpoint for `TT-112233445566`, while still returning a second BLE-only device `TT-AABBCCDDEEFF` on `ble:TT-AABBCCDDEEFF`.
3. `list_endpoints(include_ble=True)` tolerates `BleUnavailableError` / `BlePermissionError` gracefully by still returning USB endpoints (never breaks USB users when Bluetooth is off).
4. `open_transport("ble:TT-AABBCCDDEEFF")` constructs `BleConsoleConnection`; `open_transport("/dev/cu.usbmodem101")` opens `serial.Serial`.

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv/bin/python -m unittest tests/test_ble_transport.py -v`
Expected: FAIL (`ModuleNotFoundError: No module named 'tinytouch_transport'`)

- [ ] **Step 3: Implement `macos/tinytouch_transport.py`**

Implement `is_ble_port`, `ble_device_id_from_port`, `TransportEndpoint`, `list_endpoints`, and `open_transport` cleanly with lazy imports of `serial` and `tinytouch_ble`.

- [ ] **Step 4: Run test to verify pass**

Run: `.venv/bin/python -m unittest tests/test_ble_transport.py -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add macos/tinytouch_transport.py tests/test_ble_transport.py
git commit -m "feat(macos): add unified USB/BLE transport discovery and deduplication"
```

---

### Task 7: macOS Background Helper BLE Support (`macos/tinytouch_helper.py`)

**Files:**
- Modify: `macos/tinytouch_helper.py` (`port_identity`, `device_endpoints`, `serve_port`, `_manage_workers`, `run`)
- Create: `tests/test_ble_helper.py`

**Interfaces:**
- Consumes: `tinytouch_transport.list_endpoints`, `tinytouch_transport.open_transport`, `tinytouch_transport.is_ble_port`, `tinytouch_transport.ble_device_id_from_port`, `tinytouch_ble.BleError`.
- Produces: Background `tinytouch_helper` serving both USB and BLE tinyTouch endpoints transparently with `LeaseObserver` suspend/resume and reconnect backoff.

- [ ] **Step 1: Write failing tests in `tests/test_ble_helper.py`**

Create `tests/test_ble_helper.py` testing:
1. `port_identity("ble:TT-AABBCCDDEEFF")` returns `"TT-AABBCCDDEEFF"` without calling USB `comports()`.
2. `device_endpoints()` includes BLE-only devices alongside USB devices and deduplicates a dual-connected `TT-...` device in favor of USB.
3. `serve_port("ble:TT-AABBCCDDEEFF", ...)` opens `open_transport()`, runs startup `STATUS`, sends periodic `SCREEN` updates, receives `EV2 ...`, and writes a valid HMAC-authenticated encrypted `PW2 ...` reply back over BLE.
4. When `stop_event` is set (simulating `LeaseObserver` CLI suspend during `tinytouch update` or `tinytouch status`), the BLE worker closes `BleConsoleConnection` promptly and exits cleanly without counting as a worker failure.
5. On transient `BleError` (e.g. Mac sleep/wake or post-OTA reboot), the worker exits cleanly and `_manage_workers` schedules exponential backoff retry using `BackoffPolicy`.

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv/bin/python -m unittest tests/test_ble_helper.py -v`
Expected: FAIL

- [ ] **Step 3: Update `macos/tinytouch_helper.py`**

1. Update `port_identity(port_name)`: if `is_ble_port(port_name)`, return `normalize_serial(ble_device_id_from_port(port_name))`.
2. Update `device_endpoints(*, include_ble: bool = True, active_ble_scan: bool = False)` to merge USB `comports()` and BLE `list_endpoints()` with USB-first deduplication.
3. In `_manage_workers()`:
   - Poll USB endpoints every tick (`0.1s` / `1.0s` as today), and poll BLE connected peripherals every `2.0s` (with an active BLE scan every `15.0s` only if a cached/known BLE device is not currently connected), caching the last BLE endpoint list between polls so the manager loop stays lightweight.
   - Catch `BleError` cleanly during discovery (log a throttled warning diagnostic, keep USB workers running unaffected).
4. In `serve_port()`:
   - Open the port via `tinytouch_transport.open_transport(port, timeout=0.25, write_timeout=2.0)`.
   - Catch `BleError` alongside `serial.SerialException` / `OSError` in `run()` and worker error handling.
   - Ensure `read_available()` / `select()` works cleanly with `BleConsoleConnection.fileno()`.

- [ ] **Step 4: Run helper test suite**

Run: `.venv/bin/python -m unittest tests/test_ble_helper.py tests/test_helper_protocol.py tests/test_helper_recovery.py tests/test_helper_lifecycle.py tests/test_helper_runtime.py -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add macos/tinytouch_helper.py tests/test_ble_helper.py
git commit -m "feat(macos): support BLE devices and lease suspend/resume in tinytouch_helper"
```

---

### Task 8: macOS CLI BLE Setup, Management & Wireless OTA (`macos/cli.py`)

**Files:**
- Modify: `macos/cli.py` (`MODE_OPTIONS`, `choose_mode`, `detect_ports`, `choose_port`, `current_port`, `foreground_session`, `is_terminal`, `stage_ota`, `command_update`, `command_setup`, `command_ports`, new `command_ble_clear_bonds` / `ble` subcommand, argparser)
- Create: `tests/test_ble_ota_cli.py`

**Interfaces:**
- Consumes: `tinytouch_transport.is_ble_port`, `tinytouch_transport.list_endpoints`, `tinytouch_transport.open_transport`, `tinytouch_ble.forget_ble_device`, firmware commands `SET MODE BLE`, `BLE CLEAR_BONDS`, `OTA REBOOT`.
- Produces:
  - `tinytouch --port ble:TT-... <cmd>` and automatic USB-then-BLE discovery
  - `tinytouch mode ble` and `tinytouch setup --mode ble`
  - `tinytouch update` over BLE (768-byte chunks, window=1, `OTA COMMIT`, `OTA REBOOT`, post-reboot BLE reconnect & `STATUS` version verification)
  - `tinytouch ble clear-bonds`

- [ ] **Step 1: Write failing tests in `tests/test_ble_ota_cli.py`**

Create `tests/test_ble_ota_cli.py` testing:
1. **Cold-start lazy import check (Review Focus #5):** Running `subprocess.run([sys.executable, "-c", "import sys; sys.path.insert(0, 'macos'); import cli; assert 'bleak' not in sys.modules"])` succeeds cleanly.
2. `choose_port(None)` selects USB first when USB is connected; falls back to a single BLE device (`ble:TT-AABBCCDDEEFF`) when no USB device is plugged in.
3. `stage_ota("ble:TT-AABBCCDDEEFF", image, digest)` splits `image` into **768-byte** chunks (not 3072-byte chunks), sends `OTA BEGIN`, `OTA WRITE`, `OTA COMMIT`, and then `OTA REBOOT` (verifying `OK OTA REBOOT` is accepted by `is_terminal`).
4. `command_update` with `--firmware-file` on a BLE port runs `stage_ota` + `OTA REBOOT`, waits for BLE reconnect, checks `STATUS`, and prints confirmation without telling the user to unplug/replug USB.
5. `command_setup` with `--mode ble` switches mode via `SET MODE BLE`, waits for BLE device discovery, runs `PAIR OPEN`/`PAIR FINISH` + Keychain storage + helper install/restart.
6. `tinytouch ble clear-bonds` runs `AUTH` + `BLE CLEAR_BONDS` and calls `forget_ble_device(device_id)`.

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv/bin/python -m unittest tests/test_ble_ota_cli.py -v`
Expected: FAIL

- [ ] **Step 3: Implement BLE CLI support & wireless OTA in `macos/cli.py`**

1. Constants: `BLE_OTA_CHUNK_SIZE = 768`, `BLE_OTA_WRITE_WINDOW = 1`.
2. Add `"ble"` to `MODE_OPTIONS` and `choose_mode()` (accepts `b`/`ble` alongside `h`/`hid` and `p`/`piv`), and update `--mode` argparse choices to `["hid", "piv", "ble"]`.
3. Update `is_terminal()`: add `"BLE"` to `grouped` so `OK BLE CLEAR_BONDS` / `ERR BLE CLEAR_BONDS` and `OK OTA REBOOT` / `ERR OTA REBOOT` terminate cleanly.
4. Update `detect_ports()` / `choose_port()` / `current_port()` / `command_ports()`:
   - `detect_ports()` continues returning USB ports; add `detect_ble_ports()` returning `ble:<TT-...>` endpoints via `tinytouch_transport.list_endpoints(include_ble=True, active_ble_scan=True)`.
   - `choose_port(None)` returns the sole USB port if present; if no USB ports exist, checks `detect_ble_ports()` and selects or prompts.
   - `current_port(port)` returns `port` unchanged if `is_ble_port(port)`.
5. Update `foreground_session(port)`:
   - For `is_ble_port(port)`, open via `tinytouch_transport.open_transport(port, timeout=0.5, write_timeout=5.0)` inside `with foreground_helper():`, flush input, verify `PING`, and yield `port`.
6. Update `stage_ota(port, image, digest)`:
   - Choose `chunk_size = BLE_OTA_CHUNK_SIZE if is_ble_port(port) else OTA_CHUNK_SIZE` and `window = BLE_OTA_WRITE_WINDOW if is_ble_port(port) else OTA_WRITE_WINDOW`.
   - After `OK OTA STAGED`, if `is_ble_port(port)`, send `OTA REBOOT` (`serial_exchange(device, "OTA REBOOT", timeout=5)`) before exiting `foreground_session`.
7. Add `wait_for_ble_reconnect(port: str, timeout: float = 30.0) -> dict[str, str]`:
   - Sleeps briefly (`2.0s`) for ESP32 reboot, polls `status(port)` until `OK STATUS` returns (handling transient `BleError`/disconnects), and returns the new status dict.
8. Update `command_update()`:
   - When `is_ble_port(port)`, after `stage_ota()` + `OTA REBOOT`, call `wait_for_ble_reconnect(port)` and verify firmware version (when upgrading from a release manifest), reporting `"Update complete over BLE. tinyTouch is now running firmware <ver>."`.
9. Update `command_setup()`:
   - Support `--mode ble`: if connected on USB, run `AUTH` + `SET MODE BLE`, guide the user to power-cycle/connect `tinyTouch` in **System Settings → Bluetooth**, wait for BLE discovery, then execute the existing HID host pairing (`PAIR OPEN` / `PAIR FINISH`) + Keychain save + helper start.
10. Add `ble` subcommand (`tinytouch ble clear-bonds`) calling `AUTH`, `BLE CLEAR_BONDS`, and `forget_ble_device()`.

- [ ] **Step 4: Run CLI test suite**

Run: `.venv/bin/python -m unittest tests/test_ble_ota_cli.py tests/test_local_ota.py tests/test_cli_configuration.py tests/test_tinytouch_cli.py tests/test_setup_hosts.py -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add macos/cli.py tests/test_ble_ota_cli.py
git commit -m "feat(cli): add BLE mode setup, management, and wireless BLE OTA reboot flow"
```

---

### Task 9: Packaging, Hash-Pinned Dependencies, Docs, Hardware Checklist & Full Verification

**Files:**
- Modify: `macos/requirements.txt`
- Modify: `macos/requirements-release.in`
- Modify: `macos/requirements-release.txt`
- Modify: `release/build-standalone-macos.sh:42-50`
- Modify: `docs/reference/configuration.md`
- Modify: `docs/reference/cli.md`
- Create: `tests/ble_hardware.md`
- Modify: `VERSION` (bump minor/patch per CI rule)

**Interfaces:**
- Consumes: All modules from Tasks 1–8.
- Produces: Reproducible PyInstaller bundle (`dist/tinytouch.tar.gz`) containing `bleak`/CoreBluetooth, updated docs, hardware verification checklist, and passing full CI checks.

- [ ] **Step 1: Add `bleak` to requirements and regenerate hash-pinned `macos/requirements-release.txt`**

Add `bleak` to `macos/requirements.txt` and `macos/requirements-release.in`, then generate pinned hashes (including `pyobjc-core`, `pyobjc-framework-Cocoa`, `pyobjc-framework-CoreBluetooth`, `pyobjc-framework-libdispatch` for both arm64 and x86_64 macOS wheels) into `macos/requirements-release.txt`.

Update `release/build-standalone-macos.sh` PyInstaller flags to include:
```bash
  --hidden-import tinytouch_ble \
  --hidden-import tinytouch_transport \
  --hidden-import bleak \
  --hidden-import bleak.backends.corebluetooth \
```

- [ ] **Step 2: Write `tests/ble_hardware.md` and update CLI & configuration docs**

Create `tests/ble_hardware.md` covering the 6 end-to-end hardware checks from Spec Section 7 (USB PIV/HID regression with radio off, `setup --mode ble` + System Settings Bluetooth pairing, lock-screen & sleep-wake unlock + unenrolled rejection + `SCREEN` desktop gate, wireless `tinytouch update` OTA + auto reboot + post-reboot unlock, mid-OTA disconnect recovery, and USB maintenance switch back to `piv`).

Document `mode=ble`, `tinytouch setup --mode ble`, `tinytouch ble clear-bonds`, `--port ble:TT-...`, Bluetooth permission requirement, and wireless BLE OTA in `docs/reference/cli.md` and `docs/reference/configuration.md`.

Bump `VERSION` (e.g., `0.1.39` → `0.1.40`) per `.github/workflows/ci.yml` version check.

- [ ] **Step 3: Run full verification suite**

Run:
```bash
.venv/bin/python -m unittest discover -s tests -v && \
.venv/bin/python -m py_compile macos/*.py release/*.py && \
zsh -n release/build-standalone-macos.sh && \
TINYTOUCH_SIGNING_IDENTITY="-" TINYTOUCH_ALLOW_ADHOC="1" release/build-standalone-macos.sh
```
And verify CLI startup speed (CI gate):
```bash
.venv/bin/python - <<'PY'
import subprocess, time, tempfile, tarfile
with tempfile.TemporaryDirectory() as d:
    with tarfile.open("dist/tinytouch.tar.gz") as tf:
        tf.extractall(d)
    cli = f"{d}/tinytouch/tinytouch"
    subprocess.run([cli, "_package_test"], check=True)
    started = time.monotonic()
    for _ in range(5):
        subprocess.run([cli, "--version"], check=True, stdout=subprocess.DEVNULL)
    elapsed = time.monotonic() - started
    assert elapsed < 5.0, f"CLI startup too slow: {elapsed:.2f}s"
    print(f"5x --version completed in {elapsed:.2f}s")
PY
```
Expected: All tests PASS, PyInstaller bundle builds cleanly, `_package_test` passes, 5× `--version` finishes well under 5 seconds.

- [ ] **Step 4: Commit**

```bash
git add macos/requirements.txt \
        macos/requirements-release.in \
        macos/requirements-release.txt \
        release/build-standalone-macos.sh \
        docs/reference/cli.md \
        docs/reference/configuration.md \
        tests/ble_hardware.md \
        VERSION
git commit -m "chore(release): package bleak for BLE transport and document BLE unlock/OTA"
```
