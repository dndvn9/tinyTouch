# BLE Wireless Unlock & BLE OTA Design Spec

**Date:** 2026-11-26  
**Status:** Draft for review  
**Scope:** ESP32-S3 firmware (`firmware/tiny_touch_unified`), macOS CLI (`macos/cli.py`), and macOS background helper (`macos/tinytouch_helper.py`). macOS GUI (`macos/Manager/Manager.swift`) is intentionally out of scope for this phase.

---

## 1. Goal & Constraints

### Goals
1. **Wireless Mac Unlock via BLE:** Unlock macOS (Lock Screen, wake from display/system sleep, and focused desktop secure password fields) using the existing ESP32-S3 + ZW111 hardware without plugging the device into the Mac over USB.
2. **Wireless Firmware Updates (BLE OTA):** Update firmware wirelessly over BLE using the existing signed OTA pipeline, including soft reboot and automatic rollback protection so a broken BLE build cannot lock the user out.

### Agreed Constraints
- **Mode coexistence:** Add `mode=ble` alongside existing `piv` and `hid` modes. USB CDC remains available when plugged into a Mac for switching modes, inspecting logs, or recovery.
- **Power profile:** Constant external USB power (wall adapter, hub, or monitor). BLE remains continuously connected for instant unlock; deep-sleep/battery power management is out of scope.
- **Security model:** Preserve the existing `HID + Helper` model over BLE GATT — Mac passwords remain exclusively in the macOS Keychain, encrypted per-touch with `PW2` (AES-256-CTR + HMAC-SHA256 + single-use nonce), gated by the helper's `SCREEN` state (lock screen / focused secure field only).
- **Pre-boot FileVault:** Out of scope (requires macOS user-session helper).
- **macOS scope:** Firmware + CLI + `tinytouch_helper` first; `Manager.swift` GUI integration deferred to a follow-up phase.

---

## 2. High-Level Architecture

Rather than inventing a parallel protocol for BLE, both firmware and macOS introduce a thin transport boundary so the existing protocol-6 line console, `PW2` challenge-response, and OTA state machine run identically over USB or BLE:

```
┌─────────────────────────────────────────────────────────────────────────┐
│                             macOS Host                                  │
│                                                                         │
│   macOS Bluetooth HID Stack ◄══════════════ BLE HOGP (0x1812) ══════╗   │
│                                                                     ║   │
│   cli.py / tinytouch_helper.py                                      ║   │
│         │                                                           ║   │
│   tinytouch_transport.py (unified line/device interface)            ║   │
│     ├── USB Serial (pyserial + tinytouch_ports.py)                  ║   │
│     └── BLE GATT   (tinytouch_ble.py via bleak / CoreBluetooth) ══╗ ║   │
└───────────────────────────────────────────────────────────────────╫─╫───┘
                                                                    ║ ║
┌───────────────────────────────────────────────────────────────────╫─╫───┐
│                          ESP32-S3 Firmware                        ║ ║   │
│                                                                   ▼ ▼   │
│   usb_ccid / TinyUSB (CDC + HID + CCID)    ble_transport (NimBLE)       │
│     │            │                           │               │          │
│     ▼            ▼                           ▼               ▼          │
│   config_console.c (dual-channel RX/TX)    touch_pin_hid.c (HID output) │
│     │                                        │                          │
│     ├── device_config.c (NVS tt6 + ble_mode) │                          │
│     ├── host_pairing.c (ECDH + epoch)        │                          │
│     ├── fingerprint.c (ZW111 UART + GPIO2) ◄─┘                          │
│     └── firmware_update.c (OTA + SHA-256 + RSA + rollback)              │
└─────────────────────────────────────────────────────────────────────────┘
```

### Shared Device Identity
USB serial strings use `TT-<12 uppercase hex STA MAC>` (`usb_descriptors.c`). BLE exposes the exact same string via the Device Information Service (`0x2A25` Serial Number String). Because both transports resolve to the same `device_id`, macOS Keychain passwords, per-finger overrides, pairing keys (`tinyTouch-pairing`), and replay state (`settings-<device_id>.json`) are shared seamlessly between USB and BLE.

---

## 3. Configuration, Modes & Flash Partitioning

### Mode Representation & NVS Backward Compatibility
- Add `DEVICE_MODE_BLE = 2` to `device_mode_t` in `firmware/tiny_touch_unified/main/device_config.h`.
- Do **not** alter `stored_config_t` (schema 6, NVS key `tt6/config`). Instead, persist `ble_mode` (`uint8_t`, `0` or `1`, default `0`) as a separate key `tt6/ble_mode`, matching the existing pattern used for `piv_touch` and `piv_delay_ms`.
- Mapping rules in `device_config.c`:
  - `SET MODE BLE` sets `stored_config_t.mode = DEVICE_MODE_HID` and `tt6/ble_mode = 1`.
  - `SET MODE PIV` or `SET MODE HID` sets `tt6/ble_mode = 0` and writes `stored_config_t.mode` accordingly.
  - `device_config_mode()` returns `DEVICE_MODE_BLE` when `ble_mode == 1`, otherwise `stored_config_t.mode`.
  - `device_config_mode_name()` returns `"ble"`, `"hid"`, or `"piv"`.
  - `device_config_remove_hid_host()` removing the last host in `DEVICE_MODE_BLE` clears `ble_mode = 0` and falls back to `DEVICE_MODE_PIV` (matching `DEVICE_MODE_HID`).
  - `device_config_factory_reset()` clears `ble_mode = 0` (and `factory_reset` in `config_console.c` erases all NVS including NimBLE bond storage, while also calling `ble_transport_clear_bonds()` if BLE is currently active to flush in-memory bonds).
- Because `tt6/config` remains schema-6 valid, upgrading from older firmware or rolling back via OTA rollback never invalidates existing paired hosts, PIV keys, or fingerprint blocks.

### Runtime Behavior by Mode
- **`mode=piv` or `mode=hid`:** NimBLE is **not** initialized; radio stays off. `bootloader_random_enable()` stays active as before. USB behavior is unchanged.
- **`mode=ble`:**
  - `main.c` calls `bootloader_random_disable()` before starting NimBLE (ESP32-S3 hardware RNG switches to the BT radio entropy source automatically; keeping SAR ADC `bootloader_random_enable()` enabled while initializing BT conflicts with the RF subsystem).
  - NimBLE starts in Peripheral mode exposing BLE HID + BLE GATT Console.
  - USB CCID remains hidden (`idle_configuration`), USB HID does not emit keystrokes, and USB CDC remains active so plugging into a Mac always provides console access (`STATUS`, `LOGS`, `SET MODE`, `RESET FACTORY`).

### Flash Partitioning (4 MB)
- Current binary size is ~528 KiB; `partitions.csv` allocates `ota_0` (`0x100000`, 1 MiB) and `ota_1` (`0x100000`, 1 MiB).
- Configure NimBLE minimally (Peripheral role only, SM bonding + NVS persist, GATT server, no BT Classic, no Central/Observer, minimal BT logs) to target a signed binary `<= 960 KiB` (preserving >= 64 KiB headroom inside 1 MiB).
- **Explicit fallback threshold:** During the first build verification step, if the signed binary exceeds `983,040` bytes (960 KiB), expand `partitions.csv` to 1.5 MiB OTA slots within the 4 MiB flash (`ota_0` `0x10000` size `0x180000`, `ota_1` `0x190000` size `0x180000`, `otadata` `0x310000` size `0x2000`, `recovery` `0x312000` size `0x1000`) and document the one-time USB flash requirement.

---

## 4. Firmware BLE Subsystem Design

### 4.1 New Module: `ble_transport.h` / `ble_transport.c`
Owns the NimBLE host task, GAP advertising, Security Manager (SM) bonding, HOGP HID service, and Console GATT service.

#### GAP & Security Configuration
- **Device Name:** `"tinyTouch"`
- **Appearance:** `0x03C1` (Keyboard)
- **Advertising payload:** Flags (`LE General Discoverable | BR/EDR Not Supported`), Appearance (`0x03C1`), Complete 16-bit Service UUIDs (`0x1812` HID).
- **Scan Response payload:** Complete Local Name (`"tinyTouch"`) + Complete 128-bit Service UUID (`74540001-544f-4543-8820-434f4e534f4c`).
- **Security Manager:** `BLE_SM_IO_CAP_NO_IO` (Just Works), LE Secure Connections (`sc = 1`), Bonding (`bonding = 1`), persisted in NVS (`CONFIG_BT_NIMBLE_NVS_PERSIST=y`).
- **MTU:** Preferred ATT MTU = `247` (up to `512` negotiated by macOS).
- **Connection parameters:** Preferred interval 15–30 ms, slave latency 0 (constant USB power prioritizes low latency over idle power), supervision timeout 4000 ms.
- **Re-advertising:** Automatically restarts undirected connectable advertising on disconnect so macOS reconnects immediately after sleep or reboot.

#### GATT Services
1. **Device Information Service (`0x180A`)**
   - Manufacturer Name (`0x2A29`): `"tinyTouch"`
   - Serial Number String (`0x2A25`): `"TT-<12 hex MAC>"` (shared with `usb_descriptors.c`)
   - Firmware Revision (`0x2A26`): `TINYTOUCH_FIRMWARE_VERSION`
   - PnP ID (`0x2A50`): `{0x02, 0x3A, 0x30, 0x01, 0x40, 0x00, 0x01}` (USB SIG VID `0x303A`, PID `0x4001`, Ver `0x0100`)
2. **Battery Service (`0x180F`)**
   - Battery Level (`0x2A19`, Read + Notify): fixed `100` (`0x64`), required by macOS HOGP.
3. **HID Service (`0x1812`, HOGP)** — all value characteristics require `BLE_GATT_CHR_F_READ_ENC` / `WRITE_ENC`:
   - HID Information (`0x2A4A`): `{0x11, 0x01, 0x00, 0x03}` (HID v1.11, RemoteWake + NormallyConnectable)
   - Report Map (`0x2A4B`): Standard 8-byte boot keyboard report descriptor with Report ID `0x01` (1 byte modifiers, 1 byte reserved, 6 bytes keycodes) + 1-byte LED output report.
   - HID Control Point (`0x2A4C`): Write Without Response (suspend/exit suspend).
   - Protocol Mode (`0x2A4E`): Read / Write Without Response (Boot / Report mode).
   - Input Report (`0x2A4D`): Read + Notify + Report Reference descriptor (`0x2908` = `{0x01, 0x01}` — Report ID 1, Input).
   - Boot Keyboard Input Report (`0x2A22`): Read + Notify.
4. **tinyTouch Console Service (`74540001-544f-4543-8820-434f4e534f4c`)**
   - **RX (`74540002-544f-4543-8820-434f4e534f4c`)**: `WRITE | WRITE_NO_RSP | WRITE_ENC`. Incoming bytes are pushed into a FreeRTOS ring buffer / stream buffer and signal `config_console.c`'s `rx_signal`.
   - **TX (`74540003-544f-4543-8820-434f4e534f4c`)**: `NOTIFY` (with firmware enforcing `sec_state.encrypted == 1` before enabling notifications or transmitting any payload). Outgoing `\r\n`-terminated lines are segmented into chunks of `min(conn_mtu - 3, 244)` bytes and sent via `ble_gatts_notify_custom()` with bounded retry/backoff on `BLE_HS_ENOMEM`.

#### Public API of `ble_transport.h`
- `bool ble_transport_start(void);`
- `bool ble_transport_is_active(void);`
- `bool ble_transport_is_connected(void);`
- `bool ble_transport_is_encrypted(void);`
- `bool ble_transport_has_bonds(void);`
- `uint32_t ble_transport_session_id(void);` (monotonically incremented on connect/disconnect)
- `bool ble_transport_clear_bonds(void);`
- `bool ble_transport_console_ready(void);` (connected + encrypted + TX CCCD notify enabled)
- `size_t ble_transport_console_read(char *out, size_t max_len);`
- `bool ble_transport_console_write(const char *data, size_t len, int64_t deadline_us);`
- `bool ble_transport_hid_ready(void);` (connected + encrypted + HID Input Report CCCD notify enabled)
- `bool ble_transport_hid_send_report(uint8_t modifier, const uint8_t keys[6]);`
- `void ble_transport_disconnect_and_stop(void);` (used before `esp_restart()`)

### 4.2 Console Multi-Channel Integration (`config_console.c`)
- Maintain two independent line assembly buffers (`usb_rx_line` and `ble_rx_line`, 5632 bytes each — or a shared active line dispatcher draining one complete line at a time from independent RX byte ring buffers so USB and BLE bytes can never interleave mid-command).
- Track `console_channel_t active_reply_channel` (`CONSOLE_USB` or `CONSOLE_BLE`) while executing a command so `reply()` responds on the originating channel.
- `config_console_send_event_line()` routes unsolicited touch events (`EVENT FINGER ...`) to BLE when `device_config_mode() == DEVICE_MODE_BLE`, otherwise to USB CDC.
- On BLE disconnect:
  - Call `host_pairing_usb_reset()` (renamed/aliased to `host_pairing_transport_reset()`) to bump the session epoch and immediately invalidate any open `AUTH` or `PAIR OPEN` window.
  - Abort any in-progress BLE-initiated OTA (`firmware_update_abort()`, `clear_ota()`).
  - Mark enrollment disconnected if an enrollment started over BLE.
- **New / updated protocol-6 commands:**
  - `SET MODE BLE` — requires `AUTH`, returns `OK SET MODE`.
  - `BLE CLEAR_BONDS` — requires `AUTH`, clears NimBLE bonds + disconnects BLE, returns `OK BLE CLEAR_BONDS`.
  - `OTA REBOOT` — requires `firmware_update_staged() == true`; replies `OK OTA REBOOT`, waits 300 ms for TX drain, calls `ble_transport_disconnect_and_stop()`, then `esp_restart()`.
  - `STATUS` — appends `ble=<0|1> ble_connected=<yes|no> ble_bonded=<yes|no>`.

### 4.3 Wireless Unlock Flow (`touch_pin_hid.c`)
- Abstract HID send/readiness behind two helpers (`hid_transport_ready()`, `hid_transport_send_report()`) that dispatch to `ble_transport_hid_*` when `device_config_mode() == DEVICE_MODE_BLE` and to TinyUSB (`tud_hid_*`) otherwise.
- **BLE keystroke pacing:** Honor `device_config_typing_delay_ms()`, applying a BLE transport floor of **10 ms** per press/release report (so a 1 ms USB setting does not overflow the BLE notify queue or reorder keys on macOS without modifying the saved setting).
- **Touch sequence in `mode=ble`:**
  1. Enrolled finger matches (`finger_matched`).
  2. If `!ble_transport_hid_ready()` or `!ble_transport_console_ready()`: show failure LED, log `ble_disconnected`, abort cleanly.
  3. Capture `ble_session = ble_transport_session_id()`.
  4. If the Mac display may be asleep (e.g., `host_screen` is locked or stale > 5 s), emit a harmless wake key (Left Shift press + release) over BLE HID before/while starting `EVENT FINGER` exchange.
  5. Run the existing `EVENT FINGER` → `PW2` / `PW_SKIP` challenge-response exchange over BLE GATT Console.
  6. Validate every byte of the decrypted password before typing, type via BLE HID with `ble_session` checks on every report, and press Enter if `submit_enter=1`.
  7. If `ble_transport_session_id() != ble_session` or any notify fails mid-password: stop immediately, attempt a key-release report only if still connected, **never send Enter**, and log `hid_failed`.

### 4.4 Safe BLE OTA & Rollback
- Reuses `OTA BEGIN`, `OTA WRITE`, `OTA COMMIT`, `OTA ABORT`, and `firmware_update.c` (SHA-256 + ESP-IDF RSA signature check + `CONFIG_BOOTLOADER_APP_ROLLBACK_ENABLE=y`).
- In `main.c`, call `esp_ota_mark_app_valid_cancel_rollback()` **only after** `ble_transport_start()` succeeds (when in `mode=ble`) and all core tasks (`config_console`, `touch_pin_hid`) start cleanly. If a new OTA image fails to initialize NimBLE or crashes on boot, the bootloader automatically rolls back to the last known-good BLE firmware slot.

---

## 5. macOS Software Design

### 5.1 New Module: `macos/tinytouch_ble.py`
Encapsulates all CoreBluetooth / `bleak` logic behind a synchronous API compatible with `tinytouch_helper.py` and `cli.py`:
- Runs a single daemon thread hosting an `asyncio` event loop (`BleLoopThread`).
- **Device Discovery (`discover_ble_devices(timeout=3.0)`):**
  1. **Already-connected OS peripherals (critical for macOS HOGP):** Because a connected BLE HID keyboard stops advertising, query CoreBluetooth's `CBCentralManager.retrieveConnectedPeripheralsWithServices_([CONSOLE_SERVICE_UUID])` via `bleak`/PyObjC to discover already-paired, connected tinyTouch keyboards immediately.
  2. **Cached peripheral UUIDs:** Load known `(device_id -> cb_uuid)` mappings from `~/Library/Application Support/tinyTouch/ble-devices.json` and query `retrievePeripheralsWithIdentifiers_`.
  3. **Filtered active scan:** Run `BleakScanner.discover(service_uuids=[CONSOLE_SERVICE_UUID], timeout=timeout)` to catch advertising devices (freshly booted or not yet connected).
  4. Resolve `Serial Number (0x2A25)` on connect to verify `TT-[0-9A-F]{12}` and persist the `device_id -> cb_uuid` cache atomically.
- **`BleConsoleConnection`:**
  - Implements `.write(data: bytes)`, `.read_available() -> bytes`, `.close()`, `.is_open`, and `.device_id`.
  - Segments outbound writes to `min(client.mtu_size - 3, 244)` bytes on the Console RX characteristic (`response=False` for normal lines, or `response=True` for final chunk / flow control on OTA writes).
  - Buffers inbound Console TX notifications into a thread-safe `bytearray` + `threading.Event` / `os.pipe()` wakeup so `tinytouch_helper.py` integrates cleanly with its existing event-driven reader without busy-polling.
  - Exposes clear, actionable exceptions when macOS Bluetooth is powered off or Bluetooth permission (`NSBluetoothAlwaysUsageDescription` / TCC) is denied.

### 5.2 New Module: `macos/tinytouch_transport.py`
Unified transport layer for both `tinytouch_helper.py` and `cli.py`:
- `DeviceEndpoint(NamedTuple)`: `address` (`/dev/cu.usbmodem...` or `ble:TT-AABBCCDDEEFF`), `transport` (`"usb"` | `"ble"`), `device_id` (`TT-...`), `ble_uuid` (`str | None`).
- `list_devices(include_ble: bool = True) -> list[DeviceEndpoint]`:
  - Lists USB tinyTouch ports via `tinytouch_ports.comports()` and BLE tinyTouch devices via `tinytouch_ble.discover_ble_devices()`.
  - **Deduplication rule:** When the same `device_id` is reachable over both USB and BLE (e.g., plugged in for maintenance), prefer the USB endpoint for helper workers so only one worker owns that device.
- `open_device(endpoint_or_port: str, timeout: float = ...)` returns a unified connection object (either `serial.Serial` wrapper or `BleConsoleConnection`).

### 5.3 Background Helper (`macos/tinytouch_helper.py`)
- Extend the manager loop to track both USB and BLE endpoints discovered by `tinytouch_transport.list_devices()`.
- BLE discovery runs on a slower cadence than USB IOKit polling (e.g., CoreBluetooth connected-peripheral check every 2 s, active scan only on startup/wake or every 15 s when a paired BLE device is missing) to avoid unnecessary radio/CPU churn.
- Worker lifecycle (`WorkerPhase`, `BackoffPolicy`, `STATUS`, periodic `SCREEN`, `EVENT FINGER` → `PW2` / `PW_SKIP`) remains identical across USB and BLE transports.
- On `LeaseObserver` suspend (`helper-suspend` created by `cli.py`), BLE workers close their `BleakClient` GATT session promptly (leaving the macOS OS-level BLE HID keyboard connection intact) and reconnect once the CLI releases the lease.

### 5.4 CLI (`macos/cli.py`)
- `--port` accepts both `/dev/cu.*` paths and `ble:<TT-...>` addresses. When `--port` is omitted, auto-detection checks USB first, then falls back to BLE (prompting or erroring clearly if multiple devices exist).
- **`tinytouch setup --mode ble`**:
  1. If currently on USB, runs `AUTH` + `SET MODE BLE` and instructs the user to power-cycle/reconnect or plug into desk power.
  2. Prompts the user to connect `tinyTouch` in **System Settings → Bluetooth** and waits until CoreBluetooth sees the encrypted BLE device.
  3. Runs standard `PAIR OPEN` / `PAIR FINISH` (ECDH wrapped key), stores password in Keychain under `device_id`, and installs/restarts `tinytouch_helper`.
- **`tinytouch update` over BLE**:
  - Automatically selects a **768-byte** raw chunk size (1024 base64 chars, ~5 MTU packets per `OTA WRITE`) instead of USB's 3072-byte chunk size.
  - Shows chunk progress, runs `OTA COMMIT <token>`, then sends `OTA REBOOT` (instead of asking the user to unplug power).
  - Waits up to 30 seconds for the device to reconnect over BLE, runs `STATUS`, and verifies the reported firmware version matches the installed release.
- **`tinytouch ble clear-bonds`**: Runs `AUTH` + `BLE CLEAR_BONDS` and removes the stale entry from `ble-devices.json`.

### 5.5 Packaging & Dependencies
- Add `bleak` (and its macOS CoreBluetooth dependencies `pyobjc-core`, `pyobjc-framework-Cocoa`, `pyobjc-framework-CoreBluetooth`, `pyobjc-framework-libdispatch`) to `macos/requirements.txt`, `macos/requirements-release.in`, and regenerated hash-pinned `macos/requirements-release.txt`.
- Add `--hidden-import bleak`, `--hidden-import bleak.backends.corebluetooth`, `--hidden-import tinytouch_ble`, and `--hidden-import tinytouch_transport` to `release/build-standalone-macos.sh`.

---

## 6. Security & Error Handling Matrix

| Failure / Threat Scenario | Design Behavior |
|---|---|
| Unauthorized BLE device tries to read/write Console or HID | Rejected at GATT layer (`ENC` required; link must be encrypted & bonded). |
| BLE link drops during `AUTH` or `PAIR OPEN` | Disconnect callback bumps `transport_epoch`, invalidating `authorized_until` and ephemeral ECDH state immediately. |
| BLE link drops mid-password typing | `ble_transport_session_id()` check aborts typing immediately; **never** emits Enter on partial input; logs `hid_failed`. |
| Touch occurs while Mac is unlocked on desktop | Helper reports `SCREEN 1` / responds `PW_SKIP`; firmware does not type password. |
| BLE link drops mid-OTA | Disconnect callback and 30 s `OTA_WINDOW_US` call `firmware_update_abort()` + wipe `ota_token`; running slot stays untouched. |
| Bad OTA image breaks NimBLE startup | `esp_ota_mark_app_valid_cancel_rollback()` is not reached; bootloader automatically rolls back to the previous working BLE slot on reset. |
| Bluetooth disabled or permission denied on macOS | `tinytouch_ble.py` surfaces a clear error directing the user to System Settings → Privacy & Security → Bluetooth; helper backs off cleanly without crashing. |
| Same device connected via USB and BLE simultaneously | `tinytouch_transport.list_devices()` deduplicates by `device_id`, preferring USB for the background helper. |

---

## 7. Testing & Verification Plan

### Host C Unit Tests (`tests/host/`)
- **`device_config` tests:** `DEVICE_MODE_BLE` stored in `tt6/ble_mode` without breaking schema-6 `tt6/config`, switching `piv`/`hid`/`ble`, removing last HID host in `ble` mode falls back to `piv`, `factory_reset` clears `ble_mode` and bonds.
- **`config_console` tests:** Independent USB & BLE RX buffers (interleaved bytes never corrupt lines), replies route to originating channel, `BLE CLEAR_BONDS` requires `AUTH`, `OTA REBOOT` rejected unless staged, BLE disconnect invalidates `AUTH` and active OTA.
- **`touch_pin_hid` tests:** BLE mode dispatches through `ble_transport_hid_*`, respects 10 ms BLE pacing floor, wakes display with Shift, aborts without Enter on BLE disconnect mid-typing, logs `ble_disconnected` when not ready.

### Python Unit Tests (`tests/`)
- **`test_ble_transport.py`:** Mocked `bleak` client testing MTU chunking, notification line reassembly, connected-peripheral discovery + `ble-devices.json` cache, USB+BLE deduplication by `device_id`, and permission/power-off error handling.
- **`test_ble_helper.py`:** BLE worker lifecycle, `LeaseObserver` suspend/resume releasing GATT without dropping OS HID assumptions, `EVENT FINGER` → `PW2` flow, reconnect backoff.
- **`test_ble_ota_cli.py`:** `tinytouch setup --mode ble`, `tinytouch update` over BLE using 768-byte chunks + `OTA COMMIT` + `OTA REBOOT` + post-reboot `STATUS` verification, `tinytouch ble clear-bonds`.

### ESP-IDF Build & Size Gate
- Build `firmware/tiny_touch_unified` with ESP-IDF 5.3 and NimBLE enabled; verify binary size against the `960 KiB` threshold before deciding whether `partitions.csv` stays at 1 MiB or expands to 1.5 MiB.

### Real Hardware Verification (`tests/ble_hardware.md`)
1. Flash BLE-capable firmware via USB; verify `piv` and `hid` modes still work with radio off.
2. Run `tinytouch setup --mode ble`, unplug Mac USB, plug tinyTouch into an external USB power source, pair in System Settings → Bluetooth.
3. Verify lock-screen unlock (display awake and display asleep/Mac wake), unenrolled finger rejection, unlocked desktop non-typing (`SCREEN` gate), and focused desktop secure password field entry.
4. Run `tinytouch update` wirelessly over BLE; verify chunk upload, `OTA REBOOT`, automatic BLE reconnect, new firmware version in `STATUS`, and immediate unlock afterward.
5. Interrupt BLE mid-OTA; confirm device stays healthy on the old firmware and a retry succeeds.
6. Plug into Mac via USB while in `mode=ble`; verify `STATUS`, `LOGS`, and switching back to `mode=piv`.
