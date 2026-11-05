import base64
import http.client
import importlib.util
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "web-terminal.py"
spec = importlib.util.spec_from_file_location("web_terminal", SCRIPT)
web = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = web
spec.loader.exec_module(web)


class SettingsTests(unittest.TestCase):
    def test_missing_password_never_enables_terminal(self):
        for value in ("", "7681", "7681::"):
            with self.subTest(value=value):
                self.assertIsNone(web.terminal_settings({"TTYD_P1": value}, "p1").credential)
        self.assertIsNone(web.terminal_settings({}, "p2"))
        self.assertIsNone(web.terminal_settings({"TTYD_P2": "7682"}, "p2").credential)

    def test_shared_and_independent_passwords(self):
        env = {"SSH_USER": "owner", "SSH_PWD": "shared-secret", "TTYD_P2": "8080"}
        self.assertEqual(web.terminal_settings(env, "p1").credential, "owner:shared-secret")
        self.assertEqual(web.terminal_settings(env, "p2").credential, "owner:shared-secret")
        env["TTYD_P1"] = ":admin:separate:secret"
        self.assertEqual(web.terminal_settings(env, "p1").credential, "admin:separate:secret")

    def test_legacy_variables(self):
        env = {"TTYD": "admin:legacy-secret", "TTYD_PORT": "8080"}
        self.assertEqual(web.terminal_settings(env, "p1"), web.Terminal(8080, "admin:legacy-secret"))
        env["TTYD_P1"] = "9000"
        self.assertIsNone(web.terminal_settings(env, "p1").credential)

    def test_malformed_settings_fail_without_disclosing_secrets(self):
        secret = "private-test-secret"
        for value in (f"0:admin:{secret}", f"65536:admin:{secret}",
                      f"abc:admin:{secret}", f"7681::{secret}", "7681:admin:",
                      "7681:admin", f"7681:admin:{secret}\n", "7681:admin:" + "x" * 187):
            with self.subTest(value=value):
                with self.assertRaises(ValueError) as error:
                    web.terminal_settings({"TTYD_P1": value}, "p1")
                self.assertNotIn(secret, str(error.exception))
        for password in ("pwd123", "secret\ninjected"):
            with self.assertRaises(ValueError):
                web.terminal_settings({"SSH_PWD": password}, "p1")

    def test_credentials_are_one_argument_and_not_logged(self):
        password = "quotes'\" spaces & / % $ ` :secret"
        env = {"TTYD_P1": f"7681:admin:{password}"}
        with patch.dict(os.environ, env, clear=True), patch.object(sys, "argv", [str(SCRIPT), "p1"]), \
                patch.object(web.os, "execv", side_effect=SystemExit) as execute, \
                patch("builtins.print") as output:
            with self.assertRaises(SystemExit):
                web.main()
        args = execute.call_args.args[1]
        self.assertEqual(args[args.index("-c") + 1], f"admin:{password}")
        self.assertEqual(args[args.index("-d") + 1], "3")
        self.assertNotIn(password, str(output.call_args_list))


class StartupMigrationTests(unittest.TestCase):
    def test_old_volume_and_password_changes(self):
        # Exercise the real entrypoint in a redirected filesystem, with account
        # tools/Supervisor stubbed so the host's users and services are untouched.
        with tempfile.TemporaryDirectory() as directory:
            sandbox = Path(directory)
            home = sandbox / "root"
            conf = sandbox / "local-etc"
            binary = sandbox / "bin"
            for folder in (home / "boot/system.conf.d", conf / "fragments", binary,
                           sandbox / "etc/sudoers.d"):
                folder.mkdir(parents=True, exist_ok=True)
            for source in (ROOT / "fragments").glob("*.conf"):
                (conf / "fragments" / source.name).write_bytes(source.read_bytes())
            (conf / "supervisord.conf.template").write_bytes((ROOT / "supervisord.conf").read_bytes())
            (binary / "web-terminal.py").write_bytes(SCRIPT.read_bytes())
            for name in ("passwd", "chpasswd", "chown", "supervisord"):
                stub = binary / name
                stub.write_text("#!/bin/sh\nexit 0\n")
                stub.chmod(0o755)
            script = (ROOT / "entrypoint.sh").read_text()
            for old, new in (("/usr/local/etc", str(conf)), ("/usr/local/bin", str(binary)),
                             ("/usr/bin/supervisord", str(binary / "supervisord")),
                             ("/etc/", str(sandbox / "etc") + "/"), ('TARGET_HOME="/root"', f'TARGET_HOME="{home}"')):
                script = script.replace(old, new)
            entrypoint = sandbox / "entrypoint.sh"
            entrypoint.write_text(script)
            boot_conf = home / "supervisord.conf"
            state = home / "boot/.config_state"
            ttyd_conf = home / "boot/system.conf.d/ttyd.conf"
            boot_conf.write_text("old config")
            state.write_text("USER:root|P1:7681|P2:none")
            ttyd_conf.write_text("command=/usr/local/bin/ttyd -p 7681 -W bash\n")
            previous = state.read_text()
            for password in (None, "first-secret", "changed-secret", None):
                env = {"PATH": f"{binary}:/usr/bin:/bin", "SSH_USER": "root"}
                if password:
                    env["SSH_PWD"] = password
                result = subprocess.run(["sh", str(entrypoint)], env=env, capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("web-terminal.py p1", ttyd_conf.read_text())
                self.assertNotEqual(state.read_text(), previous)
                self.assertIn("AUTH:v2:", state.read_text())
                if password:
                    self.assertNotIn(password, state.read_text() + ttyd_conf.read_text() + result.stdout)
                else:
                    self.assertIn("已锁定账户密码登录", result.stdout)
                previous = state.read_text()


class HTTPTests(unittest.TestCase):
    def start_server(self, env, binary=None):
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            port = listener.getsockname()[1]
        env = dict(env)
        value = env.get("TTYD_P1", "")
        env["TTYD_P1"] = str(port) + (":" + value.split(":", 1)[1] if ":" in value else "")
        if binary:
            # Redirect only execv's executable in the child, exercising the real
            # wrapper/argument handling with an official ttyd binary from /tmp.
            code = ("import runpy,sys; scope=runpy.run_path(sys.argv[1]); "
                    "binary=sys.argv[2]; execute=scope['os'].execv; "
                    "scope['os'].execv=lambda _,args:execute(binary,args); "
                    "sys.argv=['web-terminal.py','p1']; scope['main']()")
            command = [sys.executable, "-c", code, str(SCRIPT), binary]
        else:
            command = [sys.executable, str(SCRIPT), "p1"]
        process = subprocess.Popen(command, env={"PATH": "/usr/bin:/bin", **env},
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.addCleanup(self.stop_server, process)
        for _ in range(100):
            if process.poll() is not None:
                self.fail(f"Server exited: {process.communicate()}")
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.1):
                    return port, process
            except OSError:
                time.sleep(0.02)
        self.fail("Server did not start")

    @staticmethod
    def stop_server(process):
        if process.poll() is None:
            process.terminate()
        process.communicate(timeout=5)

    def request(self, port, path="/", headers=None, method="GET"):
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
        try:
            connection.request(method, path, headers=headers or {})
            response = connection.getresponse()
            return response.status, dict(response.getheaders()), response.read()
        finally:
            connection.close()

    def test_setup_page_has_no_terminal_endpoints(self):
        port, _ = self.start_server({})
        for path in ("/", "/healthz"):
            status, headers, body = self.request(port, path)
            self.assertEqual(status, 200)
            self.assertIn("请先设置终端密码".encode(), body)
            self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertEqual(self.request(port, method="HEAD")[0], 200)
        for path in ("/token", "/ws", "/etc/passwd"):
            self.assertEqual(self.request(port, path)[0], 404)
        self.assertEqual(self.request(port, "/ws", {"Upgrade": "websocket"})[0], 403)

    @unittest.skipUnless(os.environ.get("TTYD_TEST_BINARY"), "Set TTYD_TEST_BINARY for real ttyd HTTP checks")
    def test_real_ttyd_requires_password_and_does_not_log_it(self):
        password = "quotes'\" spaces & / % $ ` :secret"
        port, process = self.start_server({"TTYD_P1": f"7681:admin:{password}"}, os.environ["TTYD_TEST_BINARY"])
        for path in ("/", "/token", "/healthz"):
            status, headers, _ = self.request(port, path)
            self.assertEqual(status, 401)
            self.assertIn("www-authenticate", {key.lower(): value for key, value in headers.items()})
        incorrect = base64.b64encode(b"admin:incorrect").decode()
        self.assertEqual(self.request(port, headers={"Authorization": f"Basic {incorrect}"})[0], 401)
        encoded = base64.b64encode(f"admin:{password}".encode()).decode()
        self.assertEqual(self.request(port, headers={"Authorization": f"Basic {encoded}"})[0], 200)
        websocket = {"Connection": "Upgrade", "Upgrade": "websocket",
                     "Sec-WebSocket-Version": "13", "Sec-WebSocket-Protocol": "tty",
                     "Sec-WebSocket-Key": base64.b64encode(b"0123456789abcdef").decode()}
        for token in (None, incorrect):
            headers = dict(websocket)
            if token:
                headers["Authorization"] = f"Basic {token}"
            try:
                status = self.request(port, "/ws", headers)[0]
            except http.client.RemoteDisconnected:
                status = 0
            self.assertNotEqual(status, 101, "Unauthenticated WebSocket must not upgrade")
        websocket["Authorization"] = f"Basic {encoded}"
        self.assertEqual(self.request(port, "/ws", websocket)[0], 101)
        process.terminate()
        stdout, stderr = process.communicate(timeout=5)
        for secret in (password.encode(), encoded.encode()):
            self.assertNotIn(secret, stdout + stderr)


if __name__ == "__main__":
    unittest.main()
