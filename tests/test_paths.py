"""Single data directory: flag > env > ~/.utxoproof (Sprint 12)."""

import argparse
import zipfile
from pathlib import Path

from utxoproof.paths import (
    add_data_dir_arg,
    data_dir,
    db_path,
    evidence_root,
    filesystem_note,
    network_mount,
)


def _args(**overrides):
    parser = argparse.ArgumentParser()
    add_data_dir_arg(parser)
    parser.add_argument("--db", default=None)
    parser.add_argument("--evidence-dir", default=None)
    args = parser.parse_args([])
    for key, value in overrides.items():
        setattr(args, key, value)
    return args


def test_defaults_point_home(monkeypatch) -> None:
    monkeypatch.delenv("UTXOPROOF_DATA_DIR", raising=False)
    args = _args()
    assert data_dir(args.data_dir) == Path("~/.utxoproof").expanduser()
    assert db_path(args) == Path("~/.utxoproof/utxoproof.db").expanduser()
    assert evidence_root(args) == Path("~/.utxoproof/evidence").expanduser()


def test_env_redirects_everything(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("UTXOPROOF_DATA_DIR", str(tmp_path / "mydata"))
    args = _args()
    assert db_path(args) == tmp_path / "mydata" / "utxoproof.db"
    assert evidence_root(args) == tmp_path / "mydata" / "evidence"


def test_explicit_flags_win(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("UTXOPROOF_DATA_DIR", str(tmp_path / "envdata"))
    args = _args(db=str(tmp_path / "custom.db"), evidence_dir=str(tmp_path / "ev"))
    assert db_path(args) == tmp_path / "custom.db"
    assert evidence_root(args) == tmp_path / "ev"
    flag_dir = _args()
    flag_dir.data_dir = str(tmp_path / "flagdata")
    assert db_path(flag_dir) == tmp_path / "flagdata" / "utxoproof.db"


def test_network_mount_detection(tmp_path: Path) -> None:
    mountinfo = tmp_path / "mountinfo"
    mountinfo.write_text(
        "22 1 8:1 / / rw,relatime shared:1 - ext4 /dev/sda1 rw\n"
        "23 1 0:42 / /mnt/nas rw,relatime shared:2 - nfs4 nas:/export rw\n"
        "24 1 0:43 / /mnt/nas/sub rw,relatime shared:3 - ext4 /dev/sdb1 rw\n",
        encoding="utf-8",
    )
    assert network_mount("/mnt/nas/utxoproof", mountinfo=str(mountinfo)) == (
        "nfs4",
        "/mnt/nas",
    )
    # A local filesystem mounted below the network mount wins by longest prefix.
    assert network_mount("/mnt/nas/sub/data", mountinfo=str(mountinfo)) is None
    assert network_mount("/home/user", mountinfo=str(mountinfo)) is None
    note = filesystem_note("/mnt/nas/utxoproof", mountinfo=str(mountinfo))
    assert "nfs4" in note and "SQLite" in note


def test_network_mount_unescapes_spaces(tmp_path: Path) -> None:
    mountinfo = tmp_path / "mountinfo"
    mountinfo.write_text(
        "23 1 0:42 / /mnt/my\\040nas rw,relatime shared:2 - nfs nas:/export rw\n",
        encoding="utf-8",
    )
    assert network_mount("/mnt/my nas/data", mountinfo=str(mountinfo)) == (
        "nfs",
        "/mnt/my nas",
    )


def test_attach_lives_entirely_in_data_dir(monkeypatch, tmp_path: Path) -> None:
    from utxoproof.cli import main

    data = tmp_path / "canon"
    monkeypatch.setenv("UTXOPROOF_DATA_DIR", str(data))
    src = tmp_path / "receipt.png"
    src.write_bytes(b"\x89PNG\r\n\x1a\n")
    assert main(["attach", "--file", str(src), "--year", "2023"]) == 0
    assert (data / "utxoproof.db").is_file()
    assert (data / "evidence" / "2023" / "receipt.png").is_file()

    # The report flow picks the same evidence dir up without extra flags.
    fixture = Path(__file__).parent / "fixtures" / "manual_2023.csv"
    out = tmp_path / "report"
    assert main(["report", "--input", str(fixture), "--year", "2023", "--out", str(out)]) == 0
    zips = list(out.glob("utxoproof_evidence_2023_*.zip"))
    assert len(zips) == 1
    with zipfile.ZipFile(zips[0]) as zf:
        assert "attachments/receipt.png" in zf.namelist()
