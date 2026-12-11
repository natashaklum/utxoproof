"""Filesystem layout: one code checkout, one data directory (Sprint 12).

Everything utxoproof writes — the SQLite DB, evidence files, price cache —
lives under a single *data directory* so real financial data never mixes
with the code checkout and never sprays across home. Resolution order:

1. explicit CLI flags (``--data-dir``, ``--db``, ``--evidence-dir``),
2. ``UTXOPROOF_DATA_DIR`` environment variable,
3. ``~/.utxoproof`` default.
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path

DEFAULT_DATA_DIR = "~/.utxoproof"

# SQLite locking over these filesystems is slow or unsupported. The data
# directory (DB + WAL/journal + evidence) should stay on a local disk.
NETWORK_FILESYSTEMS = frozenset(
    {
        "9p",
        "afs",
        "ceph",
        "cifs",
        "fuse.rclone",
        "fuse.smbnetfs",
        "fuse.sshfs",
        "glusterfs",
        "nfs",
        "nfs4",
        "smb3",
        "smbfs",
    }
)


def _unescape_mountinfo(value: str) -> str:
    # /proc/self/mountinfo escapes space, tab, newline and backslash.
    for escaped, plain in (("\\040", " "), ("\\011", "\t"), ("\\012", "\n"), ("\\134", "\\")):
        value = value.replace(escaped, plain)
    return value


def network_mount(
    path: str | Path, mountinfo: str | Path = "/proc/self/mountinfo"
) -> tuple[str, str] | None:
    """Return ``(fstype, mountpoint)`` when ``path`` sits on a network mount."""
    try:
        lines = Path(mountinfo).read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    target = Path(path).expanduser().resolve()
    best: tuple[int, str, str] | None = None
    for line in lines:
        left, separator, right = line.partition(" - ")
        if not separator:
            continue
        fields = left.split()
        after = right.split()
        if len(fields) < 5 or not after:
            continue
        mountpoint = _unescape_mountinfo(fields[4])
        fstype = after[0]
        mount_path = Path(mountpoint)
        if target != mount_path and mount_path not in target.parents:
            continue
        score = len(mountpoint)
        if best is None or score > best[0]:
            best = (score, fstype, mountpoint)
    if best is None or best[1] not in NETWORK_FILESYSTEMS:
        return None
    return (best[1], best[2])


def filesystem_note(path: str | Path, mountinfo: str | Path = "/proc/self/mountinfo") -> str:
    """A one-line warning when the data directory is on a network mount."""
    found = network_mount(path, mountinfo=mountinfo)
    if found is None:
        return ""
    fstype, mountpoint = found
    return (
        f"note: data dir {path} is on {fstype} ({mountpoint}); keep the SQLite "
        "database on a local disk (use a local --data-dir, then copy reports)"
    )


def add_data_dir_arg(parser: argparse.ArgumentParser) -> None:
    """Global ``--data-dir`` flag, available on every subcommand."""
    parser.add_argument(
        "--data-dir",
        default=None,
        help="Data directory for DB + evidence (default: $UTXOPROOF_DATA_DIR or ~/.utxoproof)",
    )


def data_dir(explicit: str | None = None) -> Path:
    """Resolve the data directory from flag, env, or default (in that order)."""
    raw = explicit or os.environ.get("UTXOPROOF_DATA_DIR") or DEFAULT_DATA_DIR
    return Path(raw).expanduser()


def db_path(args: argparse.Namespace) -> Path:
    """``--db`` wins; otherwise ``<data-dir>/utxoproof.db``."""
    if getattr(args, "db", None):
        return Path(args.db).expanduser()
    return data_dir(getattr(args, "data_dir", None)) / "utxoproof.db"


def evidence_root(args: argparse.Namespace) -> Path:
    """``--evidence-dir`` wins; otherwise ``<data-dir>/evidence``."""
    if getattr(args, "evidence_dir", None):
        return Path(args.evidence_dir).expanduser()
    return data_dir(getattr(args, "data_dir", None)) / "evidence"
