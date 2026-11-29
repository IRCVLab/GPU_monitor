#!/usr/bin/env python3
"""Set up, upgrade or revert the storage-viz agent on the TrueNAS SCALE host (Nexus).

Runs on central and drives the host over SSH as its admin account (truenas_admin).
TrueNAS regenerates /etc and keeps / and /usr read-only, so nothing goes there: the
agent, its data and the gate live in the pool dataset tank/storage-viz, and the
user, its key and the cron job persist through the middleware (midclt).

  install   create the dataset and the storage-viz-collector group if missing, lay
            out /mnt/tank/storage-viz, install gate.py, update.py, the pinned
            allowed_signers and agent.yaml, install the signed bundle through
            `update.py --root` (signature, tar checks, self-test, then `current`),
            create or update the `monitoring` user with the gate as its forced
            command, create or update the cron job, then run one `observe`
            through the gate with central's key.
  upgrade   install a newer signed bundle the same way. update.py keeps the
            previous release for a manual rollback. This is how the host gets
            agent updates: its inventory entry says `agent_updates: manual`.
  revert    remove the cron job and the user. --purge also removes the dataset
            and the group.

Every step reads the host's state first, so a rerun converges and changes nothing
that is already right. The sudo password comes from $STORAGE_VIZ_SUDO_PASSWORD or,
with --sudo-password-stdin, the first line of stdin. It goes to `sudo -S` on
stdin only: never in an argument, never printed. A sudo command gets no other
stdin, so a password sudo did not read cannot land in a file.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence

sys.path.insert(0, str(Path(__file__).resolve().parent))

import hostsetup  # noqa: E402
from hostsetup import (  # noqa: E402,F401  (re-exported for the tests)
    BOOTSTRAP_FILES, BUNDLE, DEFAULT_BUNDLE_DIR, METADATA, SIGNATURE, Bundle, Reply, Secret, SetupError, SshRunner,
    Staging, read_bundle,
)

SERVER_ID = "nexus"
DATASET = "tank/storage-viz"
ROOT = "/mnt/tank/storage-viz"
USER_DATASETS = ("/mnt/tank/datasets", "/mnt/tank/workspace")
GROUP = "storage-viz-collector"
USER = "monitoring"
SHELL = "/usr/bin/sh"  # sshd runs a forced command through the user's shell; nologin would refuse it
CRON_DESCRIPTION = "storage-viz agent"
PYTHON = "/usr/bin/python3"
PASSWORD_ENV = "STORAGE_VIZ_SUDO_PASSWORD"
LAYOUT = hostsetup.Layout(ROOT, GROUP, PYTHON)
GATE_COMMAND = LAYOUT.gate_command
AGENT_COMMAND = LAYOUT.agent_command


class Nexus(hostsetup.Host):
    """The admin's session on the host, plus the TrueNAS middleware."""

    def __init__(self, runner: Any, admin: str, admin_key: Path, password: Optional[Secret],
                 say: Callable[[str], None] = print) -> None:
        super().__init__(runner, admin, admin_key, password, say, PASSWORD_ENV)

    def midclt(self, method: str, *args: Any) -> Any:
        reply = self.call(["midclt", "call", method, *(json.dumps(arg, sort_keys=True) for arg in args)])
        text = reply.stdout.decode("utf-8", "replace").strip()
        try:
            return json.loads(text) if text else None
        except ValueError:
            raise SetupError(f"midclt {method} printed no JSON: {text[:200]}")

    def query(self, method: str, field: str, value: str) -> List[dict]:
        rows = self.midclt(method, [[field, "=", value]])
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise SetupError(f"{method} returned {rows!r}")
        return rows


def key_line(public_key: Path) -> str:
    """monitoring's sshpubkey: central's key behind the gate as a forced command."""
    return hostsetup.key_line(hostsetup.public_key(public_key), GATE_COMMAND)


def agent_config() -> dict:
    return {
        "server_id": SERVER_ID,
        "scanner_path": f"{ROOT}/opt/current/bin/hstscan",
        "data_dir": f"{ROOT}/data",
        "run_dir": f"{ROOT}/run",
        "host_profile": "truenas",
        "volume_aliases": {path: f"{SERVER_ID}-{path.rsplit('/', 1)[1]}" for path in USER_DATASETS},
        "volume_media": {path: "ssd" for path in USER_DATASETS},
        # Clients mount tank as /nexus (/nexus/datasets, /nexus/workspace): publish those paths.
        "display_prefixes": {"/mnt/tank": "/nexus"},
        "threads": 4, "prune_home_mb": 50, "prune_data_mb": 100, "top": 200, "stale_days": 180,
    }


def cron_job() -> dict:
    return {"user": "root", "command": AGENT_COMMAND, "description": CRON_DESCRIPTION,
            "schedule": {"minute": "*/5", "hour": "*", "dom": "*", "month": "*", "dow": "*"},
            "enabled": True, "stdout": True, "stderr": False}


def changed(wanted: Mapping[str, Any], row: Mapping[str, Any]) -> Dict[str, Any]:
    return {key: value for key, value in wanted.items() if row.get(key) != value}


# ------------------------------------------------------------------ steps


def ensure_dataset(nexus: Nexus) -> None:
    rows = nexus.query("pool.dataset.query", "id", DATASET)
    if not rows:
        nexus.midclt("pool.dataset.create", {"name": DATASET, "type": "FILESYSTEM", "acltype": "POSIX",
                                             "aclmode": "DISCARD", "exec": "ON"})
        rows = nexus.query("pool.dataset.query", "id", DATASET)
    if len(rows) != 1 or rows[0].get("mountpoint") != ROOT:
        raise SetupError(f"{DATASET} is not mounted at {ROOT}: {[row.get('mountpoint') for row in rows]}")
    if (rows[0].get("exec") or {}).get("value") == "OFF":
        raise SetupError(f"{DATASET} has exec=off; the agent runs from it")


def ensure_group(nexus: Nexus) -> int:
    rows = nexus.query("group.query", "group", GROUP)
    if not rows:
        nexus.midclt("group.create", {"name": GROUP, "smb": False})
        rows = nexus.query("group.query", "group", GROUP)
    if len(rows) != 1 or type(rows[0].get("id")) is not int:
        raise SetupError(f"group {GROUP} did not resolve to one middleware id: {rows}")
    return rows[0]["id"]


def ensure_user(nexus: Nexus, group_id: int, sshpubkey: str) -> None:
    wanted = {"full_name": "storage-viz gate", "group": group_id, "home": f"{ROOT}/home", "shell": SHELL,
              "sshpubkey": sshpubkey, "password_disabled": True}
    rows = nexus.query("user.query", "username", USER)
    if not rows:
        nexus.midclt("user.create", dict(wanted, username=USER, group_create=False, home_create=False, smb=False))
    else:
        row = dict(rows[0], group=(rows[0].get("group") or {}).get("id"))
        diff = changed(wanted, row)
        if diff:
            nexus.midclt("user.update", rows[0]["id"], diff)
        else:
            nexus.say(f"[=] user {USER} is as wanted")
    keys = nexus.sudo(["cat", f"{ROOT}/home/.ssh/authorized_keys"], check=False)
    if keys.returncode != 0 or keys.stdout.decode("utf-8", "replace").strip() != sshpubkey.strip():
        raise SetupError(f"{ROOT}/home/.ssh/authorized_keys does not hold exactly the forced-command line; the "
                         f"middleware may have changed it: {keys.stdout.decode('utf-8', 'replace').strip()[:300]!r}")


def ensure_cron(nexus: Nexus) -> None:
    wanted = cron_job()
    rows = nexus.query("cronjob.query", "description", CRON_DESCRIPTION)
    if len(rows) > 1:
        raise SetupError(f"{len(rows)} cron jobs are named {CRON_DESCRIPTION!r}; remove the extras")
    if not rows:
        nexus.midclt("cronjob.create", wanted)
        return
    diff = changed(wanted, rows[0])
    if diff:
        nexus.midclt("cronjob.update", rows[0]["id"], diff)
    else:
        nexus.say("[=] cron job is as wanted")


def install(nexus: Nexus, bundle: Bundle, sshpubkey: str, observer: Callable[[str], dict]) -> None:
    ensure_dataset(nexus)
    group_id = ensure_group(nexus)
    hostsetup.lay_out(nexus, LAYOUT)
    with Staging(nexus) as staging:
        hostsetup.install_files(nexus, staging, LAYOUT, agent_config())
        hostsetup.install_release(nexus, staging, bundle, LAYOUT)
    ensure_user(nexus, group_id, sshpubkey)
    ensure_cron(nexus)
    observer(bundle.sha)


def upgrade(nexus: Nexus, bundle: Bundle, observer: Optional[Callable[[str], dict]]) -> None:
    rows = nexus.query("pool.dataset.query", "id", DATASET)
    if not rows:
        raise SetupError(f"{DATASET} does not exist: run install first")
    with Staging(nexus) as staging:
        hostsetup.install_release(nexus, staging, bundle, LAYOUT)
    if observer is not None:
        observer(bundle.sha)


def revert(nexus: Nexus, purge: bool) -> None:
    for row in nexus.query("cronjob.query", "description", CRON_DESCRIPTION):
        nexus.midclt("cronjob.delete", row["id"])
    for row in nexus.query("user.query", "username", USER):
        nexus.midclt("user.delete", row["id"])
    if not purge:
        nexus.say(f"[=] kept {DATASET} and group {GROUP}; --purge removes them")
        return
    for row in nexus.query("group.query", "group", GROUP):
        nexus.midclt("group.delete", row["id"])
    if nexus.query("pool.dataset.query", "id", DATASET):
        nexus.midclt("pool.dataset.delete", DATASET, {"recursive": True})


def main(argv: Optional[Sequence[str]] = None, runner: Optional[Any] = None,
         environ: Mapping[str, str] = os.environ, stdin: Any = sys.stdin, say: Callable[[str], None] = print) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--upgrade", action="store_true", help="install a newer signed bundle only")
    action.add_argument("--revert", action="store_true", help="remove the cron job and the user")
    parser.add_argument("--purge", action="store_true", help="with --revert: also remove the dataset and the group")
    parser.add_argument("--host", required=True)
    parser.add_argument("--port", type=int, default=22)
    parser.add_argument("--known-hosts", type=Path, help="known_hosts for the host key (default: ssh's own)")
    parser.add_argument("--admin", default="truenas_admin")
    parser.add_argument("--admin-key", type=Path, required=True, help="the admin's private key")
    parser.add_argument("--monitoring-key", type=Path, help="central's public key for monitoring (KEY.pub)")
    parser.add_argument("--monitoring-identity", type=Path, help="its private key, for the final observe (default: KEY)")
    parser.add_argument("--bundle-dir", type=Path, default=DEFAULT_BUNDLE_DIR)
    parser.add_argument("--signers", type=Path, default=BOOTSTRAP_FILES["allowed_signers"])
    parser.add_argument("--sudo-password-stdin", action="store_true", help=f"read the sudo password from stdin, not ${PASSWORD_ENV}")
    args = parser.parse_args(argv)
    if args.purge and not args.revert:
        parser.error("--purge needs --revert")
    if not args.revert and not args.upgrade and args.monitoring_key is None:
        parser.error("install needs --monitoring-key")
    runner = runner or SshRunner(args.host, args.port, args.known_hosts)
    password: Optional[Secret] = None
    try:
        password = hostsetup.read_password(args.sudo_password_stdin, environ, PASSWORD_ENV, stdin)
        nexus = Nexus(runner, args.admin, args.admin_key, password, say)
        identity = args.monitoring_identity or (args.monitoring_key.with_suffix("") if args.monitoring_key else None)
        observer = (lambda sha: hostsetup.observe(runner, USER, identity, sha, nexus.say)) if identity else None
        if args.revert:
            revert(nexus, args.purge)
        else:
            if password is None:
                raise SetupError(f"set ${PASSWORD_ENV} or pass --sudo-password-stdin")
            bundle = read_bundle(args.bundle_dir, args.signers)
            if args.upgrade:
                upgrade(nexus, bundle, observer)
            else:
                install(nexus, bundle, key_line(args.monitoring_key), observer)
    except (SetupError, OSError, ValueError, subprocess.TimeoutExpired) as error:
        text = str(error)
        say(f"ERROR: {password.scrub(text) if password else text}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
