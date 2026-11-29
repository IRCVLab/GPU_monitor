"""The ``synology`` host profile on the DSM mount table of Ark: one volume, each share a root of it."""
import functools
import json
import os
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent.storage_viz_agent import capacity, config, mount_policy, runner
from agent.test_truenas import NoSysfsMedia, Scanner

# Built from Ark's /proc/mounts: / on md0, /volume1 (btrfs subvol @syno) and two bind mounts inside it.
ARK = (Path(__file__).parent / "testdata/synology/ark-mountinfo").read_text()
ROOT = "/volume1/@storage-viz"
SHARES = ["IRCVLab", "datasets", "docker", "homes", "web", "web_packages"]
ROOTS = ["/volume1"] + ["/volume1/" + name for name in SHARES]


class Volume:
    """lstat and listdir of /volume1: each share is a subvolume with its own st_dev."""

    def __init__(self, base=40, agent_subvolume=True):
        dev = lambda minor: os.makedev(0, minor)
        # As on Ark: /volume1 is the @syno subvolume (0:36), not the mount's superblock device (0:34).
        self.tree = {"/volume1": dev(36), "/volume1/@appstore": dev(36), "/volume1/@docker": dev(60),
                     "/volume1/#recycle": dev(36)}
        for i, name in enumerate(SHARES):
            self.tree["/volume1/" + name] = dev(base + i)
        self.tree[ROOT] = dev(base + 10) if agent_subvolume else dev(36)
        self.files = {"/volume1/.DS_Store"}

    def lstat(self, path):
        if path in self.files:
            return SimpleNamespace(st_dev=self.tree["/volume1"], st_mode=stat.S_IFREG | 0o644)
        if path not in self.tree:
            raise FileNotFoundError(path)
        return SimpleNamespace(st_dev=self.tree[path], st_mode=stat.S_IFDIR | 0o755)

    def listdir(self, path):
        assert path == "/volume1"
        return [p.rsplit("/", 1)[1] for p in list(self.tree) + list(self.files) if p.startswith("/volume1/")]

    def device(self, path):
        return "%d:%d" % (os.major(self.tree[path]), os.minor(self.tree[path]))


def use(monkeypatch, volume):
    shares = functools.partial(mount_policy.synology_share_roots, lstat=volume.lstat, listdir=volume.listdir)
    monkeypatch.setattr(mount_policy, "synology_share_roots", shares)


def select(text, volume):
    entries = mount_policy.parse_mountinfo(text)
    selection = mount_policy.select_scan_roots(entries, classify=mount_policy.classifier("synology", entries, ROOT + "/data"))
    return mount_policy.synology_share_roots(selection, entries, ROOT + "/data", lstat=volume.lstat, listdir=volume.listdir)


def write_config(tmp, **overrides):
    raw = dict(server_id="ark", scanner_path="/bin/hstscan", data_dir=str(tmp / "data"), run_dir=str(tmp / "run"),
               host_profile="synology", volume_aliases={"/volume1": "ark-volume1"}, volume_media={"/volume1": "hdd"})
    raw.update(overrides)
    path = tmp / "agent.yaml"
    path.write_text(json.dumps(raw))
    return path


def test_synology_profile_keeps_only_the_data_volume():
    entries = mount_policy.parse_mountinfo(ARK)
    result = mount_policy.select_scan_roots(entries, classify=mount_policy.classifier("synology", entries, ROOT + "/data"))
    assert [r.mountpoint for r in result.selected] == ["/volume1"]
    reasons = {s.mountpoint: s.reason for s in result.skipped}
    assert reasons["/"] == "synology-not-btrfs"
    assert reasons["/volume1/@docker"] == reasons["/volume1/@docker/btrfs"] == "synology-not-volume"
    assert reasons["/tmp"] == "virtual-fs"


def test_each_share_subvolume_is_a_root_with_its_own_device():
    volume = Volume()
    result = select(ARK, volume)
    assert sorted(r.mountpoint for r in result.selected) == sorted(ROOTS)
    shares = {r.mountpoint: r.device for r in result.selected if r.reason == "synology-share"}
    assert shares == {p: volume.device(p) for p in ROOTS[1:]}
    assert {r.mountpoint: r.device for r in result.selected}["/volume1"] == "0:36", "the volume root's own st_dev"
    reasons = {s.mountpoint: s.reason for s in result.skipped}
    assert reasons[ROOT] == "synology-agent-subvolume"
    assert reasons["/volume1/@docker"] == "synology-mountpoint"
    assert "/volume1/@appstore" not in reasons and "/volume1/#recycle" not in reasons, "plain directories stay in /volume1"


def test_a_plain_agent_directory_is_part_of_the_volume_scan():
    result = select(ARK, Volume(agent_subvolume=False))
    assert ROOT not in {r.mountpoint for r in result.selected} | {s.mountpoint for s in result.skipped}


def test_ark_is_one_hdd_volume_with_a_root_per_share(tmp_path, monkeypatch):
    volume = Volume()
    use(monkeypatch, volume)
    cfg = config.load_config(write_config(tmp_path, data_dir=ROOT + "/data"))
    roots, _ = runner.discover(cfg, lambda: ARK, NoSysfsMedia())
    assert sorted(r.path for r in roots) == sorted(ROOTS)
    assert {(r.identity, r.media, r.media_confidence, r.fstype) for r in roots} == {("alias", "hdd", "resolved", "btrfs")}
    assert len({r.volume_id for r in roots}) == 1
    assert len({r.binding for r in roots}) == len(ROOTS), "each root keeps its own binding"
    assert {r.path: r.device for r in roots} == {p: volume.device(p) for p in ROOTS}, "the scanner's guard is each root's own st_dev"
    [vol] = runner.prepare_volumes({"volumes": []}, roots, 100).values()
    assert vol["mountpoint"] == "/volume1" and vol["group"] == "slow"
    assert [d["scan_root"] for d in vol["roots"]] == sorted(ROOTS)


def test_a_reboot_keeps_the_volume_id_and_bindings(tmp_path, monkeypatch):
    cfg = config.load_config(write_config(tmp_path, data_dir=ROOT + "/data"))
    use(monkeypatch, Volume())
    before, _ = runner.discover(cfg, lambda: ARK, NoSysfsMedia())
    use(monkeypatch, Volume(base=70))
    after, _ = runner.discover(cfg, lambda: ARK.replace(" 0:34 ", " 0:35 "), NoSysfsMedia())
    assert {r.device for r in before} != {r.device for r in after}
    assert [(r.path, r.volume_id, r.binding) for r in before] == [(r.path, r.volume_id, r.binding) for r in after]


def test_volume_capacity_is_sampled_at_the_volume_root(tmp_path, monkeypatch):
    use(monkeypatch, Volume())
    cfg = config.load_config(write_config(tmp_path, data_dir=ROOT + "/data"))
    roots, _ = runner.discover(cfg, lambda: ARK, NoSysfsMedia())
    seen = []
    monkeypatch.setattr(capacity, "sample", lambda root, previous, now: seen.append((root.path, root.device)) or
                        dict(total=48, used=42, avail=6, observed_unix=now, status="ok"))
    [vol] = runner.prepare_volumes({"volumes": []}, roots, 100).values()
    assert seen == [("/volume1", "0:36")] and vol["capacity"]["status"] == "ok"


def test_cron_run_scans_every_root_with_its_device(tmp_path, monkeypatch):
    monkeypatch.delenv("INVOCATION_ID", raising=False)
    volume = Volume(agent_subvolume=False)  # data_dir is under tmp_path here, not in the volume
    use(monkeypatch, volume)
    argvs = []
    scanner = Scanner()

    def record(argv):
        argvs.append(argv)
        return scanner(argv)

    assert runner.run_once(write_config(tmp_path), scheduled=True, mountinfo_reader=lambda: ARK,
                           media_resolver=NoSysfsMedia(), scanner_runner=record, clock=lambda: 100000) == 0
    [argv] = argvs
    tail = argv[argv.index("--out") + 2:]
    assert [tuple(tail[i + 1:i + 3]) for i in range(0, len(tail), 4)] == [(p, volume.device(p)) for p in sorted(ROOTS)]
    manifest = json.loads((tmp_path / "data/manifest.json").read_bytes())
    [vol] = manifest["volumes"]
    assert vol["mountpoint"] == "/volume1" and len(vol["roots"]) == len(ROOTS)


def test_config_accepts_the_synology_profile(tmp_path):
    assert config.load_config(write_config(tmp_path)).host_profile == "synology"
    with pytest.raises(ValueError, match="host_profile"):
        config.load_config(write_config(tmp_path, host_profile="dsm"))
