"""macOS CoreBluetooth/bleak BLE console transport client."""

from __future__ import annotations

import asyncio
import concurrent.futures
import errno
import importlib
import json
import os
import re
import select
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, NamedTuple

try:
    from tinytouch_runtime import atomic_write_json
except ModuleNotFoundError:
    _MACOS_DIR = str(Path(__file__).resolve().parent)
    if _MACOS_DIR not in sys.path:
        sys.path.insert(0, _MACOS_DIR)
    from tinytouch_runtime import atomic_write_json


BLE_CONSOLE_SERVICE_UUID = "74540001-544f-4543-8820-434f4e534f4c"
BLE_CONSOLE_RX_UUID = "74540002-544f-4543-8820-434f4e534f4c"
BLE_CONSOLE_TX_UUID = "74540003-544f-4543-8820-434f4e534f4c"
BLE_DIS_SERIAL_UUID = "00002a25-0000-1000-8000-00805f9b34fb"
BLE_PORT_PREFIX = "ble:"

DEFAULT_BLE_CACHE_PATH = (
    Path.home() / "Library" / "Application Support" / "tinyTouch" / "ble-devices.json"
)
BLE_CACHE_SCHEMA = 1
BLE_MIN_CHUNK_BYTES = 20
BLE_MAX_CHUNK_BYTES = 244
BLE_MAX_RX_BUFFER_BYTES = 1024 * 1024
_SERIAL_PATTERN = re.compile(r"^TT-[0-9A-F]{12}$")

_BLE_LOOP_LOCK = threading.Lock()
_BLE_LOOP_INSTANCE: _BleLoop | None = None
_CACHE_LOCK = threading.Lock()
_CB_DELEGATE_LOCK = threading.Lock()
_CB_DELEGATE_CLASS: Any = None


class BleError(OSError):
    """Base error for macOS BLE transport operations."""


class BleUnavailableError(BleError):
    """Bluetooth is missing, powered off, or the target device is unreachable."""


class BlePermissionError(BleError):
    """macOS denied Bluetooth permission for this process."""


class BleDeviceInfo(NamedTuple):
    """Discovered tinyTouch BLE peripheral metadata."""

    device_id: str
    cb_uuid: str
    name: str
    connected: bool


def _try_import(module_name: str) -> Any:
    try:
        return importlib.import_module(module_name)
    except ImportError:
        return None


def _import_bleak() -> Any:
    try:
        import bleak  # type: ignore[import-not-found]
        return bleak
    except ImportError as exc:
        raise BleUnavailableError(
            "Bluetooth Low Energy support requires the 'bleak' package. "
            "Reinstall tinyTouch or install 'bleak' in its Python environment."
        ) from exc


def _import_core_bluetooth() -> Any:
    try:
        import CoreBluetooth  # type: ignore[import-not-found]
        return CoreBluetooth
    except ImportError as exc:
        raise BleUnavailableError(
            "macOS CoreBluetooth bindings are unavailable. "
            "Reinstall tinyTouch with pyobjc-framework-CoreBluetooth."
        ) from exc


def _parse_device_id(value: str | bytes | bytearray | memoryview) -> str | None:
    if isinstance(value, (bytes, bytearray, memoryview)):
        text = bytes(value).decode("utf-8", errors="replace").rstrip("\x00")
    elif isinstance(value, str):
        text = value
    else:
        return None
    normalized = text.strip()
    if normalized.startswith(BLE_PORT_PREFIX):
        normalized = normalized[len(BLE_PORT_PREFIX) :]
    normalized = normalized.strip().upper()
    if _SERIAL_PATTERN.fullmatch(normalized):
        return normalized
    return None


def _normalize_required_device_id(value: str) -> str:
    parsed = _parse_device_id(value)
    if parsed is None:
        raise ValueError(f"Invalid tinyTouch BLE device ID: {value!r}")
    return parsed


def _read_attr_or_call(obj: Any, name: str) -> Any:
    value = getattr(obj, name, None)
    return value() if callable(value) else value


def _map_ble_error(exc: BaseException, context: str = "BLE operation failed") -> BleError:
    if isinstance(exc, BleError):
        return exc
    message = str(exc)
    lowered = message.lower()
    reason_name = getattr(getattr(exc, "reason", None), "name", "")
    if (isinstance(reason_name, str) and reason_name.startswith("DENIED_")) or any(
        token in lowered
        for token in (
            "unauthorized",
            "not authorized",
            "permission",
            "tcc",
            "denied by the user",
            "access is denied",
            "access is restricted",
        )
    ):
        return BlePermissionError(
            "Bluetooth access is denied for tinyTouch. "
            "Enable Bluetooth permission in System Settings → Privacy & Security → Bluetooth."
        )
    if type(exc).__name__ == "BleakBluetoothNotAvailableError" or any(
        token in lowered
        for token in (
            "powered off",
            "turned off",
            "not powered on",
            "bluetooth is off",
            "cbmanagerstatepoweredoff",
            "unsupported",
            "unavailable",
            "not available",
        )
    ):
        return BleUnavailableError(
            "Bluetooth is turned off or unavailable on this Mac. "
            "Turn on Bluetooth in System Settings → Bluetooth and try again."
        )
    return BleError(f"{context}: {message}" if message else context)


class _BleLoop:
    """Singleton daemon thread running a private asyncio event loop for bleak."""

    def __init__(self) -> None:
        self._loop: asyncio.AbstractEventLoop | None = None
        self._ready = threading.Event()
        self._delegate_lock = threading.Lock()
        self._bleak_delegate_cls: Any = None
        self._bleak_delegate: Any = None
        self._thread = threading.Thread(
            target=self._run_loop,
            name="tinytouch-ble-loop",
            daemon=True,
        )
        self._thread.start()
        self._ready.wait()

    def _run_loop(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        self._ready.set()
        loop.run_forever()

    def get_central_delegate(self, cb_delegate_mod: Any) -> Any:
        """Return a CoreBluetooth CentralManagerDelegate owned by the BLE loop thread."""
        delegate_cls = getattr(cb_delegate_mod, "CentralManagerDelegate", None)
        with self._delegate_lock:
            if (
                self._bleak_delegate is not None
                and delegate_cls is not None
                and self._bleak_delegate_cls is delegate_cls
            ):
                return self._bleak_delegate
            getter = getattr(cb_delegate_mod, "get_central_manager_delegate", None)
            if callable(getter):
                delegate = getter()
            elif delegate_cls is not None and hasattr(delegate_cls, "alloc"):
                delegate = delegate_cls.alloc().init()
            elif delegate_cls is not None:
                delegate = delegate_cls()
            else:
                delegate = None
            if delegate is not None:
                self._bleak_delegate_cls = delegate_cls
                self._bleak_delegate = delegate
            return delegate

    def reset_central_delegate(self, delegate: Any) -> None:
        with self._delegate_lock:
            if self._bleak_delegate is delegate:
                self._bleak_delegate = None
                self._bleak_delegate_cls = None

    def run(self, coro: Any, timeout: float | None = None) -> Any:
        if threading.current_thread() is self._thread:
            coro.close()
            raise RuntimeError("Cannot blockingly await BLE coroutine on the BLE loop thread.")
        assert self._loop is not None
        try:
            future = asyncio.run_coroutine_threadsafe(coro, self._loop)
        except BaseException:
            coro.close()
            raise
        try:
            return future.result(timeout=timeout)
        except concurrent.futures.TimeoutError as exc:
            future.cancel()
            raise TimeoutError("BLE operation timed out.") from exc


def _get_ble_loop() -> _BleLoop:
    global _BLE_LOOP_INSTANCE
    with _BLE_LOOP_LOCK:
        if _BLE_LOOP_INSTANCE is None:
            _BLE_LOOP_INSTANCE = _BleLoop()
        return _BLE_LOOP_INSTANCE


def _get_cb_delegate_class() -> Any:
    global _CB_DELEGATE_CLASS
    with _CB_DELEGATE_LOCK:
        if _CB_DELEGATE_CLASS is not None:
            return _CB_DELEGATE_CLASS
        foundation = _try_import("Foundation")
        objc = _try_import("objc")
        nsobject = getattr(foundation, "NSObject", None) if foundation is not None else None
        if nsobject is None or objc is None or not isinstance(nsobject, type):
            return None

        class _TinyTouchCentralDelegate(nsobject):  # type: ignore[misc,valid-type]
            def init(self) -> Any:
                self = objc.super(_TinyTouchCentralDelegate, self).init()
                if self is None:
                    return None
                self.ready_event = threading.Event()
                return self

            def centralManagerDidUpdateState_(self, _central: Any) -> None:
                self.ready_event.set()

        _CB_DELEGATE_CLASS = _TinyTouchCentralDelegate
        return _CB_DELEGATE_CLASS


def _pump_runloop(seconds: float) -> None:
    foundation = _try_import("Foundation")
    if foundation is None:
        time.sleep(seconds)
        return
    run_loop_cls = getattr(foundation, "NSRunLoop", None)
    ns_date_cls = getattr(foundation, "NSDate", None)
    if run_loop_cls is None or ns_date_cls is None:
        time.sleep(seconds)
        return
    run_loop_cls.currentRunLoop().runUntilDate_(ns_date_cls.dateWithTimeIntervalSinceNow_(seconds))


def _check_cb_manager_state(CoreBluetooth: Any, state: Any) -> None:
    state_unsupported = getattr(CoreBluetooth, "CBManagerStateUnsupported", 2)
    state_unauthorized = getattr(CoreBluetooth, "CBManagerStateUnauthorized", 3)
    state_powered_off = getattr(CoreBluetooth, "CBManagerStatePoweredOff", 4)
    state_powered_on = getattr(CoreBluetooth, "CBManagerStatePoweredOn", 5)

    if state == state_powered_on:
        return
    if state == state_powered_off:
        raise BleUnavailableError(
            "Bluetooth is turned off on this Mac. "
            "Turn on Bluetooth in System Settings → Bluetooth and try again."
        )
    if state == state_unauthorized:
        raise BlePermissionError(
            "Bluetooth access is denied for tinyTouch. "
            "Enable Bluetooth permission in System Settings → Privacy & Security → Bluetooth."
        )
    if state == state_unsupported:
        raise BleUnavailableError("This Mac does not support Bluetooth Low Energy.")
    raise BleUnavailableError(
        "macOS Bluetooth is unavailable or still initializing. "
        "Ensure Bluetooth is turned on in System Settings → Bluetooth and try again."
    )


def _open_central_manager(CoreBluetooth: Any) -> tuple[Any, Any]:
    delegate_cls = _get_cb_delegate_class()
    delegate = delegate_cls.alloc().init() if delegate_cls is not None else None
    dispatch_mod = _try_import("dispatch")
    queue = None
    if dispatch_mod is not None and hasattr(dispatch_mod, "dispatch_queue_create"):
        serial_attr = getattr(dispatch_mod, "DISPATCH_QUEUE_SERIAL", None)
        queue = dispatch_mod.dispatch_queue_create(b"com.tinytouch.ble.cb", serial_attr)

    cb_cls = CoreBluetooth.CBCentralManager
    alloc_obj = cb_cls.alloc() if hasattr(cb_cls, "alloc") else cb_cls()
    power_alert_key = getattr(CoreBluetooth, "CBCentralManagerOptionShowPowerAlertKey", None)
    options = {power_alert_key: False} if isinstance(power_alert_key, str) else None

    if hasattr(alloc_obj, "initWithDelegate_queue_options_"):
        manager = alloc_obj.initWithDelegate_queue_options_(delegate, queue, options)
    elif hasattr(alloc_obj, "initWithDelegate_queue_"):
        manager = alloc_obj.initWithDelegate_queue_(delegate, queue)
    else:
        manager = alloc_obj

    state_unknown = getattr(CoreBluetooth, "CBManagerStateUnknown", 0)
    state_resetting = getattr(CoreBluetooth, "CBManagerStateResetting", 1)
    state = _read_attr_or_call(manager, "state")
    deadline = time.monotonic() + 2.0
    while state in (state_unknown, state_resetting) and time.monotonic() < deadline:
        if queue is None:
            _pump_runloop(0.05)
        elif delegate is not None:
            delegate.ready_event.wait(timeout=0.05)
            delegate.ready_event.clear()
        else:
            time.sleep(0.05)
        state = _read_attr_or_call(manager, "state")

    try:
        _check_cb_manager_state(CoreBluetooth, state)
    except BaseException:
        if hasattr(manager, "setDelegate_"):
            manager.setDelegate_(None)
        raise
    return manager, delegate


def _extract_cb_peripheral(peripheral: Any, connected_state: int) -> tuple[str, str, bool] | None:
    identifier = _read_attr_or_call(peripheral, "identifier")
    if identifier is not None and hasattr(identifier, "UUIDString"):
        cb_uuid = str(_read_attr_or_call(identifier, "UUIDString") or "").strip()
    elif identifier is not None:
        cb_uuid = str(identifier).strip()
    else:
        cb_uuid = str(getattr(peripheral, "address", "") or "").strip()
    if not cb_uuid:
        return None
    name = str(_read_attr_or_call(peripheral, "name") or "tinyTouch").strip() or "tinyTouch"
    state = _read_attr_or_call(peripheral, "state")
    return cb_uuid, name, state == connected_state


def _collect_cb_peripherals(cb_mod: Any, peripherals: Any) -> list[tuple[str, str, bool]]:
    connected_state = getattr(cb_mod, "CBPeripheralStateConnected", 2)
    found: list[tuple[str, str, bool]] = []
    for peripheral in peripherals or []:
        extracted = _extract_cb_peripheral(peripheral, connected_state)
        if extracted is not None:
            found.append(extracted)
    return found


def _run_with_central_manager(
    cb_mod: Any,
    manager: Any,
    fn: Callable[[Any], Any],
) -> Any:
    owned_manager = manager is None
    delegate = None
    if owned_manager:
        manager, delegate = _open_central_manager(cb_mod)
    try:
        return fn(manager)
    finally:
        if owned_manager and hasattr(manager, "setDelegate_"):
            manager.setDelegate_(None)
        _ = delegate


def _build_cbuuid(cb_mod: Any, uuid_str: str) -> Any:
    cbuuid_cls = getattr(cb_mod, "CBUUID", None)
    if cbuuid_cls is not None and hasattr(cbuuid_cls, "UUIDWithString_"):
        return cbuuid_cls.UUIDWithString_(uuid_str)
    return uuid_str


def _build_nsuuid_list(uuids: list[str]) -> list[Any]:
    foundation = _try_import("Foundation")
    nsuuid_cls = getattr(foundation, "NSUUID", None) if foundation is not None else None
    if nsuuid_cls is not None and hasattr(nsuuid_cls, "alloc"):
        return [
            nsuuid
            for raw in uuids
            if (nsuuid := nsuuid_cls.alloc().initWithUUIDString_(raw)) is not None
        ]
    return list(uuids)


def _retrieve_connected_cb_uuids(
    service_uuid: str,
    *,
    manager: Any = None,
    CoreBluetooth: Any = None,
) -> list[tuple[str, str]]:
    """Return (cb_uuid, name) pairs for peripherals already connected to macOS."""
    cb_mod = CoreBluetooth if CoreBluetooth is not None else _import_core_bluetooth()

    def _query(active_manager: Any) -> list[tuple[str, str]]:
        svc_uuid = _build_cbuuid(cb_mod, service_uuid)
        peripherals = active_manager.retrieveConnectedPeripheralsWithServices_([svc_uuid])
        return [(cb_uuid, name) for cb_uuid, name, _ in _collect_cb_peripherals(cb_mod, peripherals)]

    return _run_with_central_manager(cb_mod, manager, _query)


def _retrieve_cached_cb_uuids(
    uuids: list[str],
    *,
    manager: Any = None,
    CoreBluetooth: Any = None,
) -> list[tuple[str, str, bool]]:
    """Return (cb_uuid, name, is_connected) tuples for known cached CoreBluetooth UUIDs."""
    cb_mod = CoreBluetooth if CoreBluetooth is not None else _import_core_bluetooth()

    def _query(active_manager: Any) -> list[tuple[str, str, bool]]:
        if not uuids:
            return []
        identifiers = _build_nsuuid_list(uuids)
        if not identifiers:
            return []
        peripherals = active_manager.retrievePeripheralsWithIdentifiers_(identifiers)
        return _collect_cb_peripherals(cb_mod, peripherals)

    return _run_with_central_manager(cb_mod, manager, _query)


async def _async_resolve_bleak_target(
    cb_uuid: str,
    *,
    name: str = "tinyTouch",
    service_uuid: str = BLE_CONSOLE_SERVICE_UUID,
    ble_device: Any = None,
) -> Any:
    """Resolve a CoreBluetooth UUID to a BLEDevice backed by CentralManagerDelegate.

    bleak's macOS backend performs an active advertisement scan when given a
    plain string address, which fails for already-connected non-advertising
    BLE HID keyboards. Wrapping the retrieved CBPeripheral + delegate inside
    BLEDevice.details bypasses scanning.
    """
    if ble_device is not None:
        return ble_device

    cb_delegate_mod = _try_import("bleak.backends.corebluetooth.CentralManagerDelegate")
    device_mod = _try_import("bleak.backends.device")
    cb_mod = _try_import("CoreBluetooth")
    ble_device_cls = getattr(device_mod, "BLEDevice", None) if device_mod is not None else None
    if cb_delegate_mod is None or ble_device_cls is None or cb_mod is None:
        return cb_uuid

    loop = _get_ble_loop()
    delegate = loop.get_central_delegate(cb_delegate_mod)
    if delegate is None:
        return cb_uuid

    wait_fn = getattr(delegate, "wait_until_ready", None)
    if callable(wait_fn):
        try:
            await wait_fn()
        except Exception as exc:
            loop.reset_central_delegate(delegate)
            raise _map_ble_error(exc, "CoreBluetooth central manager unavailable") from exc

    central_manager = getattr(delegate, "central_manager", None)
    if central_manager is None:
        return cb_uuid

    state_unknown = getattr(cb_mod, "CBManagerStateUnknown", 0)
    state_resetting = getattr(cb_mod, "CBManagerStateResetting", 1)
    state = _read_attr_or_call(central_manager, "state")
    deadline = time.monotonic() + 2.0
    while state in (state_unknown, state_resetting) and time.monotonic() < deadline:
        await asyncio.sleep(0.05)
        state = _read_attr_or_call(central_manager, "state")
    _check_cb_manager_state(cb_mod, state)

    target_lower = cb_uuid.lower()
    connected_state = getattr(cb_mod, "CBPeripheralStateConnected", 2)

    def _find_matching(peripherals: Any) -> Any:
        for peripheral in peripherals or []:
            extracted = _extract_cb_peripheral(peripheral, connected_state)
            if extracted is not None and extracted[0].lower() == target_lower:
                return ble_device_cls(
                    address=extracted[0],
                    name=extracted[1] or name,
                    details=(peripheral, delegate),
                )
        return None

    identifiers = _build_nsuuid_list([cb_uuid])
    if identifiers:
        matched = _find_matching(central_manager.retrievePeripheralsWithIdentifiers_(identifiers))
        if matched is not None:
            return matched

    svc_uuid = _build_cbuuid(cb_mod, service_uuid)
    matched = _find_matching(central_manager.retrieveConnectedPeripheralsWithServices_([svc_uuid]))
    if matched is not None:
        return matched

    return cb_uuid


def _resolve_bleak_target(
    cb_uuid: str,
    *,
    name: str = "tinyTouch",
    service_uuid: str = BLE_CONSOLE_SERVICE_UUID,
    ble_device: Any = None,
    timeout: float = 5.0,
) -> Any:
    if ble_device is not None:
        return ble_device
    if hasattr(cb_uuid, "details") and getattr(cb_uuid, "details", None) is not None:
        return cb_uuid
    try:
        return _get_ble_loop().run(
            _async_resolve_bleak_target(
                str(cb_uuid),
                name=name,
                service_uuid=service_uuid,
                ble_device=ble_device,
            ),
            timeout=timeout,
        )
    except TimeoutError as exc:
        raise BleUnavailableError("Timed out resolving tinyTouch over BLE.") from exc


def _resolve_cache_path(cache_path: Path | None) -> Path:
    return cache_path if cache_path is not None else DEFAULT_BLE_CACHE_PATH


def _load_cache_locked(path: Path) -> dict[str, dict[str, Any]]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, OSError, UnicodeError, json.JSONDecodeError):
        return {}
    if not isinstance(raw, dict):
        return {}
    entries = raw.get("devices") if isinstance(raw.get("devices"), dict) else raw
    if not isinstance(entries, dict):
        return {}
    devices: dict[str, dict[str, Any]] = {}
    for key, value in entries.items():
        if key == "schema":
            continue
        device_id = _parse_device_id(str(key))
        if device_id is None:
            continue
        if isinstance(value, str) and value.strip():
            devices[device_id] = {"cb_uuid": value.strip(), "name": "tinyTouch"}
        elif isinstance(value, dict):
            cb_uuid = value.get("cb_uuid")
            if isinstance(cb_uuid, str) and cb_uuid.strip():
                entry: dict[str, Any] = {
                    "cb_uuid": cb_uuid.strip(),
                    "name": str(value.get("name") or "tinyTouch").strip() or "tinyTouch",
                }
                if isinstance(value.get("updated_at"), (int, float)):
                    entry["updated_at"] = float(value["updated_at"])
                devices[device_id] = entry
    return devices


def _save_cache_locked(path: Path, devices: dict[str, dict[str, Any]]) -> None:
    atomic_write_json(path, {"schema": BLE_CACHE_SCHEMA, "devices": devices}, mode=0o600)


def remember_ble_device(
    device_id: str,
    cb_uuid: str,
    cache_path: Path | None = None,
    *,
    name: str = "tinyTouch",
) -> None:
    """Persist a validated TT-<MAC> to CoreBluetooth UUID mapping atomically."""
    normalized_id = _normalize_required_device_id(device_id)
    cleaned_uuid = cb_uuid.strip()
    if not cleaned_uuid:
        raise ValueError("CoreBluetooth UUID must not be empty.")
    cleaned_name = name.strip() or "tinyTouch"
    resolved_path = _resolve_cache_path(cache_path)
    with _CACHE_LOCK:
        devices = _load_cache_locked(resolved_path)
        devices[normalized_id] = {
            "cb_uuid": cleaned_uuid,
            "name": cleaned_name,
            "updated_at": round(time.time(), 3),
        }
        _save_cache_locked(resolved_path, devices)


def forget_ble_device(device_id: str, cache_path: Path | None = None) -> None:
    """Remove a cached BLE device mapping if present."""
    normalized_id = _normalize_required_device_id(device_id)
    resolved_path = _resolve_cache_path(cache_path)
    with _CACHE_LOCK:
        if not resolved_path.exists():
            return
        devices = _load_cache_locked(resolved_path)
        if normalized_id in devices:
            devices.pop(normalized_id, None)
            _save_cache_locked(resolved_path, devices)


def _cached_cb_uuid(device_id: str, cache_path: Path | None = None) -> str | None:
    resolved_path = _resolve_cache_path(cache_path)
    with _CACHE_LOCK:
        entry = _load_cache_locked(resolved_path).get(device_id)
        return str(entry["cb_uuid"]) if entry else None


async def _async_read_dis_serial(bleak: Any, target: Any, timeout: float) -> str | None:
    client = bleak.BleakClient(target)
    try:
        await asyncio.wait_for(client.connect(), timeout=timeout)
        raw_serial = await asyncio.wait_for(
            client.read_gatt_char(BLE_DIS_SERIAL_UUID), timeout=timeout
        )
        return _parse_device_id(raw_serial)
    finally:
        try:
            await asyncio.wait_for(client.disconnect(), timeout=3.0)
        except Exception:
            pass


async def _async_safe_disconnect(client: Any) -> None:
    try:
        await client.stop_notify(BLE_CONSOLE_TX_UUID)
    except Exception:
        pass
    try:
        await client.disconnect()
    except Exception:
        pass


def discover_ble_devices(
    *,
    active_scan: bool = True,
    timeout: float = 2.5,
    cache_path: Path | None = None,
) -> list[BleDeviceInfo]:
    """Discover connected, cached-connected, and advertising tinyTouch BLE peripherals."""
    CoreBluetooth = _import_core_bluetooth()
    resolved_path = _resolve_cache_path(cache_path)

    with _CACHE_LOCK:
        cached_devices = _load_cache_locked(resolved_path)
    uuid_to_cached_id = {
        entry["cb_uuid"].lower(): (dev_id, entry["cb_uuid"], entry["name"])
        for dev_id, entry in cached_devices.items()
    }

    manager, delegate = _open_central_manager(CoreBluetooth)
    try:
        connected_entries = _retrieve_connected_cb_uuids(
            BLE_CONSOLE_SERVICE_UUID, manager=manager, CoreBluetooth=CoreBluetooth
        )
        cached_uuids = [entry["cb_uuid"] for entry in cached_devices.values()]
        cached_entries = _retrieve_cached_cb_uuids(
            cached_uuids, manager=manager, CoreBluetooth=CoreBluetooth
        )
    finally:
        if hasattr(manager, "setDelegate_"):
            manager.setDelegate_(None)
        _ = delegate

    bleak = _import_bleak()
    loop = _get_ble_loop()

    # Keyed by lowercase cb_uuid -> {cb_uuid, name, connected, ble_device}
    candidates: dict[str, dict[str, Any]] = {}

    for cb_uuid, name in connected_entries:
        candidates[cb_uuid.lower()] = {
            "cb_uuid": cb_uuid,
            "name": name,
            "connected": True,
            "ble_device": None,
        }

    for cb_uuid, name, is_connected in cached_entries:
        if not is_connected:
            continue
        key = cb_uuid.lower()
        existing = candidates.get(key)
        if existing is None:
            candidates[key] = {
                "cb_uuid": cb_uuid,
                "name": name,
                "connected": True,
                "ble_device": None,
            }
        else:
            existing["connected"] = True

    if active_scan:
        try:
            scanned = loop.run(
                bleak.BleakScanner.discover(
                    timeout=timeout, service_uuids=[BLE_CONSOLE_SERVICE_UUID]
                ),
                timeout=max(timeout + 5.0, 5.0),
            )
        except TimeoutError as exc:
            raise BleError("Timed out scanning for tinyTouch BLE devices.") from exc
        except Exception as exc:
            raise _map_ble_error(exc, "BLE scan failed") from exc

        for device in scanned or []:
            cb_uuid = str(getattr(device, "address", "") or "").strip()
            if not cb_uuid:
                continue
            name = str(getattr(device, "name", None) or "tinyTouch").strip() or "tinyTouch"
            key = cb_uuid.lower()
            existing = candidates.get(key)
            if existing is None:
                candidates[key] = {
                    "cb_uuid": cb_uuid,
                    "name": name,
                    "connected": False,
                    "ble_device": device,
                }
            else:
                existing["ble_device"] = device
                if name != "tinyTouch":
                    existing["name"] = name

    by_device_id: dict[str, BleDeviceInfo] = {}
    cache_updates: dict[str, tuple[str, str]] = {}
    probe_timeout = min(max(timeout, 3.0), 8.0)

    for key, candidate in candidates.items():
        cached_match = uuid_to_cached_id.get(key)
        if cached_match is not None:
            device_id, _, _ = cached_match
        else:
            try:
                target = (
                    candidate["ble_device"]
                    if candidate["ble_device"] is not None
                    else _resolve_bleak_target(
                        candidate["cb_uuid"],
                        name=candidate["name"],
                        timeout=probe_timeout,
                    )
                )
                device_id = loop.run(
                    _async_read_dis_serial(bleak, target, probe_timeout),
                    timeout=probe_timeout + 3.0,
                )
            except TimeoutError:
                continue
            except Exception as exc:
                mapped = _map_ble_error(exc, "Failed to inspect BLE device")
                if isinstance(mapped, BlePermissionError) or (
                    isinstance(mapped, BleUnavailableError)
                    and any(
                        tok in str(mapped).lower()
                        for tok in ("turned off", "powered off", "not powered on", "unsupported")
                    )
                ):
                    raise mapped from exc
                continue
            if device_id is None:
                continue
            cache_updates[device_id] = (candidate["cb_uuid"], candidate["name"])

        info = BleDeviceInfo(
            device_id=device_id,
            cb_uuid=candidate["cb_uuid"],
            name=candidate["name"],
            connected=bool(candidate["connected"]),
        )
        existing_info = by_device_id.get(device_id)
        if existing_info is None or (info.connected and not existing_info.connected):
            by_device_id[device_id] = info

    if cache_updates:
        with _CACHE_LOCK:
            latest_cache = _load_cache_locked(resolved_path)
            changed = False
            now = round(time.time(), 3)
            for device_id, (cb_uuid, name) in cache_updates.items():
                existing_entry = latest_cache.get(device_id)
                if (
                    existing_entry is None
                    or existing_entry.get("cb_uuid") != cb_uuid
                    or existing_entry.get("name") != name
                ):
                    latest_cache[device_id] = {
                        "cb_uuid": cb_uuid,
                        "name": name,
                        "updated_at": now,
                    }
                    changed = True
            if changed:
                _save_cache_locked(resolved_path, latest_cache)

    return sorted(by_device_id.values(), key=lambda item: (item.device_id, item.cb_uuid))


class BleConsoleConnection:
    """Synchronous file-like wrapper around the tinyTouch BLE GATT console."""

    def __init__(
        self,
        target: str | BleDeviceInfo | Any,
        *,
        device_id: str | None = None,
        timeout: float = 0.25,
        write_timeout: float = 2.0,
        connect_timeout: float = 10.0,
        cache_path: Path | None = None,
    ) -> None:
        self.timeout = float(timeout)
        self.write_timeout = float(write_timeout)
        self._connect_timeout = float(connect_timeout)
        self._cache_path = cache_path
        self._rx_lock = threading.Lock()
        self._waiter_cond = threading.Condition(self._rx_lock)
        self._write_lock = threading.Lock()
        self._rx_buf = bytearray()
        self._closed = False
        self._disconnected = False
        self._connected = False
        self._waiters = 0
        self._client: Any = None
        self.device_id = ""
        self.port = ""

        wake_r, wake_w = os.pipe()
        os.set_blocking(wake_r, False)
        os.set_blocking(wake_w, False)
        self._wake_r: int | None = wake_r
        self._wake_w: int | None = wake_w

        try:
            bleak = _import_bleak()
            self._open_target(bleak, target, device_id=device_id)
        except BaseException:
            self.close()
            raise

    def _open_target(self, bleak: Any, target: Any, *, device_id: str | None) -> None:
        expected_id: str | None = _normalize_required_device_id(device_id) if device_id else None
        if isinstance(target, BleDeviceInfo):
            expected_id = expected_id or _normalize_required_device_id(target.device_id)
            resolved = _resolve_bleak_target(
                target.cb_uuid, name=target.name, timeout=self._connect_timeout
            )
            self._connect_and_subscribe(bleak, resolved, expected_id)
            return

        if isinstance(target, str):
            parsed = _parse_device_id(target)
            if parsed is not None:
                expected_id = expected_id or parsed
                cached_uuid = _cached_cb_uuid(expected_id, cache_path=self._cache_path)
                cached_error: BaseException | None = None
                if cached_uuid is not None:
                    try:
                        resolved_cached = _resolve_bleak_target(
                            cached_uuid, timeout=self._connect_timeout
                        )
                        self._connect_and_subscribe(bleak, resolved_cached, expected_id)
                        return
                    except BlePermissionError:
                        raise
                    except BleUnavailableError as exc:
                        lowered = str(exc).lower()
                        if any(
                            tok in lowered
                            for tok in ("turned off", "powered off", "not powered on", "unsupported")
                        ):
                            raise
                        cached_error = exc
                    except (BleError, TimeoutError) as exc:
                        cached_error = exc

                discovered = discover_ble_devices(
                    active_scan=True,
                    timeout=min(self._connect_timeout, 5.0),
                    cache_path=self._cache_path,
                )
                match = next((item for item in discovered if item.device_id == expected_id), None)
                if match is None:
                    if cached_error is not None:
                        raise cached_error
                    raise BleUnavailableError(
                        f"tinyTouch BLE device {expected_id} is not connected or advertising."
                    )
                resolved_match = _resolve_bleak_target(
                    match.cb_uuid, name=match.name, timeout=self._connect_timeout
                )
                self._connect_and_subscribe(bleak, resolved_match, expected_id)
                return

            resolved_raw = _resolve_bleak_target(target, timeout=self._connect_timeout)
            self._connect_and_subscribe(bleak, resolved_raw, expected_id)
            return

        self._connect_and_subscribe(bleak, target, expected_id)

    def _connect_and_subscribe(
        self, bleak: Any, connect_target: Any, expected_id: str | None
    ) -> None:
        loop = _get_ble_loop()
        try:
            actual_id, client = loop.run(
                self._async_connect(bleak, connect_target, expected_id),
                timeout=self._connect_timeout,
            )
        except TimeoutError as exc:
            raise BleUnavailableError("Timed out connecting to tinyTouch over BLE.") from exc
        except BleError:
            raise
        except Exception as exc:
            raise _map_ble_error(exc, "Could not connect to tinyTouch over BLE") from exc

        self._client = client
        self._connected = True
        self.device_id = actual_id
        self.port = f"{BLE_PORT_PREFIX}{actual_id}"

    async def _async_connect(
        self, bleak: Any, connect_target: Any, expected_id: str | None
    ) -> tuple[str, Any]:
        client = bleak.BleakClient(connect_target, disconnected_callback=self._on_disconnected)
        await client.connect()
        try:
            raw_serial = await client.read_gatt_char(BLE_DIS_SERIAL_UUID)
            actual_id = _parse_device_id(raw_serial)
            if actual_id is None:
                raise BleError(
                    "Connected BLE peripheral did not report a valid tinyTouch serial number."
                )
            if expected_id is not None and actual_id != expected_id:
                raise BleError(
                    f"Connected BLE peripheral serial {actual_id} does not match expected {expected_id}."
                )
            await client.start_notify(BLE_CONSOLE_TX_UUID, self._on_tx_notification)
            return actual_id, client
        except BaseException:
            await _async_safe_disconnect(client)
            raise

    def _signal_wakeup_locked(self) -> None:
        if self._wake_w is None:
            return
        try:
            os.write(self._wake_w, b"\x01")
        except OSError as exc:
            if exc.errno not in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EBADF, errno.EPIPE):
                raise

    def _drain_wakeup_locked(self) -> None:
        if self._wake_r is None:
            return
        while True:
            try:
                chunk = os.read(self._wake_r, 4096)
                if not chunk:
                    break
            except OSError as exc:
                if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EBADF):
                    break
                raise

    def _on_tx_notification(self, _sender: Any, data: bytearray | bytes) -> None:
        if not data:
            return
        with self._rx_lock:
            if self._closed:
                return
            available_space = BLE_MAX_RX_BUFFER_BYTES - len(self._rx_buf)
            if available_space <= 0:
                return
            self._rx_buf.extend(bytes(data[:available_space]))
            self._signal_wakeup_locked()

    def _on_disconnected(self, _client: Any = None) -> None:
        with self._rx_lock:
            if self._disconnected:
                return
            self._disconnected = True
            self._signal_wakeup_locked()

    @property
    def is_open(self) -> bool:
        with self._rx_lock:
            client = self._client
            if self._closed or self._disconnected or not self._connected or client is None:
                return False
        return getattr(client, "is_connected", True) is not False

    @property
    def in_waiting(self) -> int:
        with self._rx_lock:
            return len(self._rx_buf)

    def fileno(self) -> int:
        with self._rx_lock:
            if self._wake_r is None:
                raise BleError("BLE console connection is closed.")
            return self._wake_r

    def _chunk_size(self, client: Any) -> int:
        raw_mtu = getattr(client, "mtu_size", 23)
        mtu = int(raw_mtu) if isinstance(raw_mtu, int) and raw_mtu >= 23 else 23
        return max(BLE_MIN_CHUNK_BYTES, min(mtu - 3, BLE_MAX_CHUNK_BYTES))

    def write(self, data: bytes | bytearray | memoryview) -> int:
        payload = bytes(data)
        with self._write_lock:
            with self._rx_lock:
                client = self._client
                open_now = (
                    client is not None
                    and not self._closed
                    and not self._disconnected
                    and self._connected
                    and getattr(client, "is_connected", True) is not False
                )
            if not open_now or client is None:
                raise BleError("BLE connection is closed.")
            if not payload:
                return 0
            chunk_size = self._chunk_size(client)
            chunks = [
                payload[offset : offset + chunk_size]
                for offset in range(0, len(payload), chunk_size)
            ]
            timeout = self.write_timeout if self.write_timeout and self.write_timeout > 0 else None
            try:
                _get_ble_loop().run(self._async_write_chunks(client, chunks), timeout=timeout)
            except TimeoutError:
                raise
            except Exception as exc:
                raise _map_ble_error(exc, "BLE GATT write failed") from exc
            return len(payload)

    async def _async_write_chunks(self, client: Any, chunks: list[bytes]) -> None:
        total = len(chunks)
        for index, chunk in enumerate(chunks):
            use_response = (index == total - 1) or ((index + 1) % 4 == 0)
            await client.write_gatt_char(BLE_CONSOLE_RX_UUID, chunk, response=use_response)

    def _read_loop(self, extractor: Callable[[], bytes | None]) -> bytes:
        deadline = None if self.timeout is None or self.timeout < 0 else time.monotonic() + self.timeout
        while True:
            with self._rx_lock:
                if self._closed:
                    raise BleError("BLE console connection is closed.")
                chunk = extractor()
                if chunk is not None:
                    if not self._rx_buf and not self._disconnected and not self._closed:
                        self._drain_wakeup_locked()
                    return chunk
                if self._disconnected:
                    if self._rx_buf:
                        leftover = bytes(self._rx_buf)
                        self._rx_buf.clear()
                        return leftover
                    raise BleError("BLE device disconnected.")
                if deadline is not None:
                    remaining: float | None = deadline - time.monotonic()
                    if remaining <= 0:
                        if self._rx_buf:
                            self._signal_wakeup_locked()
                        return b""
                else:
                    remaining = None
                self._drain_wakeup_locked()
                wake_r = self._wake_r
                if wake_r is None:
                    raise BleError("BLE console connection is closed.")
                self._waiters += 1

            try:
                select.select([wake_r], [], [], remaining)
            finally:
                with self._rx_lock:
                    self._waiters -= 1
                    self._waiter_cond.notify_all()

    def readline(self, size: int = -1) -> bytes:
        def _extract_line() -> bytes | None:
            search_limit = len(self._rx_buf) if size < 0 else min(len(self._rx_buf), size)
            newline_index = self._rx_buf.find(b"\n", 0, search_limit)
            if newline_index != -1:
                end = newline_index + 1
                line = bytes(self._rx_buf[:end])
                del self._rx_buf[:end]
                return line
            if size >= 0 and len(self._rx_buf) >= size:
                line = bytes(self._rx_buf[:size])
                del self._rx_buf[:size]
                return line
            return None

        return self._read_loop(_extract_line)

    def read_available(self) -> bytes:
        def _extract_all() -> bytes | None:
            if not self._rx_buf:
                return None
            data = bytes(self._rx_buf)
            self._rx_buf.clear()
            return data

        return self._read_loop(_extract_all)

    def read(self, size: int = 1) -> bytes:
        if size <= 0:
            return b""

        def _extract_up_to() -> bytes | None:
            if not self._rx_buf:
                return None
            count = min(size, len(self._rx_buf))
            data = bytes(self._rx_buf[:count])
            del self._rx_buf[:count]
            return data

        return self._read_loop(_extract_up_to)

    def reset_input_buffer(self) -> None:
        with self._rx_lock:
            if self._closed:
                raise BleError("BLE console connection is closed.")
            self._rx_buf.clear()
            if not self._disconnected:
                self._drain_wakeup_locked()

    def reset_output_buffer(self) -> None:
        with self._rx_lock:
            if self._closed:
                raise BleError("BLE console connection is closed.")

    def flush(self) -> None:
        return None

    def close(self) -> None:
        with self._rx_lock:
            already_closed = self._closed
            self._closed = True
            self._connected = False
            self._signal_wakeup_locked()
            deadline = time.monotonic() + 0.5
            while self._waiters > 0:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._waiter_cond.wait(timeout=remaining)
            wake_r, self._wake_r = self._wake_r, None
            wake_w, self._wake_w = self._wake_w, None
            client, self._client = self._client, None

        for fd in (wake_r, wake_w):
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass

        if not already_closed and client is not None:
            try:
                _get_ble_loop().run(_async_safe_disconnect(client), timeout=5.0)
            except Exception:
                pass

    def __enter__(self) -> BleConsoleConnection:
        return self

    def __exit__(self, _exc_type: Any, _exc: Any, _tb: Any) -> None:
        self.close()

    def __del__(self) -> None:
        wake_r = getattr(self, "_wake_r", None)
        wake_w = getattr(self, "_wake_w", None)
        self._wake_r = None
        self._wake_w = None
        for fd in (wake_r, wake_w):
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
