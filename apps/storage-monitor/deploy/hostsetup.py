"""What the setup tools for NAS hosts share (bootstrap-truenas.py, bootstrap-synology.py).

Both run on central and drive a host that cannot take the systemd install over SSH as
its admin account. The agent, its data and the gate live under one root directory
(a `Layout`), cron runs the agent as root, and the gate serves central over a forced
command. The admin's password goes to `sudo -S` on stdin only, and, when the admin
logs in with a password, to ssh through an askpass helper's environment: never in an
argument, never printed.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional, Sequence, Tuple

APP_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP_ROOT))

from agent.bootstrap import update  # noqa: E402

DEFAULT_BUNDLE_DIR = Path("/opt/storage-viz-dashboard/agent")
BUNDLE = "storage-viz-agent.tar.gz"
SIGNATURE = BUNDLE + ".sig"
METADATA = "storage-viz-agent.json"
BOOTSTRAP_FILES = {  # installed name -> source in this repository
    "gate.py": APP_ROOT / "agent/bootstrap/gate.py",
    "update.py": APP_ROOT / "agent/bootstrap/update.py",
    "allowed_signers": APP_ROOT / "agent/bootstrap/allowed_signers",
}
STAGING_RE = re.compile(r"\A/tmp/storage-viz-setup\.[A-Za-z0-9]{6,}\Z")
KEY_RE = re.compile(r"\A(ssh-ed25519|ssh-rsa|ecdsa-sha2-nistp(?:256|384|521)) [A-Za-z0-9+/=]+(?: [\x21-\x7e][\x20-\x7e]*)?\Z")
_ASKPASS_ENV = "STORAGE_VIZ_SSH_SECRET"


class SetupError(Exception):
    pass


class Secret:
    """The admin's password: no repr, no str, only bytes for sudo's stdin and ssh's askpass."""

    def __init__(self, value: str) -> None:
        if not value or "\n" in value:
            raise SetupError("the password is empty or spans lines")
        self._value = value

    def stdin(self) -> bytes:
        return self._value.encode() + b"\n"

    def askpass_env(self) -> dict:
        return {_ASKPASS_ENV: self._value}

    def scrub(self, text: str) -> str:
        return text.replace(self._value, "***")

    def __repr__(self) -> str:
        return "Secret(***)"

    __str__ = __repr__


@dataclass(frozen=True)
class Reply:
    returncode: int
    stdout: bytes
    stderr: bytes


@dataclass(frozen=True)
class Layout:
    """The host's storage-viz root: opt, data, run, bootstrap and home under one directory."""

    root: str
    group: str
    """The gate account's group: it reads data and run, and writes only data/requests."""
    python: str = "/usr/bin/python3"

    @property
    def gate_command(self) -> str:
        return f"{self.python} -I {self.root}/bootstrap/gate.py --root {self.root} --no-units"

    @property
    def agent_command(self) -> str:
        return f"{self.root}/opt/current/bin/storage-viz-agent run --config {self.root}/agent.yaml --scheduled"

    @property
    def directories(self) -> Tuple[Tuple[Tuple[str, ...], str, str], ...]:
        """Directory, mode, group. The agent runs as root; setgid gives its files the gate's group."""
        root = self.root
        return (
            ((root, f"{root}/opt", f"{root}/opt/releases", f"{root}/bootstrap", f"{root}/home"), "0755", "root"),
            ((f"{root}/data", f"{root}/run", f"{root}/data/captures", f"{root}/data/update", f"{root}/data/update/incoming"),
             "2750", self.group),
            ((f"{root}/data/requests",), "2770", self.group),
        )


class SshRunner:
    """Runs one remote command per call. With a key: `ssh -i KEY USER@HOST -- COMMAND`. Without one,
    the password logs in once through askpass and later calls reuse that connection."""

    def __init__(self, host: str, port: int, known_hosts: Optional[Path], password: Optional[Secret] = None) -> None:
        self.host, self.port, self.known_hosts, self.password = host, port, known_hosts, password
        self._private: Optional[str] = None

    def _askpass_dir(self) -> str:
        if self._private is None:
            # /tmp keeps the control socket path under the sun_path limit.
            self._private = tempfile.mkdtemp(prefix="sv-ssh.", dir="/tmp")
            askpass = Path(self._private) / "askpass"
            askpass.write_text(f'#!/bin/sh\nprintf \'%s\\n\' "${_ASKPASS_ENV}"\n')
            askpass.chmod(0o700)
        return self._private

    def _common(self) -> list:
        argv = ["-p", str(self.port), "-o", "StrictHostKeyChecking=yes", "-o", "ConnectTimeout=15"]
        if self.known_hosts is not None:
            argv += ["-o", f"UserKnownHostsFile={self.known_hosts}"]
        return argv

    def _password_options(self) -> list:
        private = self._askpass_dir()
        return ["-o", "PubkeyAuthentication=no", "-o", "PreferredAuthentications=keyboard-interactive,password",
                "-o", "NumberOfPasswordPrompts=1", "-o", "ControlMaster=auto",
                "-o", f"ControlPath={private}/%C", "-o", "ControlPersist=300"]

    def run(self, user: str, key: Optional[Path], command: str, stdin: bytes) -> Reply:
        env = None
        if key is not None:
            # ControlPath=none: a key login never rides the admin's password connection.
            argv = ["ssh", "-i", str(key), *self._common(), "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes",
                    "-o", "PasswordAuthentication=no", "-o", "ControlPath=none"]
        elif self.password is not None:
            argv = ["ssh", *self._common(), *self._password_options()]
            env = dict(os.environ, SSH_ASKPASS=f"{self._askpass_dir()}/askpass", SSH_ASKPASS_REQUIRE="force",
                       DISPLAY=os.environ.get("DISPLAY", ":0"), **self.password.askpass_env())
        else:
            raise SetupError("ssh needs the admin's key or password")
        argv += [f"{user}@{self.host}", "--", command]
        done = subprocess.run(argv, input=stdin, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=900,
                              check=False, env=env)
        return Reply(done.returncode, done.stdout, done.stderr)

    def close(self) -> None:
        if self._private is None:
            return
        subprocess.run(["ssh", *self._common(), "-o", f"ControlPath={self._private}/%C", "-O", "exit", self.host],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30, check=False)
        shutil.rmtree(self._private, ignore_errors=True)
        self._private = None


Runner = Any  # anything with SshRunner.run's signature; tests pass a fake host


class Host:
    """The admin's session on the host. Every remote command goes through `call`."""

    def __init__(self, runner: Runner, admin: str, admin_key: Optional[Path], password: Optional[Secret],
                 say: Callable[[str], None] = print, password_env: str = "the password variable") -> None:
        self.runner, self.admin, self.admin_key, self.password, self._say = runner, admin, admin_key, password, say
        self.password_env = password_env

    def scrub(self, text: str) -> str:
        return self.password.scrub(text) if self.password else text

    def say(self, text: str) -> None:
        self._say(self.scrub(text))

    def call(self, argv: Sequence[str], stdin: bytes = b"", check: bool = True, quiet: bool = False) -> Reply:
        command = shlex.join(argv)
        if not quiet:
            self.say(f"$ {command}")
        reply = self.runner.run(self.admin, self.admin_key, command, stdin)
        if check and reply.returncode != 0:
            detail = reply.stderr.decode("utf-8", "replace").strip()[-800:]
            raise SetupError(self.scrub(f"`{command}` exited {reply.returncode}: {detail}"))
        return reply

    def sudo(self, argv: Sequence[str], check: bool = True) -> Reply:
        if self.password is None:
            raise SetupError(f"this step needs sudo: set ${self.password_env} or pass the password on stdin")
        return self.call(["sudo", "-S", "-k", "-p", "", "--", *argv], stdin=self.password.stdin(), check=check)

    def upload(self, path: str, data: bytes) -> None:
        self.call(["sh", "-c", 'umask 077 && cat > "$1"', "sh", path], stdin=data)


# ------------------------------------------------------------------ central-side inputs


@dataclass(frozen=True)
class Bundle:
    sha: str
    release_seq: int
    data: bytes
    signature: bytes


def read_bundle(bundle_dir: Path, signers: Path) -> Bundle:
    """The dashboard release's agent bundle, checked here before anything reaches the host."""
    try:
        metadata = json.loads((bundle_dir / METADATA).read_text())
        data = (bundle_dir / BUNDLE).read_bytes()
        signature = (bundle_dir / SIGNATURE).read_bytes()
    except (OSError, ValueError) as exc:
        raise SetupError(f"no usable agent bundle in {bundle_dir}: {exc}")
    sha = metadata.get("source_sha") if isinstance(metadata, dict) else None
    if not isinstance(sha, str) or not update.SHA40.fullmatch(sha):
        raise SetupError(f"{bundle_dir / METADATA} names no source_sha")
    with tempfile.TemporaryDirectory(prefix="storage-viz-verify.") as scratch:
        if not update.verify_signature(signers, data, signature, Path(scratch)):
            raise SetupError(f"the bundle's signature does not verify against {signers}")
    try:
        _members, manifest = update.read_bundle(data, sha)
    except update.Failed as failure:
        raise SetupError(f"the bundle fails the updater's archive checks: {failure}")
    if manifest["bootstrap_version"] > update.BOOTSTRAP_VERSION:
        raise SetupError(f"the bundle needs bootstrap {manifest['bootstrap_version']}")
    return Bundle(sha, manifest["release_seq"], data, signature)


def public_key(path: Path) -> str:
    """Central's one public key line, with no options of its own."""
    lines = [line.strip() for line in path.read_text().splitlines() if line.strip() and not line.startswith("#")]
    if len(lines) != 1 or not KEY_RE.fullmatch(lines[0]):
        raise SetupError(f"{path} must hold exactly one public key line with no options")
    return lines[0]


def key_line(key: str, gate_command: str) -> str:
    """Central's key behind the gate as a forced command."""
    return f'restrict,command="{gate_command}" {key}'


# ------------------------------------------------------------------ steps


def lay_out(host: Host, layout: Layout) -> None:
    for paths, mode, group in layout.directories:
        host.sudo(["install", "-d", "-o", "root", "-g", group, "-m", mode, *paths])


def install_files(host: Host, staging: str, layout: Layout, config: dict) -> None:
    for name, source in BOOTSTRAP_FILES.items():
        host.upload(f"{staging}/{name}", source.read_bytes())
        host.sudo(["install", "-o", "root", "-g", "root", "-m", "0644", f"{staging}/{name}", f"{layout.root}/bootstrap/{name}"])
    host.upload(f"{staging}/agent.yaml", (json.dumps(config, indent=2, sort_keys=True) + "\n").encode())
    host.sudo(["install", "-o", "root", "-g", layout.group, "-m", "0640", f"{staging}/agent.yaml", f"{layout.root}/agent.yaml"])


def install_release(host: Host, staging: str, bundle: Bundle, layout: Layout) -> None:
    """Stage the bundle and run update.py --root: the host verifies, extracts and self-tests it."""
    root = layout.root
    current = host.sudo(["readlink", f"{root}/opt/current"], check=False)
    if current.returncode == 0 and current.stdout.decode().strip() == f"releases/{bundle.sha}":
        host.say(f"[=] agent release {bundle.sha} is already current")
        return
    incoming = f"{root}/data/update/incoming"
    for name, data in ((f"{bundle.sha}.tar.gz", bundle.data), (f"{bundle.sha}.tar.gz.sig", bundle.signature),
                       ("activate", f"activate {bundle.sha}\n".encode())):
        host.upload(f"{staging}/{name}", data)
        host.sudo(["install", "-o", "root", "-g", layout.group, "-m", "0640", f"{staging}/{name}", f"{incoming}/{name}"])
    done = host.sudo([layout.python, "-I", f"{root}/bootstrap/update.py", "--root", root], check=False)
    state_reply = host.sudo(["cat", f"{root}/data/update/state.json"], check=False)
    try:
        state = json.loads(state_reply.stdout)
    except ValueError:
        state = {}
    if done.returncode == update.EXIT_BUSY:
        raise SetupError("a scan holds the lock; the request stays queued, rerun once the scan ends")
    if done.returncode != 0 or state.get("active") != bundle.sha:
        raise SetupError(f"update.py did not activate {bundle.sha}: {state.get('last_attempt')} "
                         f"{done.stderr.decode('utf-8', 'replace')[-400:]}")
    host.say(f"[+] agent release {bundle.sha} (release_seq {bundle.release_seq}) is current; previous {state.get('previous')}")


def observe(runner: Runner, user: str, identity: Path, sha: str, say: Callable[[str], None]) -> dict:
    """One `observe` as central sends it: central's key, the gate account, the forced command."""
    say(f"$ ssh {user}@host observe")
    reply = runner.run(user, identity, "observe", b"")
    header, _, body = reply.stdout.partition(b"\n")
    if reply.returncode != 0 or not re.fullmatch(rb"storage-viz-gate/[0-9]+ ok [0-9]+", header):
        raise SetupError(f"observe through the gate failed: {header[:120]!r} {reply.stderr[-300:]!r}")
    report = json.loads(body)
    agent = report.get("agent") or {}
    if report.get("scheduler") != "cron" or agent.get("release_sha") != sha or agent.get("health") != "ok":
        raise SetupError(f"observe shows scheduler {report.get('scheduler')!r}, agent {agent!r}")
    say(f"[+] observe through the gate: scan {report['scan']['state']}, release {sha}, health ok")
    return report


class Staging:
    """A private scratch directory on the host for files on their way to a sudo install."""

    def __init__(self, host: Host) -> None:
        self.host = host
        self.path = ""

    def __enter__(self) -> str:
        path = self.host.call(["mktemp", "-d", "/tmp/storage-viz-setup.XXXXXX"]).stdout.decode().strip()
        if not STAGING_RE.fullmatch(path):
            raise SetupError(f"mktemp printed {path!r}")
        self.path = path
        return path

    def __exit__(self, *exc: Any) -> None:
        if self.path:
            self.host.call(["rm", "-rf", "--", self.path], check=False)


def read_password(from_stdin: bool, environ: Any, name: str, stdin: Any) -> Optional[Secret]:
    if from_stdin:
        return Secret(stdin.readline().rstrip("\n"))
    if environ.get(name):
        return Secret(environ[name])
    return None
