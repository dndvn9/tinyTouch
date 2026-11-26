"""Tests for BLE CLI discovery, setup, bond management, and wireless BLE OTA."""

from __future__ import annotations

import base64
import contextlib
import hashlib
import hmac
import importlib.util
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

ROOT = Path(__file__).resolve().parents[1]
MACOS_DIR = ROOT / "macos"
if str(MACOS_DIR) not in sys.path:
    sys.path.insert(0, str(MACOS_DIR))

SPEC = importlib.util.spec_from_file_location("ble_ota_cli", MACOS_DIR / "cli.py")
cli = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(cli)

import tinytouch_ble  # noqa: E402
import tinytouch_transport  # noqa: E402

DEVICE_ID = "TT-AABBCCDDEEFF"
BLE_PORT = f"ble:{DEVICE_ID}"
USB_PORT = "/dev/cu.usbmodem101"


class FakeTransportConnection:
    """In-memory line-oriented USB/BLE transport double for CLI flows."""

    def __init__(self, port: str, responder) -> None:
        self.port = port
        self.responder = responder
        self.timeout = 0.5
        self.write_timeout = 5.0
        self.commands: list[str] = []
        self.write_chunks: list[int] = []
        self.write_read_trace: list[str] = []
        self.responses: list[bytes] = []
        self.reset_calls = 0
        self.closed = False

    def reset_input_buffer(self) -> None:
        self.reset_calls += 1

    def write(self, payload: bytes) -> int:
        command = payload.decode("ascii").strip()
        self.commands.append(command)
        self.write_read_trace.append(f"W:{command.split()[0]}")
        parts = command.split()
        if parts[:2] == ["OTA", "WRITE"]:
            self.write_chunks.append(len(base64.b64decode(parts[4])))
        reply = self.responder(command)
        if isinstance(reply, str):
            reply = [reply]
        for line in reply:
            self.responses.append((line + "\n").encode("ascii"))
        return len(payload)

    def readline(self) -> bytes:
        self.write_read_trace.append("R")
        if self.responses:
            return self.responses.pop(0)
        return b""

    def flush(self) -> None:
        return None

    def close(self) -> None:
        self.closed = True


class BleCliTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for name, value in (
            ("LAUNCH_AGENT", self.root / "agent.plist"),
            ("SUPPORT_DIR", self.root / "support"),
            ("LOG_DIR", self.root / "logs"),
            ("HELPER_SUSPEND", self.root / "suspend"),
            ("HELPER_SUSPEND_ACK", self.root / "ack"),
            ("_helper_suppressed", False),
            ("_active_serial", None),
            ("_setup_password", None),
        ):
            self.enterContext(mock.patch.object(cli, name, value))

    def test_cold_start_import_keeps_ble_packages_lazy(self) -> None:
        script = (
            "import sys; "
            "sys.path.insert(0, 'macos'); "
            "import cli; "
            "assert 'bleak' not in sys.modules, 'bleak loaded eagerly'; "
            "assert 'CoreBluetooth' not in sys.modules, 'CoreBluetooth loaded eagerly'; "
            "assert 'tinytouch_ble' not in sys.modules, 'tinytouch_ble loaded eagerly'"
        )
        completed = subprocess.run(
            [sys.executable, "-c", script],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(
            completed.returncode,
            0,
            msg=f"stdout={completed.stdout!r} stderr={completed.stderr!r}",
        )

        import time
        started = time.monotonic()
        for _ in range(5):
            version_run = subprocess.run(
                [sys.executable, str(MACOS_DIR / "cli.py"), "--version"],
                cwd=ROOT,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(version_run.returncode, 0)
            self.assertIn("tinyTouch CLI", version_run.stdout)
        self.assertLess(time.monotonic() - started, 5.0)

    def test_choose_port_selects_usb_first_and_falls_back_to_single_ble(self) -> None:
        ble_endpoint = tinytouch_transport.TransportEndpoint(
            port=BLE_PORT,
            device_id=DEVICE_ID,
            transport="ble",
            cb_uuid="cb-uuid-1",
        )
        with (
            mock.patch.object(cli, "detect_ports", return_value=[USB_PORT]),
            mock.patch.object(
                tinytouch_transport, "list_endpoints", return_value=[ble_endpoint]
            ) as list_mock,
        ):
            self.assertEqual(cli.choose_port(None), USB_PORT)
            list_mock.assert_not_called()

        with (
            mock.patch.object(cli, "detect_ports", return_value=[]),
            mock.patch.object(
                tinytouch_transport, "list_endpoints", return_value=[ble_endpoint]
            ) as list_mock,
        ):
            self.assertEqual(cli.choose_port(None), BLE_PORT)
            list_mock.assert_called_once_with(include_ble=True, active_ble_scan=True)

        second_ble = tinytouch_transport.TransportEndpoint(
            port="ble:TT-112233445566",
            device_id="TT-112233445566",
            transport="ble",
            cb_uuid="cb-uuid-2",
        )
        with (
            mock.patch.object(cli, "detect_ports", return_value=[]),
            mock.patch.object(
                tinytouch_transport,
                "list_endpoints",
                return_value=[ble_endpoint, second_ble],
            ),
            mock.patch.object(cli, "say"),
            mock.patch.object(cli, "ask", return_value="2"),
        ):
            self.assertEqual(cli.choose_port(None), "ble:TT-112233445566")

        for error in (
            tinytouch_ble.BleUnavailableError("Bluetooth off"),
            OSError("transport unavailable"),
        ):
            with (
                self.subTest(error=error),
                mock.patch.object(cli, "detect_ports", return_value=[]),
                mock.patch.object(
                    tinytouch_transport, "list_endpoints", side_effect=error
                ),
                self.assertRaisesRegex(cli.ToolError, "No tinyTouch"),
            ):
                cli.choose_port(None)

        self.assertEqual(cli.current_port(BLE_PORT), BLE_PORT)
        self.assertEqual(cli.device_account(BLE_PORT), DEVICE_ID)

        ports_output = io.StringIO()
        with (
            contextlib.redirect_stdout(ports_output),
            mock.patch.object(cli, "detect_ports", return_value=[USB_PORT]),
            mock.patch.object(
                tinytouch_transport, "list_endpoints", return_value=[ble_endpoint]
            ),
        ):
            ports_args = cli.parser().parse_args(["ports", "--json"])
            ports_args.func(ports_args)
        self.assertEqual(json.loads(ports_output.getvalue()), [USB_PORT, BLE_PORT])

    def test_stage_ota_over_ble_uses_768_byte_chunks_window_1_and_reboots(self) -> None:
        self.assertEqual(cli.BLE_OTA_CHUNK_SIZE, 768)
        self.assertEqual(cli.BLE_OTA_WRITE_WINDOW, 1)
        self.assertTrue(cli.is_terminal("OTA REBOOT", "OK OTA REBOOT"))
        self.assertTrue(cli.is_terminal("OTA REBOOT", "ERR OTA REBOOT not_staged"))
        self.assertTrue(cli.is_terminal("BLE CLEAR_BONDS", "OK BLE CLEAR_BONDS"))
        self.assertTrue(cli.is_terminal("BLE CLEAR_BONDS", "ERR BLE CLEAR_BONDS"))

        image = bytes(range(256)) * 10  # 2560 bytes -> 768, 768, 768, 256
        digest = hashlib.sha256(image).hexdigest()
        connections: list[FakeTransportConnection] = []

        def responder(command: str):
            parts = command.split()
            if command == "PING":
                return "PONG 6"
            if command == "OTA ABORT":
                return "OK OTA ABORT"
            if command == "AUTH":
                return "OK AUTH"
            if parts[:2] == ["OTA", "BEGIN"]:
                return "OK OTA BEGIN next=0"
            if parts[:2] == ["OTA", "WRITE"]:
                offset = int(parts[3]) + len(base64.b64decode(parts[4]))
                return f"OK OTA WRITE next={offset}"
            if parts[:2] == ["OTA", "COMMIT"]:
                return "OK OTA STAGED power_cycle=required"
            if command == "OTA REBOOT":
                return "OK OTA REBOOT"
            raise AssertionError(f"Unexpected command: {command}")

        def fake_open_transport(port: str, *, timeout: float = 0.25, write_timeout: float = 2.0):
            self.assertEqual(port, BLE_PORT)
            self.assertEqual(timeout, 0.5)
            self.assertEqual(write_timeout, 5.0)
            conn = FakeTransportConnection(port, responder)
            connections.append(conn)
            return conn

        with (
            mock.patch.object(cli, "foreground_helper"),
            mock.patch.object(tinytouch_transport, "open_transport", side_effect=fake_open_transport),
            mock.patch.object(cli, "say"),
        ):
            cli.stage_ota(BLE_PORT, image, digest)

        self.assertEqual(len(connections), 1)
        conn = connections[0]
        self.assertTrue(conn.closed)
        self.assertEqual(conn.reset_calls, 1)
        self.assertEqual(conn.write_chunks, [768, 768, 768, 256])
        self.assertEqual(
            [cmd.split()[0] if not cmd.startswith("OTA ") else " ".join(cmd.split()[:2]) for cmd in conn.commands],
            [
                "PING",
                "OTA ABORT",
                "AUTH",
                "OTA BEGIN",
                "OTA WRITE",
                "OTA WRITE",
                "OTA WRITE",
                "OTA WRITE",
                "OTA COMMIT",
                "OTA REBOOT",
            ],
        )
        # Window=1: every OTA WRITE write must be followed by a readline before the next write.
        ota_write_start = conn.commands.index(next(c for c in conn.commands if c.startswith("OTA WRITE ")))
        first_write_trace = conn.write_read_trace.index("W:OTA")
        # Trace after OTA BEGIN (2 pairs: PING, OTA ABORT, AUTH, OTA BEGIN -> 8 entries)
        write_section = conn.write_read_trace[8:16]
        self.assertEqual(write_section, ["W:OTA", "R"] * 4)
        self.assertGreaterEqual(ota_write_start, 0)
        self.assertGreaterEqual(first_write_trace, 0)

    def test_stage_ota_translates_mid_upload_ble_error_and_timeout_to_tool_error(self) -> None:
        image = bytes(range(256)) * 6  # 1536 bytes -> two 768-byte chunks
        digest = hashlib.sha256(image).hexdigest()

        for error_kind, raised_exc, expected_cls, expected_msg in (
            (
                "ble_disconnect",
                tinytouch_ble.BleError("GATT write failed"),
                cli.ToolError,
                "GATT write failed",
            ),
            (
                "write_timeout",
                TimeoutError("BLE write timed out"),
                cli.SerialTimeout,
                "timed out",
            ),
        ):
            with self.subTest(error_kind=error_kind):
                write_count = 0
                commands: list[str] = []

                class FailingBleTransport(FakeTransportConnection):
                    def write(self, payload: bytes) -> int:
                        nonlocal write_count
                        command = payload.decode("ascii").strip()
                        commands.append(command)
                        if command.startswith("OTA WRITE "):
                            write_count += 1
                            if write_count == 2:
                                raise raised_exc
                        return super().write(payload)

                def responder(command: str):
                    parts = command.split()
                    if command == "PING":
                        return "PONG 6"
                    if command == "OTA ABORT":
                        return "OK OTA ABORT"
                    if command == "AUTH":
                        return "OK AUTH"
                    if parts[:2] == ["OTA", "BEGIN"]:
                        return "OK OTA BEGIN next=0"
                    if parts[:2] == ["OTA", "WRITE"]:
                        offset = int(parts[3]) + len(base64.b64decode(parts[4]))
                        return f"OK OTA WRITE next={offset}"
                    if parts[:2] == ["OTA", "ABORT"]:
                        return "OK OTA ABORT"
                    raise AssertionError(f"Unexpected command: {command}")

                conn = FailingBleTransport(BLE_PORT, responder)
                with (
                    mock.patch.object(cli, "foreground_helper"),
                    mock.patch.object(tinytouch_transport, "open_transport", return_value=conn),
                    mock.patch.object(cli, "say"),
                ):
                    with self.assertRaises(expected_cls) as ctx:
                        cli.stage_ota(BLE_PORT, image, digest)

                self.assertIsInstance(ctx.exception, cli.ToolError)
                self.assertNotIsInstance(ctx.exception, tinytouch_ble.BleError)
                self.assertIn(expected_msg, str(ctx.exception))
                self.assertTrue(commands[-1].startswith("OTA ABORT "))
                self.assertTrue(conn.closed)

    def test_stage_ota_handles_post_commit_reboot_ble_and_timeout_errors_without_abort(self) -> None:
        image = b"small-ble-image"
        digest = hashlib.sha256(image).hexdigest()

        for raised_exc in (
            tinytouch_ble.BleError("BLE device disconnected."),
            TimeoutError("BLE reboot write timeout"),
        ):
            with self.subTest(exc=type(raised_exc).__name__):
                commands: list[str] = []

                class RebootFailingTransport(FakeTransportConnection):
                    def write(self, payload: bytes) -> int:
                        command = payload.decode("ascii").strip()
                        commands.append(command)
                        if command == "OTA REBOOT":
                            raise raised_exc
                        return super().write(payload)

                def responder(command: str):
                    parts = command.split()
                    if command == "PING":
                        return "PONG 6"
                    if command == "OTA ABORT":
                        return "OK OTA ABORT"
                    if command == "AUTH":
                        return "OK AUTH"
                    if parts[:2] == ["OTA", "BEGIN"]:
                        return "OK OTA BEGIN next=0"
                    if parts[:2] == ["OTA", "WRITE"]:
                        offset = int(parts[3]) + len(base64.b64decode(parts[4]))
                        return f"OK OTA WRITE next={offset}"
                    if parts[:2] == ["OTA", "COMMIT"]:
                        return "OK OTA STAGED power_cycle=required"
                    raise AssertionError(f"Unexpected command: {command}")

                conn = RebootFailingTransport(BLE_PORT, responder)
                with (
                    mock.patch.object(cli, "foreground_helper"),
                    mock.patch.object(tinytouch_transport, "open_transport", return_value=conn),
                    mock.patch.object(cli, "say"),
                ):
                    with self.assertRaisesRegex(cli.ToolError, "staged") as ctx:
                        cli.stage_ota(BLE_PORT, image, digest)

                self.assertNotIsInstance(ctx.exception, tinytouch_ble.BleError)
                self.assertFalse(any(cmd.startswith("OTA ABORT ") for cmd in commands))
                self.assertTrue(conn.closed)

    def test_command_update_over_ble_reboots_waits_for_reconnect_and_reports_version(self) -> None:
        image_path = self.root / "signed.bin"
        payload = b"ble-ota-signed-firmware" * 100
        image_path.write_bytes(payload)

        status_attempts = 0
        all_commands: list[str] = []

        def open_ble(port: str, *, timeout: float = 0.25, write_timeout: float = 2.0):
            nonlocal status_attempts

            def responder(command: str):
                nonlocal status_attempts
                all_commands.append(command)
                parts = command.split()
                if command == "PING":
                    return "PONG 6"
                if command == "STATUS":
                    status_attempts += 1
                    if status_attempts == 1:
                        return "OK STATUS protocol=6 firmware=0.1.35 mode=ble sensor=ready"
                    if status_attempts == 2:
                        raise tinytouch_ble.BleError("BLE device disconnected.")
                    return "OK STATUS protocol=6 firmware=0.1.36 mode=ble sensor=ready"
                if command == "OTA ABORT":
                    return "OK OTA ABORT"
                if command == "AUTH":
                    return "OK AUTH"
                if parts[:2] == ["OTA", "BEGIN"]:
                    return "OK OTA BEGIN next=0"
                if parts[:2] == ["OTA", "WRITE"]:
                    offset = int(parts[3]) + len(base64.b64decode(parts[4]))
                    return f"OK OTA WRITE next={offset}"
                if parts[:2] == ["OTA", "COMMIT"]:
                    return "OK OTA STAGED power_cycle=required"
                if command == "OTA REBOOT":
                    return "OK OTA REBOOT"
                raise AssertionError(f"Unexpected command: {command}")

            return FakeTransportConnection(port, responder)

        output = io.StringIO()
        args = cli.parser().parse_args(["update", "--file", str(image_path), "--port", BLE_PORT])
        with (
            contextlib.redirect_stdout(output),
            mock.patch.object(cli, "foreground_helper"),
            mock.patch.object(tinytouch_transport, "open_transport", side_effect=open_ble),
            mock.patch.object(cli.time, "sleep") as sleep_mock,
            mock.patch.object(cli, "notify") as notify_mock,
        ):
            args.func(args)

        self.assertIn("OTA REBOOT", all_commands)
        self.assertGreaterEqual(status_attempts, 3)
        sleep_mock.assert_any_call(2.0)
        text = output.getvalue()
        self.assertIn("Update complete over BLE. tinyTouch is now running firmware 0.1.36.", text)
        self.assertNotIn("Unplug and reconnect", text)
        notify_mock.assert_called_once()
        self.assertNotIn("Unplug and reconnect", notify_mock.call_args.args[1])

    def test_command_update_release_over_ble_verifies_firmware_version(self) -> None:
        payload = b"release-ble-image" * 80
        digest = hashlib.sha256(payload).hexdigest()
        manifest = {
            "version": "0.1.36",
            "ota": {"file": "tiny_touch_unified.bin", "sha256": digest},
        }
        args = SimpleNamespace(
            port=BLE_PORT,
            firmware_only=True,
            release_version="0.1.36",
            firmware_file=None,
        )
        with (
            mock.patch.object(cli, "update_release", return_value=("https://release", manifest)),
            mock.patch.object(cli, "command_upgrade_helper"),
            mock.patch.object(cli, "status", return_value={"protocol": "6", "firmware": "0.1.35"}),
            mock.patch.object(cli, "download", return_value=payload),
            mock.patch.object(cli, "stage_ota") as stage_mock,
            mock.patch.object(
                cli,
                "wait_for_ble_reconnect",
                return_value={"protocol": "6", "firmware": "0.1.35"},
            ),
        ):
            with self.assertRaisesRegex(cli.ToolError, "0.1.35"):
                cli.command_update(args)
        stage_mock.assert_called_once_with(BLE_PORT, payload, digest)

    def test_command_setup_mode_ble_switches_discovers_pairs_and_installs_helper(self) -> None:
        self.assertEqual(cli.choose_mode("ble"), "ble")
        with mock.patch.object(cli, "say"), mock.patch.object(cli, "ask", return_value="b"):
            self.assertEqual(cli.choose_mode(None), "ble")

        device_private = ec.generate_private_key(ec.SECP256R1())
        device_public = device_private.public_key().public_bytes(
            serialization.Encoding.X962,
            serialization.PublicFormat.UncompressedPoint,
        )
        device_state = {
            "mode": "piv",
            "hosts": set(),
            "commands": [],
        }
        credentials: dict[tuple[str, str], str] = {}
        endpoint = tinytouch_transport.TransportEndpoint(
            port=BLE_PORT,
            device_id=DEVICE_ID,
            transport="ble",
            cb_uuid="cb-uuid-ble",
        )
        discovery_calls = 0

        def list_endpoints_side_effect(*, include_ble: bool = True, active_ble_scan: bool = False):
            nonlocal discovery_calls
            self.assertTrue(include_ble)
            self.assertTrue(active_ble_scan)
            discovery_calls += 1
            if discovery_calls == 1:
                return []
            return [endpoint]

        def responder(channel: str):
            def handle(command: str):
                device_state["commands"].append((channel, command))
                if command == "PING":
                    return "PONG 6"
                if command == "STATUS":
                    return (
                        f"OK STATUS protocol=6 firmware=0.1.36 mode={device_state['mode']} "
                        f"sensor=ready fingerprints=1 pair_wrap=1 hosts={len(device_state['hosts'])}"
                    )
                if command == "AUTH":
                    return "OK AUTH"
                if command == "SET MODE BLE":
                    device_state["mode"] = "ble"
                    return "OK SET MODE"
                if command == "HOST LIST":
                    ids = ",".join(sorted(device_state["hosts"])) or "none"
                    return f"OK HOST LIST ids={ids} capacity=8"
                if command.startswith("PAIR OPEN "):
                    peer_bytes = bytes.fromhex(command.split()[2])
                    peer_key = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), peer_bytes)
                    shared = device_private.exchange(ec.ECDH(), peer_key)
                    device_state["wrap_key"] = hashlib.sha256(
                        b"tinyTouch host pairing v1" + peer_bytes + device_public + shared
                    ).digest()
                    return f"OK PAIR OPEN {device_public.hex()}"
                if command.startswith("PAIR FINISH "):
                    packet = bytes.fromhex(command.split()[2])
                    identifier, iv, ciphertext = packet[:8], packet[8:20], packet[20:]
                    key = AESGCM(device_state["wrap_key"]).decrypt(iv, ciphertext, identifier)
                    self.assertEqual(identifier.hex(), hashlib.sha256(key).hexdigest()[:16])
                    device_state["hosts"].add(identifier.hex())
                    receipt = hmac.digest(key, packet, "sha256").hex()
                    return ["EVENT TOUCH", f"OK PAIR FINISH {receipt}"]
                raise AssertionError(f"Unexpected command on {channel}: {command}")

            return handle

        usb_conn = FakeTransportConnection(USB_PORT, responder("usb"))
        ble_conn = FakeTransportConnection(BLE_PORT, responder("ble"))
        fake_serial_mod = SimpleNamespace(Serial=mock.Mock(return_value=usb_conn))
        fake_usb_port_info = SimpleNamespace(device=USB_PORT, serial_number=DEVICE_ID)
        fake_ports_mod = SimpleNamespace(comports=mock.Mock(return_value=[fake_usb_port_info]))

        def prepare_password() -> None:
            cli._setup_password = bytearray(b"secret-mac-password")

        output = io.StringIO()
        args = cli.parser().parse_args(["setup", "--mode", "ble"])
        with (
            contextlib.redirect_stdout(output),
            mock.patch.dict(
                sys.modules,
                {"serial": fake_serial_mod, "tinytouch_ports": fake_ports_mod},
            ),
            mock.patch.object(cli, "require_macos"),
            mock.patch.object(cli, "foreground_helper"),
            mock.patch.object(cli, "detect_ports", return_value=[USB_PORT]),
            mock.patch.object(cli, "current_port", side_effect=lambda p: p),
            mock.patch.object(
                tinytouch_transport,
                "list_endpoints",
                side_effect=list_endpoints_side_effect,
            ),
            mock.patch.object(
                tinytouch_transport,
                "open_transport",
                side_effect=lambda p, **_kw: ble_conn,
            ),
            mock.patch.object(cli, "prepare_hid_password", side_effect=prepare_password),
            mock.patch.object(
                cli,
                "keychain_get",
                side_effect=lambda service, account: credentials.get((service, account)),
            ),
            mock.patch.object(
                cli,
                "keychain_set",
                side_effect=lambda service, account, value: credentials.update({(service, account): value}),
            ),
            mock.patch.object(cli, "install_helper") as install_mock,
            mock.patch.object(cli, "helper_loaded", return_value=True),
            mock.patch.object(cli, "notify"),
            mock.patch.object(cli.time, "sleep"),
        ):
            args.func(args)

        self.assertIn(("usb", "SET MODE BLE"), device_state["commands"])
        self.assertTrue(
            any(ch == "ble" and cmd.startswith("PAIR OPEN ") for ch, cmd in device_state["commands"])
        )
        self.assertTrue(
            any(ch == "ble" and cmd.startswith("PAIR FINISH ") for ch, cmd in device_state["commands"])
        )
        self.assertEqual(credentials[(cli.PASSWORD_SERVICE, DEVICE_ID)], "secret-mac-password")
        self.assertTrue(credentials[(cli.PAIRING_SERVICE, DEVICE_ID)].startswith("live1:"))
        install_mock.assert_called_once_with()
        text = output.getvalue()
        self.assertIn("System Settings → Bluetooth", text)
        self.assertIn("Ready (BLE).", text)

    def test_ble_clear_bonds_authorizes_clears_bonds_and_forgets_cached_device(self) -> None:
        commands: list[str] = []

        def responder(command: str):
            commands.append(command)
            if command == "PING":
                return "PONG 6"
            if command == "STATUS":
                return "OK STATUS protocol=6 firmware=0.1.36 mode=ble ble=1 ble_connected=yes ble_bonded=yes"
            if command == "AUTH":
                return "OK AUTH"
            if command == "BLE CLEAR_BONDS":
                return "OK BLE CLEAR_BONDS"
            raise AssertionError(f"Unexpected command: {command}")

        args = cli.parser().parse_args(["ble", "clear-bonds", "--port", BLE_PORT])
        output = io.StringIO()
        with (
            contextlib.redirect_stdout(output),
            mock.patch.object(cli, "foreground_helper"),
            mock.patch.object(
                tinytouch_transport,
                "open_transport",
                side_effect=lambda p, **_kw: FakeTransportConnection(p, responder),
            ),
            mock.patch.object(tinytouch_ble, "forget_ble_device") as forget_mock,
        ):
            args.func(args)

        self.assertEqual(commands, ["PING", "STATUS", "AUTH", "BLE CLEAR_BONDS"])
        forget_mock.assert_called_once_with(DEVICE_ID)
        self.assertIn(DEVICE_ID, output.getvalue())

    def test_ble_clear_bonds_device_error_preserves_cache(self) -> None:
        def responder(command: str):
            if command == "PING":
                return "PONG 6"
            if command == "STATUS":
                return "OK STATUS protocol=6 firmware=0.1.36 mode=ble"
            if command == "AUTH":
                return "OK AUTH"
            if command == "BLE CLEAR_BONDS":
                return "ERR BLE CLEAR_BONDS"
            raise AssertionError(f"Unexpected command: {command}")

        args = cli.parser().parse_args(["ble", "clear-bonds", "--port", BLE_PORT])
        with (
            mock.patch.object(cli, "foreground_helper"),
            mock.patch.object(
                tinytouch_transport,
                "open_transport",
                side_effect=lambda p, **_kw: FakeTransportConnection(p, responder),
            ),
            mock.patch.object(tinytouch_ble, "forget_ble_device") as forget_mock,
            self.assertRaises(cli.ToolError),
        ):
            args.func(args)
        forget_mock.assert_not_called()

    def test_command_mode_ble_and_status_summary_handle_ble_mode(self) -> None:
        endpoint = tinytouch_transport.TransportEndpoint(
            port=BLE_PORT, device_id=DEVICE_ID, transport="ble", cb_uuid="cb-uuid-ble"
        )
        mode_state = {"mode": "hid"}

        def responder(command: str):
            if command == "PING":
                return "PONG 6"
            if command == "STATUS":
                return (
                    f"OK STATUS protocol=6 firmware=0.1.36 mode={mode_state['mode']} "
                    "sensor=ready hosts=1 ble=1 ble_connected=yes ble_bonded=yes"
                )
            if command == "HOST LIST":
                return "OK HOST LIST ids=0011223344556677 capacity=8"
            if command == "AUTH":
                return "OK AUTH"
            if command == "SET MODE BLE":
                mode_state["mode"] = "ble"
                return "OK SET MODE"
            raise AssertionError(f"Unexpected command: {command}")

        usb_conn = FakeTransportConnection(USB_PORT, responder)
        ble_conn = FakeTransportConnection(BLE_PORT, responder)
        fake_serial_mod = SimpleNamespace(Serial=mock.Mock(return_value=usb_conn))
        fake_ports_mod = SimpleNamespace(
            comports=mock.Mock(
                return_value=[SimpleNamespace(device=USB_PORT, serial_number=DEVICE_ID)]
            )
        )

        output = io.StringIO()
        mode_args = cli.parser().parse_args(["mode", "ble", "--port", USB_PORT])
        with (
            contextlib.redirect_stdout(output),
            mock.patch.dict(
                sys.modules,
                {"serial": fake_serial_mod, "tinytouch_ports": fake_ports_mod},
            ),
            mock.patch.object(cli, "foreground_helper"),
            mock.patch.object(cli, "current_port", side_effect=lambda p: p),
            mock.patch.object(cli, "verify_hid_host"),
            mock.patch.object(
                tinytouch_transport, "list_endpoints", return_value=[endpoint]
            ),
            mock.patch.object(
                tinytouch_transport, "open_transport", return_value=ble_conn
            ),
            mock.patch.object(cli, "install_helper") as install_mock,
            mock.patch.object(cli, "helper_loaded", return_value=True),
            mock.patch.object(cli, "notify"),
            mock.patch.object(cli.time, "sleep"),
        ):
            mode_args.func(mode_args)

        install_mock.assert_called_once_with()
        self.assertIn("BLE mode is active.", output.getvalue())

        summary_output = io.StringIO()
        status_args = cli.parser().parse_args(["status", "--summary", "--port", BLE_PORT])
        with (
            contextlib.redirect_stdout(summary_output),
            mock.patch.object(cli, "foreground_helper"),
            mock.patch.object(
                tinytouch_transport,
                "open_transport",
                side_effect=lambda p, **_kw: FakeTransportConnection(p, responder),
            ),
        ):
            status_args.func(status_args)
        self.assertIn("BLE", summary_output.getvalue())
        self.assertIn("Connected", summary_output.getvalue())

    def test_serial_command_translates_ble_timeout_error_to_serial_timeout(self) -> None:
        class WriteTimeoutTransport(FakeTransportConnection):
            def write(self, payload: bytes) -> int:
                command = payload.decode("ascii").strip()
                if command == "STATUS":
                    raise TimeoutError("BLE operation timed out.")
                return super().write(payload)

        def responder(command: str):
            if command == "PING":
                return "PONG 6"
            raise AssertionError(f"Unexpected command: {command}")

        # Outside active foreground session.
        with (
            mock.patch.object(cli, "foreground_helper"),
            mock.patch.object(
                tinytouch_transport,
                "open_transport",
                side_effect=lambda p, **_kw: WriteTimeoutTransport(p, responder),
            ),
        ):
            with self.assertRaises(cli.SerialTimeout) as ctx:
                cli.serial_command(BLE_PORT, "STATUS", timeout=1)
        self.assertIsInstance(ctx.exception, cli.ToolError)
        self.assertIn("timed out", str(ctx.exception).lower())

        # Inside active foreground session.
        with (
            mock.patch.object(cli, "foreground_helper"),
            mock.patch.object(
                tinytouch_transport,
                "open_transport",
                side_effect=lambda p, **_kw: WriteTimeoutTransport(p, responder),
            ),
            cli.foreground_session(BLE_PORT),
        ):
            with self.assertRaises(cli.SerialTimeout) as in_ctx:
                cli.serial_command(BLE_PORT, "STATUS", timeout=1)
        self.assertIsInstance(in_ctx.exception, cli.ToolError)
        self.assertIn("timed out", str(in_ctx.exception).lower())

    def test_command_factory_reset_over_ble_completes_cleanup_after_bond_disconnect(self) -> None:
        for post_reset_exc in (
            tinytouch_ble.BleError("BLE device disconnected."),
            TimeoutError("BLE operation timed out."),
        ):
            with self.subTest(post_reset_exc=type(post_reset_exc).__name__):
                state = {"reset_done": False, "commands": []}

                def responder(command: str):
                    state["commands"].append(command)
                    if command == "PING":
                        return "PONG 6"
                    if command == "STATUS":
                        if state["reset_done"]:
                            raise post_reset_exc
                        return (
                            "OK STATUS protocol=6 firmware=0.1.36 mode=ble "
                            "sensor=ready fingerprints=1 hosts=1 piv=unconfigured"
                        )
                    if command == "AUTH":
                        return "OK AUTH"
                    if command == "RESET FACTORY":
                        state["reset_done"] = True
                        return "OK RESET FACTORY"
                    raise AssertionError(f"Unexpected command: {command}")

                output = io.StringIO()
                args = cli.parser().parse_args(["factory-reset", "--port", BLE_PORT])
                with (
                    contextlib.redirect_stdout(output),
                    mock.patch.object(cli, "foreground_helper"),
                    mock.patch.object(
                        tinytouch_transport,
                        "open_transport",
                        side_effect=lambda p, **_kw: FakeTransportConnection(p, responder),
                    ),
                    mock.patch.object(cli, "ask", return_value="y"),
                    mock.patch.object(cli, "paired_piv_identities", return_value=[]),
                    mock.patch.object(cli, "remove_helper") as remove_mock,
                    mock.patch.object(cli, "keychain_delete") as keychain_mock,
                    mock.patch.object(tinytouch_ble, "forget_ble_device") as forget_mock,
                ):
                    args.func(args)

                self.assertEqual(
                    state["commands"][:4],
                    ["PING", "STATUS", "AUTH", "RESET FACTORY"],
                )
                remove_mock.assert_called_once_with()
                keychain_mock.assert_has_calls(
                    [
                        mock.call(cli.PAIRING_SERVICE, DEVICE_ID),
                        mock.call(cli.PASSWORD_SERVICE, DEVICE_ID),
                    ]
                )
                forget_mock.assert_called_once_with(DEVICE_ID)
                self.assertIn("Factory reset complete.", output.getvalue())

        # If firmware rejects RESET FACTORY over BLE, local cleanup must NOT run.
        def failing_responder(command: str):
            if command == "PING":
                return "PONG 6"
            if command == "STATUS":
                return "OK STATUS protocol=6 firmware=0.1.36 mode=ble sensor=ready fingerprints=1"
            if command == "AUTH":
                return "OK AUTH"
            if command == "RESET FACTORY":
                return "ERR RESET FACTORY"
            raise AssertionError(f"Unexpected command: {command}")

        fail_args = cli.parser().parse_args(["factory-reset", "--port", BLE_PORT])
        with (
            mock.patch.object(cli, "foreground_helper"),
            mock.patch.object(
                tinytouch_transport,
                "open_transport",
                side_effect=lambda p, **_kw: FakeTransportConnection(p, failing_responder),
            ),
            mock.patch.object(cli, "ask", return_value="y"),
            mock.patch.object(cli, "paired_piv_identities", return_value=[]),
            mock.patch.object(cli, "remove_helper") as remove_mock,
            mock.patch.object(cli, "keychain_delete") as keychain_mock,
            mock.patch.object(tinytouch_ble, "forget_ble_device") as forget_mock,
            self.assertRaises(cli.ToolError),
        ):
            fail_args.func(fail_args)
        remove_mock.assert_not_called()
        keychain_mock.assert_not_called()
        forget_mock.assert_not_called()


if __name__ == "__main__":
    unittest.main()
