#!/usr/bin/env python3
"""Set up, upgrade or revert the storage-viz agent on the Synology DSM host (Ark).

Runs on central and drives the NAS over SSH as its admin account, which logs in with
a password. DSM may rebuild / and /etc on update, so nothing goes there: the agent,
its data and the gate live in the btrfs subvolume /volume1/@storage-viz, the gate
account's key lives in its home on /volume1, and DSM's Task Scheduler runs the agent.

  install   create /volume1/@storage-viz as a btrfs subvolume (so the volume's scan
            skips it), lay it out, install gate.py, update.py, the pinned
            allowed_signers, agent.yaml and cron.sh, install the signed bundle through
            `update.py --root` (signature, tar checks, self-test, then `current`), add
            central's key to the gate account's authorized_keys behind the gate's
            forced command, create the Task Scheduler job (root, every 5 minutes), then
            run one `observe` through the gate with central's key.
  upgrade   install a newer signed bundle the same way. update.py keeps the previous
            release for a manual rollback. Ark's inventory entry says
            `agent_updates: manual`.
  revert    remove the Task Scheduler job and the forced-command key line. The
            subvolume and its data stay.

The gate account is an existing DSM account (--gate-user, default admin): DSM lets only
administrators log in over SSH. Its other authorized_keys lines stay byte for byte.
Its primary group (users on DSM) reads data and run and writes data/requests.

Every step reads the host's state first, so a rerun converges. The admin's password
comes from $STORAGE_VIZ_ADMIN_PASSWORD or, with --password-stdin, the first line of
stdin. It reaches ssh through an askpass helper's environment and sudo on stdin:
never in an argument, never printed.
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Sequence

sys.path.insert(0, str(Path(__file__).resolve().parent))

import hostsetup  # noqa: E402
from hostsetup import (  # noqa: E402,F401  (Reply is re-exported for the tests)
    BOOTSTRAP_FILES, DEFAULT_BUNDLE_DIR, Host, Layout, Reply, Secret, SetupError, SshRunner, Staging, read_bundle,
)

SERVER_ID = "ark"
VOLUME = "/volume1"
ROOT = "/volume1/@storage-viz"
PYTHON = "/usr/bin/python3"
PASSWORD_ENV = "STORAGE_VIZ_ADMIN_PASSWORD"
TASK_NAME = "storage-viz agent"
CRON_SCRIPT = f"{ROOT}/bootstrap/cron.sh"
TASK_COMMAND = f"/bin/sh {CRON_SCRIPT}"
SYNOSCHEDTASK = "/usr/syno/bin/synoschedtask"
SYNOWEBAPI = "/usr/syno/bin/synowebapi"
NOLOGIN_SHELLS = ("/sbin/nologin", "/usr/sbin/nologin", "/bin/false", "/usr/bin/false", "")
# Prints the gate account as JSON, and the StrictModes facts of its home, .ssh and authorized_keys.
ACCOUNT_PROBE = r"""
import base64, grp, json, os, pwd, sys
p = pwd.getpwnam(sys.argv[1])
def st(path):
    try:
        s = os.lstat(path)
    except FileNotFoundError:
        return None
    return {"uid": s.st_uid, "gid": s.st_gid, "mode": s.st_mode & 0o7777, "dir": os.path.isdir(path) and not os.path.islink(path)}
keys = os.path.join(p.pw_dir, ".ssh", "authorized_keys")
try:
    with open(keys, "rb") as f:
        content = base64.b64encode(f.read()).decode()
except FileNotFoundError:
    content = None
print(json.dumps({"uid": p.pw_uid, "gid": p.pw_gid, "group": grp.getgrgid(p.pw_gid).gr_name, "home": p.pw_dir,
                  "shell": p.pw_shell, "stat": {"home": st(p.pw_dir), "ssh": st(os.path.dirname(keys)), "keys": st(keys)},
                  "keys": content}))
"""


def cron_script(layout: Layout) -> bytes:
    """What the Task Scheduler job runs: the agent at low CPU and idle I/O priority."""
    return (f"#!/bin/sh\n# storage-viz agent: DSM Task Scheduler runs this as root every 5 minutes (bootstrap-synology.py).\n"
            f"if command -v ionice >/dev/null 2>&1; then\n"
            f"    exec nice -n 10 ionice -c3 {layout.agent_command}\n"
            f"fi\n"
            f"exec nice -n 10 {layout.agent_command}\n").encode()


def agent_config() -> dict:
    return {
        "server_id": SERVER_ID,
        "scanner_path": f"{ROOT}/opt/current/bin/hstscan",
        "data_dir": f"{ROOT}/data",
        "run_dir": f"{ROOT}/run",
        "host_profile": "synology",
        "volume_aliases": {VOLUME: f"{SERVER_ID}-volume1"},
        "volume_media": {VOLUME: "hdd"},  # four 18 TB HDDs; DSM's device-mapper cache hides them from sysfs
        "threads": 4, "prune_home_mb": 50, "prune_data_mb": 100, "top": 200, "stale_days": 180,
    }


# ------------------------------------------------------------------ the gate account


@dataclass(frozen=True)
class Account:
    name: str
    uid: int
    gid: int
    group: str
    home: str
    shell: str
    stat: Mapping[str, Optional[Mapping[str, Any]]]
    keys: Optional[bytes]

    @property
    def keys_path(self) -> str:
        return f"{self.home}/.ssh/authorized_keys"


def read_account(host: Host, name: str) -> Account:
    reply = host.sudo([PYTHON, "-I", "-c", ACCOUNT_PROBE, name], check=False)
    if reply.returncode != 0:
        raise SetupError(f"no DSM account {name!r}: {reply.stderr.decode('utf-8', 'replace').strip()[-300:]}")
    raw = json.loads(reply.stdout)
    keys = base64.b64decode(raw["keys"]) if raw["keys"] is not None else None
    return Account(name, raw["uid"], raw["gid"], raw["group"], raw["home"], raw["shell"], raw["stat"], keys)


def _lines(content: bytes) -> list:
    lines = content.split(b"\n")
    if lines and lines[-1] == b"":
        lines.pop()
    return lines


def with_gate_line(content: bytes, key: str, gate_command: str) -> bytes:
    """authorized_keys with exactly one gate line for central's key, every other line kept byte for byte.

    Another line with central's key would let central log in without the gate, so it is refused."""
    marker = f'command="{gate_command}"'.encode()
    wanted = hostsetup.key_line(key, gate_command).encode()
    lines = _lines(content)
    ours = [line for line in lines if marker in line]
    others = [line for line in lines if marker not in line]
    blob = key.split()[1].encode()
    if any(blob in line.split() for line in others):
        raise SetupError("authorized_keys already holds central's key without the gate's forced command; "
                         "remove that line first, or central would bypass the gate")
    if ours == [wanted]:
        return content
    return b"".join(line + b"\n" for line in others + [wanted])


def without_gate_line(content: bytes, gate_command: str) -> bytes:
    marker = f'command="{gate_command}"'.encode()
    lines = _lines(content)
    kept = [line for line in lines if marker not in line]
    return content if len(kept) == len(lines) else b"".join(line + b"\n" for line in kept)


def strict_modes(host: Host, account: Account) -> None:
    """sshd's StrictModes refuses keys under a group- or world-writable home or .ssh, or one owned by
    another user. Create .ssh if it is missing."""
    for label, path in (("home", account.home), ("ssh", f"{account.home}/.ssh")):
        st = account.stat.get(label)
        if st is None and label == "ssh":
            host.sudo(["install", "-d", "-o", str(account.uid), "-g", str(account.gid), "-m", "0700", path])
            host.say(f"[+] created {path} (0700)")
            continue
        if st is None or not st["dir"]:
            raise SetupError(f"{path} is not a directory")
        if st["uid"] not in (0, account.uid):
            raise SetupError(f"{path} is owned by uid {st['uid']}; sshd's StrictModes would refuse the key")
        # DSM homes carry Synology ACLs: sshd refused the key under a 0711 home and .ssh until chmod
        # rewrote them to plain 0755/0700 (seen on Ark, DSM 7.2.2, 2026-11-29). Set exactly those modes.
        want = 0o755 if label == "home" else 0o700
        if st["mode"] != want:
            host.sudo(["chmod", f"{want:04o}", path])
            host.say(f"[!] {path} was {st['mode']:04o}; set {want:04o} so sshd accepts the key")


def write_keys(host: Host, account: Account, staging: str, content: bytes) -> None:
    """Replace authorized_keys atomically, keeping its owner and mode (0600 for a new file)."""
    st = account.stat.get("keys")
    uid, gid, mode = (st["uid"], st["gid"], st["mode"] & ~0o022) if st else (account.uid, account.gid, 0o600)
    host.upload(f"{staging}/authorized_keys", content)
    temporary = account.keys_path + ".storage-viz"
    host.sudo(["install", "-o", str(uid), "-g", str(gid), "-m", f"{mode:04o}", f"{staging}/authorized_keys", temporary])
    host.sudo(["mv", "-f", "--", temporary, account.keys_path])


def ensure_key(host: Host, account: Account, staging: str, key: str, layout: Layout) -> None:
    if account.shell in NOLOGIN_SHELLS:
        raise SetupError(f"{account.name}'s shell is {account.shell!r}; sshd runs the forced command through it")
    strict_modes(host, account)
    before = account.keys or b""
    after = with_gate_line(before, key, layout.gate_command)
    if after == before and account.keys is not None:
        host.say(f"[=] {account.keys_path} holds the gate line")
        return
    write_keys(host, account, staging, after)
    host.say(f"[+] {account.keys_path}: central's key now runs only the gate")


# ------------------------------------------------------------------ DSM Task Scheduler


def scheduled_tasks(host: Host) -> list:
    """(id, name) of each Task Scheduler job, read from `synoschedtask --get`."""
    text = host.sudo([SYNOSCHEDTASK, "--get"]).stdout.decode("utf-8", "replace")
    tasks = []
    for block in re.split(r"\n\s*\n", text):
        task_id = re.search(r"^\s*ID:\s*\[(\d+)\]", block, re.M)
        name = re.search(r"^\s*Name:\s*\[(.*)\]\s*$", block, re.M)
        if name:
            tasks.append((int(task_id.group(1)) if task_id else None, name.group(1)))
    return tasks


def manual_task_steps() -> str:
    return (f"create it in DSM: Control Panel > Task Scheduler > Create > Scheduled Task > User-defined script; "
            f"task {TASK_NAME!r}, user root; Schedule: daily, first run 00:00, every 5 minutes, last run 23:55; "
            f"Task Settings > Run command: {TASK_COMMAND}. Then rerun this tool")


def task_create_argv() -> list:
    """The Task Scheduler create call, as synowebapi takes it locally as root (JSON-valued parameters)."""
    # repeat_date 1001 (daily) and monthly_week are required by TaskScheduler v4 (DSM 7.2.2).
    schedule = {"date_type": 0, "repeat_date": 1001, "monthly_week": [], "week_day": "0,1,2,3,4,5,6", "hour": 0, "minute": 0,
                "repeat_hour": 0, "repeat_min": 5, "last_work_hour": 23, "last_work_minute": 55}
    extra = {"notify_enable": False, "notify_mail": "", "notify_if_error": False, "script": TASK_COMMAND}
    return [SYNOWEBAPI, "--exec", "api=SYNO.Core.TaskScheduler", "method=create", "version=4",
            f"name={json.dumps(TASK_NAME)}", 'owner="root"', "enable=true", 'type="script"',
            f"schedule={json.dumps(schedule, sort_keys=True)}", f"extra={json.dumps(extra, sort_keys=True)}"]


def ensure_task(host: Host) -> None:
    named = [task for task in scheduled_tasks(host) if task[1] == TASK_NAME]
    if len(named) > 1:
        raise SetupError(f"{len(named)} Task Scheduler jobs are named {TASK_NAME!r}; remove the extras")
    if named:
        host.say("[=] the Task Scheduler job exists")
        return
    reply = host.sudo(task_create_argv(), check=False)
    text = reply.stdout.decode("utf-8", "replace")
    if reply.returncode != 0 or not re.search(r'"success"\s*:\s*true', text) or \
            not [task for task in scheduled_tasks(host) if task[1] == TASK_NAME]:
        raise SetupError(f"synowebapi did not create the Task Scheduler job ({text.strip()[:200]!r}); "
                         + manual_task_steps())
    host.say(f"[+] Task Scheduler job {TASK_NAME!r}: root, every 5 minutes, {TASK_COMMAND}")


def remove_task(host: Host) -> None:
    for task_id, name in scheduled_tasks(host):
        if name != TASK_NAME:
            continue
        if task_id is None:
            raise SetupError(f"cannot read the id of {TASK_NAME!r}; delete it in Control Panel > Task Scheduler")
        host.sudo([SYNOSCHEDTASK, "--del", f"id={task_id}"])


# ------------------------------------------------------------------ install, upgrade, revert


def ensure_root(host: Host) -> None:
    """The agent's root is its own btrfs subvolume: the scanner stays on one st_dev, so the volume's
    scan skips it, and the agent never counts its own captures."""
    host.sudo(["sh", "-c", 'test -d "$1" || btrfs subvolume create "$1"', "sh", ROOT])


def install(host: Host, bundle: hostsetup.Bundle, gate_user: str, key: str, observer: Optional[Callable[[str], dict]]) -> None:
    account = read_account(host, gate_user)
    layout = Layout(ROOT, account.group, PYTHON)
    ensure_root(host)
    hostsetup.lay_out(host, layout)
    with Staging(host) as staging:
        hostsetup.install_files(host, staging, layout, agent_config())
        host.upload(f"{staging}/cron.sh", cron_script(layout))
        host.sudo(["install", "-o", "root", "-g", "root", "-m", "0755", f"{staging}/cron.sh", CRON_SCRIPT])
        hostsetup.install_release(host, staging, bundle, layout)
        ensure_key(host, account, staging, key, layout)
    ensure_task(host)
    if observer is not None:
        observer(bundle.sha)


def upgrade(host: Host, bundle: hostsetup.Bundle, gate_user: str, observer: Optional[Callable[[str], dict]]) -> None:
    if host.sudo(["test", "-f", f"{ROOT}/agent.yaml"], check=False).returncode != 0:
        raise SetupError(f"{ROOT}/agent.yaml does not exist: run install first")
    layout = Layout(ROOT, read_account(host, gate_user).group, PYTHON)
    with Staging(host) as staging:
        hostsetup.install_release(host, staging, bundle, layout)
    if observer is not None:
        observer(bundle.sha)


def revert(host: Host, gate_user: str) -> None:
    remove_task(host)
    account = read_account(host, gate_user)
    layout = Layout(ROOT, account.group, PYTHON)
    if account.keys is None or without_gate_line(account.keys, layout.gate_command) == account.keys:
        host.say(f"[=] {account.keys_path} holds no gate line")
    else:
        with Staging(host) as staging:
            write_keys(host, account, staging, without_gate_line(account.keys, layout.gate_command))
        host.say(f"[-] removed the gate line from {account.keys_path}")
    host.say(f"[=] kept {ROOT} and its data; `btrfs subvolume delete {ROOT}` as root removes them")


def main(argv: Optional[Sequence[str]] = None, runner: Optional[Any] = None,
         environ: Mapping[str, str] = os.environ, stdin: Any = sys.stdin, say: Callable[[str], None] = print) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--upgrade", action="store_true", help="install a newer signed bundle only")
    action.add_argument("--revert", action="store_true", help="remove the Task Scheduler job and the gate key line")
    parser.add_argument("--host", required=True)
    parser.add_argument("--port", type=int, default=8902)
    parser.add_argument("--known-hosts", type=Path, help="known_hosts for the host key (default: ssh's own)")
    parser.add_argument("--admin", default="admin", help="the DSM administrator the tool logs in as")
    parser.add_argument("--admin-key", type=Path, help="the admin's private key (default: log in with the password)")
    parser.add_argument("--gate-user", default="admin", help="the DSM account whose key runs the gate (central's username)")
    parser.add_argument("--monitoring-key", type=Path, help="central's public key for the gate (KEY.pub)")
    parser.add_argument("--monitoring-identity", type=Path, help="its private key, for the final observe (default: KEY)")
    parser.add_argument("--bundle-dir", type=Path, default=DEFAULT_BUNDLE_DIR)
    parser.add_argument("--signers", type=Path, default=BOOTSTRAP_FILES["allowed_signers"])
    parser.add_argument("--password-stdin", action="store_true", help=f"read the admin password from stdin, not ${PASSWORD_ENV}")
    args = parser.parse_args(argv)
    if not args.revert and not args.upgrade and args.monitoring_key is None:
        parser.error("install needs --monitoring-key")
    password: Optional[Secret] = None
    own_runner = runner is None
    try:
        password = hostsetup.read_password(args.password_stdin, environ, PASSWORD_ENV, stdin)
        if password is None:
            raise SetupError(f"set ${PASSWORD_ENV} or pass --password-stdin: ssh and sudo need the admin password")
        runner = runner or SshRunner(args.host, args.port, args.known_hosts, password)
        host = Host(runner, args.admin, args.admin_key, password, say, PASSWORD_ENV)
        identity = args.monitoring_identity or (args.monitoring_key.with_suffix("") if args.monitoring_key else None)
        observer = (lambda sha: hostsetup.observe(runner, args.gate_user, identity, sha, host.say)) if identity else None
        if args.revert:
            revert(host, args.gate_user)
        else:
            bundle = read_bundle(args.bundle_dir, args.signers)
            if args.upgrade:
                upgrade(host, bundle, args.gate_user, observer)
            else:
                install(host, bundle, args.gate_user, hostsetup.public_key(args.monitoring_key), observer)
    except (SetupError, OSError, ValueError, KeyError, subprocess.TimeoutExpired) as error:
        text = str(error)
        say(f"ERROR: {password.scrub(text) if password else text}")
        return 1
    finally:
        if own_runner and isinstance(runner, SshRunner):
            runner.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
