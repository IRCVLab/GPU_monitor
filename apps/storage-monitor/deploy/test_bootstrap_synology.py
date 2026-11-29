"""bootstrap-synology.py: what it sends the DSM host, the authorized_keys it leaves, and that the password never leaks."""
from __future__ import annotations

import base64
import importlib.util
import io
import json
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

APP_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP_ROOT))

from agent.bootstrap import fixtures  # noqa: E402

spec = importlib.util.spec_from_file_location("bootstrap_synology", APP_ROOT / "deploy/bootstrap-synology.py")
tool = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = tool
spec.loader.exec_module(tool)
hostsetup = sys.modules["hostsetup"]

PASSWORD = "correct horse battery staple"
SHA, NEWER = "a" * 40, "b" * 40
ROOT = tool.ROOT
HOME = "/var/services/homes/admin"
KEYS = HOME + "/.ssh/authorized_keys"
STAGING = "/tmp/storage-viz-setup.Ab12Cd"
CENTRAL_KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIGNlbnRyYWwta2V5LWZvci10ZXN0cw storage-viz@central"
GATE = f"/usr/bin/python3 -I {ROOT}/bootstrap/gate.py --root {ROOT} --no-units"
GATE_LINE = f'restrict,command="{GATE}" {CENTRAL_KEY}'.encode()
SUDO = ["sudo", "-S", "-k", "-p", "", "--"]
# The admin's own lines: a comment, a key with options, and a last line with no newline.
ADMIN_KEYS = (b"# laptop\nssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIGxhcHRvcA me@laptop\r\n"
              b'from="10.0.0.0/8" ssh-rsa AAAAB3NzaC1yc2EAAAADAQABAAABAQ== ops')


def ok(text=""):
    return tool.Reply(0, text.encode() if isinstance(text, str) else text, b"")


class FakeSynology:
    """The DSM host as the tool sees it over ssh."""

    def __init__(self, keys=ADMIN_KEYS):
        self.calls = []  # (user, key, argv, stdin)
        self.files = {}
        self.subvolume = False
        self.tasks = {1: "DSM auto update"}
        self.current = self.previous = None
        self.update_exit = 0
        self.webapi_works = True
        self.account = {"uid": 1024, "gid": 100, "group": "users", "home": HOME, "shell": "/bin/sh"}
        self.stat = {"home": {"uid": 1024, "gid": 100, "mode": 0o755, "dir": True},
                     "ssh": {"uid": 1024, "gid": 100, "mode": 0o700, "dir": True},
                     "keys": {"uid": 1024, "gid": 100, "mode": 0o600, "dir": False} if keys is not None else None}
        if keys is not None:
            self.files[KEYS] = keys
        self.modes = {}

    def run(self, user, key, command, stdin):
        argv = shlex.split(command)
        self.calls.append((user, key, argv, stdin))
        if key == Path("/keys/central"):
            return self.gate(user, argv)
        assert user == "admin" and key is None, "the admin logs in with the password"
        if argv[:len(SUDO)] == SUDO:
            assert stdin == PASSWORD.encode() + b"\n", "a sudo command gets the password and nothing else"
            return self.sudo(argv[len(SUDO):])
        assert PASSWORD.encode() not in stdin
        if argv[:2] == ["mktemp", "-d"]:
            return ok(STAGING + "\n")
        if argv[:2] == ["sh", "-c"]:
            self.files[argv[4]] = stdin
            return ok()
        if argv[:2] == ["rm", "-rf"]:
            return ok()
        raise AssertionError(f"unexpected command {argv}")

    def sudo(self, argv):
        if argv[:3] == [tool.PYTHON, "-I", "-c"]:
            if argv[4] != "admin" and argv[4] != self.account.get("name", "admin"):
                return tool.Reply(1, b"", b"KeyError: getpwnam(): name not found")
            keys = self.files.get(KEYS)
            return ok(json.dumps(dict(self.account, stat=self.stat,
                                      keys=base64.b64encode(keys).decode() if keys is not None else None)))
        if argv[:2] == ["sh", "-c"] and "btrfs subvolume create" in argv[2]:
            self.subvolume = True
            return ok()
        if argv[:2] == ["install", "-d"]:
            if argv[-1] == HOME + "/.ssh":
                self.stat["ssh"] = {"uid": int(argv[3]), "gid": int(argv[5]), "mode": int(argv[7], 8), "dir": True}
            return ok()
        if argv[0] == "install":
            self.files[argv[-1]] = self.files[argv[-2]]
            self.modes[argv[-1]] = (int(argv[2]) if argv[2].isdigit() else argv[2], argv[4], argv[6])
            return ok()
        if argv[:3] == ["mv", "-f", "--"]:
            self.files[argv[4]] = self.files.pop(argv[3])
            uid, gid, mode = self.modes.pop(argv[3])
            self.stat["keys"] = {"uid": uid, "gid": int(gid), "mode": int(mode, 8), "dir": False}
            return ok()
        if argv[0] == "chmod":
            label = "home" if argv[2] == HOME else "ssh"
            self.stat[label]["mode"] = int(argv[1], 8)
            return ok()
        if argv[0] == "readlink":
            return ok(f"releases/{self.current}\n") if self.current else tool.Reply(1, b"", b"")
        if argv[:2] == [tool.PYTHON, "-I"]:
            if self.update_exit == 0:
                _action, sha = self.files[f"{ROOT}/data/update/incoming/activate"].decode().split()
                self.previous, self.current = self.current, sha
            return tool.Reply(self.update_exit, b"", b"")
        if argv[:2] == ["cat", f"{ROOT}/data/update/state.json"]:
            return ok(json.dumps({"active": self.current, "previous": self.previous, "last_attempt": {}}))
        if argv[:2] == ["test", "-f"]:
            return ok() if argv[2] in self.files else tool.Reply(1, b"", b"")
        if argv == [tool.SYNOSCHEDTASK, "--get"]:
            return ok("".join(f"User: [root]\nID: [{i}]\nName: [{n}]\nState: [enabled]\n\n" for i, n in self.tasks.items()))
        if argv[0] == tool.SYNOWEBAPI:
            if not self.webapi_works:
                return ok('{"error":{"code":103},"success":false}')
            params = dict(arg.split("=", 1) for arg in argv[2:])
            assert params["api"] == "SYNO.Core.TaskScheduler" and params["method"] == "create"
            assert json.loads(params["extra"])["script"] == tool.TASK_COMMAND
            assert json.loads(params["schedule"])["repeat_min"] == 5 and json.loads(params["schedule"])["repeat_date"] == 1001 and json.loads(params["owner"]) == "root"
            self.tasks[max(self.tasks) + 1] = json.loads(params["name"])
            return ok('{"data":{"id":7},"success":true}')
        if argv[:2] == [tool.SYNOSCHEDTASK, "--del"]:
            del self.tasks[int(argv[2].split("=")[1])]
            return ok()
        raise AssertionError(f"unexpected sudo command {argv}")

    def gate(self, user, argv):
        assert argv == ["observe"]
        lines = self.files.get(KEYS, b"").split(b"\n")
        if GATE_LINE.replace(b"admin", user.encode()) not in lines and GATE_LINE not in lines:
            return tool.Reply(255, b"", b"Permission denied (publickey)")
        body = json.dumps({"scheduler": "cron", "scan": {"state": "idle"},
                           "agent": {"release_sha": self.current, "health": "ok"}}).encode()
        return tool.Reply(0, b"storage-viz-gate/1 ok %d\n" % len(body) + body, b"")

    def commands(self):
        return [argv for _u, _k, argv, _s in self.calls]

    def sudo_commands(self):
        return [argv[len(SUDO):] for argv in self.commands() if argv[:len(SUDO)] == SUDO]


@unittest.skipUnless(shutil.which("ssh-keygen"), "ssh-keygen is required for signature checks")
class BootstrapSynologyTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="sv-synology-test."))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.key = fixtures.SigningKey(self.tmp)
        self.signers = self.key.write_allowed_signers(self.tmp / "allowed_signers")
        self.bundle_dir = self.write_bundle(self.tmp / "agent", SHA)
        self.public = self.tmp / "central.pub"
        self.public.write_text(CENTRAL_KEY + "\n")
        self.host = FakeSynology()
        self.output = []

    def write_bundle(self, directory, sha, signature=None):
        directory.mkdir(parents=True, exist_ok=True)
        data = fixtures.bundle(sha)
        (directory / hostsetup.BUNDLE).write_bytes(data)
        (directory / hostsetup.SIGNATURE).write_bytes(self.key.sign(data) if signature is None else signature)
        (directory / hostsetup.METADATA).write_text(json.dumps({"source_sha": sha, "release_seq": 100}))
        return directory

    def main(self, *extra, environ=None, stdin=""):
        argv = ["--host", "166.104.168.169", "--bundle-dir", str(self.bundle_dir), "--signers", str(self.signers), *extra]
        if "--revert" not in extra and "--upgrade" not in extra:
            argv += ["--monitoring-key", str(self.public), "--monitoring-identity", "/keys/central"]
        environ = {tool.PASSWORD_ENV: PASSWORD} if environ is None else environ
        return tool.main(argv, runner=self.host, environ=environ, stdin=io.StringIO(stdin), say=self.output.append)

    def assert_no_leak(self):
        for _user, _key, argv, _stdin in self.host.calls:
            self.assertNotIn(PASSWORD, " ".join(argv))
        self.assertNotIn(PASSWORD, "\n".join(self.output))

    def test_install_lays_out_the_subvolume_installs_the_release_and_ends_with_observe(self):
        self.assertEqual(self.main(), 0, self.output)
        sudo = self.host.sudo_commands()
        self.assertEqual(sudo[0][:3], [tool.PYTHON, "-I", "-c"], "the gate account is read first")
        self.assertEqual(sudo[1], ["sh", "-c", 'test -d "$1" || btrfs subvolume create "$1"', "sh", ROOT])
        self.assertEqual(sudo[2:5], [
            ["install", "-d", "-o", "root", "-g", "root", "-m", "0755", ROOT, f"{ROOT}/opt", f"{ROOT}/opt/releases",
             f"{ROOT}/bootstrap", f"{ROOT}/home"],
            ["install", "-d", "-o", "root", "-g", "users", "-m", "2750", f"{ROOT}/data", f"{ROOT}/run",
             f"{ROOT}/data/captures", f"{ROOT}/data/update", f"{ROOT}/data/update/incoming"],
            ["install", "-d", "-o", "root", "-g", "users", "-m", "2770", f"{ROOT}/data/requests"]])
        self.assertIn(["install", "-o", "root", "-g", "root", "-m", "0755", f"{STAGING}/cron.sh", tool.CRON_SCRIPT], sudo)
        self.assertIn([tool.PYTHON, "-I", f"{ROOT}/bootstrap/update.py", "--root", ROOT], sudo)
        self.assertEqual(self.host.current, SHA)
        self.assertEqual(list(self.host.tasks.values()), ["DSM auto update", "storage-viz agent"])
        self.assertEqual(self.host.calls[-1][:3], ("admin", Path("/keys/central"), ["observe"]))
        self.assertTrue(self.host.subvolume)
        self.assert_no_leak()

    def test_agent_config_and_cron_script(self):
        self.assertEqual(self.main(), 0, self.output)
        path = self.tmp / "agent.yaml"
        path.write_bytes(self.host.files[f"{ROOT}/agent.yaml"])
        from agent.storage_viz_agent import config as agent_config
        cfg = agent_config.load_config(path)
        self.assertEqual((cfg.server_id, cfg.host_profile, cfg.volume_aliases, dict(cfg.volume_media), str(cfg.data_dir)),
                         ("ark", "synology", {"/volume1": "ark-volume1"}, {"/volume1": "hdd"}, f"{ROOT}/data"))
        script = self.host.files[tool.CRON_SCRIPT].decode()
        agent = f"{ROOT}/opt/current/bin/storage-viz-agent run --config {ROOT}/agent.yaml --scheduled"
        self.assertIn(f"exec nice -n 10 ionice -c3 {agent}\n", script)
        self.assertTrue(script.endswith(f"exec nice -n 10 {agent}\n"), "without ionice the agent still runs")
        for name in ("gate.py", "update.py", "allowed_signers"):
            self.assertEqual(self.host.files[f"{ROOT}/bootstrap/{name}"], (APP_ROOT / "agent/bootstrap" / name).read_bytes())

    def test_the_gate_line_is_appended_and_every_other_line_kept_byte_for_byte(self):
        self.assertEqual(self.main(), 0, self.output)
        self.assertEqual(self.host.files[KEYS], ADMIN_KEYS + b"\n" + GATE_LINE + b"\n")
        self.assertEqual(self.host.stat["keys"], {"uid": 1024, "gid": 100, "mode": 0o600, "dir": False}, "owner and mode kept")

    def test_a_rerun_writes_nothing(self):
        self.assertEqual(self.main(), 0, self.output)
        first = len(self.host.calls)
        self.assertEqual(self.main(), 0, self.output)
        again = [argv[len(SUDO):] for _u, _k, argv, _s in self.host.calls[first:] if argv[:len(SUDO)] == SUDO]
        self.assertFalse([argv for argv in again if argv[0] in ("mv", "chmod") or argv[0] == tool.SYNOWEBAPI])
        self.assertNotIn([tool.PYTHON, "-I", f"{ROOT}/bootstrap/update.py", "--root", ROOT], again)
        self.assertIn(f"[=] {KEYS} holds the gate line", self.output)
        self.assertIn("[=] the Task Scheduler job exists", self.output)

    def test_a_new_authorized_keys_is_the_gate_line_only(self):
        self.host = FakeSynology(keys=None)
        self.host.stat["ssh"] = None
        self.assertEqual(self.main(), 0, self.output)
        self.assertEqual(self.host.files[KEYS], GATE_LINE + b"\n")
        self.assertIn(["install", "-d", "-o", "1024", "-g", "100", "-m", "0700", HOME + "/.ssh"], self.host.sudo_commands())
        self.assertEqual(self.host.stat["keys"]["mode"], 0o600)

    def test_central_key_outside_the_gate_is_refused(self):
        self.host.files[KEYS] = ADMIN_KEYS + b"\n" + CENTRAL_KEY.encode() + b"\n"
        self.assertEqual(self.main(), 1)
        self.assertIn("bypass the gate", self.output[-1])
        self.assertFalse([argv for argv in self.host.sudo_commands() if argv[0] == "mv"])
        self.assertEqual(list(self.host.tasks.values()), ["DSM auto update"], "no job before the gate path is proven")

    def test_strict_modes_sets_plain_home_and_ssh_modes_and_says_so(self):
        self.host.stat["home"]["mode"] = 0o711
        self.host.stat["ssh"]["mode"] = 0o711
        self.assertEqual(self.main(), 0, self.output)
        self.assertIn(["chmod", "0755", HOME], self.host.sudo_commands())
        self.assertIn(["chmod", "0700", HOME + "/.ssh"], self.host.sudo_commands())
        self.assertTrue(any("was 0711" in line for line in self.output))
        self.host.stat["ssh"]["uid"] = 1030
        self.assertEqual(self.main(), 1)
        self.assertIn("owned by uid 1030", self.output[-1])

    def test_a_nologin_shell_is_refused(self):
        self.host.account["shell"] = "/sbin/nologin"
        self.assertEqual(self.main(), 1)
        self.assertIn("forced command through it", self.output[-1])

    def test_a_task_scheduler_that_refuses_the_create_names_the_manual_step(self):
        self.host.webapi_works = False
        self.assertEqual(self.main(), 1)
        self.assertIn("Control Panel > Task Scheduler", self.output[-1])
        self.assertIn(tool.TASK_COMMAND, self.output[-1])
        self.host.tasks[9] = tool.TASK_NAME  # the operator created it by hand
        self.assertEqual(self.main(), 0, self.output)
        self.host.tasks[10] = tool.TASK_NAME
        self.assertEqual(self.main(), 1)
        self.assertIn("remove the extras", self.output[-1])

    def test_gate_user_flag_switches_the_account(self):
        self.host.account["name"] = "monitoring"
        self.assertEqual(self.main("--gate-user", "monitoring"), 0, self.output)
        probe = next(argv for argv in self.host.sudo_commands() if argv[:3] == [tool.PYTHON, "-I", "-c"])
        self.assertEqual(probe[4], "monitoring")
        self.assertEqual(self.host.calls[-1][0], "monitoring")

    def test_upgrade_installs_the_newer_bundle_and_keeps_the_previous_release(self):
        self.assertEqual(self.main("--upgrade"), 1)
        self.assertIn("run install first", self.output[-1])
        self.main()
        self.write_bundle(self.bundle_dir, NEWER)
        before = len(self.host.calls)
        self.assertEqual(self.main("--upgrade"), 0, self.output)
        commands = [argv for _u, _k, argv, _s in self.host.calls[before:]]
        self.assertFalse([c for c in commands if c[len(SUDO):][:1] in (["mv"], [tool.SYNOWEBAPI])])
        self.assertEqual((self.host.current, self.host.previous), (NEWER, SHA))
        self.assertNotIn(["observe"], commands, "no monitoring key given: no observe")
        self.assert_no_leak()

    def test_revert_removes_only_the_job_and_the_gate_line(self):
        self.main()
        self.assertEqual(self.main("--revert"), 0, self.output)
        self.assertEqual(self.host.files[KEYS], ADMIN_KEYS + b"\n")
        self.assertEqual(list(self.host.tasks.values()), ["DSM auto update"])
        self.assertEqual(self.main("--revert"), 0, "revert converges")
        self.assertIn(f"[=] {KEYS} holds no gate line", self.output)

    def test_password_comes_from_the_environment_or_stdin_only(self):
        self.assertEqual(self.main(environ={}), 1)
        self.assertEqual(self.host.calls, [])
        self.assertIn(tool.PASSWORD_ENV, self.output[-1])
        self.assertEqual(self.main("--password-stdin", environ={}, stdin=PASSWORD + "\n"), 0, self.output)
        self.assert_no_leak()

    def test_a_failing_sudo_command_never_echoes_the_password(self):
        real = self.host.sudo

        def failing(argv):
            if argv[:2] == ["install", "-d"]:
                return tool.Reply(1, b"", f"sudo: echoed {PASSWORD} by a broken host".encode())
            return real(argv)
        self.host.sudo = failing
        self.assertEqual(self.main(), 1)
        self.assertIn("***", self.output[-1])
        self.assert_no_leak()

    def test_a_bundle_that_fails_verification_never_reaches_the_host(self):
        self.write_bundle(self.bundle_dir, SHA, signature=fixtures.SigningKey(self.tmp, "other").sign(b"x"))
        self.assertEqual(self.main(), 1)
        self.assertIn("signature does not verify", self.output[-1])
        self.assertEqual([argv for argv in self.host.sudo_commands() if argv[0] != tool.PYTHON], [])


class SshRunnerTest(unittest.TestCase):
    """The password reaches ssh through askpass's environment, and a key login never rides that connection."""

    def run_ssh(self, key):
        seen = []

        def fake(argv, **kwargs):
            seen.append((argv, kwargs.get("env")))
            return subprocess.CompletedProcess(argv, 0, b"", b"")
        runner = hostsetup.SshRunner("166.104.168.169", 8902, None, hostsetup.Secret(PASSWORD))
        real = hostsetup.subprocess.run
        hostsetup.subprocess.run = fake
        try:
            runner.run("admin", key, "true", b"")
            askpass = Path(runner._private) / "askpass" if runner._private else None
            script = askpass.read_text() if askpass else ""
            runner.close()
        finally:
            hostsetup.subprocess.run = real
        return seen, script

    def test_password_login(self):
        seen, script = self.run_ssh(None)
        (argv, env), (close, _) = seen
        self.assertIn('"$STORAGE_VIZ_SSH_SECRET"', script)
        self.assertNotIn(PASSWORD, " ".join(argv) + " ".join(close) + script)
        self.assertEqual(close[-3:], ["-O", "exit", "166.104.168.169"], "the shared connection is closed")
        self.assertEqual(env["STORAGE_VIZ_SSH_SECRET"], PASSWORD)
        self.assertEqual(env["SSH_ASKPASS_REQUIRE"], "force")
        self.assertIn("PubkeyAuthentication=no", argv, "central's key would land in the gate")
        self.assertIn("8902", argv)

    def test_key_login(self):
        [(argv, env)], _ = self.run_ssh(Path("/keys/central"))
        self.assertIn("ControlPath=none", argv)
        self.assertIn("PasswordAuthentication=no", argv)
        self.assertIsNone(env)


if __name__ == "__main__":
    unittest.main()
