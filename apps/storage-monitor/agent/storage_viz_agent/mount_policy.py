"""Deterministic mountinfo parsing and local scan-root selection.

This module is intentionally pure for parsing/classification/selection.  The
only live filesystem adapter is ``read_mountinfo``; callers pass its text into
``parse_mountinfo`` before using selection logic.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
import os
import stat
import re
from typing import Callable, List, Optional, Sequence, Tuple

from .identity import display_path
from storage_fstypes import REMOTE_FSTYPES


@dataclass(frozen=True)
class MountEntry:
    mount_id: int
    parent_id: int
    major_minor: str
    root: str
    mountpoint: str
    options: str
    optional_fields: Tuple[str, ...]
    fstype: str
    source: str
    super_options: str


@dataclass(frozen=True)
class MountDecision:
    status: str  # selected, prohibited, unsupported
    reason: str


@dataclass(frozen=True)
class SelectedRoot:
    mountpoint: str
    entry: MountEntry
    source_mount_id: int
    source_mountpoint: str
    reason: str = "selected"
    device: Optional[str] = None
    """The root's own st_dev when it is not its mount's: a btrfs subvolume (synology_share_roots)."""


@dataclass(frozen=True)
class SkippedMount:
    mount_id: int
    mountpoint: str
    reason: str
    chosen_mount_id: Optional[int] = None
    entry: Optional[MountEntry] = None


@dataclass(frozen=True)
class SelectionResult:
    selected: List[SelectedRoot]
    skipped: List[SkippedMount]


LOCAL_FSTYPES = frozenset(
    {
        "ext2",
        "ext3",
        "ext4",
        "xfs",
        "btrfs",
        "zfs",
        "f2fs",
        "jfs",
        "reiserfs",
        "nilfs2",
        "vfat",
        "exfat",
        "ntfs",
        "ntfs3",
    }
)

VIRTUAL_FSTYPES = frozenset(
    {
        "proc",
        "sysfs",
        "tmpfs",
        "devtmpfs",
        "devpts",
        "cgroup",
        "cgroup2",
        "pstore",
        "securityfs",
        "debugfs",
        "tracefs",
        "configfs",
        "fusectl",
        "mqueue",
        "hugetlbfs",
        "ramfs",
        "autofs",
        "binfmt_misc",
        "nsfs",
        "bpf",
        "rpc_pipefs",
    }
)

CONTAINER_FSTYPES = frozenset({"overlay", "aufs", "squashfs"})
_IMAGE_SOURCE_RE = re.compile(r"\.(img|image|iso|qcow2|vdi|vmdk|raw)$", re.IGNORECASE)
_REMOTE_COLON_RE = re.compile(r"^[A-Za-z0-9_.-]+:/")


def read_mountinfo(path: str = "/proc/self/mountinfo") -> str:
    """Read mountinfo text.

    This is the sole live filesystem adapter.  Parsing and selection functions
    are pure and deterministic over text/entry inputs.
    """

    with open(path, "r", encoding="utf-8", errors="surrogateescape") as handle:
        return handle.read()


def _decode_mountinfo_field(value: str) -> str:
    """Decode Linux mountinfo octal escapes without interpreting other slashes."""

    out: List[str] = []
    i = 0
    while i < len(value):
        if (
            value[i] == "\\"
            and i + 3 < len(value)
            and all("0" <= c <= "7" for c in value[i + 1 : i + 4])
        ):
            out.append(chr(int(value[i + 1 : i + 4], 8)))
            i += 4
        else:
            out.append(value[i])
            i += 1
    return "".join(out)


def parse_mountinfo(text: str) -> List[MountEntry]:
    """Parse Linux ``/proc/self/mountinfo`` text into MountEntry records."""

    entries: List[MountEntry] = []
    for line_number, raw_line in enumerate(text.splitlines(), 1):
        line = raw_line.strip()
        if not line:
            continue
        parts = line.split(" ")
        try:
            sep = parts.index("-")
        except ValueError as exc:
            raise ValueError(f"malformed mountinfo line {line_number}: missing separator") from exc
        if sep < 6 or len(parts) - sep - 1 < 3:
            raise ValueError(f"malformed mountinfo line {line_number}: too few fields")
        mount_id_s, parent_id_s, major_minor, root, mountpoint, options = parts[:6]
        optional = tuple(parts[6:sep])
        fstype = parts[sep + 1]
        source = parts[sep + 2]
        super_options = " ".join(parts[sep + 3 :])
        try:
            mount_id = int(mount_id_s)
            parent_id = int(parent_id_s)
        except ValueError as exc:
            raise ValueError(f"malformed mountinfo line {line_number}: invalid mount id") from exc
        if ":" not in major_minor:
            raise ValueError(f"malformed mountinfo line {line_number}: invalid major:minor")
        entries.append(
            MountEntry(
                mount_id=mount_id,
                parent_id=parent_id,
                major_minor=major_minor,
                root=_decode_mountinfo_field(root),
                mountpoint=_normalize_mountpoint(_decode_mountinfo_field(mountpoint)),
                options=_decode_mountinfo_field(options),
                optional_fields=tuple(_decode_mountinfo_field(field) for field in optional),
                fstype=_decode_mountinfo_field(fstype),
                source=_decode_mountinfo_field(source),
                super_options=_decode_mountinfo_field(super_options),
            )
        )
    return entries


def classify_mount(entry: MountEntry) -> MountDecision:
    """Classify one mount as selected, prohibited, or unsupported."""

    fstype = entry.fstype.lower()
    source = entry.source
    opts = _split_options(entry.options) | _split_options(entry.super_options)

    if is_boot_filesystem_path(entry.mountpoint):
        return MountDecision("prohibited", "boot-filesystem")
    if fstype in REMOTE_FSTYPES:
        return MountDecision("prohibited", "remote-fs")
    if fstype in VIRTUAL_FSTYPES:
        return MountDecision("prohibited", "virtual-fs")
    if fstype in CONTAINER_FSTYPES:
        return MountDecision("prohibited", "container-fs")
    if fstype == "fuse" or fstype.startswith("fuse."):
        return MountDecision("prohibited", "generic-fuse")
    if "_netdev" in opts:
        return MountDecision("prohibited", "netdev")
    if _is_remote_source(source):
        return MountDecision("prohibited", "remote-source")
    if _is_loop_or_image_source(source, entry.major_minor):
        return MountDecision("prohibited", "loop-source")
    if fstype in LOCAL_FSTYPES and entry.root != "/" and fstype != "btrfs":
        return MountDecision("prohibited", "bind-subtree")
    if fstype in LOCAL_FSTYPES:
        return MountDecision("selected", "local-fs")
    return MountDecision("unsupported", "unsupported-fstype")


Classifier = Callable[[MountEntry], MountDecision]


def owning_mount(entries: Sequence[MountEntry], path: str) -> Optional[MountEntry]:
    """The mount a path lives on: the deepest mountpoint containing it, the last of equals winning."""

    path = _normalize_mountpoint(path)
    owner = None
    for entry in entries:
        mountpoint = entry.mountpoint
        if mountpoint == "/" or path == mountpoint or path.startswith(mountpoint + "/"):
            if owner is None or len(mountpoint) >= len(owner.mountpoint):
                owner = entry
    return owner


def _truenas_prohibition(entry: MountEntry, agent_dataset: Optional[str]) -> Optional[str]:
    dataset = entry.source
    parts = dataset.split("/")
    if entry.fstype.lower() != "zfs":
        return "truenas-not-zfs"
    if parts[0] == "boot-pool":
        return "truenas-boot-pool"
    if len(parts) < 2 or not all(parts):
        return "truenas-pool-root"
    if ".system" in parts:
        return "truenas-system-dataset"
    if not entry.mountpoint.startswith("/mnt/"):
        return "truenas-outside-mnt"
    if dataset == agent_dataset:
        return "truenas-agent-dataset"
    return None


def truenas_classifier(entries: Sequence[MountEntry], data_dir: str) -> Classifier:
    """``classify_mount`` narrowed to the data-pool datasets of a TrueNAS SCALE host.

    The boot pool, pool roots, the ``.system`` datasets and anything outside /mnt
    are TrueNAS itself, and the dataset holding ``data_dir`` is the agent's own.
    """

    owner = owning_mount(entries, data_dir)
    agent_dataset = owner.source if owner is not None and owner.fstype.lower() == "zfs" else None

    def classify(entry: MountEntry) -> MountDecision:
        decision = classify_mount(entry)
        if decision.status != "selected":
            return decision
        reason = _truenas_prohibition(entry, agent_dataset)
        return MountDecision("prohibited", reason) if reason else decision

    return classify


_SYNOLOGY_VOLUME_RE = re.compile(r"/volume[0-9]+")


def synology_classify(entry: MountEntry) -> MountDecision:
    """``classify_mount`` narrowed to the DSM data volumes: the btrfs mounts at exactly /volumeN.

    The DSM system on / and the bind mounts inside a volume (/volume1/@docker) are dropped.
    """

    decision = classify_mount(entry)
    if decision.status != "selected":
        return decision
    if entry.fstype.lower() != "btrfs":
        return MountDecision("prohibited", "synology-not-btrfs")
    if not _SYNOLOGY_VOLUME_RE.fullmatch(entry.mountpoint):
        return MountDecision("prohibited", "synology-not-volume")
    return decision


def synology_share_roots(
    selection: SelectionResult,
    entries: Sequence[MountEntry],
    data_dir: str,
    *,
    lstat: Callable[[str], os.stat_result] = os.lstat,
    listdir: Callable[[str], List[str]] = os.listdir,
) -> SelectionResult:
    """Add each share of a DSM volume as a scan root of that volume.

    A DSM share is a btrfs subvolume with its own st_dev, and the scanner never leaves its
    root's st_dev, so the volume's own scan skips every share. A top-level directory on
    another st_dev is a share and becomes a root of the volume, the way the datasets of a
    ZFS pool are roots of one Nexus volume. The subvolume holding ``data_dir`` is the
    agent's own, and a mounted directory is not a share.
    """

    mountpoints = {entry.mountpoint for entry in entries}
    data = _normalize_mountpoint(data_dir)
    selected = list(selection.selected)
    skipped = list(selection.skipped)
    for volume in selection.selected:
        try:
            volume_dev = lstat(volume.mountpoint).st_dev
            names = sorted(listdir(volume.mountpoint))
        except OSError:
            continue
        own = "%d:%d" % (os.major(volume_dev), os.minor(volume_dev))
        if own != volume.entry.major_minor:
            # /volumeN is itself a subvolume (@syno): its st_dev is not the mount's superblock
            # device, and capacity checks the root's st_dev before statvfs.
            selected[selected.index(volume)] = replace(volume, device=own)
        for name in names:
            path = volume.mountpoint + "/" + name
            try:
                st = lstat(path)
            except OSError:
                continue
            if not stat.S_ISDIR(st.st_mode) or st.st_dev == volume_dev:
                continue  # a plain directory: the volume's own scan covers it
            if path in mountpoints:
                reason = "synology-mountpoint"
            elif data == path or data.startswith(path + "/"):
                reason = "synology-agent-subvolume"
            else:
                device = "%d:%d" % (os.major(st.st_dev), os.minor(st.st_dev))
                selected.append(SelectedRoot(path, volume.entry, volume.source_mount_id, volume.source_mountpoint,
                                             "synology-share", device))
                continue
            skipped.append(SkippedMount(volume.entry.mount_id, path, reason, entry=volume.entry))
    selected.sort(key=_selected_sort_key)
    return SelectionResult(selected=selected, skipped=skipped)


def classifier(host_profile: str, entries: Sequence[MountEntry], data_dir: str) -> Classifier:
    """The mount classification of a config ``host_profile``."""

    profiles = {
        "standard": lambda: classify_mount,
        "truenas": lambda: truenas_classifier(entries, data_dir),
        "synology": lambda: synology_classify,
    }
    return profiles[host_profile]()


def select_scan_roots(
    entries: Sequence[MountEntry],
    home_path: str = "/home",
    root_directory_paths: Sequence[str] = (),
    classify: Classifier = classify_mount,
) -> SelectionResult:
    """Select deterministic scan roots from parsed mount entries.

    Root filesystem entries are limited to ``home_path`` plus caller-supplied
    root-backed directory paths. If an exact actual mount exists at a synthetic
    path, that mount record owns the path and the root fallback is skipped.
    """

    normalized_home = _normalize_mountpoint(home_path)
    normalized_root_directories = _normalize_unique_mountpoints(root_directory_paths)
    exact_mountpoints = {entry.mountpoint for entry in entries}
    selected_entries: List[MountEntry] = []
    skipped: List[SkippedMount] = []

    for entry in entries:
        decision = classify(entry)
        if decision.status != "selected":
            skipped.append(SkippedMount(entry.mount_id, entry.mountpoint, decision.reason, entry=entry))
            continue
        selected_entries.append(entry)

    canonical_entries: List[MountEntry] = []
    groups = {}
    for entry in selected_entries:
        groups.setdefault(_identity(entry), []).append(entry)

    for group in groups.values():
        chosen = _choose_canonical_mount(group)
        canonical_entries.append(chosen)
        for entry in sorted(group, key=lambda item: _choice_key(item, item.mountpoint)):
            if entry is chosen:
                continue
            skipped.append(
                SkippedMount(
                    mount_id=entry.mount_id,
                    mountpoint=entry.mountpoint,
                    reason="duplicate",
                    chosen_mount_id=chosen.mount_id,
                    entry=entry,
                )
            )

    selected: List[SelectedRoot] = []
    for entry in canonical_entries:
        if entry.mountpoint == "/":
            skipped.append(SkippedMount(entry.mount_id, entry.mountpoint, "root-limited-to-home", entry=entry))
            if normalized_home in exact_mountpoints:
                skipped.append(SkippedMount(entry.mount_id, entry.mountpoint, "root-home-covered", entry=entry))
            else:
                selected.append(_selected_root(entry, normalized_home, "root-home"))
            for root_directory in normalized_root_directories:
                if root_directory == normalized_home:
                    continue
                if root_directory in exact_mountpoints:
                    skipped.append(SkippedMount(entry.mount_id, entry.mountpoint, "root-directory-covered", entry=entry))
                else:
                    selected.append(_selected_root(entry, root_directory, "root-directory"))
        else:
            selected.append(_selected_root(entry, entry.mountpoint, "selected"))

    selected.sort(key=_selected_sort_key)
    skipped.sort(key=lambda record: (record.reason != "duplicate", record.mount_id, len(_normalize_mountpoint(record.mountpoint)), _normalize_mountpoint(record.mountpoint)))
    return SelectionResult(selected=selected, skipped=skipped)


def _split_options(options: str) -> set:
    return {part for part in options.split(",") if part}


def _is_remote_source(source: str) -> bool:
    return source.startswith("//") or bool(_REMOTE_COLON_RE.match(source))


def _is_loop_or_image_source(source: str, major_minor: str) -> bool:
    if source.startswith("/dev/loop"):
        return True
    major = major_minor.split(":", 1)[0]
    if major == "7":
        return True
    return bool(_IMAGE_SOURCE_RE.search(source))


def is_boot_filesystem_path(path: str) -> bool:
    normalized = _normalize_mountpoint(path)
    return normalized == "/boot" or normalized.startswith("/boot/")


def _identity(entry: MountEntry) -> Tuple[str, str, str, str]:
    return (entry.major_minor, entry.fstype.lower(), entry.root, entry.source)


def _choose_canonical_mount(entries: Sequence[MountEntry]) -> MountEntry:
    root_aliases = [entry for entry in entries if entry.mountpoint == "/"]
    if root_aliases:
        return min(root_aliases, key=lambda entry: _choice_key(entry, entry.mountpoint))
    return min(entries, key=lambda entry: _choice_key(entry, entry.mountpoint))


def _selected_root(entry: MountEntry, mountpoint: str, reason: str) -> SelectedRoot:
    return SelectedRoot(
        mountpoint=mountpoint,
        entry=entry,
        source_mount_id=entry.mount_id,
        source_mountpoint=entry.mountpoint,
        reason=reason,
    )


def _normalize_unique_mountpoints(paths: Sequence[str]) -> Tuple[str, ...]:
    normalized: List[str] = []
    seen = set()
    for path in paths:
        mountpoint = _normalize_mountpoint(path)
        if mountpoint == "/" or mountpoint in seen:
            continue
        seen.add(mountpoint)
        normalized.append(mountpoint)
    return tuple(normalized)


def _selected_sort_key(record: SelectedRoot) -> Tuple[int, int, int, str]:
    reason_rank = {"root-home": 0, "root-directory": 1}.get(record.reason, 0)
    normalized = _normalize_mountpoint(record.mountpoint)
    return (record.entry.mount_id, reason_rank, len(normalized), normalized)


def _normalize_mountpoint(path: str) -> str:
    if not path:
        return "/"
    while len(path) > 1 and path.endswith("/"):
        path = path[:-1]
    return path or "/"


def _choice_key(entry: MountEntry, scan_root: str) -> Tuple[int, int, str]:
    normalized = _normalize_mountpoint(scan_root)
    return (entry.mount_id, len(normalized), normalized)


def verified_root_directory_paths(
    entries: Sequence[MountEntry],
    *,
    lstat: Callable[[str], os.stat_result] = os.lstat,
) -> Tuple[str, ...]:
    """Return verified root-backed directories eligible for policy synthesis.

    The only synthesized path
    is exact /data, and it is eligible only when no exact /data mountinfo entry
    exists and lstat proves /data is a real directory on the root mount device.
    """

    candidate = "/data"
    if any(entry.mountpoint == candidate for entry in entries):
        return ()
    root_entry = next((entry for entry in entries if entry.mountpoint == "/"), None)
    if root_entry is None:
        return ()
    root_device = _parse_major_minor(root_entry.major_minor)
    if root_device is None:
        return ()
    try:
        candidate_stat = lstat(candidate)
    except OSError:
        return ()
    mode = getattr(candidate_stat, "st_mode", 0)
    if not stat.S_ISDIR(mode):
        return ()
    try:
        candidate_device = (os.major(candidate_stat.st_dev), os.minor(candidate_stat.st_dev))
    except (AttributeError, TypeError, ValueError, OverflowError):
        return ()
    if candidate_device != root_device:
        return ()
    return (candidate,)


def _parse_major_minor(value: str) -> Optional[Tuple[int, int]]:
    try:
        major_s, minor_s = value.split(":", 1)
        major = int(major_s, 10)
        minor = int(minor_s, 10)
    except (AttributeError, ValueError):
        return None
    if major < 0 or minor < 0:
        return None
    return major, minor


def mounts_within_roots(entries, roots):
    rows = {}
    for entry in entries:
        for root in roots:
            if entry.mountpoint == root.path or entry.mountpoint.startswith(root.path + "/"):
                if display_path(entry.mountpoint) != entry.mountpoint:
                    return None  # Display-only paths cannot authorize removal.
                if entry.mountpoint not in rows and len(rows) >= 1024:
                    return None
                rows[entry.mountpoint] = rows.get(entry.mountpoint, False) or entry.major_minor == root.device
    return [dict(mountpoint=p, same_device=same) for p, same in sorted(rows.items())]
