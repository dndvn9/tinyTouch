# BLE wireless unlock and BLE OTA hardware checks

Host C unit tests and Python unit tests validate protocol framing, transport
deduplication, helper lifecycle, and OTA chunking against mocks. Before a
release, run these six end-to-end checks with real ESP32-S3 + ZW111 hardware
and a Mac running macOS 13 or later.

Prerequisites:
- Bluetooth enabled on the Mac and Bluetooth permission granted for Terminal
  and `tinytouch_helper` in **System Settings → Privacy & Security → Bluetooth**.
- For desktop password fields in Check 3, Accessibility granted to the running
  helper in **System Settings → Privacy & Security → Accessibility**.
- An external USB power source (wall adapter, powered hub, or monitor) for
  wireless operation after unplugging tinyTouch from the Mac.

1. **USB PIV and HID regression (BLE radio off)**
   - Flash BLE-capable firmware via USB (`partitions.csv` retains 1 MiB `ota_0`
     and `ota_1` slots; no partition resize is required).
   - Run `tinytouch status` in `piv` mode and in `hid` mode. Confirm
     `ble=0`, `ble_connected=no`, existing host keys, PIV identity, and
     fingerprint templates are preserved.
   - Verify normal USB PIV login (including `piv_touch` if enabled) and USB HID
     lock-screen unlock succeed unchanged.

2. **`tinytouch setup --mode ble` and System Settings Bluetooth pairing**
   - Connect tinyTouch via USB and run `tinytouch setup --mode ble`.
   - Approve with an enrolled finger when prompted (or complete enrollment on a
     fresh sensor), enter the Mac password for Keychain storage under `TT-<MAC>`,
     and authorize `SET MODE BLE`.
   - Unplug tinyTouch from the Mac, plug it into an external USB power source,
     and pair/connect `"tinyTouch"` in **System Settings → Bluetooth**.
   - Confirm the CLI discovers `ble:TT-<MAC>`, completes pairing (`PAIR OPEN` /
     `PAIR FINISH`), installs and starts `tinytouch_helper`, and prints
     `Ready (BLE).`.
   - Run `tinytouch ports` and confirm `ble:TT-<MAC>` is listed. Run
     `tinytouch status` and `tinytouch status --summary` and confirm `mode=ble`,
     `ble=1`, `ble_connected=yes`, and `ble_bonded=yes`.

3. **Lock-screen & sleep-wake unlock, unenrolled rejection, and `SCREEN` gate**
   - **Lock screen (display awake):** Lock the Mac (`Ctrl+Cmd+Q`), touch an
     enrolled finger, and confirm the Mac unlocks cleanly with no dropped or
     reordered characters (firmware enforces a 10 ms BLE HID pacing floor).
   - **Display asleep / Mac asleep:** Let the display sleep, then let the Mac
     sleep with Bluetooth wake enabled; touch an enrolled finger once in each
     state and confirm the harmless Left Shift wake key wakes the display and
     the same touch unlocks.
   - **Unenrolled finger rejection:** Lock the Mac and touch an unenrolled
     finger. Confirm failure LED feedback, zero typed characters, and no helper
     errors.
   - **Unlocked desktop `SCREEN` gate:** With the Mac unlocked and no password
     field focused (including a regular Terminal window, even with **Secure
     Keyboard Entry** enabled), touch an enrolled finger. Confirm the helper
     gates typing via `SCREEN UNLOCKED` / `PW_SKIP` and nothing is typed.
   - **Focused desktop secure field:** Focus a macOS secure password field
     (`AXSecureTextField` with Accessibility enabled for the helper), touch an
     enrolled finger, and confirm the password is typed and submitted.

4. **Wireless `tinytouch update` OTA, automatic reboot, and post-reboot unlock**
   - Keep tinyTouch on external power (USB disconnected from the Mac) and run
     `tinytouch update --file <signed-firmware.bin>` (or `tinytouch update` for
     a published release).
   - Approve with an enrolled finger when prompted.
   - Confirm upload reaches 100% over BLE (768-byte chunks), passes signature
     verification (`Verifying firmware...`), sends `OTA REBOOT`, waits for
     automatic BLE reconnect without prompting to unplug USB, and reports
     `Update complete over BLE. tinyTouch is now running firmware <ver>.`.
   - Run `tinytouch status` over BLE and confirm `ota=idle` and the updated
     `firmware` version (verifying rollback cancellation ran after NimBLE
     initialized).
   - Immediately lock the Mac and touch an enrolled finger; confirm wireless
     unlock works immediately after reboot without re-pairing (`ble_bonded=yes`).

5. **Mid-OTA disconnect recovery and bond reset**
   - Start `tinytouch update --file <signed-firmware.bin>` over BLE and
     interrupt BLE mid-upload (power-cycle tinyTouch or toggle Mac Bluetooth
     off briefly).
   - Confirm the CLI reports a clear error, tinyTouch aborts the incomplete
     upload (`ota=idle` on reconnect) and continues running the prior working
     firmware, and a subsequent retry of `tinytouch update --file ...` succeeds.
   - Run `tinytouch ble clear-bonds`, approve with an enrolled finger, confirm
     `ble-devices.json` drops the cached entry, forget `"tinyTouch"` in
     **System Settings → Bluetooth**, and confirm a fresh BLE setup/pair
     succeeds cleanly.

6. **USB maintenance while in `mode=ble` and switching back to `piv`**
   - While tinyTouch is configured in `mode=ble`, plug it into the Mac with a
     USB data cable.
   - Run `tinytouch ports` and confirm the USB serial port is shown (when both
     USB and BLE are available for the same `device_id`, `tinytouch_helper`
     and CLI discovery prefer USB).
   - Run `tinytouch status` and `tinytouch logs` over USB and confirm both
     respond cleanly (`ble=1`, `hid_typed` / `ble_disconnected` / `host_screen`
     events visible).
   - Run `tinytouch mode piv`, approve with an enrolled finger, and unplug and
     reconnect USB when prompted. Confirm `tinytouch status` reports `mode=piv`
     and `ble=0`, and verify PIV authentication works normally with BLE off.

## Battery-powered BLE

- Power the board from a metered supply at the battery input with USB unplugged.
  Keep the board, sensor, supply voltage and Mac position the same for both
  firmware versions. Disable automatic reconnection during the advertising test.
- Capture advertisements at boot and after disconnect. Verify a 20 ms base
  interval for the first 30 seconds, then 760 ms while still discoverable.
  Pair or reconnect in the slow phase and unlock with a fingerprint.
- Record mean battery-input current over 60 seconds in slow advertising and
  again over 60 seconds connected and idle. Compare each with the corresponding
  baseline. Check the negotiated interval and peripheral latency in the BLE
  trace, then verify the first touch after idle and a complete BLE OTA transfer.
