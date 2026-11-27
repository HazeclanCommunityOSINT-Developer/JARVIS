import os
import tempfile
import time
import unittest
from unittest import mock

from jarvis_debug_terminal import BrowserTerminal


class BrowserTerminalTests(unittest.TestCase):
    def setUp(self):
        self.workspace = tempfile.TemporaryDirectory()
        self.terminal = BrowserTerminal(self.workspace.name)

    def tearDown(self):
        self.workspace.cleanup()

    def test_container_arguments_are_confined_and_hardened(self):
        args = self.terminal._container_args("podman", "/usr/bin/podman", "test-shell")
        self.assertIn("--network=none", args)
        self.assertIn("--read-only", args)
        self.assertIn("--cap-drop=ALL", args)
        self.assertIn("--security-opt=no-new-privileges", args)
        self.assertIn("--userns=keep-id", args)
        mount = args[args.index("--mount") + 1]
        self.assertEqual(
            mount,
            f"type=bind,source={os.path.realpath(self.workspace.name)},"
            "target=/workspace,rw",
        )
        self.assertEqual(
            args[-5:],
            ["jarvis-debug:latest", "/bin/bash", "--noprofile", "--norc", "-i"],
        )
        self.assertNotIn("/var/run/docker.sock", args)
        self.assertNotIn("--privileged", args)

    def test_docker_does_not_get_podman_user_namespace_option(self):
        args = self.terminal._container_args("docker", "/usr/bin/docker", "test-shell")
        self.assertNotIn("--userns=keep-id", args)

    def test_start_requires_existing_workspace_before_runtime(self):
        terminal = BrowserTerminal(os.path.join(self.workspace.name, "missing"))
        with mock.patch("jarvis_debug_terminal.shutil.which") as which:
            with self.assertRaisesRegex(RuntimeError, "workspace does not exist"):
                terminal.start()
        which.assert_not_called()

    def test_workspace_cannot_be_a_symlink(self):
        link = os.path.join(self.workspace.name, "workspace-link")
        os.symlink(self.workspace.name, link)
        with self.assertRaisesRegex(ValueError, "symbolic link"):
            BrowserTerminal(link)

    def test_start_rejects_nested_mounts(self):
        with mock.patch.object(self.terminal, "_has_nested_mount", return_value=True):
            with self.assertRaisesRegex(RuntimeError, "mounted filesystem"):
                self.terminal.start()

    def test_start_explains_missing_container_runtime(self):
        with mock.patch("jarvis_debug_terminal.shutil.which", return_value=None):
            with self.assertRaisesRegex(RuntimeError, "Podman or Docker"):
                self.terminal.start()

    def test_start_requires_image_to_be_built_locally(self):
        with mock.patch("jarvis_debug_terminal.shutil.which", return_value="/usr/bin/podman"), \
                mock.patch("jarvis_debug_terminal.subprocess.run") as run:
            run.return_value.returncode = 1
            with self.assertRaisesRegex(RuntimeError, "not available locally"):
                self.terminal.start()
        run.assert_called_once()

    def test_read_and_close_require_a_valid_session_token(self):
        for operation in (
            lambda: self.terminal.read("invalid"),
            lambda: self.terminal.write("invalid", "echo test"),
            lambda: self.terminal.close("invalid"),
            lambda: self.terminal.resize("invalid", 80, 24),
        ):
            with self.subTest(operation=operation):
                with self.assertRaises(PermissionError):
                    operation()

    def test_write_sends_command_and_interrupt_to_the_pty(self):
        self.terminal._session = {
            "token": "session-token",
            "last_activity": time.monotonic(),
            "fd": 9,
        }
        with mock.patch.object(self.terminal, "_running", return_value=True), \
                mock.patch("jarvis_debug_terminal.select.select",
                           return_value=([], [9], [])), \
                mock.patch("jarvis_debug_terminal.os.write") as write:
            self.terminal.write("session-token", "echo confined")
            self.terminal.write("session-token", "", interrupt=True)
        self.assertEqual(write.call_args_list[0].args, (9, b"echo confined\n"))
        self.assertEqual(write.call_args_list[1].args, (9, b"\x03"))

    def test_write_rejects_nul_and_oversized_input(self):
        self.terminal._session = {
            "token": "session-token",
            "last_activity": time.monotonic(),
            "fd": 9,
        }
        with self.assertRaisesRegex(ValueError, "without NUL"):
            self.terminal.write("session-token", "bad\x00input")
        with self.assertRaisesRegex(ValueError, "exceeds 4096"):
            self.terminal.write("session-token", "x" * 4097)

    def test_close_active_stops_and_forgets_the_session(self):
        session = {"closed": mock.Mock()}
        self.terminal._session = session
        with mock.patch.object(self.terminal, "_terminate") as terminate:
            self.terminal.close_active()
        terminate.assert_called_once_with(session)
        self.assertIsNone(self.terminal._session)
        session["closed"].set.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
