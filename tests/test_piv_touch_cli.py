"""User setting and temporary discovery during PIV pairing."""
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from test_tinytouch_cli import cli


class PivTouchCliTests(unittest.TestCase):
    def test_sudo_askpass_answers_only_named_card(self):
        with tempfile.TemporaryDirectory() as directory:
            helper = Path(directory) / "askpass"
            helper.write_text(cli.PIV_SUDO_ASKPASS)
            for prompt, accepted in (
                ("Enter PIN for 'tinyTouch PIV Authentication': ", True),
                ("Password:", False), ("Enter PIN: ", False),
                ("Enter PIN for 'Other card': ", False),
            ):
                with self.subTest(prompt=prompt):
                    result = subprocess.run(["/bin/sh", str(helper), prompt], capture_output=True)
                    self.assertEqual(result.returncode == 0, accepted)
                    self.assertEqual(result.stdout, b"111111\n" if accepted else b"")

    def test_sudo_checks_identity_and_fingerprint_before_validation(self):
        args = cli.parser().parse_args(["sudo", "--port", "TT"])
        identity = "A" * 40
        device = dict(mode="piv", piv="ready", piv_auth="1", piv_touch_active="on", piv_id=identity)
        self.enterContext(mock.patch.object(cli.sys, "platform", "darwin"))
        self.enterContext(mock.patch.object(cli.sys.stdin, "isatty", return_value=True))
        self.enterContext(mock.patch.object(cli, "foreground_session"))
        self.enterContext(mock.patch.object(cli, "status", return_value=device))
        registered = self.enterContext(mock.patch.object(cli, "user_piv_identities", return_value=[]))
        seen = self.enterContext(mock.patch.object(cli, "paired_piv_identities", return_value=[identity]))
        touch = self.enterContext(mock.patch.object(cli, "serial_command"))
        sudo = self.enterContext(mock.patch.object(cli.subprocess, "run"))
        with self.assertRaisesRegex(cli.ToolError, "Pair this device"):
            cli.command_sudo(args)
        touch.assert_not_called()
        registered.return_value = [identity]
        touch.side_effect = cli.ToolError("no_match")
        with self.assertRaisesRegex(cli.ToolError, "no_match"):
            cli.command_sudo(args)
        seen.assert_not_called()
        sudo.assert_not_called()
        touch.side_effect = None
        seen.return_value = [identity, "B" * 40]
        with self.assertRaisesRegex(cli.ToolError, "other paired smart card"):
            cli.command_sudo(args)
        sudo.assert_not_called()
        seen.return_value = [identity]
        sudo.return_value = subprocess.CompletedProcess(["/usr/bin/sudo", "-k"], 1)
        with self.assertRaisesRegex(cli.ToolError, "timestamp"):
            cli.command_sudo(args)
        sudo.assert_called_once_with(["/usr/bin/sudo", "-k"], check=False)
        sudo.reset_mock()

        def validate(command, check, env=None):
            if command == ["/usr/bin/sudo", "-k"]:
                return subprocess.CompletedProcess(command, 0)
            self.assertEqual(command, ["/usr/bin/sudo", "-A", "-v"])
            self.assertTrue(Path(env["SUDO_ASKPASS"]).is_file())
            self.assertNotIn("SUDO_PROMPT", env)
            return subprocess.CompletedProcess(command, 0)
        sudo.side_effect = validate
        cli.command_sudo(args)
        self.assertEqual([call.args[0] for call in sudo.call_args_list], [
            ["/usr/bin/sudo", "-k"], ["/usr/bin/sudo", "-A", "-v"],
        ])
        self.assertFalse(Path(sudo.call_args.kwargs["env"]["SUDO_ASKPASS"]).exists())
        self.assertEqual(touch.call_args.args, ("TT", "PIV AUTH"))

    def test_setting_saves_verifies_and_requests_reconnect(self):
        for state, value in (("on", 1), ("off", 0)):
            with (
                self.subTest(state=state),
                mock.patch.object(cli, "choose_port", return_value="TT"),
                mock.patch.object(cli, "foreground_session"),
                mock.patch.object(cli, "status", side_effect=[
                    {"firmware": "0.1.30", "protocol": "6", "piv_touch": "off"}, {"piv_touch": state},
                ]),
                mock.patch.object(cli, "unlock") as unlock,
                mock.patch.object(cli, "serial_command") as command,
                mock.patch.object(cli, "say") as output,
            ):
                args = cli.parser().parse_args(["piv-touch", state])
                args.func(args)
                unlock.assert_called_once()
                command.assert_called_once_with("TT", f"SET PIV_TOUCH {value}", timeout=5)
                self.assertIn("reconnect", " ".join(c.args[0] for c in output.call_args_list))

    def test_old_firmware_and_failed_save_never_claim_success(self):
        for device, error in (({"firmware": "0.1.30", "protocol": "6"}, "does not support"),
                              ({"firmware": "0.1.30", "protocol": "6", "piv_touch": "off"}, "ERR SET")):
            with (
                self.subTest(device=device),
                mock.patch.object(cli, "choose_port", return_value="TT"),
                mock.patch.object(cli, "foreground_session"),
                mock.patch.object(cli, "status", return_value=device),
                mock.patch.object(cli, "unlock") as unlock,
                mock.patch.object(cli, "serial_command", side_effect=cli.ToolError("ERR SET")),
                mock.patch.object(cli, "say") as output,
            ):
                args = cli.parser().parse_args(["piv-touch", "on"])
                with self.assertRaisesRegex(cli.ToolError, error):
                    args.func(args)
                output.assert_not_called()
                if "piv_touch" not in device:
                    unlock.assert_not_called()

    def test_hidden_pairing_identity_opens_after_authorization_and_closes_serial(self):
        events = []
        session = mock.MagicMock()
        session.__exit__.side_effect = lambda *a: events.append("close")
        with (
            mock.patch.object(cli, "foreground_session", return_value=session),
            mock.patch.object(cli, "status", return_value={
                "piv_touch_active": "on", "piv_visible": "no", "mode": "piv", "piv": "ready",
            }),
            mock.patch.object(cli, "unlock", side_effect=lambda *a, **k: events.append("auth")),
            mock.patch.object(cli, "serial_command", side_effect=lambda *a, **k:
                              events.append(a[1]) or ["OK PIV OPEN reconnect=required"]),
            mock.patch.object(cli.time, "sleep", side_effect=lambda *a: events.append("wait")),
            mock.patch.object(cli, "fresh_status", side_effect=lambda *a: events.append("status")),
        ):
            self.assertTrue(cli.prepare_piv_discovery("TT"))
        self.assertEqual(events, ["auth", "PIV OPEN", "close", "wait", "status"])

    def test_existing_firmware_or_visible_card_needs_no_open_command(self):
        for device in ({}, {"piv_touch_active": "off"}, {
            "piv_touch_active": "on", "piv_visible": "yes", "mode": "piv", "piv": "ready",
        }):
            with (
                self.subTest(device=device),
                mock.patch.object(cli, "foreground_session"),
                mock.patch.object(cli, "status", return_value=device),
                mock.patch.object(cli, "unlock") as unlock,
                mock.patch.object(cli, "serial_command") as command,
            ):
                result = cli.prepare_piv_discovery("TT")
                self.assertIs(result, False if device.get("piv_visible") == "yes" else None)
                unlock.assert_not_called()
                command.assert_not_called()

    def test_pairing_refresh_renews_visible_card_without_serial_reconnect(self):
        with (
            mock.patch.object(cli, "foreground_session"),
            mock.patch.object(cli, "status", return_value={
                "piv_touch_active": "on", "piv_visible": "yes", "mode": "piv", "piv": "ready",
            }),
            mock.patch.object(cli, "unlock") as unlock,
            mock.patch.object(cli, "serial_command", return_value=["OK PIV OPEN reconnect=none"]) as command,
            mock.patch.object(cli.time, "sleep") as sleep,
        ):
            self.assertFalse(cli.prepare_piv_discovery("TT", refresh=True))
            unlock.assert_called_once()
            command.assert_called_once_with("TT", "PIV OPEN", timeout=5)
            sleep.assert_not_called()

    def test_pairing_waits_if_visibility_expired_during_authorization(self):
        with (
            mock.patch.object(cli, "foreground_session"),
            mock.patch.object(cli, "status", return_value={
                "piv_touch_active": "on", "piv_visible": "yes", "mode": "piv", "piv": "ready",
            }),
            mock.patch.object(cli, "unlock"),
            mock.patch.object(cli, "serial_command", return_value=["OK PIV OPEN reconnect=required"]),
            mock.patch.object(cli.time, "sleep") as sleep,
            mock.patch.object(cli, "fresh_status") as status,
        ):
            self.assertTrue(cli.prepare_piv_discovery("TT", refresh=True))
            sleep.assert_called_once()
            status.assert_called_once_with("TT", {"piv_visible": "yes"})


if __name__ == "__main__":
    unittest.main()
