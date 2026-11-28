"""Unit tests for BLE transport support in macos/tinytouch_helper.py."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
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

import tinytouch_ble  # noqa: E402
import tinytouch_helper as helper  # noqa: E402
import tinytouch_transport  # noqa: E402
from tinytouch_ble import BleDeviceInfo, BleError  # noqa: E402
from tinytouch_ports import SerialPort  # noqa: E402
from tinytouch_runtime import BackoffPolicy, LeaseObserver, LeaseRecord  # noqa: E402


DEVICE_ID = "TT-AABBCCDDEEFF"
BLE_PORT = f"ble:{DEVICE_ID}"
USB_ID = "TT-001122334455"
USB_PORT = "/dev/cu.usbmodem101"
KEY = bytes(range(32))
NONCE = "ab" * 16


def _ev2_frame(key: bytes = KEY, nonce: str = NONCE, counter: int = 1, slot: int = 2, score: int = 99) -> bytes:
    key_id = hashlib.sha256(key).hexdigest()[:16]
    material = f"EV2|{key_id}|{nonce}|{counter}|{slot}|{score}"
    mac = helper.mac_hex(key, material)
    return f"EV2 {nonce} {counter} {slot} {score} {key_id}:{mac}\r\n".encode("ascii")


def _make_minimal_bleak(
    *,
    serial_bytes: bytes = b"TT-AABBCCDDEEFF",
    mtu_size: int = 247,
):
    clients: list[object] = []

    class BleakError(Exception):
        pass

    class BLEDevice:
        def __init__(self, address: str, name: str | None = None, details: object = None):
            self.address = address
            self.name = name
            self.details = details

    class FakeBleakClient:
        def __init__(self, address_or_ble_device, disconnected_callback=None):
            self.address_or_ble_device = address_or_ble_device
            self.disconnected_callback = disconnected_callback
            self.mtu_size = mtu_size
            self.is_connected = False
            self.writes: list[bytes] = []
            self.notify_callbacks: dict[str, object] = {}
            self.disconnect_calls = 0
            self.on_write = None
            clients.append(self)

        async def connect(self) -> None:
            self.is_connected = True

        async def disconnect(self) -> None:
            self.disconnect_calls += 1
            self.is_connected = False

        async def read_gatt_char(self, char_uuid: str) -> bytearray:
            if char_uuid.lower() == tinytouch_ble.BLE_DIS_SERIAL_UUID:
                return bytearray(serial_bytes)
            raise KeyError(char_uuid)

        async def write_gatt_char(self, _char_uuid: str, data: bytes, response: bool = False) -> None:
            _ = response
            payload = bytes(data)
            self.writes.append(payload)
            if self.on_write is not None:
                self.on_write(self, payload)

        async def start_notify(self, char_uuid: str, callback) -> None:
            self.notify_callbacks[char_uuid] = callback

        async def stop_notify(self, _char_uuid: str) -> None:
            pass

        def emit_tx(self, data: bytes) -> None:
            cb = self.notify_callbacks[tinytouch_ble.BLE_CONSOLE_TX_UUID]
            cb(tinytouch_ble.BLE_CONSOLE_TX_UUID, bytearray(data))

    class FakeBleakScanner:
        @staticmethod
        async def discover(*, timeout: float = 5.0, service_uuids=None):
            _ = (timeout, service_uuids)
            return []

    exc_mod = types.ModuleType("bleak.exc")
    exc_mod.BleakError = BleakError
    dev_mod = types.ModuleType("bleak.backends.device")
    dev_mod.BLEDevice = BLEDevice
    bleak_mod = types.ModuleType("bleak")
    bleak_mod.BleakClient = FakeBleakClient
    bleak_mod.BleakScanner = FakeBleakScanner
    bleak_mod.exc = exc_mod
    modules = {
        "bleak": bleak_mod,
        "bleak.exc": exc_mod,
        "bleak.backends": None,
        "bleak.backends.device": dev_mod,
        "bleak.backends.corebluetooth": None,
        "bleak.backends.corebluetooth.CentralManagerDelegate": None,
        "CoreBluetooth": None,
        "Foundation": None,
        "CoreFoundation": None,
        "objc": None,
        "dispatch": None,
        "libdispatch": None,
    }
    return modules, clients


class PipeBleTransport:
    """Thread-safe pipe-backed BLE console transport stand-in for deterministic tests."""

    def __init__(self, *, clock=None, on_write=None, timeout: float = 0.25) -> None:
        self.clock = clock
        self.on_write = on_write
        self.timeout = timeout
        self.write_timeout = 2.0
        self.port = BLE_PORT
        self.device_id = DEVICE_ID
        self.written: list[bytes] = []
        self.closed = False
        self._lock = threading.Lock()
        self._rx_buf = bytearray()
        self._r_fd, self._w_fd = os.pipe()
        os.set_blocking(self._r_fd, False)
        os.set_blocking(self._w_fd, False)

    @property
    def is_open(self) -> bool:
        return not self.closed

    @property
    def in_waiting(self) -> int:
        with self._lock:
            return len(self._rx_buf)

    def fileno(self) -> int:
        if self.closed:
            raise BleError("closed")
        return self._r_fd

    def push_rx(self, data: bytes) -> None:
        with self._lock:
            self._rx_buf.extend(data)
            try:
                os.write(self._w_fd, b"\x01")
            except OSError:
                pass

    def read(self, size: int = 1) -> bytes:
        with self._lock:
            if self.closed:
                raise BleError("BLE console connection is closed.")
            if not self._rx_buf:
                if self.clock is not None:
                    self.clock["now"] += 0.25
                return b""
            chunk = bytes(self._rx_buf[:size])
            del self._rx_buf[:size]
            if not self._rx_buf:
                while True:
                    try:
                        if not os.read(self._r_fd, 4096):
                            break
                    except BlockingIOError:
                        break
            return chunk

    def write(self, data: bytes) -> int:
        payload = bytes(data)
        self.written.append(payload)
        if self.on_write is not None:
            self.on_write(self, payload)
        return len(payload)

    def close(self) -> None:
        with self._lock:
            if self.closed:
                return
            self.closed = True
            for fd in (self._r_fd, self._w_fd):
                try:
                    os.close(fd)
                except OSError:
                    pass

    def __enter__(self) -> PipeBleTransport:
        return self

    def __exit__(self, *_args) -> None:
        self.close()


class EndManager(Exception):
    """Stop deterministic _manage_workers tests cleanly."""


class BleHelperIdentityAndDiscoveryTests(unittest.TestCase):
    def test_import_keeps_bleak_and_corebluetooth_lazy(self):
        script = (
            "import sys; "
            f"sys.path.insert(0, {str(MACOS_DIR)!r}); "
            "import tinytouch_helper; "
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

    def test_port_identity_for_ble_skips_usb_comports(self):
        with mock.patch.object(
            helper, "comports", side_effect=AssertionError("comports() must not be called for ble: ports")
        ):
            self.assertEqual(helper.port_identity("ble:TT-AABBCCDDEEFF"), "TT-AABBCCDDEEFF")
            self.assertEqual(helper.port_identity("ble:tt-aabbccddeeff"), "TT-AABBCCDDEEFF")
            with self.assertRaises(ValueError):
                helper.port_identity("ble:invalid")

    def test_device_endpoints_includes_ble_only_and_prefers_usb_on_dual_connect(self):
        usb_ports = [
            SerialPort(USB_PORT, 0x303A, 0x4001, "TT-001122334455", "1-1"),
            SerialPort("/dev/cu.other", 0x1234, 0x5678, USB_ID, "1-2"),
        ]
        ble_devices = [
            BleDeviceInfo(device_id=USB_ID, cb_uuid="11111111-1111-1111-1111-111111111111", name="tinyTouch", connected=True),
            BleDeviceInfo(device_id=DEVICE_ID, cb_uuid="22222222-2222-2222-2222-222222222222", name="tinyTouch", connected=True),
        ]
        with (
            mock.patch.object(helper, "comports", return_value=usb_ports),
            mock.patch.object(tinytouch_ble, "discover_ble_devices", return_value=ble_devices) as discover,
        ):
            endpoints = helper.device_endpoints()
            self.assertEqual(
                endpoints,
                [
                    helper.DeviceEndpoint(USB_ID, USB_PORT, "1-1"),
                    helper.DeviceEndpoint(DEVICE_ID, BLE_PORT, "ble"),
                ],
            )
            discover.assert_called_once_with(active_scan=False)

            usb_only = helper.device_endpoints(include_ble=False)
            self.assertEqual(usb_only, [helper.DeviceEndpoint(USB_ID, USB_PORT, "1-1")])


class BleHelperServePortTests(unittest.TestCase):
    def test_serve_port_ble_status_periodic_screen_and_ev2_pw2_reply(self):
        clock = {"now": 0.0}
        password = bytearray(b"ble-unlock-secret!")
        key = bytearray(KEY)
        ev2_sent = False

        def on_write(conn: PipeBleTransport, payload: bytes) -> None:
            nonlocal ev2_sent
            if payload == b"STATUS\n":
                conn.push_rx(b"OK STATUS mode=ble protocol=6\r\n")
            elif payload.startswith(b"SCREEN ") and not ev2_sent and clock["now"] >= 2.0:
                ev2_sent = True
                conn.push_rx(_ev2_frame())

        conn = PipeBleTransport(clock=clock, on_write=on_write)
        with (
            mock.patch.object(tinytouch_transport, "open_transport", return_value=conn) as open_tx,
            mock.patch.object(helper, "REATTACHED_DEVICES", []),
            mock.patch.object(helper.time, "monotonic", side_effect=lambda: clock["now"]),
            mock.patch.object(helper, "screen_state", return_value="LOCKED"),
            mock.patch.object(helper, "load_passwords", return_value={0: password}),
            mock.patch.object(helper, "pairing_keychain_get", return_value=key),
            mock.patch.object(helper, "load_settings", return_value={"keyboard_layout": "us"}),
            mock.patch.object(helper, "load_state", return_value={"seen_nonces": []}),
            mock.patch.object(helper, "remember_nonce") as remember,
            mock.patch.object(helper, "diagnostic"),
        ):
            helper.serve_port(BLE_PORT, once=True)

        open_tx.assert_called_once_with(BLE_PORT, timeout=0.25, write_timeout=2.0)
        self.assertTrue(conn.closed)
        self.assertNotIn(b"USB RECONNECT\n", conn.written)
        self.assertEqual(conn.written[0], b"STATUS\n")
        screen_writes = [item for item in conn.written if item == b"SCREEN LOCKED\n"]
        self.assertGreaterEqual(len(screen_writes), 2)

        pw2_writes = [item for item in conn.written if item.startswith(b"PW2 ")]
        self.assertEqual(len(pw2_writes), 1)
        reply = pw2_writes[0].decode("ascii").strip()
        kind, key_id, nonce, iv_hex, ct_hex, reply_mac = reply.split()
        self.assertEqual(kind, "PW2")
        self.assertEqual(key_id, hashlib.sha256(KEY).hexdigest()[:16])
        self.assertEqual(nonce, NONCE)
        expected_mac = helper.mac_hex(KEY, f"PW2|{key_id}|{nonce}|{iv_hex}|{ct_hex}")
        self.assertTrue(hmac.compare_digest(reply_mac, expected_mac))
        decrypted = helper.aes_ctr_crypt(
            helper.session_key(KEY, NONCE), bytes.fromhex(iv_hex), bytes.fromhex(ct_hex)
        )
        self.assertEqual(decrypted, b"ble-unlock-secret!")
        remember.assert_called_once()
        self.assertFalse(any(password))
        self.assertFalse(any(key))


class BleHelperSuspendAndBackoffTests(unittest.TestCase):
    def test_lease_suspend_stops_ble_worker_promptly_without_failure(self):
        modules, clients = _make_minimal_bleak(serial_bytes=DEVICE_ID.encode("ascii"))
        opened_conns: list[tinytouch_ble.BleConsoleConnection] = []
        status_sent = threading.Event()
        password = bytearray(b"secret")
        key = bytearray(KEY)

        def fake_open_transport(port: str, *, timeout: float = 0.25, write_timeout: float = 2.0):
            with mock.patch.dict(sys.modules, modules):
                conn = tinytouch_ble.BleConsoleConnection(
                    "11111111-2222-3333-4444-555555555555",
                    device_id=tinytouch_transport.ble_device_id_from_port(port),
                    timeout=timeout,
                    write_timeout=write_timeout,
                )
            clients[-1].on_write = lambda client, payload: (
                (client.emit_tx(b"OK STATUS mode=ble\r\n"), status_sent.set())
                if payload == b"STATUS\n"
                else None
            )
            opened_conns.append(conn)
            return conn

        endpoint = helper.DeviceEndpoint(DEVICE_ID, BLE_PORT, "ble")
        worker = helper.Worker(endpoint)
        with (
            mock.patch.object(tinytouch_transport, "open_transport", side_effect=fake_open_transport),
            mock.patch.object(helper, "REATTACHED_DEVICES", []),
            mock.patch.object(helper, "screen_state", return_value="UNLOCKED"),
            mock.patch.object(helper, "load_passwords", return_value={0: password}),
            mock.patch.object(helper, "pairing_keychain_get", return_value=key),
            mock.patch.object(helper, "load_settings", return_value={"keyboard_layout": "us"}),
            mock.patch.object(helper, "load_state", return_value={"seen_nonces": []}),
            mock.patch.object(helper, "diagnostic") as diag,
        ):
            worker.start()
            self.assertTrue(status_sent.wait(timeout=2.0))
            started_stop = time.monotonic()
            worker.stop()
            worker.thread.join(timeout=2.0)
            elapsed = time.monotonic() - started_stop

        self.assertFalse(worker.thread.is_alive())
        self.assertLess(elapsed, 0.25)
        self.assertTrue(worker.planned_stop)
        self.assertIsNone(worker.error)
        self.assertEqual(worker.phase, helper.WorkerPhase.STOPPED)
        self.assertEqual(len(opened_conns), 1)
        self.assertFalse(opened_conns[0].is_open)
        self.assertEqual(clients[0].disconnect_calls, 1)
        self.assertFalse(any(password))
        self.assertFalse(any(key))
        self.assertFalse(
            any(call.args and call.args[0] == "worker.failed" for call in diag.call_args_list)
        )

    def test_lease_observer_drains_ble_worker_without_counting_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            suspend = root / "helper-suspend"
            ack = root / "helper-suspend-ack"
            endpoint = helper.DeviceEndpoint(DEVICE_ID, BLE_PORT, "ble")
            conn_closed = threading.Event()
            worker_entered = threading.Event()

            class FakeStoppableBle:
                is_open = True

                def __init__(self) -> None:
                    self._lock = threading.Lock()
                    self._rx_buf = bytearray()
                    self._r, self._w = os.pipe()
                    os.set_blocking(self._r, False)
                    os.set_blocking(self._w, False)

                @property
                def in_waiting(self) -> int:
                    with self._lock:
                        return len(self._rx_buf)

                def fileno(self) -> int:
                    return self._r

                def write(self, data: bytes) -> int:
                    if data == b"STATUS\n":
                        with self._lock:
                            self._rx_buf.extend(b"OK STATUS mode=ble\r\n")
                            os.write(self._w, b"\x01")
                    return len(data)

                def read(self, size: int) -> bytes:
                    worker_entered.set()
                    with self._lock:
                        if not self._rx_buf:
                            return b""
                        chunk = bytes(self._rx_buf[:size])
                        del self._rx_buf[:size]
                        if not self._rx_buf:
                            while True:
                                try:
                                    if not os.read(self._r, 4096):
                                        break
                                except BlockingIOError:
                                    break
                        return chunk

                def close(self) -> None:
                    conn_closed.set()
                    with self._lock:
                        for fd in (self._r, self._w):
                            try:
                                os.close(fd)
                            except OSError:
                                pass

                def __enter__(self):
                    return self

                def __exit__(self, *_args):
                    self.close()

            lease = LeaseRecord(os.getpid(), "a" * 32, time.time())
            tick = 0

            def active_lease():
                nonlocal tick
                tick += 1
                if tick == 1:
                    return None
                if tick <= 5:
                    return lease
                raise EndManager()

            observer = LeaseObserver(suspend, ack)
            with (
                mock.patch.object(helper, "STATE_DIR", root),
                mock.patch.object(helper, "SUSPEND_PATH", suspend),
                mock.patch.object(helper, "SUSPEND_ACK_PATH", ack),
                mock.patch.object(helper, "comports", return_value=[]),
                mock.patch.object(
                    tinytouch_transport,
                    "list_endpoints",
                    return_value=[tinytouch_transport.TransportEndpoint(BLE_PORT, DEVICE_ID, "ble", "uuid-1")],
                ),
                mock.patch.object(tinytouch_transport, "open_transport", return_value=FakeStoppableBle()),
                mock.patch.object(helper, "credentials_exist", return_value=True),
                mock.patch.object(helper, "load_passwords", return_value={0: bytearray(b"pw")}),
                mock.patch.object(helper, "pairing_keychain_get", return_value=bytearray(KEY)),
                mock.patch.object(helper, "load_settings", return_value={"keyboard_layout": "us"}),
                mock.patch.object(helper, "load_state", return_value={"seen_nonces": []}),
                mock.patch.object(helper, "screen_state", return_value="UNLOCKED"),
                mock.patch.object(helper, "LeaseObserver", return_value=observer),
                mock.patch.object(observer, "active", side_effect=active_lease),
                mock.patch.object(observer, "acknowledge", wraps=observer.acknowledge) as ack_spy,
                mock.patch.object(helper, "diagnostic") as diag,
            ):
                # Allow worker to enter read loop before lease becomes active.
                orig_sleep = time.sleep
                def smart_sleep(delay):
                    if tick == 1:
                        worker_entered.wait(timeout=1.0)
                    orig_sleep(min(delay, 0.02))

                with mock.patch.object(helper.time, "sleep", side_effect=smart_sleep):
                    with self.assertRaises(EndManager):
                        helper._manage_workers({})

            self.assertTrue(conn_closed.is_set())
            ack_spy.assert_called_once_with(lease)
            self.assertFalse(
                any(call.args and call.args[0] == "worker.failed" for call in diag.call_args_list)
            )

    def test_transient_ble_error_schedules_exponential_backoff_retry(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            now = {"t": 100.0}
            attempts = 0
            workers_seen: list[helper.Worker] = []
            orig_worker_cls = helper.Worker

            def make_worker(endpoint, screen_only=False):
                worker = orig_worker_cls(endpoint, screen_only=screen_only)
                workers_seen.append(worker)
                return worker

            def failing_open(_port, *, timeout=0.25, write_timeout=2.0):
                nonlocal attempts
                _ = (timeout, write_timeout)
                attempts += 1
                raise BleError("transient BLE disconnect")

            delays = []
            orig_backoff_delay = BackoffPolicy.delay

            def spy_delay(policy, failures, *, random_value=lambda: 0.5):
                # Deterministic midpoint (random_value=0.5) matches exact 0.25, 0.5, 1.0...
                value = orig_backoff_delay(policy, failures, random_value=lambda: 0.5)
                delays.append((failures, value))
                return value

            def advance_sleep(seconds):
                now["t"] += seconds

            tick_count = 0

            def check_lease(_self):
                nonlocal tick_count
                tick_count += 1
                if (attempts >= 3 and tick_count > 10) or tick_count > 100:
                    raise EndManager()
                return None

            # Wait synchronously for each worker thread to finish failing before next tick
            def synced_sleep(seconds):
                for w in workers_seen:
                    if w.thread.ident is not None:
                        w.thread.join(timeout=1.0)
                advance_sleep(seconds)

            ble_ep = tinytouch_transport.TransportEndpoint(BLE_PORT, DEVICE_ID, "ble", "uuid-1")
            with (
                mock.patch.object(helper, "STATE_DIR", root),
                mock.patch.object(helper, "Worker", side_effect=make_worker),
                mock.patch.object(helper, "comports", return_value=[]),
                mock.patch.object(tinytouch_transport, "list_endpoints", return_value=[ble_ep]),
                mock.patch.object(tinytouch_transport, "open_transport", side_effect=failing_open),
                mock.patch.object(helper, "credentials_exist", return_value=True),
                mock.patch.object(helper, "load_passwords", return_value={0: bytearray(b"pw")}),
                mock.patch.object(helper, "pairing_keychain_get", return_value=bytearray(KEY)),
                mock.patch.object(helper, "load_settings", return_value={"keyboard_layout": "us"}),
                mock.patch.object(helper, "load_state", return_value={"seen_nonces": []}),
                mock.patch.object(helper.LeaseObserver, "active", check_lease),
                mock.patch.object(BackoffPolicy, "delay", spy_delay),
                mock.patch.object(helper.time, "monotonic", side_effect=lambda: now["t"]),
                mock.patch.object(helper.time, "sleep", side_effect=synced_sleep),
                mock.patch.object(helper, "diagnostic") as diag,
            ):
                with self.assertRaises(EndManager):
                    helper._manage_workers({})

            self.assertGreaterEqual(attempts, 3)
            self.assertEqual(delays[:2], [(1, 0.25), (2, 0.5)])
            failed_logs = [
                call.kwargs for call in diag.call_args_list if call.args and call.args[0] == "worker.failed"
            ]
            self.assertGreaterEqual(len(failed_logs), 2)
            self.assertEqual(failed_logs[0]["error_type"], "BleError")
            self.assertEqual(failed_logs[0]["device_id"], DEVICE_ID)


class BleHelperManagerCadenceAndErrorsTests(unittest.TestCase):
    def test_manage_workers_polls_ble_every_2s_and_active_scans_every_15s_when_cached_missing(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "ble-devices.json").write_text(
                json.dumps({"schema": 1, "devices": {DEVICE_ID: {"cb_uuid": "uuid-1", "name": "tinyTouch"}}}),
                encoding="utf-8",
            )
            now = {"t": 0.0}
            ble_calls: list[tuple[float, bool]] = []
            usb_calls: list[float] = []

            def fake_comports():
                usb_calls.append(now["t"])
                return []

            def fake_list_endpoints(*, include_ble=True, active_ble_scan=False):
                self.assertTrue(include_ble)
                ble_calls.append((round(now["t"], 3), active_ble_scan))
                return []

            def fake_sleep(seconds):
                now["t"] += seconds
                if now["t"] > 17.5:
                    raise EndManager()

            with (
                mock.patch.object(helper, "STATE_DIR", root),
                mock.patch.object(helper, "comports", side_effect=fake_comports),
                mock.patch.object(tinytouch_transport, "list_endpoints", side_effect=fake_list_endpoints),
                mock.patch.object(helper.LeaseObserver, "active", return_value=None),
                mock.patch.object(helper.time, "monotonic", side_effect=lambda: now["t"]),
                mock.patch.object(helper.time, "sleep", side_effect=fake_sleep),
                mock.patch.object(helper, "diagnostic"),
            ):
                with self.assertRaises(EndManager):
                    helper._manage_workers({})

            # USB polled every tick (~18 ticks at 1.0s interval)
            self.assertGreaterEqual(len(usb_calls), 17)
            # BLE polled only at 2.0s intervals (t = 0, 2, 4, 6, 8, 10, 12, 14, 16)
            self.assertEqual(
                [t for t, _ in ble_calls],
                [0.0, 2.0, 4.0, 6.0, 8.0, 10.0, 12.0, 14.0, 16.0],
            )
            # Active scan only triggered once >= 15.0s elapsed while cached device disconnected
            active_flags = [flag for _, flag in ble_calls]
            self.assertEqual(active_flags[:-1], [False] * 8)
            self.assertTrue(active_flags[-1])

    def test_manage_workers_skips_active_scan_when_cached_ble_device_is_connected(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "ble-devices.json").write_text(
                json.dumps({"schema": 1, "devices": {DEVICE_ID: {"cb_uuid": "uuid-1", "name": "tinyTouch"}}}),
                encoding="utf-8",
            )
            now = {"t": 0.0}
            ble_calls: list[bool] = []
            fake_worker = mock.Mock()
            fake_worker.endpoint = helper.DeviceEndpoint(DEVICE_ID, BLE_PORT, "ble")
            fake_worker.thread = mock.Mock()
            fake_worker.thread.is_alive.return_value = True

            def fake_list_endpoints(*, include_ble=True, active_ble_scan=False):
                _ = include_ble
                ble_calls.append(active_ble_scan)
                return [tinytouch_transport.TransportEndpoint(BLE_PORT, DEVICE_ID, "ble", "uuid-1")]

            def fake_sleep(seconds):
                now["t"] += seconds
                if now["t"] > 17.5:
                    raise EndManager()

            with (
                mock.patch.object(helper, "STATE_DIR", root),
                mock.patch.object(helper, "comports", return_value=[]),
                mock.patch.object(tinytouch_transport, "list_endpoints", side_effect=fake_list_endpoints),
                mock.patch.object(helper, "credentials_exist", return_value=True),
                mock.patch.object(helper, "Worker", return_value=fake_worker),
                mock.patch.object(helper.LeaseObserver, "active", return_value=None),
                mock.patch.object(helper.time, "monotonic", side_effect=lambda: now["t"]),
                mock.patch.object(helper.time, "sleep", side_effect=fake_sleep),
                mock.patch.object(helper, "diagnostic"),
            ):
                with self.assertRaises(EndManager):
                    helper._manage_workers({})

            self.assertGreaterEqual(len(ble_calls), 8)
            self.assertFalse(any(ble_calls))

    def test_manage_workers_catches_ble_discovery_error_and_keeps_usb_running(self):
        now = {"t": 0.0}
        usb_ports = [SerialPort(USB_PORT, 0x303A, 0x4001, USB_ID, "1-1")]
        usb_worker = mock.Mock()
        usb_worker.endpoint = helper.DeviceEndpoint(USB_ID, USB_PORT, "1-1")
        usb_worker.thread = mock.Mock()
        usb_worker.thread.is_alive.return_value = True

        def fake_sleep(seconds):
            now["t"] += seconds
            if now["t"] > 5.0:
                raise EndManager()

        with (
            mock.patch.object(helper, "comports", return_value=usb_ports),
            mock.patch.object(tinytouch_transport, "list_endpoints", side_effect=BleError("CoreBluetooth hiccup")),
            mock.patch.object(helper, "credentials_exist", return_value=True),
            mock.patch.object(helper, "Worker", return_value=usb_worker),
            mock.patch.object(helper.LeaseObserver, "active", return_value=None),
            mock.patch.object(helper.time, "monotonic", side_effect=lambda: now["t"]),
            mock.patch.object(helper.time, "sleep", side_effect=fake_sleep),
            mock.patch.object(helper, "diagnostic") as diag,
        ):
            with self.assertRaises(EndManager):
                helper._manage_workers({})

        usb_worker.stop.assert_not_called()
        discovery_logs = [
            call for call in diag.call_args_list if call.args and call.args[0] == "ble.discovery_failed"
        ]
        # Throttled: emitted once across multiple 2s BLE poll failures within 30s.
        self.assertEqual(len(discovery_logs), 1)
        self.assertEqual(discovery_logs[0].kwargs.get("level"), "warning")

    def test_ble_status_timeout_raises_ble_error(self):
        clock = {"now": 0.0}
        with (
            mock.patch.object(helper, "REATTACHED_DEVICES", []),
            mock.patch.object(helper.time, "monotonic", side_effect=lambda: clock["now"]),
            mock.patch.object(helper, "diagnostic"),
            mock.patch.object(
                tinytouch_transport,
                "open_transport",
                return_value=PipeBleTransport(clock=clock),
            ),
        ):
            with self.assertRaises(BleError):
                helper.serve_port(BLE_PORT, once=True, screen_only=True)

    def test_run_catches_ble_error_and_retries_single_port_mode(self):
        calls = 0

        def fake_serve(port, once=False):
            nonlocal calls
            self.assertEqual(port, BLE_PORT)
            self.assertTrue(once)
            calls += 1
            if calls == 1:
                raise BleError("transient BLE failure")

        with (
            mock.patch.object(helper, "serve_port", side_effect=fake_serve),
            mock.patch.object(helper.time, "sleep") as sleep,
            mock.patch.object(helper, "diagnostic") as diag,
        ):
            helper.run(BLE_PORT, once=True)

        self.assertEqual(calls, 2)
        sleep.assert_called_once_with(1)
        diag.assert_called_once_with("worker.reconnect", level="warning", error_type="BleError")

    def test_usb_worker_in_ble_mode_switches_to_ble_when_ble_peripheral_present(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            opened_ports: list[str] = []
            ble_connected = threading.Event()
            usb_ports = [SerialPort(USB_PORT, 0x303A, 0x4001, DEVICE_ID, "1-1")]
            ble_devices = [
                BleDeviceInfo(
                    device_id=DEVICE_ID,
                    cb_uuid="11111111-2222-3333-4444-555555555555",
                    name="tinyTouch",
                    connected=True,
                )
            ]

            def fake_open_transport(port: str, *, timeout=0.25, write_timeout=2.0):
                _ = (timeout, write_timeout)
                opened_ports.append(port)

                def on_write(conn: PipeBleTransport, payload: bytes) -> None:
                    if payload == b"STATUS\n":
                        conn.push_rx(b"OK STATUS protocol=6 mode=ble ble=1 ble_connected=yes\r\n")
                        if port == BLE_PORT:
                            ble_connected.set()

                return PipeBleTransport(on_write=on_write)

            tick = 0
            real_sleep = time.sleep

            def fake_sleep(seconds):
                nonlocal tick
                tick += 1
                if ble_connected.is_set() or tick > 50:
                    raise EndManager()
                real_sleep(min(seconds, 0.02))

            with (
                mock.patch.object(helper, "STATE_DIR", root),
                mock.patch.object(helper, "REATTACHED_DEVICES", []),
                mock.patch.object(helper, "comports", return_value=usb_ports),
                mock.patch.object(tinytouch_ble, "discover_ble_devices", return_value=ble_devices),
                mock.patch.object(helper, "open_serial", side_effect=fake_open_transport),
                mock.patch.object(tinytouch_transport, "open_transport", side_effect=fake_open_transport),
                mock.patch.object(helper, "credentials_exist", return_value=True),
                mock.patch.object(helper, "load_passwords", return_value={0: bytearray(b"pw")}),
                mock.patch.object(helper, "pairing_keychain_get", return_value=bytearray(KEY)),
                mock.patch.object(helper, "load_settings", return_value={"keyboard_layout": "us"}),
                mock.patch.object(helper, "load_state", return_value={"seen_nonces": []}),
                mock.patch.object(helper, "screen_state", return_value="UNLOCKED"),
                mock.patch.object(helper.LeaseObserver, "active", return_value=None),
                mock.patch.object(helper.time, "sleep", side_effect=fake_sleep),
                mock.patch.object(helper, "diagnostic") as diag,
            ):
                with self.assertRaises(EndManager):
                    helper._manage_workers({})

            self.assertEqual(opened_ports[:2], [USB_PORT, BLE_PORT])
            self.assertTrue(ble_connected.is_set())
            self.assertFalse(
                any(call.args and call.args[0] == "worker.failed" for call in diag.call_args_list)
            )
            self.assertFalse(
                any(
                    call.args and call.args[0] == "worker.usb_reattach_requested"
                    for call in diag.call_args_list
                )
            )


if __name__ == "__main__":
    unittest.main()
