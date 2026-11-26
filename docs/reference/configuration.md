---
title: Device configuration
description: tinyTouch persistent state, defaults, limits, status fields, and local macOS files.
---

# Device configuration

tinyTouch stores schema-6 configuration in ESP32 NVS. Invalid data resets to defaults.

## User preferences

Run `tinytouch config list` for the complete catalog, or open **Device settings**
in the interactive menu. All preferences below are available through both entry
points. `tinytouch config` displays saved values beside defaults.

| Name | Default | Values | Effect |
|---|---|---|---|
| `mode` | `piv` | `piv`, `hid`, `ble` | Smart card authentication, USB HID password entry, or BLE wireless password entry; requires reconnect or power-cycle |
| `led` | `on` | `on`, `off`, `only-auth` | All lighting, no lighting, or authentication feedback only |
| `piv_wake_delay_ms` | `700` | 0–5000 ms | Delay between the display wake keystroke and PIV card presentation |
| `piv_delay_ms` | `50` | 0–5000 ms | Delay before automatic PIV PIN entry |
| `typing_delay_ms` | `1` | 1–100 ms | Delay after each HID key press and release |
| `submit_enter` | `on` | `on`/`off`, `1`/`0` | Press Enter after typing the password or automatic PIV PIN |
| `touch_cooldown_ms` | `800` | 100–5000 ms | Minimum interval between touch actions |
| `led_idle_color` | `blue` | Palette below | Idle and enrollment color |
| `led_success_color` | `green` | Palette below | Fingerprint match color |
| `led_failure_color` | `red` | Palette below | Failed fingerprint match color |
| `led_idle_end_color` | `blue` | Palette below | End color for the breathing effect |
| `led_idle_effect` | `steady` | `steady`, `breathe`, `flash`, `fade-in`, `fade-out` | Idle animation |
| `led_idle_cycles` | `0` | 0–255 | 0 repeats continuously; other values limit animation repeats |
| `led_feedback_ms` | `350` | 50–2000 ms | Success and failure feedback duration; authentication continues during feedback |
| `piv_auto_type` | `on` | `on`/`off`, `1`/`0` | Automatically type the PIV PIN after a fingerprint match |

Colors and effects use the ordinary RGB `PS_ControlBLN` command documented in
the [Hi-Link sensor manual, section 3.5.7](https://r0.hlktech.com/download/HLK-ZW111/1/%E6%8C%87%E7%BA%B9%E6%A8%A1%E7%BB%84%E4%BA%A7%E5%93%81%E7%94%A8%E6%88%B7%E6%89%8B%E5%86%8C_V1.5.1.pdf).
The palette is `off`, `blue`, `green`, `cyan`, `red`, `purple`, `yellow`, `white`.
`magenta` is accepted as an alias for `purple` by `config`.

Custom LED preferences and `piv_auto_type` are included in firmware 0.1.34 with
`custom_config=1`. With automatic PIV entry off, a matching fingerprint still
grants smart card presence. Enter `111111` manually if macOS requests the PIN.

Preferences apply immediately except device mode and touch-activated PIV, which require reconnecting. Factory reset restores all
defaults. The original credential blob, host keys and fingerprint journal retain
their existing storage formats. New preferences use a separate, versioned NVS
blob; missing or invalid extra preferences use defaults without rewriting credentials.

## Firmware defaults and limits

| Setting | Default | Valid range |
|---|---:|---:|
| Sensor lighting | On | Off, on, or authentication feedback only |
| Mode | PIV | PIV, HID, or BLE |
| Touch-activated PIV | Off | Off or on |
| PIV delay after display wake | 700 ms | 0–5000 ms |
| PIV delay before PIN entry | 50 ms | 0–5000 ms |
| Submit Enter after HID password | On | Off or on |
| HID typing delay | 1 ms | 1–100 ms |
| Touch cooldown | 800 ms | 100–5000 ms |
| HID computers | 0 | Up to 8 |
| Fingerprint blocks | 0 | Up to 10 fixed blocks, four templates per finger |

After enrollment, protected changes require a matching fingerprint.

Existing devices retain their saved typing delay. Select faster pacing with
`tinytouch config typing_delay_ms 1`. USB completion and a millisecond timer pace
both key presses and releases; increase the delay if a field drops characters.
See [Unlock latency](/reference/performance) for testing and measurements.

## Sensor lighting

Run `tinytouch led off` to disable the ring, or `tinytouch led on` to restore it.
This applies to idle and authentication lighting without disabling fingerprint
sensing. The setting survives reconnects; factory reset restores it to on.
Use `tinytouch led only-auth` to disable idle lighting while keeping configured
authentication feedback (CLI and firmware 0.1.30+).
The LED setting, introduced in 0.1.29, is stored separately from other configuration,
so upgrading preserves fingerprints, paired computers, and timing settings.

```sh
tinytouch led color idle purple
tinytouch led color success cyan
tinytouch led effect breathe
tinytouch config led_idle_end_color blue
tinytouch config led_feedback_ms 200
tinytouch led preset neon
tinytouch led preview cyan --effect flash
```

Only the breathing effect uses separate start and end colors. Other effects use
the idle color for both. Repeat count is ignored for steady lighting. Presets
preserve lighting mode and feedback duration. Preview restores the saved idle state
without changing NVS.

The ordinary RGB packet does not include brightness or period controls. Extended
speed, brightness and marquee formats require sensor-specific support and are
not exposed. UART pins, baud rate, sensor address, fingerprint block size, PIV
authentication windows and protocol identifiers remain implementation parameters.
## Brief green flash with LED off

Older firmware sends an off command after authentication, but the sensor's
automatic mode can illuminate green during a match. Manual sensor lighting
removes that animation. The setting is written once and takes effect after
physically disconnecting USB and reconnecting the device.

After installing firmware with this fix, run `tinytouch led off`. Follow any
reconnect instruction, then check `tinytouch status`: `led=off`,
`led_control=manual`, and `led_sync=synced`.

The [ZW111 manufacturer manual, section 3.5.6](https://r0.hlktech.com/download/HLK-ZW111/1/%E6%8C%87%E7%BA%B9%E6%A8%A1%E7%BB%84%E4%BA%A7%E5%93%81%E7%94%A8%E6%88%B7%E6%89%8B%E5%86%8C_V1.5.1.pdf)
specifies the manual-lighting command and required sensor power cycle.

## Password entry in PIV mode

Firmware 0.1.34 includes `tinytouch piv-touch on`. After authorizing the change,
unplug and reconnect tinyTouch. PIV mode then hides its smart-card interface
while idle, so macOS can offer password entry at the login or lock screen.

With firmware 0.1.38, a matching fingerprint requests USB remote wake if
the bus is suspended and waits up to 20 seconds for it to resume. The request
repeats every 2 seconds while the bus stays suspended. If the Mac resets or
reconnects USB as it wakes, tinyTouch continues on the new connection, so the
same touch still unlocks. tinyTouch
presses and releases left Shift even if the card is already visible, since
the display can sleep independently of USB. On firmware reporting
`piv_wake_delay_ms`, the device waits 700 ms by default before presenting the
card. The device uses a high-resolution timer for this minimum delay, including
values below 10 ms. Adjust it with `tinytouch config piv_wake_delay_ms 1000`.
macOS can discover the card at any point during the 20-second touch window.
Any reconnect requested by USB resume takes place at that point so macOS
can select the card and unlock with the same touch. A host that declines remote
wake needs to be woken separately. The device log records a completed wake
report as `piv_wake_sent`. The Mac controls when the PIN field is ready and visible.
When the touch is ready to complete, tinyTouch grants presence for PIV operations.
The card hides again after login and Login Keychain responses complete or the
visibility window expires.

The setting is off by default, survives reconnects, and does not change HID
authentication. Run `tinytouch piv-touch off`, then unplug and reconnect, to
restore continuous PIV visibility. Factory reset restores the default. Upgrading
preserves the existing configuration and pairings.

### PIN entry only into password fields

PIV setup keeps the background service running. It reports the active console's
lock screen or, on the desktop, a focused secure text field with Secure Event
Input enabled. To use desktop password fields, grant the running tinyTouch
helper access in **System Settings → Privacy & Security → Accessibility**.
The helper never requests access automatically. Without access it blocks
desktop entry. The lock-screen check runs independently of Accessibility.
The service repeats its report every 2 seconds.

When the Mac is unlocked and no password field has focus, a matching
fingerprint only wakes the display. tinyTouch does not show the card or type,
and logs `piv_touch_unlocked`. If the state changes during a touch, such as
when a sleeping Mac wakes unlocked, the service reports again after the card
appears. tinyTouch then hides the card without typing and logs `piv_entry_blocked`.

A Mac without the service, such as at the login window after startup, gets PIN
entry as before. Terminal's **Secure Keyboard Entry** setting alone does not
authorize typing at a shell prompt. A background user session also blocks
entry. Live HID pairings check the active target again after device proof.
Legacy HID pairings retain their original behavior. `tinytouch logs` records each reported state change as `host_screen` (1 unlocked,
2 password expected).

`tinytouch pair` can temporarily expose the card for setup after fingerprint
authorization. This discovery window lasts 60 seconds; it does not grant
private-key access by itself. A Mac policy requiring smart cards still applies.

### Delay before PIN entry

After macOS selects the PIV applet and USB/HID are ready, tinyTouch waits
at least 50 ms by default before typing its dummy PIN. On a slow Mac with
PIV touch activation and automatic PIN entry enabled, keep your enrolled
finger on the sensor until the PIN field appears, then lift to type. A quick
tap uses the configured delay. If the card window expires first, lift and
touch again. Set a different delay with:

```sh
tinytouch config piv_delay_ms 25
```

The range is 0–5000 ms. Fingerprint approval is required. The setting persists
across reconnects and applies to the next touch login without a reboot.
`tinytouch status` reports the saved value as `piv_delay_ms`.
With `piv_auto_type` off, the device grants presence as soon as the card is ready.
With automatic entry on, the scheduler checks the PIN delay in 10 ms ticks. Existing saved delays are
retained when firmware is updated.

The device cannot confirm when macOS finishes switching the login field. Test
50 ms on your Mac, including after wake and reconnect. If PIN entry starts too
early, increase the delay. Use the previous one-second delay with
`tinytouch config piv_delay_ms 1000`.

## Fingers and existing enrollment

Each finger owns a fixed block of four templates. You enroll the whole finger
with one command; the CLI guides you through its left, right, top, and center
views. Use the same finger throughout the sequence.

```sh
tinytouch fingers
tinytouch enroll 1
tinytouch enroll 2
tinytouch delete 2
```

| Finger | Logical templates |
|---|---|
| 1 | 1–4 |
| 2 | 5–8 |
| 3 | 9–12 |
| 4 | 13–16 |
| 5 | 17–20 |
| 6 | 21–24 |
| 7 | 25–28 |
| 8 | 29–32 |
| 9 | 33–36 |
| 10 | 37–40 |

Any occupied template reserves its entire block. For example, existing templates
1–5 occupy fingers 1 and 2, leaving eight empty fingerprint blocks. Sparse enrollment
is checked from the sensor's actual index, not inferred from its total count.
`tinytouch fingers` and the interactive menu use the same **Enrolled**,
**Partially enrolled**, and **Cleanup pending** descriptions. Both show the
remaining capacity. Partial blocks are usable with their existing prints; they are never
silently filled or overwritten.

Upgrading preserves every existing template. Older independently enrolled prints
within a block can belong to different physical fingers; the CLI reports the
block as occupied without claiming those prints belong to one person or finger.
`tinytouch enroll 1` asks before replacing **all** templates in block 1 and leaves
other blocks untouched. `--replace` explicitly authorizes replacement without
that prompt. `tinytouch delete 1` removes the entire first block.

First-time setup enrolls finger 1. Rerunning setup preserves existing enrollment,
including incomplete legacy blocks. An older CLI's individual-template write
commands are rejected with an update instruction, preventing accidental changes
to a whole-finger enrollment.

Enrollment writes a persistent journal before changing its block. A failed or
cancelled enrollment removes its partial templates. If disconnected or powered
off during cleanup, the device retries cleanup on its next boot or enrollment.
Pending templates cannot authorize or unlock. Replacing a finger removes its old
prints; if replacement fails, enroll that finger again. Other blocks remain intact.

The [ZW111 specification](https://5.imimg.com/data5/SELLER/Doc/2025/5/514350720/IS/QD/SO/1833510/apt-hi-link-hlk-zw111-finger-print-module-with-cable.pdf)
lists a capacity of 40 templates. Firmware checks the reported capacity and
occupied index before writing; an unreadable or inconsistent inventory stops the
operation. Sensor addresses are zero-based: logical template 40 uses physical
address 0, preserving the existing physical addresses 1–5 while allowing all ten
blocks. HID event IDs remain 1–40.

On sensors with fewer than 40 slots, enrollment requires room for all four views
in the selected block. You can still delete legacy prints in a partial block
that extends beyond the sensor's capacity. Deletion uses the live occupied index
and removes only stored templates in that block.

The sensor stores templates. ESP32 NVS stores the LED preference and enrollment
journal, separately from the existing device configuration and credentials.

## Registered HID computers

Firmware supports eight registered HID computers (shared across USB HID and BLE). The login Keychain stores
each Mac's password and pairing key under the device ID (`TT-<12 hex MAC>`).

```sh
tinytouch computers
tinytouch computers remove HOST_ID
```

Removing the last registered computer in `hid` or `ble` mode selects PIV mode.

## BLE wireless unlock and OTA

When `mode=ble` is selected (`tinytouch setup --mode ble` or `tinytouch mode ble`),
tinyTouch persists the preference in ESP32 NVS (`tt6/ble_mode`) alongside schema-6
configuration (`tt6/config`), preserving enrolled fingerprints, registered
computers, and PIV keys across firmware upgrades and rollbacks.

- **Radio and USB coexistence:** In `piv` and `hid` modes, the BLE radio stays
  off. In `ble` mode, NimBLE runs in Peripheral mode exposing BLE HID over GATT
  (`0x1812`, keyboard) and the encrypted tinyTouch Console service
  (`74540001-544f-4543-8820-434f4e534f4c`), while USB HID and CCID remain
  inactive. USB CDC remains active whenever plugged into a Mac for diagnostics,
  logs, and mode switching.
- **Shared device identity:** BLE Device Information Service Serial Number
  (`0x2A25`) reports the same `TT-<12 hex MAC>` identifier as USB, so Keychain
  passwords, per-finger overrides, pairing keys, and replay state are shared
  between USB HID and BLE. When the same device is connected over both USB and
  BLE, the helper and CLI prefer USB.
- **Security and typing gate:** BLE GATT Console and HID characteristics require
  an encrypted, bonded link (`LE Secure Connections` / Just Works). Unlock
  requests use `PW2` encrypted challenge-response and are gated by the helper's
  `SCREEN` state (lock screen or a focused secure password field with
  Accessibility permission). Firmware enforces a 10 ms minimum BLE HID pacing
  floor per keystroke report without modifying the saved `typing_delay_ms`
  setting.
- **macOS Bluetooth permission:** BLE discovery, setup, helper workers, and
  wireless updates require Bluetooth turned on and permission granted in
  **System Settings → Privacy & Security → Bluetooth** for Terminal and the
  running helper.
- **Wireless BLE OTA and rollback:** `tinytouch update` over BLE transfers
  signed firmware in 768-byte chunks, verifies the signature, sends `OTA REBOOT`
  automatically, and waits for BLE reconnection. Firmware cancels OTA rollback
  only after NimBLE initializes cleanly; if a broken build fails BLE startup,
  the bootloader automatically rolls back to the previous working slot.
- **Clearing BLE bonds:** Run `tinytouch ble clear-bonds` to clear bonds on the
  device (`BLE CLEAR_BONDS`) and remove the cached peripheral mapping from
  `ble-devices.json`, then remove **tinyTouch** in **System Settings → Bluetooth**
  to clear the macOS bond.

## PIV state

`piv=ready` means the device has a private key and certificate. Run `sc_auth identities` to check macOS pairing.
With touch activation enabled, an idle card is hidden from discovery; use
`tinytouch pair` to discover it for pairing. `piv_touch` reports the saved setting,
`piv_touch_active` reports the setting applied at boot, and `piv_visible` reports
current USB visibility.

## macOS paths

| Path | Purpose |
|---|---|
| `~/Library/LaunchAgents/com.tinytouch.helper.plist` | HID background service |
| `~/Library/Application Support/tinyTouch/` | CLI bundles, helper coordination, replay state, and per-device settings |
| `~/Library/Application Support/tinyTouch/ble-devices.json` | Cached `TT-<MAC>` to CoreBluetooth peripheral UUID mappings (mode `0600`) |
| `~/Library/Logs/tinyTouch/helper.log` | HID helper standard output |
| `~/Library/Logs/tinyTouch/helper.err` | HID helper diagnostics |

The login Keychain stores secrets. Run setup on each Mac.

## Reset behavior

`tinytouch factory-reset` clears device state, local HID credentials, and PIV pairing. Browser recovery clears device state without normal authorization.

See [Recovery](/reference/recovery) for a comparison of each reset path.
