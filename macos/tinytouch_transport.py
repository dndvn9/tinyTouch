"""Unified USB serial and BLE console transport abstraction for macOS."""

from __future__ import annotations

import importlib
import re
import sys
from pathlib import Path
from typing import Any, NamedTuple

_BLE_PREFIX = "ble:"
_USB_VID = 0x303A
_USB_PID = 0x4001
_USB_SERIAL_PATTERN = re.compile(r"TT-[0-9A-Fa-f]{12}")
_BLE_SERIAL_PATTERN = re.compile(r"TT-[0-9A-F]{12}")
_MACOS_DIR = str(Path(__file__).resolve().parent)


class TransportEndpoint(NamedTuple):
    """Discovered tinyTouch transport endpoint (USB serial or BLE GATT)."""

    port: str
    device_id: str
    transport: str
    cb_uuid: str | None = None


def _import_sibling(module_name: str) -> Any:
    try:
        return importlib.import_module(module_name)
    except ModuleNotFoundError:
        if module_name in sys.modules:
            raise
        if _MACOS_DIR not in sys.path:
            sys.path.insert(0, _MACOS_DIR)
        return importlib.import_module(module_name)


def is_ble_port(port: str) -> bool:
    """Return True if the given port selector targets a BLE transport."""
    return isinstance(port, str) and port.strip().lower().startswith(_BLE_PREFIX)


def ble_device_id_from_port(port: str) -> str:
    """Extract and validate a normalized uppercase `TT-...` ID from a `ble:` port."""
    if not isinstance(port, str):
        raise ValueError(f"Invalid tinyTouch BLE port: {port!r}")
    text = port.strip()
    if not text.lower().startswith(_BLE_PREFIX):
        raise ValueError(f"Invalid tinyTouch BLE port: {port!r}")
    candidate = text[len(_BLE_PREFIX) :].strip().upper()
    if not _BLE_SERIAL_PATTERN.fullmatch(candidate):
        raise ValueError(f"Invalid tinyTouch BLE port: {port!r}")
    return candidate


def list_endpoints(
    *,
    include_ble: bool = True,
    active_ble_scan: bool = False,
) -> list[TransportEndpoint]:
    """List connected tinyTouch endpoints, preferring USB over BLE per device ID."""
    ports_mod = _import_sibling("tinytouch_ports")
    usb_candidates: list[TransportEndpoint] = []
    for item in ports_mod.comports():
        if not (
            item.vid == _USB_VID
            and item.pid == _USB_PID
            and isinstance(item.serial_number, str)
            and _USB_SERIAL_PATTERN.fullmatch(item.serial_number)
        ):
            continue
        usb_candidates.append(
            TransportEndpoint(
                port=item.device,
                device_id=item.serial_number.upper(),
                transport="usb",
                cb_uuid=None,
            )
        )

    usb_candidates.sort(key=lambda endpoint: (endpoint.device_id, endpoint.port))
    endpoints: list[TransportEndpoint] = []
    seen_ids: set[str] = set()
    for endpoint in usb_candidates:
        if endpoint.device_id in seen_ids:
            continue
        seen_ids.add(endpoint.device_id)
        endpoints.append(endpoint)

    if not include_ble:
        return endpoints

    ble_mod = _import_sibling("tinytouch_ble")
    try:
        ble_devices = ble_mod.discover_ble_devices(active_scan=active_ble_scan)
    except (ble_mod.BleUnavailableError, ble_mod.BlePermissionError):
        return endpoints

    for device in ble_devices:
        device_id = device.device_id.strip().upper()
        if not _BLE_SERIAL_PATTERN.fullmatch(device_id) or device_id in seen_ids:
            continue
        seen_ids.add(device_id)
        endpoints.append(
            TransportEndpoint(
                port=f"{ble_mod.BLE_PORT_PREFIX}{device_id}",
                device_id=device_id,
                transport="ble",
                cb_uuid=device.cb_uuid,
            )
        )

    return endpoints


def open_transport(
    port: str,
    *,
    timeout: float = 0.25,
    write_timeout: float = 2.0,
) -> Any:
    """Open a USB serial or BLE console transport for the given port selector."""
    if is_ble_port(port):
        device_id = ble_device_id_from_port(port)
        ble_mod = _import_sibling("tinytouch_ble")
        normalized_port = f"{ble_mod.BLE_PORT_PREFIX}{device_id}"
        return ble_mod.BleConsoleConnection(
            normalized_port,
            timeout=timeout,
            write_timeout=write_timeout,
        )
    serial_mod = importlib.import_module("serial")
    return serial_mod.Serial(
        port,
        115200,
        timeout=timeout,
        write_timeout=write_timeout,
    )
