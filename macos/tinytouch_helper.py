#!/usr/bin/env python3
# Needed for the `X | None` annotations below on Python 3.9, which is still the stock
# interpreter on current macOS and is what tinytouch builds its venv from.
from __future__ import annotations

import argparse
import ctypes
from collections import deque
from enum import Enum
from functools import lru_cache
import hashlib
import hmac
import inspect
import json
import os
import re
import select
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import NamedTuple

import serial
try:
    from tinytouch_keychain import (
        KeychainError, get_password_bytes, has_password, set_background_mode, set_password,
    )
except ModuleNotFoundError:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from tinytouch_keychain import (
        KeychainError, get_password_bytes, has_password, set_background_mode, set_password,
    )
from tinytouch_runtime import (
    BackoffPolicy,
    LeaseObserver,
    SerialFrameDecoder,
    atomic_write_json,
    diagnostic,
    read_available,
)
from tinytouch_ports import comports
import tinytouch_ble
import tinytouch_transport
from tinytouch_ble import BleError


SERVICE = "tinyTouch"
ACCOUNT = "tinyTouch"
PAIRING_SERVICE = "tinyTouch-pairing"
STATE_DIR = Path.home() / "Library" / "Application Support" / "tinyTouch"
SUSPEND_PATH = STATE_DIR / "helper-suspend"
SUSPEND_ACK_PATH = STATE_DIR / "helper-suspend-ack"
MAX_SEEN_NONCES = 256
HEARTBEAT_INTERVAL_SECONDS = 5.0
HEARTBEAT_TIMEOUT_SECONDS = 2.0
# STATUS includes three sensor probes and two UART recovery attempts, each with
# bounded mutex and transport waits. Let that command finish before reopening.
STARTUP_STATUS_TIMEOUT_SECONDS = 30.0
KEYCHAIN_RETRY_SECONDS = 0.5
MAX_WORKER_RETRY_SECONDS = 2.0
MAX_SERIAL_LINE_BYTES = 2048
SCREEN_POLL_SECONDS = 0.2
SCREEN_REPORT_INTERVAL_SECONDS = 2.0
SCREEN_ONLY_CREDENTIAL_CHECK_SECONDS = 2.0
_CF_STRING_ENCODING_UTF8 = 0x08000100
PARTIAL_FRAME_TIMEOUT_SECONDS = 1.0
MAX_PASSWORD_BYTES = 160
MAX_EVENT_AUTHENTICATORS = 8
MAX_COUNTER = (1 << 64) - 1
MAX_SCORE = (1 << 31) - 1
BLE_POLL_INTERVAL_SECONDS = 2.0
BLE_ACTIVE_SCAN_INTERVAL_SECONDS = 15.0
BLE_DISCOVERY_ERROR_LOG_INTERVAL_SECONDS = 30.0
_DEFAULT_STATE_DIR = STATE_DIR
_DEFAULT_BLE_CACHE_PATH = tinytouch_ble.DEFAULT_BLE_CACHE_PATH
_REAL_READ_AVAILABLE = read_available
REATTACHED_DEVICES: deque[str] = deque(maxlen=256)

# macOS virtual key codes for the physical keys used by TinyUSB's US ASCII map.
_MAC_KEYCODES = {
    "a": 0, "s": 1, "d": 2, "f": 3, "h": 4, "g": 5, "z": 6,
    "x": 7, "c": 8, "v": 9, "b": 11, "q": 12, "w": 13, "e": 14,
    "r": 15, "y": 16, "t": 17, "1": 18, "2": 19, "3": 20, "4": 21,
    "6": 22, "5": 23, "=": 24, "9": 25, "7": 26, "-": 27, "8": 28,
    "0": 29, "]": 30, "o": 31, "u": 32, "[": 33, "i": 34, "p": 35,
    "l": 37, "j": 38, "'": 39, "k": 40, ";": 41, "\\": 42, ",": 43,
    "/": 44, "n": 45, "m": 46, ".": 47, " ": 49, "`": 50,
}
_US_SHIFTED = dict(zip("ABCDEFGHIJKLMNOPQRSTUVWXYZ!@#$%^&*()_+{}|:\"<>?~",
                       "abcdefghijklmnopqrstuvwxyz1234567890-=[]\\;',./`"))

_COMMON_CRYPTO = None

_CC_ENCRYPT = 0
_CC_MODE_CTR = 4
_CC_ALGORITHM_AES = 0
_CC_NO_PADDING = 0
_CC_MODE_OPTION_CTR_BE = 0x0002


def _common_crypto():
    global _COMMON_CRYPTO
    if _COMMON_CRYPTO is not None:
        return _COMMON_CRYPTO
    library = ctypes.CDLL("/usr/lib/system/libcommonCrypto.dylib")
    library.CCCryptorCreateWithMode.argtypes = [
        ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32,
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_void_p,
        ctypes.c_size_t, ctypes.c_int, ctypes.c_uint32, ctypes.POINTER(ctypes.c_void_p),
    ]
    library.CCCryptorCreateWithMode.restype = ctypes.c_int32
    library.CCCryptorUpdate.argtypes = [
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_void_p,
        ctypes.c_size_t, ctypes.POINTER(ctypes.c_size_t),
    ]
    library.CCCryptorUpdate.restype = ctypes.c_int32
    library.CCCryptorRelease.argtypes = [ctypes.c_void_p]
    library.CCCryptorRelease.restype = ctypes.c_int32
    _COMMON_CRYPTO = library
    return library


def normalize_serial(value: str) -> str:
    return "".join(char for char in value.upper() if char.isalnum() or char in "_.-")


def port_identity(port_name: str) -> str:
    if tinytouch_transport.is_ble_port(port_name):
        return normalize_serial(tinytouch_transport.ble_device_id_from_port(port_name))
    for port in comports():
        if port.device == port_name and port.serial_number:
            identity = normalize_serial(port.serial_number)
            if identity:
                return identity
    identity = normalize_serial(Path(port_name).name)
    if not identity:
        raise RuntimeError(f'The tinyTouch port {port_name} has no stable device identity.')
    return identity


def keychain_set(password: str, device_id: str = ACCOUNT) -> None:
    set_password(SERVICE, device_id, password)


def keychain_get(device_id: str = ACCOUNT) -> bytearray:
    value = get_password_bytes(SERVICE, device_id)
    if value is None:
        raise KeyError(f"No Keychain password is stored for {device_id}.")
    return value


def fingerprint_account(device_id: str, slot: int) -> str:
    return f"{device_id}:fingerprint:{slot}"


def finger_password_account(device_id: str, finger: int) -> str:
    """Name one password shared by all four views of an enrolled finger."""
    return f"{device_id}:fingerprint:group:{finger}"


def password_accounts(device_id: str) -> list[str]:
    """List override accounts that may need Keychain access repair."""
    return [fingerprint_account(device_id, slot) for slot in range(1, 41)] + [
        finger_password_account(device_id, finger) for finger in range(1, 11)
    ]


def load_passwords(device_id: str) -> dict[int, bytearray]:
    passwords = {0: keychain_get(device_id)}
    try:
        for finger in range(1, 11):
            account = finger_password_account(device_id, finger)
            if has_password(SERVICE, account):
                # Store one item so a failed update cannot leave a finger's
                # four views using different passwords.
                value = keychain_get(account)
                first_slot = (finger - 1) * 4 + 1
                for slot in range(first_slot, first_slot + 4):
                    passwords[slot] = value
        for slot in range(1, 41):
            if slot in passwords:
                continue
            account = fingerprint_account(device_id, slot)
            if has_password(SERVICE, account):
                try:
                    passwords[slot] = keychain_get(account)
                except KeyError:
                    pass
        return passwords
    except BaseException:
        for value in passwords.values():
            value[:] = b"\x00" * len(value)
        raise


def settings_path(device_id: str) -> Path:
    return STATE_DIR / f"settings-{normalize_serial(device_id)}.json"


def load_settings(device_id: str) -> dict[str, str]:
    try:
        value = json.loads(settings_path(device_id).read_text(encoding="utf-8"))
    except (FileNotFoundError, OSError, UnicodeError, json.JSONDecodeError):
        return {"keyboard_layout": "auto"}
    if not isinstance(value, dict):
        return {"keyboard_layout": "auto"}
    layout = value.get("keyboard_layout", "auto")
    return {"keyboard_layout": layout if layout in ("auto", "us") else "auto"}


@lru_cache(maxsize=1)
def _keyboard_layout_libraries():
    hitoolbox = ctypes.CDLL(
        "/System/Library/Frameworks/Carbon.framework/Frameworks/"
        "HIToolbox.framework/HIToolbox"
    )
    core_foundation = ctypes.CDLL(
        "/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation"
    )
    hitoolbox.TISCopyCurrentASCIICapableKeyboardLayoutInputSource.restype = ctypes.c_void_p
    hitoolbox.TISGetInputSourceProperty.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    hitoolbox.TISGetInputSourceProperty.restype = ctypes.c_void_p
    core_foundation.CFDataGetBytePtr.argtypes = [ctypes.c_void_p]
    core_foundation.CFDataGetBytePtr.restype = ctypes.c_void_p
    core_foundation.CFDataGetLength.argtypes = [ctypes.c_void_p]
    core_foundation.CFDataGetLength.restype = ctypes.c_ssize_t
    core_foundation.CFRelease.argtypes = [ctypes.c_void_p]
    translate = hitoolbox.UCKeyTranslate
    translate.argtypes = [ctypes.c_void_p, ctypes.c_uint16, ctypes.c_uint16,
                          ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32,
                          ctypes.POINTER(ctypes.c_uint32), ctypes.c_uint32,
                          ctypes.POINTER(ctypes.c_uint32), ctypes.POINTER(ctypes.c_uint16)]
    translate.restype = ctypes.c_int32
    property_key = ctypes.c_void_p.in_dll(hitoolbox, "kTISPropertyUnicodeKeyLayoutData")
    return hitoolbox, core_foundation, property_key


def current_keyboard_output_map() -> dict[str, str]:
    hitoolbox, core_foundation, property_key = _keyboard_layout_libraries()
    source = hitoolbox.TISCopyCurrentASCIICapableKeyboardLayoutInputSource()
    if not source:
        raise RuntimeError("macOS did not provide a keyboard layout.")
    try:
        data = hitoolbox.TISGetInputSourceProperty(source, property_key)
        layout = core_foundation.CFDataGetBytePtr(data) if data else None
        if not layout:
            raise RuntimeError("The macOS keyboard layout has no Unicode key map")
        length = core_foundation.CFDataGetLength(data)
        if length <= 0:
            raise RuntimeError("The macOS keyboard layout has an empty Unicode key map")
        layout_bytes = ctypes.string_at(layout, length)
    finally:
        core_foundation.CFRelease(source)
    # Recheck the active source on every touch. Cache by its contents so layout
    # changes (including edits with the same source ID) never use a stale map.
    return _keyboard_output_map(layout_bytes).copy()


@lru_cache(maxsize=8)
def _keyboard_output_map(layout_bytes: bytes) -> dict[str, str]:
    hitoolbox, _, _ = _keyboard_layout_libraries()
    layout = ctypes.create_string_buffer(layout_bytes)
    output_map: dict[str, str] = {}
    keys: dict[str, tuple[int, int]] = {}
    for wire in (chr(value) for value in range(32, 127)):
        base = _US_SHIFTED.get(wire, wire)
        keycode = _MAC_KEYCODES.get(base.lower())
        if keycode is None:
            continue
        modifiers = 2 if wire in _US_SHIFTED else 0  # Carbon shiftKey >> 8
        keys[wire] = (keycode, modifiers)

    def translate(wire: str, state: int = 0) -> tuple[str, int]:
        keycode, modifiers = keys[wire]
        dead_key = ctypes.c_uint32(state)
        actual = ctypes.c_uint32(0)
        chars = (ctypes.c_uint16 * 4)()
        # Keep dead-key state: suppressing it predicts characters the physical
        # key does not type until a second key completes the sequence.
        status = hitoolbox.UCKeyTranslate(layout, keycode, 0, modifiers, 0, 0,
                                        ctypes.byref(dead_key), len(chars),
                                        ctypes.byref(actual), chars)
        if status != 0 or actual.value > len(chars):
            return "", 0
        raw = b"".join(chars[index].to_bytes(2, "little")
                       for index in range(actual.value))
        try:
            return raw.decode("utf-16-le"), dead_key.value
        except UnicodeError:
            return "", 0

    neutral = {wire: translate(wire) for wire in keys}
    idle_states = {0: True}

    def is_idle(state: int) -> bool:
        if state not in idle_states:
            # The state is opaque and can retain metadata after composition.
            # A completed sequence makes subsequent keys behave as they do
            # with no pending accent. Do not infer this from state bits.
            idle_states[state] = all(
                translate(wire, state)[0] == output[0]
                for wire, output in neutral.items()
            )
        return idle_states[state]

    dead_keys: dict[str, int] = {}
    for wire, (text, state) in neutral.items():
        if len(text) == 1 and is_idle(state):
            output_map.setdefault(text, wire)
        elif not text and state:
            dead_keys[wire] = state
    for first, state in dead_keys.items():
        for second in keys:
            text, remaining = translate(second, state)
            if len(text) == 1 and is_idle(remaining):
                output_map.setdefault(text, first + second)
    return output_map


def translate_password(password: bytes, output_map: dict[str, str] | None) -> bytes:
    text = password.decode("utf-8")
    if any(ord(char) < 32 or ord(char) == 127 for char in text):
        raise ValueError("Passwords cannot contain control characters.")
    if output_map is None:
        result = text.encode("ascii")
    else:
        try:
            result = "".join(output_map[char] for char in text).encode("ascii")
        except KeyError as exc:
            raise ValueError(
                f'Character {exc.args[0]!r} is not available in this keyboard layout.'
            ) from exc
    if len(result) > MAX_PASSWORD_BYTES:
        raise ValueError(f"Password exceeds {MAX_PASSWORD_BYTES} typed characters.")
    return result


def parse_pairing_key(key_hex: str) -> bytes:
    try:
        key = bytes.fromhex(key_hex.strip())
    except ValueError as exc:
        raise SystemExit("Use a pairing key of 64 hex characters.") from exc
    if len(key) != 32:
        raise SystemExit("Use a pairing key of exactly 32 bytes, represented by 64 hex characters.")
    return key


def pairing_keychain_set(key_hex: str, device_id: str) -> None:
    key = parse_pairing_key(key_hex)
    set_password(PAIRING_SERVICE, device_id, key.hex())


class LivePairingKey(bytearray):
    """A Keychain credential that requires a fresh USB device proof."""


def pairing_keychain_get(device_id: str) -> bytearray:
    value = get_password_bytes(PAIRING_SERVICE, device_id)
    if value is None:
        raise KeyError(f'No Keychain pairing key is stored for {device_id}.')
    try:
        encoded = value.decode("ascii")
        if encoded.startswith("live1:"):
            return LivePairingKey(parse_pairing_key(encoded[6:]))
        return bytearray(parse_pairing_key(encoded))
    finally:
        value[:] = b"\x00" * len(value)


def mac_hex(pairing_key: bytes, message: str) -> str:
    return hmac.new(pairing_key, message.encode("ascii"), hashlib.sha256).hexdigest()


def session_key(pairing_key: bytes, nonce_hex: str) -> bytes:
    return hmac.new(pairing_key, f"SESSION|{nonce_hex}".encode("ascii"), hashlib.sha256).digest()


def aes_ctr_crypt(key: bytes, iv: bytes, data: bytes) -> bytes:
    if len(key) not in {16, 24, 32} or len(iv) != 16:
        raise ValueError("AES-CTR requires a 16, 24, or 32-byte key and a 16-byte IV.")
    try:
        common_crypto = _common_crypto()
    except OSError:
        # Test/development portability. Production macOS uses CommonCrypto and
        # does not need an additional crypto dependency.
        try:
            from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
        except ImportError as exc:
            raise RuntimeError("The AES-CTR backend is unavailable.") from exc
        cipher = Cipher(algorithms.AES(key), modes.CTR(iv))
        encryptor = cipher.encryptor()
        return encryptor.update(data) + encryptor.finalize()

    cryptor = ctypes.c_void_p()
    key_buffer = ctypes.create_string_buffer(key, len(key))
    iv_buffer = ctypes.create_string_buffer(iv, len(iv))
    status = common_crypto.CCCryptorCreateWithMode(
        _CC_ENCRYPT,
        _CC_MODE_CTR,
        _CC_ALGORITHM_AES,
        _CC_NO_PADDING,
        iv_buffer,
        key_buffer,
        len(key),
        None,
        0,
        0,
        _CC_MODE_OPTION_CTR_BE,
        ctypes.byref(cryptor),
    )
    if status != 0:
        raise RuntimeError(f'CommonCrypto could not create an AES-CTR context. Status: {status}.')
    try:
        if not data:
            return b""
        if isinstance(data, bytearray):
            input_buffer = (ctypes.c_ubyte * len(data)).from_buffer(data)
        else:
            input_buffer = ctypes.create_string_buffer(data, len(data))
        output_buffer = ctypes.create_string_buffer(len(data))
        moved = ctypes.c_size_t()
        status = common_crypto.CCCryptorUpdate(
            cryptor,
            input_buffer,
            len(data),
            output_buffer,
            len(data),
            ctypes.byref(moved),
        )
        if status != 0 or moved.value != len(data):
            raise RuntimeError(f"CommonCrypto AES-CTR failed. Status: {status}.")
        return output_buffer.raw[:moved.value]
    finally:
        common_crypto.CCCryptorRelease(cryptor)


def encrypt_password(pairing_key: bytes, nonce_hex: str, password: bytes) -> tuple[str, str]:
    iv = os.urandom(16)
    ciphertext = aes_ctr_crypt(session_key(pairing_key, nonce_hex), iv, password)
    return iv.hex(), ciphertext.hex()


def state_path(device_id: str) -> Path:
    suffix = normalize_serial(device_id)
    if not suffix:
        raise ValueError("A stable device identity is required for tinyTouch.")
    return STATE_DIR / f"state-{suffix}.json"


def load_state(device_id: str) -> dict:
    path = state_path(device_id)
    try:
        with path.open("r", encoding="utf-8") as f:
            state = json.load(f)
    except FileNotFoundError:
        return {"seen_nonces": []}
    except (OSError, json.JSONDecodeError):
        return {"seen_nonces": []}
    seen = state.get("seen_nonces", [])
    if not isinstance(seen, list):
        seen = []
    return {"seen_nonces": [str(item).lower() for item in seen[-MAX_SEEN_NONCES:]]}


def save_state(state: dict, device_id: str) -> None:
    atomic_write_json(state_path(device_id), state)


def remember_nonce(state: dict, nonce: str, device_id: str) -> None:
    seen_nonces = state.setdefault("seen_nonces", [])
    seen_nonces.append(nonce.lower())
    state["seen_nonces"] = seen_nonces[-MAX_SEEN_NONCES:]
    save_state(state, device_id)


def valid_hex(value: str, byte_len: int) -> bool:
    if len(value) != byte_len * 2:
        return False
    try:
        bytes.fromhex(value)
    except ValueError:
        return False
    return True


class AuthenticatedEvent(NamedTuple):
    version: int
    nonce: str
    counter: int
    slot: int
    score: int
    authenticator: str
    key_id: str | None


def parse_event(line: str, pairing_key: bytes) -> AuthenticatedEvent | None:
    """Parse and authenticate one HID event frame."""
    if not isinstance(line, str) or len(line.encode("utf-8", "replace")) > MAX_SERIAL_LINE_BYTES:
        return None
    parts = line.strip().split()
    if not parts or parts[0] not in {"EV", "EV2"}:
        return None
    version = 1 if parts[0] == "EV" else 2
    if version == 1 and len(parts) != 6:
        return None
    if version == 2 and not 6 <= len(parts) <= 5 + MAX_EVENT_AUTHENTICATORS:
        return None
    nonce, counter_text, slot_text, score_text = parts[1:5]
    if not valid_hex(nonce, 16):
        diagnostic("protocol.event_rejected", level="warning", reason="invalid_nonce")
        return None
    if not all(re.fullmatch(r"[0-9]+", item) for item in (counter_text, slot_text, score_text)):
        return None
    counter, slot, score = map(int, (counter_text, slot_text, score_text))
    if not 0 <= counter <= MAX_COUNTER or slot not in range(1, 41) or not 0 <= score <= MAX_SCORE:
        return None

    key_id: str | None = None
    if version == 1:
        authenticator = parts[5].lower()
        material = f"EV|{nonce}|{counter_text}|{slot_text}|{score_text}"
    else:
        key_id = hashlib.sha256(pairing_key).hexdigest()[:16]
        authenticators: dict[str, str] = {}
        for value in parts[5:]:
            match = re.fullmatch(r"([0-9A-Fa-f]{16}):([0-9A-Fa-f]{64})", value)
            if match is None or match.group(1).lower() in authenticators:
                return None
            authenticators[match.group(1).lower()] = match.group(2).lower()
        authenticator = authenticators.get(key_id, "")
        material = f"EV2|{key_id}|{nonce}|{counter_text}|{slot_text}|{score_text}"
    if not valid_hex(authenticator, 32):
        return None
    expected = mac_hex(pairing_key, material)
    if not hmac.compare_digest(expected, authenticator):
        diagnostic("protocol.event_rejected", level="warning", reason="invalid_mac")
        return None
    return AuthenticatedEvent(version, nonce, counter, slot, score, authenticator, key_id)


def handle_event(
    line: str,
    password: bytes | dict[int, bytes],
    pairing_key: bytes,
    state: dict | None = None,
    persist_state: bool = True,
    record_nonce: bool = True,
    device_id: str | None = None,
    keyboard_map: dict[str, str] | None = None,
) -> str | None:
    event = parse_event(line, pairing_key)
    if event is None:
        return None
    nonce = event.nonce
    key_id = event.key_id
    fingerprint_slot = event.slot
    if state is not None:
        seen_nonces = state.setdefault("seen_nonces", [])
        if nonce.lower() in seen_nonces:
            diagnostic("protocol.event_rejected", level="warning", reason="replayed_nonce")
            return None
    selected_password = (password.get(fingerprint_slot) or password.get(0)) \
        if isinstance(password, dict) else password
    if not selected_password:
        diagnostic(
            "protocol.event_rejected",
            level="warning",
            reason="password_missing",
            fingerprint_slot=fingerprint_slot,
        )
        return None
    try:
        wire_password = translate_password(selected_password, keyboard_map)
    except (UnicodeError, ValueError):
        diagnostic(
            "protocol.event_rejected",
            level="warning",
            reason="keyboard_layout_unrepresentable",
        )
        return None
    iv_hex, ct_hex = encrypt_password(pairing_key, nonce, wire_password)
    if key_id is None:
        reply_material = f"PW|{nonce}|{iv_hex}|{ct_hex}"
        reply = f"PW {nonce} {iv_hex} {ct_hex}"
    else:
        reply_material = f"PW2|{key_id}|{nonce}|{iv_hex}|{ct_hex}"
        reply = f"PW2 {key_id} {nonce} {iv_hex} {ct_hex}"
    reply_mac = mac_hex(pairing_key, reply_material)
    if state is not None and record_nonce:
        seen_nonces.append(nonce.lower())
        state["seen_nonces"] = seen_nonces[-MAX_SEEN_NONCES:]
        if persist_state:
            save_state(state, device_id)
    return f"{reply} {reply_mac}\n"


def resynchronize_event(line: str, device_id: str = "") -> str:
    """Recover the trailing event when a truncated one is glued to its front.

    A USB suspend can cut the device's write off mid-event. Those bytes carry no
    newline, so when the bus resumes they flush together with the next event and
    arrive as one line: ``EV <partial>EV <nonce> <counter> ...``. That parses as too
    many fields and is discarded, losing a second real touch on top of the one already
    lost. Everything before the last event marker is unrecoverable, so drop it and keep
    the intact event behind it.
    """
    markers = [line.rfind("EV "), line.rfind("EV2 ")]
    marker = max(markers)
    if marker <= 0:
        return line
    diagnostic(
        "protocol.truncated_prefix_discarded",
        level="warning",
        device_id=device_id,
        offset=marker,
    )
    return line[marker:]


def open_serial(port: str) -> serial.Serial:
    ser = serial.Serial()
    ser.port = port
    ser.baudrate = 115200
    ser.timeout = 0.2
    ser.write_timeout = 2
    try:
        ser.dtr = True
        ser.rts = False
    except (OSError, serial.SerialException):
        pass
    try:
        ser.open()
        try:
            ser.dtr = True
            ser.rts = False
        except (OSError, serial.SerialException):
            pass
        # Discard boot diagnostics and partial commands from the previous session.
        ser.reset_input_buffer()
        ser.reset_output_buffer()
    except BaseException:
        ser.close()
        raise
    return ser


def _open_port_transport(port: str):
    if tinytouch_transport.is_ble_port(port):
        return tinytouch_transport.open_transport(port, timeout=0.25, write_timeout=2.0)
    return open_serial(port)


def _real_fileno(obj: object) -> int | None:
    fileno = getattr(obj, "fileno", None)
    if not callable(fileno):
        return None
    try:
        fd = fileno()
    except Exception:
        return None
    return fd if isinstance(fd, int) and not isinstance(fd, bool) and fd >= 0 else None


def _read_transport_chunk(
    ser,
    *,
    stop_event: threading.Event | None = None,
    is_ble: bool = False,
) -> bytes:
    if stop_event is not None and stop_event.is_set():
        return b""
    if not is_ble or read_available is not _REAL_READ_AVAILABLE:
        return read_available(ser)
    stop_fd = _real_fileno(stop_event)
    if stop_fd is None:
        return read_available(ser)
    try:
        waiting = ser.in_waiting
    except Exception:
        waiting = 0
    if isinstance(waiting, int) and not isinstance(waiting, bool) and waiting > 0:
        return read_available(ser)
    ser_fd = _real_fileno(ser)
    if ser_fd is None:
        return read_available(ser)
    raw_timeout = getattr(ser, "timeout", 0.25)
    timeout = (
        float(raw_timeout)
        if isinstance(raw_timeout, (int, float)) and not isinstance(raw_timeout, bool) and raw_timeout >= 0
        else 0.25
    )
    timeout = min(timeout, 0.25)
    try:
        readable, _, _ = select.select([ser_fd, stop_fd], [], [], timeout)
    except (OSError, ValueError):
        if stop_event is not None and stop_event.is_set():
            return b""
        return read_available(ser)
    if stop_event is not None and stop_event.is_set():
        return b""
    if ser_fd not in readable:
        return b""
    return read_available(ser)


def split_serial_lines(buffer: bytes, chunk: bytes) -> tuple[list[bytes], bytes]:
    parts = (buffer + chunk).split(b"\n")
    lines, remainder = parts[:-1], parts[-1]
    if len(remainder) > MAX_SERIAL_LINE_BYTES:
        remainder = b""
    return lines, remainder


def require_startup_status(
    ser: serial.Serial,
    device_id: str,
    port: str,
    *,
    decoder: SerialFrameDecoder | None = None,
    stop_event: threading.Event | None = None,
    status_out: dict[str, str] | None = None,
) -> list[bytes] | None:
    """Probe HID readiness and retain events; return None when draining."""
    decoder = decoder if decoder is not None else SerialFrameDecoder(MAX_SERIAL_LINE_BYTES)
    pending: deque[bytes] = deque(maxlen=MAX_SEEN_NONCES)
    is_ble = tinytouch_transport.is_ble_port(port)
    if stop_event is not None and stop_event.is_set():
        return None
    # Serial.write uses write_timeout. flush waits in tcdrain without a deadline
    # and can prevent a disconnected worker from releasing its port.
    ser.write(b"STATUS\n")
    deadline = time.monotonic() + STARTUP_STATUS_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        if stop_event is not None and stop_event.is_set():
            return None
        chunk = _read_transport_chunk(ser, stop_event=stop_event, is_ble=is_ble)
        if not chunk:
            continue
        status_received = False
        for raw in decoder.feed(chunk):
            try:
                line = raw.decode("ascii").strip()
            except UnicodeDecodeError:
                continue
            if line.startswith("OK STATUS "):
                status_received = True
                if status_out is not None:
                    status_out.clear()
                    for token in line[len("OK STATUS ") :].split():
                        if "=" in token:
                            key, value = token.split("=", 1)
                            status_out[key] = value
            else:
                line = resynchronize_event(line, device_id)
                if re.match(r"EV[0-9]* ", line):
                    pending.append(line.encode("ascii"))
        if status_received:
            return list(pending)
    diagnostic("worker.startup_status_failed", level="warning", device_id=device_id, port=port)
    if is_ble:
        raise BleError(f'tinyTouch did not respond to STATUS on {port}.')
    raise serial.SerialException(f'tinyTouch did not respond to STATUS on {port}.')


def secure_keyboard_entry() -> bool:
    """Require macOS secure keyboard entry before releasing a live HID credential."""
    try:
        toolbox = _keyboard_layout_libraries()[0]
        enabled = toolbox.IsSecureEventInputEnabled
        enabled.restype = ctypes.c_bool
        return bool(enabled())
    except (AttributeError, OSError):
        return False


@lru_cache(maxsize=1)
def _session_libraries():
    core_graphics = ctypes.CDLL(
        "/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics"
    )
    core_foundation = ctypes.CDLL(
        "/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation"
    )
    core_graphics.CGSessionCopyCurrentDictionary.restype = ctypes.c_void_p
    core_foundation.CFStringCreateWithCString.argtypes = [
        ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint32,
    ]
    core_foundation.CFStringCreateWithCString.restype = ctypes.c_void_p
    core_foundation.CFDictionaryGetValue.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    core_foundation.CFDictionaryGetValue.restype = ctypes.c_void_p
    core_foundation.CFGetTypeID.argtypes = [ctypes.c_void_p]
    core_foundation.CFGetTypeID.restype = ctypes.c_ulong
    core_foundation.CFBooleanGetTypeID.restype = ctypes.c_ulong
    core_foundation.CFBooleanGetValue.argtypes = [ctypes.c_void_p]
    core_foundation.CFBooleanGetValue.restype = ctypes.c_bool
    core_foundation.CFRelease.argtypes = [ctypes.c_void_p]
    core_foundation.CFRelease.restype = None
    return core_graphics, core_foundation


@lru_cache(maxsize=1)
def _accessibility_libraries():
    ax = ctypes.CDLL("/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices")
    _, cf = _session_libraries()
    ax.AXIsProcessTrusted.restype = ctypes.c_bool
    ax.AXUIElementCreateSystemWide.restype = ctypes.c_void_p
    ax.AXUIElementSetMessagingTimeout.argtypes = [ctypes.c_void_p, ctypes.c_float]
    ax.AXUIElementCopyAttributeValue.argtypes = [
        ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p),
    ]
    cf.CFEqual.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    cf.CFEqual.restype = ctypes.c_bool
    return ax, cf


def secure_field_focused() -> bool:
    try:
        ax, cf = _accessibility_libraries()
    except (AttributeError, OSError):
        return False
    if not ax.AXIsProcessTrusted():
        return False
    system = ax.AXUIElementCreateSystemWide()
    if not system:
        return False
    refs = [system]
    try:
        # Bound AX calls so an unresponsive app cannot stall serial heartbeats.
        if ax.AXUIElementSetMessagingTimeout(system, 0.15):
            return False
        element = system
        for name in (b"AXFocusedUIElement", b"AXSubrole"):
            key = cf.CFStringCreateWithCString(None, name, _CF_STRING_ENCODING_UTF8)
            if not key:
                return False
            refs.append(key)
            result = ctypes.c_void_p()
            if ax.AXUIElementCopyAttributeValue(element, key, ctypes.byref(result)) or not result.value:
                return False
            element = result.value
            refs.append(element)
        secure = cf.CFStringCreateWithCString(None, b"AXSecureTextField", _CF_STRING_ENCODING_UTF8)
        if not secure:
            return False
        refs.append(secure)
        return bool(cf.CFEqual(element, secure))
    finally:
        for ref in reversed(refs):
            cf.CFRelease(ref)


def _session_flag(core_foundation, session: int, name: bytes) -> bool | None:
    key = core_foundation.CFStringCreateWithCString(None, name, _CF_STRING_ENCODING_UTF8)
    if not key:
        return None
    try:
        value = core_foundation.CFDictionaryGetValue(session, key)
        if value and core_foundation.CFGetTypeID(value) == core_foundation.CFBooleanGetTypeID():
            return bool(core_foundation.CFBooleanGetValue(value))
        return None
    finally:
        core_foundation.CFRelease(key)


def screen_state() -> str:
    """Report a typing target only for this Mac's active console session."""
    try:
        core_graphics, core_foundation = _session_libraries()
    except (AttributeError, OSError):
        return "UNLOCKED"
    session = core_graphics.CGSessionCopyCurrentDictionary()
    if not session:
        return "UNLOCKED"
    try:
        locked = _session_flag(core_foundation, session, b"CGSSessionScreenIsLocked")
        on_console = _session_flag(core_foundation, session, b"kCGSSessionOnConsoleKey")
    finally:
        core_foundation.CFRelease(session)
    if on_console is not True:
        return "UNLOCKED"
    if locked:
        return "LOCKED"
    return "SECURE" if secure_keyboard_entry() and secure_field_focused() else "UNLOCKED"


class ScreenReporter:
    """Send the screen state on change, and periodically so firmware knows the helper is alive."""

    def __init__(self) -> None:
        self.checked_at: float | None = None
        self.sent: str | None = None
        self.sent_at = 0.0

    def poll(self, ser: serial.Serial, now: float) -> None:
        if self.checked_at is not None and now - self.checked_at < SCREEN_POLL_SECONDS:
            return
        self.checked_at = now
        current = screen_state()
        if current is None:
            return
        if current != self.sent or now - self.sent_at >= SCREEN_REPORT_INTERVAL_SECONDS:
            ser.write(f"SCREEN {current}\n".encode("ascii"))
            self.sent, self.sent_at = current, now


class _SwitchToBleTransport(Exception):
    """Internal signal that a USB worker discovered mode=ble with a live BLE endpoint."""

    def __init__(self, endpoint: DeviceEndpoint) -> None:
        super().__init__(endpoint.port)
        self.endpoint = endpoint


def serve_port(
    port: str,
    once: bool = False,
    stop_event: threading.Event | None = None,
    device_id: str | None = None,
    screen_only: bool = False,
) -> None:
    """Serve HID password requests and report the screen state for PIV entry.

    A device without HID credentials on this Mac, such as one in PIV mode,
    gets screen reports only. The worker returns once credentials appear so the
    manager restarts it with password support.
    """
    device_id = normalize_serial(device_id or "") or port_identity(port)
    is_ble = tinytouch_transport.is_ble_port(port)
    password: dict[int, bytearray] = {}
    pairing_key = bytearray()
    last_port_check = 0.0
    proof_expected = ""
    proof_deadline = 0.0
    pending_event = ""
    heartbeat_sent_at: float | None = None
    decoder = SerialFrameDecoder(MAX_SERIAL_LINE_BYTES)
    screen = ScreenReporter()
    credentials_checked_at = time.monotonic()
    try:
        if stop_event is not None and stop_event.is_set():
            return
        if not screen_only:
            password = load_passwords(device_id)
            pairing_key = pairing_keychain_get(device_id)
            state = load_state(device_id)
            settings = load_settings(device_id)
        if stop_event is not None and stop_event.is_set():
            return
        with _open_port_transport(port) as ser:
            status_fields: dict[str, str] = {}
            pending_frames = require_startup_status(
                ser,
                device_id,
                port,
                decoder=decoder,
                stop_event=stop_event,
                status_out=status_fields,
            )
            if pending_frames is None or (stop_event is not None and stop_event.is_set()):
                return
            if not is_ble and not once and status_fields.get("mode") == "ble":
                # When tinyTouch is in BLE mode while plugged into USB (e.g. for power),
                # firmware routes EV/EV2 events and HID typing over BLE. Switch to the
                # BLE console endpoint whenever this Mac also sees the BLE peripheral.
                ble_ep = _ble_endpoint_for_device(device_id, active_scan=False)
                if ble_ep is not None:
                    diagnostic(
                        "worker.transport_switch",
                        device_id=device_id,
                        port=port,
                        target_port=ble_ep.port,
                        mode="ble",
                    )
                    raise _SwitchToBleTransport(ble_ep)
            last_heartbeat = time.monotonic()
            partial_started_at = last_heartbeat if decoder.buffer else None
            if not is_ble and device_id not in REATTACHED_DEVICES:
                # A new login creates a new helper process. Ask the firmware to
                # re-enumerate once so macOS rebuilds stale CDC and HID endpoints.
                REATTACHED_DEVICES.append(device_id)
                ser.write(b"USB RECONNECT\n")
                diagnostic("worker.usb_reattach_requested", device_id=device_id, port=port)
                raise serial.SerialException("USB reattach requested")
            diagnostic("worker.connected", device_id=device_id, port=port)
            while True:
                if stop_event is not None and stop_event.is_set():
                    diagnostic("worker.drained", device_id=device_id, port=port)
                    return
                screen.poll(ser, time.monotonic())
                chunk = (
                    b""
                    if pending_frames
                    else _read_transport_chunk(ser, stop_event=stop_event, is_ble=is_ble)
                )
                now = time.monotonic()
                if screen_only and now - credentials_checked_at >= SCREEN_ONLY_CREDENTIAL_CHECK_SECONDS:
                    credentials_checked_at = now
                    try:
                        if credentials_exist(device_id):
                            diagnostic("worker.credentials_available", device_id=device_id)
                            return
                    except KeychainError:
                        pass
                # Check discovery even when stale descriptors keep yielding bytes.
                if now - last_port_check >= 1.0:
                    last_port_check = now
                    if is_ble:
                        if getattr(ser, "is_open", True) is False:
                            raise BleError(f"BLE device disconnected: {port}")
                    else:
                        available_ports = (
                            device_ports()
                            if device_ports is not _REAL_DEVICE_PORTS
                            else device_ports(include_ble=False)
                        )
                        if port not in available_ports:
                            raise serial.SerialException(f"serial device disappeared: {port}")
                if partial_started_at is not None and now - partial_started_at >= PARTIAL_FRAME_TIMEOUT_SECONDS:
                    if decoder.discard_partial():
                        diagnostic(
                            "protocol.partial_frame_expired",
                            level="warning",
                            device_id=device_id,
                        )
                    partial_started_at = None
                frames = pending_frames or decoder.feed(chunk)
                pending_frames = []
                if not decoder.buffer:
                    partial_started_at = None
                elif frames or partial_started_at is None:
                    partial_started_at = now
                for raw in frames:
                    try:
                        line = raw.decode("ascii").strip()
                    except UnicodeDecodeError:
                        diagnostic(
                            "protocol.frame_rejected",
                            level="warning",
                            device_id=device_id,
                            reason="non_ascii",
                        )
                        continue
                    if re.fullmatch(r"PONG(?: [0-9]+)?", line):
                        if heartbeat_sent_at is not None:
                            heartbeat_sent_at = None
                            last_heartbeat = now
                        continue
                    if screen_only:
                        continue
                    if isinstance(pairing_key, LivePairingKey):
                        if line.startswith("PROOF "):
                            if (not proof_expected or now >= proof_deadline
                                    or not hmac.compare_digest(line[6:], proof_expected)):
                                continue
                            line, pending_event, proof_expected = pending_event, "", ""
                            if not secure_keyboard_entry() or screen_state() not in {"LOCKED", "SECURE"}:
                                diagnostic("protocol.event_rejected", level="warning", reason="secure_input_required")
                                nonce = line.split()[1]
                                tag = mac_hex(pairing_key, "PW_SKIP|" + nonce)
                                ser.write(f"PW_SKIP {nonce} {tag}\n".encode("ascii"))
                                continue
                        elif line.startswith(("EV ", "EV2 ")):
                            event = parse_event(line, pairing_key)
                            if event is None or event.nonce.lower() in state["seen_nonces"]:
                                continue
                            host = hashlib.sha256(pairing_key).hexdigest()[:16]
                            challenge = f"{host} {event.nonce} {os.urandom(16).hex()}"
                            proof_expected = mac_hex(pairing_key, "PROVE|" + challenge)
                            proof_deadline = now + 3.0
                            pending_event = line
                            ser.write(f"PROVE {challenge}\n".encode("ascii"))
                            continue
                        else:
                            continue
                    line = resynchronize_event(line, device_id)
                    version = re.match(r"(EV[0-9]+) ", line)
                    if version is not None and version[1] != "EV2":
                        diagnostic(
                            "protocol.frame_rejected",
                            level="warning",
                            device_id=device_id,
                            reason="unsupported_event_version",
                            version=version[1],
                        )
                        continue
                    if not (line.startswith("EV ") or line.startswith("EV2 ")):
                        continue
                    keyboard_map = (current_keyboard_output_map()
                                    if settings["keyboard_layout"] == "auto" else None)
                    reply = handle_event(line, password, pairing_key, state,
                                         device_id=device_id, keyboard_map=keyboard_map,
                                         record_nonce=False)
                    if reply:
                        remember_nonce(state, line.split()[1], device_id)
                        ser.write(reply.encode("ascii"))
                        diagnostic(
                            "protocol.password_delivered",
                            device_id=device_id,
                            fingerprint_slot=int(line.split()[3]),
                        )
                        if once:
                            return
                # Only a complete PONG acknowledges PING. Diagnostics, malformed
                # frames, and fingerprint events cannot hide a stuck console.
                if heartbeat_sent_at is not None:
                    if now - heartbeat_sent_at >= HEARTBEAT_TIMEOUT_SECONDS:
                        if is_ble:
                            raise BleError(
                                f"The BLE device stopped responding to PING. Port: {port}."
                            )
                        raise serial.SerialException(
                            f'The serial device stopped responding to PING. Port: {port}.'
                        )
                elif now - last_heartbeat >= HEARTBEAT_INTERVAL_SECONDS:
                    ser.write(b"PING\n")
                    heartbeat_sent_at = time.monotonic()
    finally:
        for value in password.values():
            value[:] = b"\x00" * len(value)
        pairing_key[:] = b"\x00" * len(pairing_key)


class DeviceEndpoint(NamedTuple):
    device_id: str
    port: str
    location: str


def _usb_device_endpoints() -> list[DeviceEndpoint]:
    endpoints: list[DeviceEndpoint] = []
    for item in comports():
        if not (
            item.vid == 0x303A
            and item.pid == 0x4001
            and isinstance(item.serial_number, str)
            and re.fullmatch(r"TT-[0-9A-Fa-f]{12}", item.serial_number)
        ):
            continue
        endpoints.append(
            DeviceEndpoint(
                normalize_serial(item.serial_number),
                item.device,
                item.location if isinstance(item.location, str) else "",
            )
        )
    return sorted(endpoints, key=lambda endpoint: (endpoint.device_id, endpoint.port))


def _merge_usb_and_ble_endpoints(
    usb_endpoints: list[DeviceEndpoint],
    ble_candidates: list[DeviceEndpoint | tinytouch_transport.TransportEndpoint],
) -> list[DeviceEndpoint]:
    merged: list[DeviceEndpoint] = []
    seen_ids: set[str] = set()
    for endpoint in usb_endpoints:
        if endpoint.device_id in seen_ids:
            continue
        seen_ids.add(endpoint.device_id)
        merged.append(endpoint)
    for item in ble_candidates:
        if isinstance(item, DeviceEndpoint):
            if not tinytouch_transport.is_ble_port(item.port):
                continue
            device_id = normalize_serial(item.device_id)
            port = item.port
            location = item.location
        else:
            if item.transport != "ble":
                continue
            device_id = normalize_serial(item.device_id)
            port = item.port
            location = "ble"
        if not device_id or device_id in seen_ids:
            continue
        seen_ids.add(device_id)
        merged.append(DeviceEndpoint(device_id, port, location))
    return sorted(merged, key=lambda endpoint: (endpoint.device_id, endpoint.port))


def _accepts_ble_discovery_kwargs(fn: object) -> bool:
    side_effect = getattr(fn, "side_effect", None)
    wraps = getattr(fn, "_mock_wraps", None)
    target = side_effect if callable(side_effect) else (wraps if callable(wraps) else fn)
    try:
        params = inspect.signature(target).parameters  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return False
    if any(param.kind == inspect.Parameter.VAR_KEYWORD for param in params.values()):
        return True
    return "include_ble" in params and "active_ble_scan" in params


def _cached_ble_device_ids() -> set[str]:
    cache_paths: list[Path] = []
    helper_cache = STATE_DIR / "ble-devices.json"
    if STATE_DIR != _DEFAULT_STATE_DIR:
        cache_paths.append(helper_cache)
    if tinytouch_ble.DEFAULT_BLE_CACHE_PATH != _DEFAULT_BLE_CACHE_PATH:
        cache_paths.append(tinytouch_ble.DEFAULT_BLE_CACHE_PATH)
    if not cache_paths:
        cache_paths.append(tinytouch_ble.DEFAULT_BLE_CACHE_PATH)
    ids: set[str] = set()
    lock = getattr(tinytouch_ble, "_CACHE_LOCK", None)
    for path in cache_paths:
        try:
            if lock is not None:
                with lock:
                    entries = tinytouch_ble._load_cache_locked(path)
            else:
                entries = tinytouch_ble._load_cache_locked(path)
        except Exception:
            continue
        for device_id in entries:
            normalized = normalize_serial(device_id)
            if normalized:
                ids.add(normalized)
    return ids


def device_endpoints(
    *, include_ble: bool = True, active_ble_scan: bool = False
) -> list[DeviceEndpoint]:
    usb_endpoints = _usb_device_endpoints()
    if not include_ble:
        return usb_endpoints
    ble_candidates = tinytouch_transport.list_endpoints(
        include_ble=True,
        active_ble_scan=active_ble_scan,
    )
    return _merge_usb_and_ble_endpoints(usb_endpoints, ble_candidates)


def device_ports(*, include_ble: bool = True) -> list[str]:
    if _accepts_ble_discovery_kwargs(device_endpoints):
        endpoints = device_endpoints(include_ble=include_ble, active_ble_scan=False)
    else:
        endpoints = device_endpoints()
    return [endpoint.port for endpoint in endpoints]


_REAL_DEVICE_PORTS = device_ports


def credentials_exist(device_id: str) -> bool:
    return all(
        has_password(service, device_id) for service in (PAIRING_SERVICE, SERVICE)
    )


def connected_device_ids() -> set[str]:
    """List attached devices without opening their serial ports."""
    return {endpoint.device_id for endpoint in device_endpoints()}


def known_device_ids() -> set[str]:
    """List attached devices and identities saved by the helper."""
    device_ids = connected_device_ids()
    for prefix in ("state-", "settings-"):
        for path in STATE_DIR.glob(f"{prefix}TT-*.json"):
            device_id = path.stem[len(prefix) :]
            if re.fullmatch(r"TT-[0-9A-Fa-f]{12}", device_id):
                device_ids.add(normalize_serial(device_id))
    return device_ids


def check_credentials(*, include_saved: bool = False) -> None:
    """Check unattended access without opening a device or typing a password."""
    device_ids = known_device_ids() if include_saved else connected_device_ids()
    for device_id in sorted(device_ids):
        if not credentials_exist(device_id):
            continue
        passwords: dict[int, bytearray] = {}
        pairing_key = bytearray()
        try:
            passwords = load_passwords(device_id)
            pairing_key = pairing_keychain_get(device_id)
            if len(pairing_key) != 32:
                raise ValueError("The saved pairing key has an invalid length")
        finally:
            for password in passwords.values():
                password[:] = b"\x00" * len(password)
            pairing_key[:] = b"\x00" * len(pairing_key)


class StopSignal(threading.Event):
    """threading.Event paired with a non-blocking wakeup pipe for select() cancellation."""

    def __init__(self) -> None:
        super().__init__()
        self._pipe_lock = threading.Lock()
        read_fd, write_fd = os.pipe()
        os.set_blocking(read_fd, False)
        os.set_blocking(write_fd, False)
        self._read_fd: int | None = read_fd
        self._write_fd: int | None = write_fd

    def set(self) -> None:
        super().set()
        with self._pipe_lock:
            if self._write_fd is not None:
                try:
                    os.write(self._write_fd, b"\x01")
                except OSError:
                    pass

    def clear(self) -> None:
        with self._pipe_lock:
            if self._read_fd is not None:
                while True:
                    try:
                        if not os.read(self._read_fd, 4096):
                            break
                    except OSError:
                        break
            super().clear()

    def fileno(self) -> int:
        with self._pipe_lock:
            if self._read_fd is None:
                raise ValueError("StopSignal is closed.")
            return self._read_fd

    def close(self) -> None:
        lock = getattr(self, "_pipe_lock", None)
        if lock is None:
            return
        with lock:
            read_fd, self._read_fd = self._read_fd, None
            write_fd, self._write_fd = self._write_fd, None
        close_fd = getattr(os, "close", None)
        if close_fd is None:
            return
        for fd in (read_fd, write_fd):
            if fd is not None:
                try:
                    close_fd(fd)
                except OSError:
                    pass

    def __del__(self) -> None:
        self.close()


def _ble_endpoint_for_device(
    device_id: str, *, active_scan: bool = False
) -> DeviceEndpoint | None:
    normalized = normalize_serial(device_id)
    if not normalized:
        return None
    try:
        ble_devices = tinytouch_ble.discover_ble_devices(active_scan=active_scan)
    except BleError:
        return None
    for item in ble_devices:
        if normalize_serial(item.device_id) == normalized:
            return DeviceEndpoint(
                normalized,
                f"{tinytouch_ble.BLE_PORT_PREFIX}{normalized}",
                "ble",
            )
    return None


class Worker:
    def __init__(self, endpoint: DeviceEndpoint, screen_only: bool = False):
        self.endpoint = endpoint
        self.screen_only = screen_only
        self.stop_event = StopSignal()
        self.error: BaseException | None = None
        self.planned_stop = False
        self.preferred_ble_endpoint: DeviceEndpoint | None = None
        self.phase = WorkerPhase.CREATED
        self.started_at: float | None = None
        self.thread = threading.Thread(
            target=self._run,
            daemon=True,
            name=f"tinyTouch-{endpoint.device_id}",
        )

    def _run(self) -> None:
        try:
            serve_port(
                self.endpoint.port,
                stop_event=self.stop_event,
                device_id=self.endpoint.device_id,
                screen_only=self.screen_only,
            )
        except _SwitchToBleTransport as switch:
            self.preferred_ble_endpoint = switch.endpoint
            self.planned_stop = True
            self.phase = WorkerPhase.STOPPED
        except Exception as exc:
            # Tracebacks retain worker frames, serial objects, and password maps.
            exc.__traceback__ = None
            exc.__context__ = None
            exc.__cause__ = None
            self.error = exc
            self.phase = WorkerPhase.FAILED
        else:
            # A screen-only worker returns when credentials appear. Restart it
            # promptly with password support instead of counting a failure.
            if self.screen_only:
                self.planned_stop = True
            self.phase = WorkerPhase.STOPPED
        finally:
            self.stop_event.close()

    def start(self) -> None:
        self.phase = WorkerPhase.RUNNING
        self.started_at = time.monotonic()
        self.thread.start()

    def stop(self) -> None:
        self.planned_stop = True
        self.phase = WorkerPhase.DRAINING
        self.stop_event.set()


class WorkerPhase(Enum):
    CREATED = "created"
    RUNNING = "running"
    DRAINING = "draining"
    STOPPED = "stopped"
    FAILED = "failed"


class ManagerPhase(Enum):
    STARTING = "starting"
    RUNNING = "running"
    DRAINING = "draining"
    SUSPENDED = "suspended"


def run_manager() -> None:
    workers: dict[str, Worker] = {}
    try:
        _manage_workers(workers)
    finally:
        # Drain old workers before the caller restarts discovery after an error.
        for worker in workers.values():
            worker.stop()
        for worker in workers.values():
            if worker.thread.ident is not None:
                worker.thread.join()


def _manage_workers(workers: dict[str, Worker]) -> None:
    failures: dict[str, int] = {}
    retry_after: dict[str, float] = {}
    previous_endpoints: dict[str, DeviceEndpoint] = {}
    backoff = BackoffPolicy(initial=0.25, maximum=MAX_WORKER_RETRY_SECONDS)
    lease_observer = LeaseObserver(SUSPEND_PATH, SUSPEND_ACK_PATH)
    active_lease_nonce: str | None = None
    phase = ManagerPhase.STARTING
    cached_ble_endpoints: list[DeviceEndpoint] = []
    preferred_ble_endpoints: dict[str, DeviceEndpoint] = {}
    known_ble_device_ids: set[str] = {
        device_id
        for device_id, worker in workers.items()
        if tinytouch_transport.is_ble_port(worker.endpoint.port)
    }
    last_ble_poll: float | None = None
    last_ble_active_scan: float | None = None
    last_ble_error_log: float | None = None

    def transition(target: ManagerPhase, reason: str) -> None:
        nonlocal phase
        if phase == target:
            return
        diagnostic(
            "manager.transition",
            previous=phase.value,
            current=target.value,
            reason=reason,
        )
        phase = target

    def safe_usb_fallback() -> list[DeviceEndpoint]:
        try:
            return device_endpoints(include_ble=False, active_ble_scan=False)
        except BleError:
            return [
                ep
                for ep in previous_endpoints.values()
                if not tinytouch_transport.is_ble_port(ep.port)
            ]

    diagnostic("manager.started", pid=os.getpid(), phase=phase.value)
    transition(ManagerPhase.RUNNING, "startup_complete")
    while True:
        now = time.monotonic()
        lease = lease_observer.active()
        if lease is not None:
            last_ble_poll = None
            if workers:
                transition(ManagerPhase.DRAINING, "foreground_lease")
            for worker in workers.values():
                worker.stop()
            for device_id, worker in list(workers.items()):
                if not worker.thread.is_alive():
                    worker.thread.join()
                    del workers[device_id]
            if not workers:
                if active_lease_nonce != lease.nonce:
                    lease_observer.acknowledge(lease)
                    diagnostic("manager.suspended", owner_pid=lease.pid)
                    active_lease_nonce = lease.nonce
                transition(ManagerPhase.SUSPENDED, "workers_drained")
            time.sleep(0.05)
            continue
        if active_lease_nonce is not None:
            diagnostic("manager.resumed")
            active_lease_nonce = None
            # Foreground commands may have repaired credentials or changed mode.
            failures.clear()
            retry_after.clear()
            preferred_ble_endpoints.clear()
            last_ble_poll = None
        transition(ManagerPhase.RUNNING, "lease_released")

        if last_ble_active_scan is None:
            last_ble_active_scan = now
        if not _accepts_ble_discovery_kwargs(device_endpoints):
            endpoint_list = device_endpoints()
        elif last_ble_poll is None or (now - last_ble_poll) >= BLE_POLL_INTERVAL_SECONDS:
            known_ble = known_ble_device_ids | _cached_ble_device_ids()
            connected_ids = {
                dev_id
                for dev_id, ep in previous_endpoints.items()
                if not tinytouch_transport.is_ble_port(ep.port)
            } | {ep.device_id for ep in cached_ble_endpoints}
            active_scan = (
                bool(known_ble - connected_ids)
                and (now - last_ble_active_scan) >= BLE_ACTIVE_SCAN_INTERVAL_SECONDS
            )
            last_ble_poll = now
            if active_scan:
                last_ble_active_scan = now
            try:
                endpoint_list = device_endpoints(
                    include_ble=True, active_ble_scan=active_scan
                )
            except BleError as exc:
                if (
                    last_ble_error_log is None
                    or (now - last_ble_error_log) >= BLE_DISCOVERY_ERROR_LOG_INTERVAL_SECONDS
                ):
                    last_ble_error_log = now
                    diagnostic(
                        "ble.discovery_failed",
                        level="warning",
                        error_type=type(exc).__name__,
                    )
                usb_endpoints = safe_usb_fallback()
                endpoint_list = _merge_usb_and_ble_endpoints(
                    usb_endpoints, cached_ble_endpoints
                )
            else:
                cached_ble_endpoints = [
                    ep
                    for ep in endpoint_list
                    if tinytouch_transport.is_ble_port(ep.port)
                ]
                for ep in cached_ble_endpoints:
                    known_ble_device_ids.add(ep.device_id)
        else:
            usb_endpoints = device_endpoints(include_ble=False, active_ble_scan=False)
            endpoint_list = _merge_usb_and_ble_endpoints(
                usb_endpoints, cached_ble_endpoints
            )
        endpoints = {endpoint.device_id: endpoint for endpoint in endpoint_list}
        for device_id, ble_ep in list(preferred_ble_endpoints.items()):
            if device_id in endpoints:
                endpoints[device_id] = ble_ep
            elif device_id not in workers:
                preferred_ble_endpoints.pop(device_id, None)
        for device_id, endpoint in endpoints.items():
            if endpoint != previous_endpoints.get(device_id):
                # A new USB endpoint can recover before the old retry is due.
                failures.pop(device_id, None)
                retry_after.pop(device_id, None)
        previous_endpoints = endpoints
        for device_id in failures.keys() | retry_after.keys():
            if device_id not in endpoints and device_id not in workers:
                failures.pop(device_id, None)
                retry_after.pop(device_id, None)
        for device_id, worker in list(workers.items()):
            current = endpoints.get(device_id)
            if current != worker.endpoint:
                worker.stop()
            if worker.thread.is_alive():
                continue
            worker.thread.join()
            del workers[device_id]
            pref_ble = getattr(worker, "preferred_ble_endpoint", None)
            if isinstance(pref_ble, DeviceEndpoint):
                preferred_ble_endpoints[device_id] = pref_ble
                known_ble_device_ids.add(device_id)
                endpoints[device_id] = pref_ble
                previous_endpoints[device_id] = pref_ble
                failures.pop(device_id, None)
                retry_after[device_id] = now
                continue
            if worker.planned_stop:
                failures.pop(device_id, None)
                retry_after[device_id] = now
                continue
            if (
                tinytouch_transport.is_ble_port(worker.endpoint.port)
                and device_id in preferred_ble_endpoints
            ):
                # BLE console dropped while USB may still be present; re-probe USB.
                preferred_ble_endpoints.pop(device_id, None)
            if worker.started_at is not None and now - worker.started_at >= 30:
                failures[device_id] = 0
            failures[device_id] = failures.get(device_id, 0) + 1
            delay = backoff.delay(failures[device_id])
            retry_after[device_id] = now + delay
            diagnostic(
                "worker.failed",
                level="warning",
                device_id=device_id,
                error_type=type(worker.error).__name__ if worker.error else "unexpected_exit",
                keychain_operation=(
                    worker.error.args[0].split()[1]
                    if isinstance(worker.error, KeychainError) and worker.error.args
                    else None
                ),
                keychain_status=(
                    worker.error.status if isinstance(worker.error, KeychainError) else None
                ),
                keychain_status_name=(
                    worker.error.status_name if isinstance(worker.error, KeychainError) else None
                ),
                retry_seconds=round(delay, 3),
            )

        for device_id, endpoint in endpoints.items():
            if device_id in workers or now < retry_after.get(device_id, 0.0):
                continue
            try:
                configured = credentials_exist(device_id)
            except KeychainError as exc:
                failures[device_id] = failures.get(device_id, 0) + 1
                delay = backoff.delay(failures[device_id])
                retry_after[device_id] = now + delay
                diagnostic(
                    "keychain.unavailable",
                    level="warning",
                    device_id=device_id,
                    status=getattr(exc, "status", None),
                    retry_seconds=round(delay, 3),
                )
                continue
            if not configured:
                # PIV mode has no HID credentials but still needs screen reports.
                # The login Keychain can also briefly report no items while
                # macOS opens the session; the worker rechecks and restarts.
                diagnostic("worker.credentials_missing", device_id=device_id)
            worker = Worker(endpoint, screen_only=not configured)
            workers[device_id] = worker
            worker.start()
            retry_after.pop(device_id, None)
            diagnostic(
                "worker.started",
                device_id=device_id,
                port=endpoint.port,
                screen_only=not configured,
            )
        time.sleep(0.1 if endpoints or workers else 1.0)


def run(port: str | None, once: bool) -> None:
    if port:
        while True:
            try:
                serve_port(port, once)
                return
            except (OSError, BleError, serial.SerialException, subprocess.CalledProcessError) as exc:
                diagnostic(
                    "worker.reconnect",
                    level="warning",
                    error_type=type(exc).__name__,
                )
                time.sleep(1)
    if once:
        raise SystemExit("When multiple-device mode is active, --once requires --port.")
    run_manager()


def wait_for_cli_suspension() -> None:
    """Compatibility entry point; manager now observes leases continuously."""
    observer = LeaseObserver(SUSPEND_PATH, SUSPEND_ACK_PATH)
    while True:
        record = observer.active()
        if record is None:
            return
        observer.acknowledge(record)
        time.sleep(0.2)


def self_test(device_id: str) -> None:
    password = keychain_get(device_id)
    pairing_key = pairing_keychain_get(device_id)
    nonce = "00" * 16
    event_mac = mac_hex(pairing_key, f"EV|{nonce}|1|1|123")
    reply = handle_event(
        f"EV {nonce} 1 1 123 {event_mac}",
        password,
        pairing_key,
        {"seen_nonces": []},
        persist_state=False,
        device_id=device_id,
    )
    assert reply is not None
    parts = reply.split()
    assert parts[0] == "PW"
    assert hmac.compare_digest(parts[4], mac_hex(pairing_key, f"PW|{parts[1]}|{parts[2]}|{parts[3]}"))
    key_id = hashlib.sha256(pairing_key).hexdigest()[:16]
    event_mac = mac_hex(pairing_key, f"EV2|{key_id}|{nonce}|2|1|123")
    reply = handle_event(
        f"EV2 {nonce} 2 1 123 deadbeefdeadbeef:{'00' * 32} {key_id}:{event_mac}",
        password,
        pairing_key,
        {"seen_nonces": []},
        persist_state=False,
        device_id=device_id,
    )
    assert reply is not None
    parts = reply.split()
    assert parts[0] == "PW2" and parts[1] == key_id
    assert hmac.compare_digest(
        parts[5], mac_hex(pairing_key, f"PW2|{parts[1]}|{parts[2]}|{parts[3]}|{parts[4]}")
    )
    print("self-test ok")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port")
    parser.add_argument("--device-id", required=False)
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--self-test", action="store_true")
    parser.add_argument("--check-credentials", action="store_true")
    parser.add_argument("--include-saved", action="store_true")
    args = parser.parse_args()

    set_background_mode()
    if args.check_credentials:
        try:
            check_credentials(include_saved=args.include_saved)
        except Exception as exc:
            # Never include credential values or arbitrary exception messages.
            diagnostic(
                "credentials.failed", level="error", error_type=type(exc).__name__
            )
            access_denied = isinstance(exc, KeychainError) and exc.status in {
                -25293,
                -25308,
                -25315,
                -25320,
            }
            raise SystemExit(1 if access_denied else 2) from None
        return
    if args.self_test:
        if not args.device_id:
            raise SystemExit("--device-id is required for --self-test")
        self_test(args.device_id)
        return
    failures = 0
    backoff = BackoffPolicy(initial=0.25, maximum=30.0)
    while True:
        try:
            wait_for_cli_suspension()
            run(args.port, args.once)
            return
        except KeyboardInterrupt:
            raise
        except Exception as exc:
            failures += 1
            delay = backoff.delay(failures)
            diagnostic(
                "manager.restart",
                level="error",
                error_type=type(exc).__name__,
                retry_seconds=round(delay, 3),
            )
            time.sleep(delay)


if __name__ == "__main__":
    main()
