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
    advertising_uuids: list[str] | None = None,
    central_manager: FakeCentralManager | None = None,
    mtu_size: int = 247,
    serial_bytes: bytes = b"TT-AABBCCDDEEFF",
    connect_error: Exception | None = None,
    write_delay: float = 0.0,
):
    adv_set = {
        str(addr).lower()
        for addr in (
            advertising_uuids
            if advertising_uuids is not None
            else [getattr(item, "address", "") for item in (discovered or [])]
        )
        if addr
    }
    state = {
        "clients": [],
        "discovered_calls": [],
        "mtu_size": mtu_size,
        "serial_bytes": serial_bytes,
        "advertising_uuids": adv_set,
        "delegate_inits": 0,
    }

    class BleakError(Exception):
        pass

    class BleakBluetoothNotAvailableError(BleakError):
        def __init__(self, msg: str, reason: object = None) -> None:
            if reason is None:
                super().__init__(msg)
            else:
                super().__init__(msg, reason)
            self._reason = reason

        @property
        def reason(self) -> object:
            return self._reason

    class BLEDevice:
        def __init__(self, address: str, name: str | None = None, details: object = None):
            self.address = address
            self.name = name
            self.details = details

    class _FakeCentralManagerDelegateAlloc:
        def init(self):
            try:
                asyncio.get_running_loop()
            except RuntimeError as exc:
                raise RuntimeError("CentralManagerDelegate requires running event loop") from exc
            state["delegate_inits"] += 1
            delegate = types.SimpleNamespace(central_manager=central_manager)

            async def wait_until_ready():
                return None

            delegate.wait_until_ready = wait_until_ready
            return delegate

    class CentralManagerDelegate:
        @classmethod
        def alloc(cls):
            return _FakeCentralManagerDelegateAlloc()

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
            target = self.address_or_ble_device
            if isinstance(target, str):
                if target.lower() not in state["advertising_uuids"]:
                    raise BleakError(f"Device with address {target} was not found.")
            elif isinstance(target, BLEDevice):
                details = target.details
                if not (isinstance(details, tuple) and len(details) == 2):
                    raise BleakError("BLEDevice missing CoreBluetooth details tuple")
                cb_peripheral, delegate = details
                if central_manager is not None and getattr(delegate, "central_manager", None) is not central_manager:
                    raise BleakError("BLEDevice delegate does not match central_manager")
                if not isinstance(cb_peripheral, FakePeripheral):
                    raise BleakError("BLEDevice details[0] is not a CBPeripheral")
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
    exc_module.BleakBluetoothNotAvailableError = BleakBluetoothNotAvailableError
    device_module = types.ModuleType("bleak.backends.device")
    device_module.BLEDevice = BLEDevice
    cm_module = types.ModuleType("bleak.backends.corebluetooth.CentralManagerDelegate")
    cm_module.CentralManagerDelegate = CentralManagerDelegate
    cb_backend_pkg = types.ModuleType("bleak.backends.corebluetooth")
    cb_backend_pkg.CentralManagerDelegate = cm_module
    backends_pkg = types.ModuleType("bleak.backends")
    backends_pkg.device = device_module
    backends_pkg.corebluetooth = cb_backend_pkg

    module = types.ModuleType("bleak")
    module.BleakClient = FakeBleakClient
    module.BleakScanner = FakeBleakScanner
    module.exc = exc_module
    module.backends = backends_pkg

    state["modules"] = {
        "bleak": module,
        "bleak.exc": exc_module,
        "bleak.backends": backends_pkg,
        "bleak.backends.device": device_module,
        "bleak.backends.corebluetooth": cb_backend_pkg,
        "bleak.backends.corebluetooth.CentralManagerDelegate": cm_module,
    }
    return module, exc_module, state


_ISOLATED_OBJC_MODULES = {
    "CoreBluetooth": None,
    "Foundation": None,
    "CoreFoundation": None,
    "objc": None,
    "dispatch": None,
    "libdispatch": None,
}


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
        with mock.patch.dict(
            sys.modules,
            {**_ISOLATED_OBJC_MODULES, "CoreBluetooth": fake_cb, "bleak": None},
        ):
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
            advertising_uuids=["11111111-2222-3333-4444-555555555555"],
            mtu_size=mtu_size,
            serial_bytes=serial_bytes,
        )
        with mock.patch.dict(
            sys.modules, {**_ISOLATED_OBJC_MODULES, **state["modules"]}
        ):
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

        bleak_mod, exc_mod, state = make_fake_bleak(
            advertising_uuids=["11111111-2222-3333-4444-555555555555"],
            serial_bytes=b"INVALID-SERIAL",
        )
        opened_fds: list[int] = []
        real_pipe = os.pipe

        def tracked_pipe():
            r_fd, w_fd = real_pipe()
            opened_fds.extend([r_fd, w_fd])
            return r_fd, w_fd

        with (
            mock.patch.dict(
                sys.modules, {**_ISOLATED_OBJC_MODULES, **state["modules"]}
            ),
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

        bleak_mod, exc_mod, state = make_fake_bleak(
            advertising_uuids=["11111111-2222-3333-4444-555555555555"],
            write_delay=0.3,
        )
        with mock.patch.dict(
            sys.modules, {**_ISOLATED_OBJC_MODULES, **state["modules"]}
        ):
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

            fake_cb, manager = make_fake_core_bluetooth(
                state=5,
                connected=[FakePeripheral(cb_uuid, name="tinyTouch")],
                cached=[FakePeripheral(cb_uuid, name="tinyTouch", state=2)],
            )
            # Advertising list is empty: only BLEDevice(details=(cb_peripheral, delegate)) can connect.
            bleak_mod, _, state = make_fake_bleak(
                advertising_uuids=[],
                central_manager=manager,
                serial_bytes=b"TT-AABBCCDDEEFF",
            )
            with mock.patch.dict(
                sys.modules,
                {**_ISOLATED_OBJC_MODULES, **state["modules"], "CoreBluetooth": fake_cb},
            ):
                conn = tinytouch_ble.BleConsoleConnection(
                    "ble:TT-AABBCCDDEEFF", cache_path=cache_path
                )
                try:
                    self.assertEqual(conn.device_id, "TT-AABBCCDDEEFF")
                    target = state["clients"][0].address_or_ble_device
                    self.assertIsInstance(target, bleak_mod.backends.device.BLEDevice)
                    self.assertIsInstance(target.details[0], FakePeripheral)
                finally:
                    conn.close()

            # Mismatched DIS serial number is rejected and disconnected.
            bad_cb, bad_manager = make_fake_core_bluetooth(
                state=5,
                connected=[FakePeripheral(cb_uuid, name="tinyTouch")],
                cached=[FakePeripheral(cb_uuid, name="tinyTouch", state=2)],
            )
            _, _, bad_state = make_fake_bleak(
                advertising_uuids=[],
                central_manager=bad_manager,
                serial_bytes=b"TT-001122334455",
            )
            with mock.patch.dict(
                sys.modules,
                {**_ISOLATED_OBJC_MODULES, **bad_state["modules"], "CoreBluetooth": bad_cb},
            ):
                with self.assertRaisesRegex(tinytouch_ble.BleError, "does not match expected"):
                    tinytouch_ble.BleConsoleConnection(
                        "ble:TT-AABBCCDDEEFF", cache_path=cache_path
                    )
            self.assertEqual(bad_state["clients"][0].disconnect_calls, 1)

    def test_non_advertising_connected_device_opens_via_ble_device_details(self):
        import tinytouch_ble

        cb_uuid = "11111111-2222-3333-4444-555555555555"
        fake_cb, manager = make_fake_core_bluetooth(
            state=5,
            connected=[FakePeripheral(cb_uuid, name="tinyTouch")],
        )
        bleak_mod, _, state = make_fake_bleak(
            discovered=[],
            advertising_uuids=[],
            central_manager=manager,
            serial_bytes=b"TT-AABBCCDDEEFF",
        )
        with tempfile.TemporaryDirectory() as directory:
            cache_path = Path(directory) / "ble-devices.json"
            with mock.patch.dict(
                sys.modules,
                {**_ISOLATED_OBJC_MODULES, **state["modules"], "CoreBluetooth": fake_cb},
            ):
                conn = tinytouch_ble.BleConsoleConnection(
                    "ble:TT-AABBCCDDEEFF", cache_path=cache_path
                )
                try:
                    self.assertEqual(conn.device_id, "TT-AABBCCDDEEFF")
                    self.assertGreaterEqual(state["delegate_inits"], 1)
                    for client in state["clients"]:
                        self.assertIsInstance(
                            client.address_or_ble_device, bleak_mod.backends.device.BLEDevice
                        )
                finally:
                    conn.close()

    def test_concurrent_close_and_write_does_not_raise_attribute_error(self):
        import tinytouch_ble

        entered_write = threading.Event()
        release_write = threading.Event()
        bleak_mod, exc_mod, state = make_fake_bleak(
            advertising_uuids=["11111111-2222-3333-4444-555555555555"],
        )

        async def blocking_write(self, char_uuid: str, data: bytes, response: bool = False) -> None:
            entered_write.set()
            while not release_write.is_set():
                await asyncio.sleep(0.005)
            self.writes.append((char_uuid, bytes(data), response))

        bleak_mod.BleakClient.write_gatt_char = blocking_write

        with mock.patch.dict(
            sys.modules, {**_ISOLATED_OBJC_MODULES, **state["modules"]}
        ):
            conn = tinytouch_ble.BleConsoleConnection(
                "11111111-2222-3333-4444-555555555555",
                write_timeout=2.0,
            )
            write_errors: list[BaseException] = []

            def writer():
                try:
                    conn.write(b"PING\n")
                except BaseException as exc:  # noqa: BLE001
                    write_errors.append(exc)

            thread = threading.Thread(target=writer, daemon=True)
            thread.start()
            self.assertTrue(entered_write.wait(timeout=1.0))
            # Close concurrently while write() is active -> sets self._client = None.
            close_thread = threading.Thread(target=conn.close, daemon=True)
            close_thread.start()
            time.sleep(0.02)
            release_write.set()
            thread.join(timeout=2.0)
            close_thread.join(timeout=2.0)

        for exc in write_errors:
            self.assertNotIsInstance(exc, AttributeError)
            self.assertIsInstance(exc, tinytouch_ble.BleError)
        self.assertEqual(state["clients"][0].disconnect_calls, 1)

    def test_ble_console_connection_surfaces_bluetooth_off_and_permission_errors(self):
        import tinytouch_ble

        bleak_mod, exc_mod, _ = make_fake_bleak()
        not_avail_cls = exc_mod.BleakBluetoothNotAvailableError

        # Direct BleakBluetoothNotAvailableError / power-off messages map cleanly.
        for err in (
            not_avail_cls("Bluetooth is not powered on"),
            exc_mod.BleakError("CBManagerStatePoweredOff"),
            exc_mod.BleakError("Bluetooth adapter is not available"),
        ):
            bad_bleak, bad_exc, bad_state = make_fake_bleak(
                advertising_uuids=["11111111-2222-3333-4444-555555555555"],
                connect_error=err,
            )
            with mock.patch.dict(
                sys.modules, {**_ISOLATED_OBJC_MODULES, **bad_state["modules"]}
            ):
                with self.assertRaises(tinytouch_ble.BleUnavailableError):
                    tinytouch_ble.BleConsoleConnection("11111111-2222-3333-4444-555555555555")

        # Permission-denied messages map to BlePermissionError.
        perm_bleak, perm_exc, perm_state = make_fake_bleak(
            advertising_uuids=["11111111-2222-3333-4444-555555555555"],
            connect_error=not_avail_cls("Bluetooth is not authorized for this app"),
        )
        with mock.patch.dict(
            sys.modules, {**_ISOLATED_OBJC_MODULES, **perm_state["modules"]}
        ):
            with self.assertRaises(tinytouch_ble.BlePermissionError):
                tinytouch_ble.BleConsoleConnection("11111111-2222-3333-4444-555555555555")

        # Cached UUID timeout followed by discover_ble_devices() hitting PoweredOff
        # must surface BleUnavailableError from PoweredOff (not mask with stale cached_error).
        cb_uuid = "11111111-2222-3333-4444-555555555555"
        with tempfile.TemporaryDirectory() as directory:
            cache_path = Path(directory) / "ble-devices.json"
            tinytouch_ble.remember_ble_device("TT-AABBCCDDEEFF", cb_uuid, cache_path=cache_path)
            stale_bleak, stale_exc, stale_state = make_fake_bleak(
                advertising_uuids=[],  # Forces cached attempt to raise BleakError not found
            )
            fake_cb_off, _ = make_fake_core_bluetooth(state=4)
            with mock.patch.dict(
                sys.modules,
                {**_ISOLATED_OBJC_MODULES, **stale_state["modules"], "CoreBluetooth": fake_cb_off},
            ):
                with self.assertRaisesRegex(tinytouch_ble.BleUnavailableError, "turned off"):
                    tinytouch_ble.BleConsoleConnection("ble:TT-AABBCCDDEEFF", cache_path=cache_path)

    def test_bleak_tcc_denial_reasons_map_to_ble_permission_error(self):
        import tinytouch_ble

        _, exc_mod, _ = make_fake_bleak()
        not_avail_cls = exc_mod.BleakBluetoothNotAvailableError
        denial_cases = [
            not_avail_cls(
                "Bluetooth access is denied by the user for the current application. Check macOS privacy settings.",
                types.SimpleNamespace(name="DENIED_BY_USER"),
            ),
            not_avail_cls(
                "Bluetooth access is restricted for the current application, e.g. by parental controls. Ask the admin to remove this restriction.",
                types.SimpleNamespace(name="DENIED_BY_SYSTEM"),
            ),
            not_avail_cls(
                "Bluetooth unavailable",
                types.SimpleNamespace(name="DENIED_BY_UNKNOWN"),
            ),
            not_avail_cls("Bluetooth access is denied by the user for the current application."),
            not_avail_cls("Bluetooth access is restricted for the current application."),
        ]
        try:
            import bleak.exc as real_bleak_exc
        except ImportError:
            real_bleak_exc = None
        if real_bleak_exc is not None:
            denial_cases.extend(
                [
                    real_bleak_exc.BleakBluetoothNotAvailableError(
                        "Bluetooth access is denied by the user for the current application. Check macOS privacy settings.",
                        real_bleak_exc.BleakBluetoothNotAvailableReason.DENIED_BY_USER,
                    ),
                    real_bleak_exc.BleakBluetoothNotAvailableError(
                        "Bluetooth access is restricted for the current application, e.g. by parental controls. Ask the admin to remove this restriction.",
                        real_bleak_exc.BleakBluetoothNotAvailableReason.DENIED_BY_SYSTEM,
                    ),
                ]
            )

        for err in denial_cases:
            with self.subTest(err=repr(err)):
                mapped = tinytouch_ble._map_ble_error(err, "BLE scan failed")
                self.assertIsInstance(mapped, tinytouch_ble.BlePermissionError)
                self.assertNotIsInstance(mapped, tinytouch_ble.BleUnavailableError)

                _, _, bad_state = make_fake_bleak(
                    advertising_uuids=["11111111-2222-3333-4444-555555555555"],
                    connect_error=err,
                )
                with mock.patch.dict(
                    sys.modules, {**_ISOLATED_OBJC_MODULES, **bad_state["modules"]}
                ):
                    with self.assertRaises(tinytouch_ble.BlePermissionError):
                        tinytouch_ble.BleConsoleConnection(
                            "11111111-2222-3333-4444-555555555555"
                        )

        powered_off = not_avail_cls(
            "Bluetooth device is turned off",
            types.SimpleNamespace(name="POWERED_OFF"),
        )
        self.assertIsInstance(
            tinytouch_ble._map_ble_error(powered_off, "BLE scan failed"),
            tinytouch_ble.BleUnavailableError,
        )

    def test_resolve_bleak_target_timeout_raises_ble_unavailable_error(self):
        import tinytouch_ble

        fake_loop = mock.Mock()

        def timeout_run(coro, timeout=None):
            coro.close()
            raise TimeoutError("BLE operation timed out.")

        fake_loop.run.side_effect = timeout_run
        with mock.patch.object(tinytouch_ble, "_get_ble_loop", return_value=fake_loop):
            with self.assertRaises(tinytouch_ble.BleUnavailableError):
                tinytouch_ble._resolve_bleak_target(
                    "11111111-2222-3333-4444-555555555555", timeout=0.05
                )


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
            advertising_uuids=[],
            central_manager=manager,
            serial_bytes=b"TT-AABBCCDDEEFF",
        )

        with tempfile.TemporaryDirectory() as directory:
            cache_path = Path(directory) / "ble-devices.json"
            with mock.patch.dict(
                sys.modules,
                {**_ISOLATED_OBJC_MODULES, **bleak_state["modules"], "CoreBluetooth": fake_cb},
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
                self.assertIsInstance(
                    bleak_state["clients"][0].address_or_ble_device,
                    bleak_mod.backends.device.BLEDevice,
                )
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

        # 1st discover_ble_devices + cold-cache _resolve_bleak_target + 2nd cached discover_ble_devices
        self.assertEqual(len(manager.retrieved_service_uuids), 3)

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
        bleak_mod, exc_mod, bleak_state = make_fake_bleak(
            discovered=scanned_devices,
            central_manager=manager,
        )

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
                {**_ISOLATED_OBJC_MODULES, **bleak_state["modules"], "CoreBluetooth": fake_cb},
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
            with mock.patch.dict(
                sys.modules, {**_ISOLATED_OBJC_MODULES, "CoreBluetooth": fake_cb_off}
            ):
                with self.assertRaises(tinytouch_ble.BleUnavailableError) as off_ctx:
                    tinytouch_ble.discover_ble_devices(cache_path=cache_path)
                self.assertIn("Bluetooth", str(off_ctx.exception))
                self.assertIn("off", str(off_ctx.exception).lower())

            # Unauthorized -> BlePermissionError pointing to System Settings -> Privacy & Security -> Bluetooth.
            fake_cb_denied, _ = make_fake_core_bluetooth(state=3)
            with mock.patch.dict(
                sys.modules, {**_ISOLATED_OBJC_MODULES, "CoreBluetooth": fake_cb_denied}
            ):
                with self.assertRaises(tinytouch_ble.BlePermissionError) as perm_ctx:
                    tinytouch_ble.discover_ble_devices(cache_path=cache_path)
                self.assertIn(
                    "System Settings → Privacy & Security → Bluetooth",
                    str(perm_ctx.exception),
                )

    def test_open_central_manager_pumps_runloop_when_dispatch_queue_unavailable(self):
        import tinytouch_ble

        fake_cb, manager = make_fake_core_bluetooth(state=0)

        class _FakeDelegateInstance:
            def __init__(self) -> None:
                self.ready_event = threading.Event()

        class _FakeDelegateClass:
            @classmethod
            def alloc(cls):
                return types.SimpleNamespace(init=_FakeDelegateInstance)

        pump_calls: list[float] = []

        def fake_pump(seconds: float) -> None:
            pump_calls.append(seconds)
            manager._state = 5
            if manager.delegate is not None:
                manager.delegate.ready_event.set()

        with (
            mock.patch.dict(
                sys.modules, {**_ISOLATED_OBJC_MODULES, "CoreBluetooth": fake_cb}
            ),
            mock.patch.object(tinytouch_ble, "_get_cb_delegate_class", return_value=_FakeDelegateClass),
            mock.patch.object(tinytouch_ble, "_pump_runloop", side_effect=fake_pump),
        ):
            opened_manager, opened_delegate = tinytouch_ble._open_central_manager(fake_cb)

        self.assertIs(opened_manager, manager)
        self.assertIsNotNone(opened_delegate)
        self.assertEqual(len(pump_calls), 1)
        self.assertEqual(opened_manager.state(), 5)


class TransportAbstractionTests(unittest.TestCase):
    def test_importing_tinytouch_transport_is_lazy(self):
        script = (
            "import sys; "
            f"sys.path.insert(0, {str(MACOS_DIR)!r}); "
            "import tinytouch_transport; "
            "assert 'serial' not in sys.modules, 'serial loaded eagerly'; "
            "assert 'bleak' not in sys.modules, 'bleak loaded eagerly'; "
            "assert 'CoreBluetooth' not in sys.modules, 'CoreBluetooth loaded eagerly'; "
            "assert 'tinytouch_ble' not in sys.modules, 'tinytouch_ble loaded eagerly'"
        )
        completed = subprocess.run(
            [sys.executable, "-c", script],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(
            completed.returncode,
            0,
            msg=f"stdout={completed.stdout!r} stderr={completed.stderr!r}",
        )

    def test_is_ble_port_and_ble_device_id_from_port(self):
        import tinytouch_transport

        self.assertTrue(tinytouch_transport.is_ble_port("ble:TT-112233445566"))
        self.assertTrue(tinytouch_transport.is_ble_port("BLE:tt-112233445566"))
        self.assertFalse(tinytouch_transport.is_ble_port("/dev/cu.usbmodem101"))
        self.assertFalse(tinytouch_transport.is_ble_port(""))

        self.assertEqual(
            tinytouch_transport.ble_device_id_from_port("ble:TT-112233445566"),
            "TT-112233445566",
        )
        self.assertEqual(
            tinytouch_transport.ble_device_id_from_port("BLE:tt-aabbccddeeff"),
            "TT-AABBCCDDEEFF",
        )
        for bad in ("", "ble:", "ble:invalid", "ble:TT-1234", "/dev/cu.usbmodem101", "TT-112233445566"):
            with self.assertRaises(ValueError, msg=f"Expected ValueError for {bad!r}"):
                tinytouch_transport.ble_device_id_from_port(bad)

    def test_list_endpoints_deduplicates_usb_and_ble_preferring_usb(self):
        import tinytouch_ble
        import tinytouch_ports
        import tinytouch_transport

        fake_ports = [
            tinytouch_ports.SerialPort(
                device="/dev/cu.usbmodem101",
                vid=0x303A,
                pid=0x4001,
                serial_number="TT-112233445566",
                location="1-1",
            ),
            # Non-tinyTouch VID/PID and non-tinyTouch serial must be ignored.
            tinytouch_ports.SerialPort(
                device="/dev/cu.usbmodem999",
                vid=0x1234,
                pid=0x5678,
                serial_number="TT-999999999999",
                location="1-2",
            ),
            tinytouch_ports.SerialPort(
                device="/dev/cu.usbmodem888",
                vid=0x303A,
                pid=0x4001,
                serial_number="NOT-TINYTOUCH",
                location="1-3",
            ),
        ]
        fake_ble_devices = [
            tinytouch_ble.BleDeviceInfo(
                device_id="TT-112233445566",
                cb_uuid="uuid-usb-dup",
                name="tinyTouch",
                connected=True,
            ),
            tinytouch_ble.BleDeviceInfo(
                device_id="TT-AABBCCDDEEFF",
                cb_uuid="uuid-ble-only",
                name="tinyTouch-2",
                connected=False,
            ),
        ]

        with (
            mock.patch.object(tinytouch_ports, "comports", return_value=fake_ports),
            mock.patch.object(
                tinytouch_ble, "discover_ble_devices", return_value=fake_ble_devices
            ) as discover_mock,
        ):
            endpoints = tinytouch_transport.list_endpoints(include_ble=True)
            usb_only = tinytouch_transport.list_endpoints(include_ble=False)

        self.assertEqual(
            endpoints,
            [
                tinytouch_transport.TransportEndpoint(
                    port="/dev/cu.usbmodem101",
                    device_id="TT-112233445566",
                    transport="usb",
                    cb_uuid=None,
                ),
                tinytouch_transport.TransportEndpoint(
                    port="ble:TT-AABBCCDDEEFF",
                    device_id="TT-AABBCCDDEEFF",
                    transport="ble",
                    cb_uuid="uuid-ble-only",
                ),
            ],
        )
        self.assertEqual(
            usb_only,
            [
                tinytouch_transport.TransportEndpoint(
                    port="/dev/cu.usbmodem101",
                    device_id="TT-112233445566",
                    transport="usb",
                    cb_uuid=None,
                ),
            ],
        )
        discover_mock.assert_called_once_with(active_scan=False)

    def test_list_endpoints_tolerates_ble_unavailable_and_permission_errors(self):
        import tinytouch_ble
        import tinytouch_ports
        import tinytouch_transport

        fake_ports = [
            tinytouch_ports.SerialPort(
                device="/dev/cu.usbmodem101",
                vid=0x303A,
                pid=0x4001,
                serial_number="TT-112233445566",
                location="1-1",
            ),
        ]
        expected = [
            tinytouch_transport.TransportEndpoint(
                port="/dev/cu.usbmodem101",
                device_id="TT-112233445566",
                transport="usb",
                cb_uuid=None,
            ),
        ]

        for error in (
            tinytouch_ble.BleUnavailableError("Bluetooth is turned off"),
            tinytouch_ble.BlePermissionError("Bluetooth access is denied"),
        ):
            with (
                mock.patch.object(tinytouch_ports, "comports", return_value=fake_ports),
                mock.patch.object(tinytouch_ble, "discover_ble_devices", side_effect=error),
            ):
                self.assertEqual(tinytouch_transport.list_endpoints(include_ble=True), expected)

    def test_open_transport_selects_ble_or_serial(self):
        import serial
        import tinytouch_ble
        import tinytouch_transport

        fake_ble_conn = object()
        fake_serial_conn = object()

        with (
            mock.patch.object(
                tinytouch_ble, "BleConsoleConnection", return_value=fake_ble_conn
            ) as ble_cls,
            mock.patch.object(
                serial, "Serial", return_value=fake_serial_conn
            ) as serial_cls,
        ):
            ble_transport = tinytouch_transport.open_transport(
                "ble:TT-AABBCCDDEEFF", timeout=0.5, write_timeout=3.0
            )
            usb_transport = tinytouch_transport.open_transport(
                "/dev/cu.usbmodem101", timeout=0.5, write_timeout=3.0
            )

        self.assertIs(ble_transport, fake_ble_conn)
        self.assertIs(usb_transport, fake_serial_conn)
        ble_cls.assert_called_once_with(
            "ble:TT-AABBCCDDEEFF", timeout=0.5, write_timeout=3.0
        )
        serial_cls.assert_called_once_with(
            "/dev/cu.usbmodem101", 115200, timeout=0.5, write_timeout=3.0
        )


if __name__ == "__main__":
    unittest.main()
