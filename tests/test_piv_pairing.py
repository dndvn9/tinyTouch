"""Verify PIV pairing separately from automatic login Keychain unlock."""

import unittest
from types import SimpleNamespace
from unittest import mock

from test_tinytouch_cli import cli

IDENTITY = "A" * 40
OTHER_IDENTITY = "B" * 40
KEYCHAIN_WARNING = (
    "User was successfully paired but user password will be required "
    "after next SmartCard login to unlock Login keychain."
)


class PivPairingTests(unittest.TestCase):
    def test_login_session_waits_for_selected_identity(self):
        with (
            mock.patch.object(cli, "run") as invoke,
            mock.patch.object(cli, "user_piv_identities",
                              side_effect=[[OTHER_IDENTITY], [IDENTITY]]) as read,
            mock.patch.object(cli.time, "sleep"),
        ):
            cli.pair_in_login_session(IDENTITY)
        invoke.assert_called_once_with(["/usr/sbin/sc_auth", "pairing_ui", "-f"],
                                       text=True, capture_output=True)
        self.assertEqual(read.call_count, 2)

    def test_login_session_rejects_other_card_at_timeout(self):
        with (
            mock.patch.object(cli, "run"),
            mock.patch.object(cli, "user_piv_identities", return_value=[OTHER_IDENTITY]),
            self.assertRaisesRegex(cli.ToolError, "has not paired"),
        ):
            cli.pair_in_login_session(IDENTITY, timeout=0)

    def setUp(self):
        self.args = SimpleNamespace(port="TT")
        self.enterContext(mock.patch.object(cli, "require_macos"))
        self.enterContext(mock.patch.object(cli, "choose_port", return_value="TT"))
        self.enterContext(
            mock.patch.object(cli, "prepare_piv_discovery", return_value=None)
        )
        self.enterContext(
            mock.patch.object(
                cli, "wait_for_piv_identities", return_value=([], [IDENTITY])
            )
        )
        self.enterContext(mock.patch.object(cli, "authorize_macos"))
        self.enterContext(mock.patch.object(cli, "unlock"))
        self.output = self.enterContext(mock.patch.object(cli, "say"))
        self.paired = self.enterContext(
            mock.patch.object(cli, "user_piv_identities", return_value=[IDENTITY])
        )
        self.run = self.enterContext(
            mock.patch.object(
                cli,
                "run",
                return_value=SimpleNamespace(stdout=KEYCHAIN_WARNING, stderr=""),
            )
        )

    def test_verified_pairing_survives_a_keychain_warning_on_either_stream(self):
        for stdout, stderr in ((KEYCHAIN_WARNING, ""), ("", KEYCHAIN_WARNING)):
            with self.subTest(stdout=bool(stdout)):
                self.run.reset_mock()
                self.output.reset_mock()
                self.run.return_value = SimpleNamespace(stdout=stdout, stderr=stderr)
                cli.command_pair(self.args)
                self.run.assert_called_once()
                self.assertNotIn("unpair", self.run.call_args.args[0])
                messages = [call.args[0] for call in self.output.call_args_list]
                self.assertIn("PIV pairing with this Mac is complete.", messages)
                self.assertIn(
                    "Keychain needs your Mac password after the next PIV login.",
                    messages,
                )

    def test_warning_without_selected_user_pairing_is_still_an_error(self):
        self.paired.return_value = [OTHER_IDENTITY]
        with self.assertRaisesRegex(cli.ToolError, "could not confirm PIV pairing"):
            cli.command_pair(self.args)
        messages = [call.args[0] for call in self.output.call_args_list]
        self.assertNotIn("PIV pairing with this Mac is complete.", messages)
        self.run.assert_called_once()

    def test_failed_pairing_verification_does_not_report_success(self):
        self.paired.side_effect = cli.ToolError("Could not read PIV pairings.")
        with self.assertRaisesRegex(cli.ToolError, "Could not read PIV pairings"):
            cli.command_pair(self.args)
        messages = [call.args[0] for call in self.output.call_args_list]
        self.assertNotIn("PIV pairing with this Mac is complete.", messages)

    def test_success_without_a_keychain_warning_does_not_add_warning_text(self):
        self.run.return_value = SimpleNamespace(
            stdout="User was successfully paired.", stderr=""
        )
        cli.command_pair(self.args)
        messages = [call.args[0] for call in self.output.call_args_list]
        self.assertIn("PIV pairing with this Mac is complete.", messages)
        self.assertFalse(any("Keychain needs" in message for message in messages))

    def test_authentication_failure_is_not_treated_as_a_keychain_warning(self):
        self.run.side_effect = cli.ToolError("Authentication failed.")
        with mock.patch.object(cli, "piv_identities", return_value=([], [IDENTITY])):
            with self.assertRaisesRegex(cli.ToolError, "Authentication failed"):
                cli.command_pair(self.args)
        messages = [call.args[0] for call in self.output.call_args_list]
        self.assertNotIn("PIV pairing with this Mac is complete.", messages)


class PivUnpairTests(unittest.TestCase):
    def setUp(self):
        def patch(name, **kwargs):
            return self.enterContext(mock.patch.object(cli, name, **kwargs))

        patch("choose_port", return_value="/dev/test")
        patch("foreground_session")
        self.device = {"protocol": "6", "firmware": "test", "piv_id": IDENTITY.lower()}
        patch("status", return_value=self.device)
        self.pairings = patch("user_piv_identities", side_effect=[[OTHER_IDENTITY, IDENTITY], [OTHER_IDENTITY]])
        self.run = patch("run")
        self.sudo = patch("run_sudo")
        self.enterContext(mock.patch.dict(cli.os.environ, {"TINYTOUCH_GUI": "1"}))
        self.user = cli.pwd.getpwuid(cli.os.getuid()).pw_name
        self.args = cli.parser().parse_args(["unpair", "--port", "/dev/test"])

    def test_gui_requests_admin_only_for_the_selected_identity_and_checks_result(self):
        self.args.func(self.args)
        command = self.run.call_args.args[0]
        self.assertEqual(command[:2], ["/usr/bin/osascript", "-e"])
        self.assertIn("/usr/sbin/sc_auth unpair -u ", command[2])
        self.assertIn("with administrator privileges", command[2])
        self.assertEqual(command[3:], ["--", self.user, IDENTITY])
        self.assertEqual(self.pairings.call_args_list, [mock.call(self.user)] * 2)
        self.sudo.assert_not_called()

    def test_unpaired_or_invalid_identity_never_requests_privileges(self):
        self.pairings.side_effect = [[OTHER_IDENTITY]]
        self.args.func(self.args)
        for invalid in ("", OTHER_IDENTITY + " extra"):
            self.device["piv_id"] = invalid
            with self.assertRaisesRegex(cli.ToolError, "did not report a PIV identity"):
                self.args.func(self.args)
        self.run.assert_not_called()
        self.sudo.assert_not_called()

    def test_cli_fails_if_macos_still_lists_target_after_unpair(self):
        self.pairings.side_effect = [[IDENTITY], [IDENTITY]]
        with mock.patch.dict(cli.os.environ, {"TINYTOUCH_GUI": "0"}):
            with self.assertRaisesRegex(cli.ToolError, "still lists"):
                self.args.func(self.args)
        self.sudo.assert_called_once_with(["/usr/sbin/sc_auth", "unpair", "-u", self.user, "-h", IDENTITY])


class UserPivIdentityTests(unittest.TestCase):
    def test_verification_reads_only_the_current_users_registered_hashes(self):
        result = SimpleNamespace(
            returncode=0,
            stdout=f"Hash: {IDENTITY.lower()}\nHash: {OTHER_IDENTITY}\n",
        )
        with (
            mock.patch.object(cli.getpass, "getuser", return_value="test-user"),
            mock.patch.object(cli.subprocess, "run", return_value=result) as command,
        ):
            self.assertEqual(cli.user_piv_identities(), [IDENTITY, OTHER_IDENTITY])
        command.assert_called_once_with(
            ["sc_auth", "list", "-u", "test-user"],
            check=False,
            text=True,
            capture_output=True,
        )

    def test_native_list_failure_cannot_confirm_pairing(self):
        result = SimpleNamespace(returncode=1, stdout=f"Hash: {IDENTITY}\n")
        with mock.patch.object(cli.subprocess, "run", return_value=result):
            with self.assertRaisesRegex(cli.ToolError, "Could not read PIV pairings"):
                cli.user_piv_identities()


if __name__ == "__main__":
    unittest.main()
