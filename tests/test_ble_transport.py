"""Unit tests for the macOS CoreBluetooth/bleak BLE console client."""

from __future__ import annotations

import asyncio
import errno
import json
import os
import select
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
MACOS_DIR = ROOT / "macos"
if str(MACOS_DIR) not in sys.path:
    sys.path.insert(0, str(MACOS_DIR))


class FakePeripheral:
    def __init__(self, cb_uuid: str, name: str = "tinyTouch", state: int = 2) -> None:
        self._cb_uuid = cb_uuid
        self._name = name
        self._state = state

    def identifier(self):
        return types.SimpleNamespace(UUIDString=lambda: self._cb_uuid)

    def name(self) -> str:
        return self._name

    def state(self) -> int:
        return self._state


class FakeCentralManager:
    def __init__(
        self,
        *,
        state: int = 5,
        connected: list[FakePeripheral] | None = None,
        cached: list[FakePeripheral] | None = None,
    ) -> None:
        self._state = state
        self._connected = list(connected or [])
        self._cached = list(cached or [])
        self.delegate = None
        self.retrieved_service_uuids: list[list[object]] = []
        self.retrieved_identifiers: list[list[object]] = []

    def state(self) -> int:
        return self._state

    def setDelegate_(self, delegate) -> None:
        self.delegate = delegate

    def retrieveConnectedPeripheralsWithServices_(self, service_uuids):
        self.retrieved_service_uuids.append(list(service_uuids))
        return list(self._connected)

    def retrievePeripheralsWithIdentifiers_(self, identifiers):
        self.retrieved_identifiers.append(list(identifiers))
        return list(self._cached)


def make_fake_core_bluetooth(
    *,
    state: int = 5,
    connected: list[FakePeripheral] | None = None,
    cached: list[FakePeripheral] | None = None,
):
    manager = FakeCentralManager(state=state, connected=connected, cached=cached)

    class _CBCentralManagerAlloc:
        def initWithDelegate_queue_options_(self, delegate, _queue, _options):
            manager.delegate = delegate
            return manager

        def initWithDelegate_queue_(self, delegate, _queue):
            manager.delegate = delegate
            return manager

    class CBCentralManager:
        @classmethod
        def alloc(cls):
            return _CBCentralManagerAlloc()

    class CBUUID:
        @staticmethod
        def UUIDWithString_(value: str):
            return types.SimpleNamespace(UUIDString=lambda: value, value=value)

    module = types.ModuleType("CoreBluetooth")
    module.CBManagerStateUnknown = 0
    module.CBManagerStateResetting = 1
    module.CBManagerStateUnsupported = 2
    module.CBManagerStateUnauthorized = 3
    module.CBManagerStatePoweredOff = 4
    module.CBManagerStatePoweredOn = 5
    module.CBPeripheralStateDisconnected = 0
    module.CBPeripheralStateConnected = 2
    module.CBCentralManagerOptionShowPowerAlertKey = "kCBShowPowerAlert"
    module.CBCentralManager = CBCentralManager
    module.CBUUID = CBUUID
    return module, manager


def make_fake_bleak(
    *,
    discovered: list[object] | None = None,
    mtu_size: int = 247,
    serial_bytes: bytes = b"TT-AABBCCDDEEFF",
    connect_error: Exception | None = None,
    write_delay: float = 0.0,
):
    state = {
        "clients": [],
        "discovered_calls": [],
        "mtu_size": mtu_size,
        "serial_bytes": serial_bytes,
    }

    class BleakError(Exception):
        pass

    class FakeBleakClient:
        def __init__(self, address_or_ble_device, disconnected_callback=None):
            self.address_or_ble_device = address_or_ble_device
            self.address = getattr(address_or_ble_device, "address", str(address_or_ble_device))
            self.disconnected_callback = disconnected_callback
            self.mtu_size = state["mtu_size"]
            self.is_connected = False
            self.writes: list[tuple[str, bytes, bool]] = []
            self.notify_callbacks: dict[str, object] = {}
            self.stopped_notify: list[str] = []
            self.disconnect_calls = 0
            state["clients"].append(self)

        async def connect(self) -> None:
            if connect_error is not None:
                raise connect_error
            self.is_connected = True

        async def disconnect(self) -> None:
            self.disconnect_calls += 1
            self.is_connected = False

        async def read_gatt_char(self, char_uuid: str) -> bytearray:
            if char_uuid.lower() == "00002a25-0000-1000-8000-00805f9b34fb":
                return bytearray(state["serial_bytes"])
            raise KeyError(f"Unexpected GATT read: {char_uuid}")

        async def write_gatt_char(self, char_uuid: str, data: bytes, response: bool = False) -> None:
            if write_delay > 0:
                await asyncio.sleep(write_delay)
            self.writes.append((char_uuid, bytes(data), response))

        async def start_notify(self, char_uuid: str, callback) -> None:
            self.notify_callbacks[char_uuid] = callback

        async def stop_notify(self, char_uuid: str) -> None:
            self.stopped_notify.append(char_uuid)

        def emit_notification(self, char_uuid: str, data: bytes) -> None:
            callback = self.notify_callbacks[char_uuid]
            callback(char_uuid, bytearray(data))

        def trigger_disconnect(self) -> None:
            self.is_connected = False
            if self.disconnected_callback is not None:
                self.disconnected_callback(self)

    class FakeBleakScanner:
        @staticmethod
        async def discover(*, timeout: float = 5.0, service_uuids=None):
            state["discovered_calls"].append((timeout, list(service_uuids or [])))
            return list(discovered or [])

    exc_module = types.ModuleType("bleak.exc")
    exc_module.BleakError = BleakError
    module = types.ModuleType("bleak")
    module.BleakClient = FakeBleakClient
    module.BleakScanner = FakeBleakScanner
    module.exc = exc_module
    return module, exc_module, state


class LazyImportTests(unittest.TestCase):
    def test_importing_tinytouch_ble_does_not_load_bleak_or_corebluetooth(self):
        script = (
            "import sys; "
            f"sys.path.insert(0, {str(MACOS_DIR)!r}); "
            "import tinytouch_ble; "
            "assert 'bleak' not in sys.modules, 'bleak loaded eagerly'; "
            "assert 'CoreBluetooth' not in sys.modules, 'CoreBluetooth loaded eagerly'; "
            "assert 'Foundation' not in sys.modules, 'Foundation loaded eagerly'; "
            "assert 'objc' not in sys.modules, 'objc loaded eagerly'"
        )
        result = subprocess.run(
            [sys.executable, "-c", script],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_missing_bleak_raises_ble_unavailable_error(self):
        import tinytouch_ble

        fake_cb, _ = make_fake_core_bluetooth(state=5)
        with mock.patch.dict(sys.modules, {"CoreBluetooth": fake_cb, "bleak": None}):
            with tempfile.TemporaryDirectory() as directory:
                with self.assertRaises(tinytouch_ble.BleUnavailableError):
                    tinytouch_ble.discover_ble_devices(
                        cache_path=Path(directory) / "ble-devices.json"
                    )


class BleConnectionTests(unittest.TestCase):
    def _open_mocked_connection(
        self,
        *,
        mtu_size: int = 247,
        serial_bytes: bytes = b"TT-AABBCCDDEEFF",
        timeout: float = 0.1,
        write_timeout: float = 2.0,
    ):
        import tinytouch_ble

        bleak_mod, exc_mod, state = make_fake_bleak(
            mtu_size=mtu_size, serial_bytes=serial_bytes
        )
        with mock.patch.dict(sys.modules, {"bleak": bleak_mod, "bleak.exc": exc_mod}):
            conn = tinytouch_ble.BleConsoleConnection(
                "11111111-2222-3333-4444-555555555555",
                timeout=timeout,
                write_timeout=write_timeout,
            )
        return tinytouch_ble, conn, state["clients"][0]

    def test_write_chunks_by_mtu_and_sets_response_for_backpressure(self):
        tinytouch_ble, conn, client = self._open_mocked_connection(mtu_size=247)
        try:
            payload = bytes((index % 251) for index in range(550))
            written = conn.write(payload)
            self.assertEqual(written, 550)
            self.assertEqual([len(chunk) for _, chunk, _ in client.writes], [244, 244, 62])
            self.assertTrue(
                all(uuid == tinytouch_ble.BLE_CONSOLE_RX_UUID for uuid, _, _ in client.writes)
            )
            self.assertEqual(b"".join(chunk for _, chunk, _ in client.writes), payload)
            self.assertEqual([resp for _, _, resp in client.writes], [False, False, True])

            client.writes.clear()
            large_payload = b"A" * 1100
            self.assertEqual(conn.write(large_payload), 1100)
            self.assertEqual(
                [len(chunk) for _, chunk, _ in client.writes],
                [244, 244, 244, 244, 124],
            )
            self.assertEqual(
                [resp for _, _, resp in client.writes],
                [False, False, False, True, True],
            )
        finally:
            conn.close()

    def test_notification_line_reassembly_with_wakeup_pipe_and_read_available(self):
        tinytouch_ble, conn, client = self._open_mocked_connection(timeout=0.05)
        try:
            self.assertTrue(conn.is_open)
            self.assertEqual(conn.device_id, "TT-AABBCCDDEEFF")
            self.assertEqual(conn.port, "ble:TT-AABBCCDDEEFF")
            wakeup_fd = conn.fileno()

            # Empty pipe does not trigger select readability.
            readable, _, _ = select.select([wakeup_fd], [], [], 0.0)
            self.assertEqual(readable, [])

            client.emit_notification(tinytouch_ble.BLE_CONSOLE_TX_UUID, b"OK STA")
            client.emit_notification(tinytouch_ble.BLE_CONSOLE_TX_UUID, b"TUS mode=ble\r\nPO")
            client.emit_notification(tinytouch_ble.BLE_CONSOLE_TX_UUID, b"NG 6\r\n")

            readable, _, _ = select.select([wakeup_fd], [], [], 0.1)
            self.assertEqual(readable, [wakeup_fd])

            self.assertEqual(conn.readline(), b"OK STATUS mode=ble\r\n")
            # Second line is still buffered so fileno() must remain readable.
            readable, _, _ = select.select([wakeup_fd], [], [], 0.0)
            self.assertEqual(readable, [wakeup_fd])

            self.assertEqual(conn.readline(), b"PONG 6\r\n")
            readable, _, _ = select.select([wakeup_fd], [], [], 0.0)
            self.assertEqual(readable, [])
            self.assertEqual(conn.readline(), b"")

            # Fragmented read_available() wakes promptly from background thread.
            def send_later():
                time.sleep(0.02)
                client.emit_notification(tinytouch_ble.BLE_CONSOLE_TX_UUID, b"EV2 ")
                client.emit_notification(tinytouch_ble.BLE_CONSOLE_TX_UUID, b"ok\r\n")

            sender = threading.Thread(target=send_later, daemon=True)
            sender.start()
            chunks = bytearray()
            deadline = time.monotonic() + 1.0
            while b"\n" not in chunks and time.monotonic() < deadline:
                chunks.extend(conn.read_available())
            sender.join(timeout=1.0)
            self.assertEqual(bytes(chunks), b"EV2 ok\r\n")

            # reset_input_buffer discards partial unread bytes and clears readiness.
            client.emit_notification(tinytouch_ble.BLE_CONSOLE_TX_UUID, b"PARTIAL")
            conn.reset_input_buffer()
            readable, _, _ = select.select([wakeup_fd], [], [], 0.0)
            self.assertEqual(readable, [])
            self.assertEqual(conn.read_available(), b"")
        finally:
            conn.close()

        self.assertFalse(conn.is_open)
        self.assertEqual(client.stopped_notify, [tinytouch_ble.BLE_CONSOLE_TX_UUID])
        self.assertEqual(client.disconnect_calls, 1)
        # Idempotent close and verified FD cleanup.
        conn.close()
        with self.assertRaises(OSError) as ctx:
            os.fstat(wakeup_fd)
        self.assertEqual(ctx.exception.errno, errno.EBADF)

    def test_disconnect_wakes_reader_and_rejects_subsequent_writes(self):
        tinytouch_ble, conn, client = self._open_mocked_connection(timeout=1.0)
        try:
            client.emit_notification(tinytouch_ble.BLE_CONSOLE_TX_UUID, b"OK OTA REBOOT\r\n")
            client.trigger_disconnect()
            # Buffered line is delivered before disconnect error is surfaced.
            self.assertEqual(conn.readline(), b"OK OTA REBOOT\r\n")
            self.assertFalse(conn.is_open)
            with self.assertRaises(tinytouch_ble.BleError):
                conn.readline()
            with self.assertRaises(tinytouch_ble.BleError):
                conn.write(b"PING\n")
        finally:
            conn.close()

    def test_failed_open_closes_pipe_fds_and_disconnects_cleanly(self):
        import tinytouch_ble

        bleak_mod, exc_mod, state = make_fake_bleak(serial_bytes=b"INVALID-SERIAL")
        opened_fds: list[int] = []
        real_pipe = os.pipe

        def tracked_pipe():
            r_fd, w_fd = real_pipe()
            opened_fds.extend([r_fd, w_fd])
            return r_fd, w_fd

        with (
            mock.patch.dict(sys.modules, {"bleak": bleak_mod, "bleak.exc": exc_mod}),
            mock.patch("os.pipe", side_effect=tracked_pipe),
        ):
            with self.assertRaises(tinytouch_ble.BleError):
                tinytouch_ble.BleConsoleConnection("11111111-2222-3333-4444-555555555555")

        self.assertEqual(len(opened_fds), 2)
        for fd in opened_fds:
            with self.assertRaises(OSError) as ctx:
                os.fstat(fd)
            self.assertEqual(ctx.exception.errno, errno.EBADF)
        self.assertEqual(state["clients"][0].disconnect_calls, 1)

    def test_write_timeout_raises_timeout_error(self):
        import tinytouch_ble

        bleak_mod, exc_mod, _ = make_fake_bleak(write_delay=0.3)
        with mock.patch.dict(sys.modules, {"bleak": bleak_mod, "bleak.exc": exc_mod}):
            conn = tinytouch_ble.BleConsoleConnection(
                "11111111-2222-3333-4444-555555555555",
                write_timeout=0.05,
            )
            try:
                with self.assertRaises(TimeoutError):
                    conn.write(b"PING\n")
            finally:
                conn.close()

    def test_disconnect_wakes_blocked_readline_promptly(self):
        tinytouch_ble, conn, client = self._open_mocked_connection(timeout=5.0)
        try:
            def drop_soon():
                time.sleep(0.03)
                client.trigger_disconnect()

            thread = threading.Thread(target=drop_soon, daemon=True)
            thread.start()
            started = time.monotonic()
            with self.assertRaises(tinytouch_ble.BleError):
                conn.readline()
            elapsed = time.monotonic() - started
            thread.join(timeout=1.0)
            self.assertLess(elapsed, 1.0)
        finally:
            conn.close()

    def test_runtime_read_available_and_frame_decoder_compat(self):
        from tinytouch_runtime import SerialFrameDecoder, read_available

        tinytouch_ble, conn, client = self._open_mocked_connection(timeout=0.1)
        try:
            decoder = SerialFrameDecoder(2048)
            client.emit_notification(tinytouch_ble.BLE_CONSOLE_TX_UUID, b"OK STA")
            client.emit_notification(tinytouch_ble.BLE_CONSOLE_TX_UUID, b"TUS mode=ble\n")
            frames: list[bytes] = []
            while conn.in_waiting:
                frames.extend(decoder.feed(read_available(conn)))
            self.assertEqual(frames, [b"OK STATUS mode=ble"])
        finally:
            conn.close()

    def test_ble_port_resolution_from_cache_and_serial_mismatch_rejected(self):
        import tinytouch_ble

        cb_uuid = "11111111-2222-3333-4444-555555555555"
        with tempfile.TemporaryDirectory() as directory:
            cache_path = Path(directory) / "ble-devices.json"
            tinytouch_ble.remember_ble_device("tt-aabbccddeeff", cb_uuid, cache_path=cache_path)

            bleak_mod, exc_mod, state = make_fake_bleak(serial_bytes=b"TT-AABBCCDDEEFF")
            with mock.patch.dict(sys.modules, {"bleak": bleak_mod, "bleak.exc": exc_mod}):
                conn = tinytouch_ble.BleConsoleConnection(
                    "ble:TT-AABBCCDDEEFF", cache_path=cache_path
                )
                try:
                    self.assertEqual(conn.device_id, "TT-AABBCCDDEEFF")
                    self.assertEqual(state["clients"][0].address_or_ble_device, cb_uuid)
                finally:
                    conn.close()

            # Mismatched DIS serial number is rejected and disconnected.
            bad_bleak, bad_exc, bad_state = make_fake_bleak(serial_bytes=b"TT-001122334455")
            with mock.patch.dict(sys.modules, {"bleak": bad_bleak, "bleak.exc": bad_exc}):
                with self.assertRaisesRegex(tinytouch_ble.BleError, "does not match expected"):
                    tinytouch_ble.BleConsoleConnection(
                        "ble:TT-AABBCCDDEEFF", cache_path=cache_path
                    )
            self.assertEqual(bad_state["clients"][0].disconnect_calls, 1)


class BleDiscoveryAndErrorTests(unittest.TestCase):
    def test_already_connected_peripheral_discovered_when_active_scan_empty(self):
        import tinytouch_ble

        cb_uuid = "11111111-2222-3333-4444-555555555555"
        fake_cb, manager = make_fake_core_bluetooth(
            state=5,
            connected=[FakePeripheral(cb_uuid, name="tinyTouch")],
        )
        bleak_mod, exc_mod, bleak_state = make_fake_bleak(
            discovered=[],
            serial_bytes=b"TT-AABBCCDDEEFF",
        )

        with tempfile.TemporaryDirectory() as directory:
            cache_path = Path(directory) / "ble-devices.json"
            with mock.patch.dict(
                sys.modules,
                {"CoreBluetooth": fake_cb, "bleak": bleak_mod, "bleak.exc": exc_mod},
            ):
                devices = tinytouch_ble.discover_ble_devices(
                    active_scan=True, timeout=0.5, cache_path=cache_path
                )
                self.assertEqual(
                    devices,
                    [
                        tinytouch_ble.BleDeviceInfo(
                            device_id="TT-AABBCCDDEEFF",
                            cb_uuid=cb_uuid,
                            name="tinyTouch",
                            connected=True,
                        )
                    ],
                )
                self.assertEqual(len(bleak_state["clients"]), 1)
                self.assertEqual(bleak_state["clients"][0].disconnect_calls, 1)
                self.assertTrue(cache_path.is_file())
                self.assertEqual(cache_path.stat().st_mode & 0o777, 0o600)
                cached_json = json.loads(cache_path.read_text(encoding="utf-8"))
                self.assertEqual(cached_json["devices"]["TT-AABBCCDDEEFF"]["cb_uuid"], cb_uuid)

                # Second discovery without active scan resolves device_id from cache
                # without reconnecting to read DIS 0x2A25.
                devices_cached = tinytouch_ble.discover_ble_devices(
                    active_scan=False, cache_path=cache_path
                )
                self.assertEqual(devices_cached, devices)
                self.assertEqual(len(bleak_state["clients"]), 1)

                # forget_ble_device removes the cached record.
                tinytouch_ble.forget_ble_device("TT-AABBCCDDEEFF", cache_path=cache_path)
                cached_after_forget = json.loads(cache_path.read_text(encoding="utf-8"))
                self.assertEqual(cached_after_forget["devices"], {})

        self.assertEqual(len(manager.retrieved_service_uuids), 2)

    def test_discovery_merges_connected_cached_and_active_scan_devices(self):
        import tinytouch_ble

        connected_uuid = "11111111-2222-3333-4444-555555555555"
        cached_connected_uuid = "22222222-2222-3333-4444-555555555555"
        scanned_uuid = "33333333-2222-3333-4444-555555555555"

        fake_cb, manager = make_fake_core_bluetooth(
            state=5,
            connected=[FakePeripheral(connected_uuid, name="tinyTouch")],
            cached=[FakePeripheral(cached_connected_uuid, name="tinyTouch-Cached", state=2)],
        )
        # Same connected_uuid also appears in BleakScanner.discover -> must keep connected=True.
        scanned_devices = [
            types.SimpleNamespace(address=connected_uuid, name="tinyTouch"),
            types.SimpleNamespace(address=scanned_uuid, name="tinyTouch-Adv"),
        ]
        bleak_mod, exc_mod, _ = make_fake_bleak(discovered=scanned_devices)

        serial_by_target = {
            connected_uuid: bytearray(b"TT-111111111111"),
            scanned_uuid: bytearray(b"TT-333333333333"),
        }

        async def custom_read(self, char_uuid: str) -> bytearray:
            return serial_by_target[str(self.address)]

        bleak_mod.BleakClient.read_gatt_char = custom_read

        with tempfile.TemporaryDirectory() as directory:
            cache_path = Path(directory) / "ble-devices.json"
            tinytouch_ble.remember_ble_device(
                "TT-222222222222", cached_connected_uuid, cache_path=cache_path
            )
            with mock.patch.dict(
                sys.modules,
                {"CoreBluetooth": fake_cb, "bleak": bleak_mod, "bleak.exc": exc_mod},
            ):
                devices = tinytouch_ble.discover_ble_devices(
                    active_scan=True, timeout=0.5, cache_path=cache_path
                )

        self.assertEqual(
            devices,
            [
                tinytouch_ble.BleDeviceInfo(
                    device_id="TT-111111111111",
                    cb_uuid=connected_uuid,
                    name="tinyTouch",
                    connected=True,
                ),
                tinytouch_ble.BleDeviceInfo(
                    device_id="TT-222222222222",
                    cb_uuid=cached_connected_uuid,
                    name="tinyTouch-Cached",
                    connected=True,
                ),
                tinytouch_ble.BleDeviceInfo(
                    device_id="TT-333333333333",
                    cb_uuid=scanned_uuid,
                    name="tinyTouch-Adv",
                    connected=False,
                ),
            ],
        )
        self.assertEqual(len(manager.retrieved_identifiers), 1)

    def test_bluetooth_powered_off_and_permission_denied_errors(self):
        import tinytouch_ble

        self.assertTrue(issubclass(tinytouch_ble.BleError, OSError))
        self.assertTrue(issubclass(tinytouch_ble.BleUnavailableError, tinytouch_ble.BleError))
        self.assertTrue(issubclass(tinytouch_ble.BlePermissionError, tinytouch_ble.BleError))

        with tempfile.TemporaryDirectory() as directory:
            cache_path = Path(directory) / "ble-devices.json"

            # PoweredOff -> BleUnavailableError with clear guidance.
            fake_cb_off, _ = make_fake_core_bluetooth(state=4)
            with mock.patch.dict(sys.modules, {"CoreBluetooth": fake_cb_off}):
                with self.assertRaises(tinytouch_ble.BleUnavailableError) as off_ctx:
                    tinytouch_ble.discover_ble_devices(cache_path=cache_path)
                self.assertIn("Bluetooth", str(off_ctx.exception))
                self.assertIn("off", str(off_ctx.exception).lower())

            # Unauthorized -> BlePermissionError pointing to System Settings -> Privacy & Security -> Bluetooth.
            fake_cb_denied, _ = make_fake_core_bluetooth(state=3)
            with mock.patch.dict(sys.modules, {"CoreBluetooth": fake_cb_denied}):
                with self.assertRaises(tinytouch_ble.BlePermissionError) as perm_ctx:
                    tinytouch_ble.discover_ble_devices(cache_path=cache_path)
                self.assertIn(
                    "System Settings → Privacy & Security → Bluetooth",
                    str(perm_ctx.exception),
                )


if __name__ == "__main__":
    unittest.main()
