"""数据库快照、raw 保留规则和增量备份。"""
import sqlite3
import zipfile
from datetime import date, datetime
from pathlib import Path

import pytest

from app import backup, fetch, raw
from app.config import settings

FIXTURES = Path(__file__).parent / "fixtures"
GOOD = (FIXTURES / "ledger_a.xml").read_text(encoding="utf-8")
TODAY = date(2026, 11, 30)
NOW = datetime(2026, 11, 30, 12, 40)


@pytest.fixture
def data(tmp_path, monkeypatch):
    d = tmp_path / "data"
    (d / "raw").mkdir(parents=True)
    monkeypatch.setattr(settings, "db_path", d / "ibkr.db")
    monkeypatch.setattr(settings, "raw_dir", d / "raw")
    conn = sqlite3.connect(d / "ibkr.db")
    conn.execute("CREATE TABLE t (v TEXT)")
    conn.execute("INSERT INTO t VALUES ('committed')")
    conn.commit()
    conn.close()
    return d


def _xml(folder: Path, name: str, text: str = GOOD) -> Path:
    p = folder / name
    p.write_text(text, encoding="utf-8")
    return p


def _rows(db: Path) -> list[str]:
    conn = sqlite3.connect(db)
    try:
        return [r[0] for r in conn.execute("SELECT v FROM t ORDER BY rowid")]
    finally:
        conn.close()


# ---------- 数据库快照 ----------

def test_snapshot_includes_data_still_in_the_wal(data, tmp_path):
    conn = sqlite3.connect(data / "ibkr.db")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA wal_autocheckpoint=0")
    conn.execute("INSERT INTO t VALUES ('only in wal')")
    conn.commit()
    assert (data / "ibkr.db-wal").stat().st_size > 0
    dest = tmp_path / "dest"
    dest.mkdir()
    try:
        res = backup.run([dest], keep=5, now=NOW)[str(dest)]
    finally:
        conn.close()
    assert res.errors == []
    out = backup.unpack(res.snapshot, tmp_path / "restore")
    assert _rows(out) == ["committed", "only in wal"]


def test_snapshot_is_one_zip_with_manifest_last(data, tmp_path):
    dest = tmp_path / "dest"
    dest.mkdir()
    res = backup.run([dest], keep=5, now=NOW)[str(dest)]
    assert res.snapshot == dest / "ibkr-dashboard-20261130-124000.zip"
    with zipfile.ZipFile(res.snapshot) as zf:
        assert zf.namelist() == ["ibkr.db", "manifest.json"]
    assert backup.verify(res.snapshot) == []


def test_keeps_only_the_newest_snapshots_and_leaves_other_files(data, tmp_path):
    dest = tmp_path / "dest"
    dest.mkdir()
    (dest / "notes.txt").write_text("mine")
    for day in range(1, 5):
        backup.run([dest], keep=2, now=datetime(2026, 11, day, 12, 40))
    zips = sorted(p.name for p in dest.glob("*.zip"))
    assert zips == ["ibkr-dashboard-20261103-124000.zip", "ibkr-dashboard-20261104-124000.zip"]
    assert (dest / "notes.txt").exists() and (dest / "raw").is_dir()


def test_missing_destination_fails_alone(data, tmp_path):
    good = tmp_path / "local"
    good.mkdir()
    missing = tmp_path / "nas-not-mounted"
    results = backup.run([missing, good], keep=5, now=NOW)
    assert "不存在" in results[str(missing)].errors[0]
    assert not missing.exists()  # 没挂载时不能在本机凭空建出这个路径
    assert results[str(good)].errors == [] and results[str(good)].snapshot.exists()
    assert backup.main(["--to", str(missing), "--to", str(good)]) == 1


def test_missing_database_is_an_error(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "db_path", tmp_path / "nope.db")
    dest = tmp_path / "dest"
    dest.mkdir()
    assert backup.main(["--to", str(dest)]) == 1
    assert not (tmp_path / "nope.db").exists()  # 只读打开，不会顺手建一个空库


def test_verify_and_unpack_refuse_broken_snapshots(data, tmp_path):
    dest = tmp_path / "dest"
    dest.mkdir()
    snap = backup.run([dest], keep=5, now=NOW)[str(dest)].snapshot

    cut = tmp_path / "cut.zip"
    cut.write_bytes(snap.read_bytes()[:200])
    assert backup.verify(cut)

    no_manifest = tmp_path / "no_manifest.zip"
    with zipfile.ZipFile(snap) as src, zipfile.ZipFile(no_manifest, "w") as zf:
        zf.writestr("ibkr.db", src.read("ibkr.db"))
    assert "manifest" in backup.verify(no_manifest)[0]

    tampered = tmp_path / "tampered.zip"
    with zipfile.ZipFile(snap) as src, zipfile.ZipFile(tampered, "w") as zf:
        zf.writestr("ibkr.db", src.read("ibkr.db") + b"x")
        zf.writestr("manifest.json", src.read("manifest.json"))
    assert "校验值" in backup.verify(tampered)[0]

    with pytest.raises(backup.BackupError):
        backup.unpack(tampered, tmp_path / "restore")
    assert not (tmp_path / "restore" / "ibkr.db").exists()


def test_unpack_wants_an_empty_folder(data, tmp_path):
    dest = tmp_path / "dest"
    dest.mkdir()
    snap = backup.run([dest], keep=5, now=NOW)[str(dest)].snapshot
    busy = tmp_path / "busy"
    busy.mkdir()
    (busy / "ibkr.db").write_text("current")
    with pytest.raises(backup.BackupError):
        backup.unpack(snap, busy)
    assert (busy / "ibkr.db").read_text() == "current"


# ---------- raw 保留规则 ----------

def test_plan_keeps_recent_and_earliest_valid_per_month_and_query():
    names = [
        "20261101_091000_111.xml", "20261130_091000_111.xml",                         # 30 天内
        "20261031_091000_111.xml",                                                   # 正好第 30 天
        "20261001_091000_111.xml", "20261002_091000_111.xml", "20261030_091000_111.xml",
        "20261001_091000_222.xml", "20261015_091000_222.xml",                         # 另一个 Query 单独算
        "20260901_091000_111.xml", "20260902_091000_111.xml",                         # 9/1 那份坏了
        "20260801_091000_111.xml", "20260805_091000_111.xml",                         # 8 月全坏
        "notes.txt", "manual.xml",
    ]
    bad = {"20260901_091000_111.xml", "20260801_091000_111.xml", "20260805_091000_111.xml"}
    keep = raw.plan(names, TODAY, lambda n: n not in bad)
    assert keep == {
        "20261101_091000_111.xml", "20261130_091000_111.xml", "20261031_091000_111.xml",
        "20261001_091000_111.xml", "20261001_091000_222.xml",
        "20260902_091000_111.xml",
        "20260801_091000_111.xml", "20260805_091000_111.xml",
    }


def test_is_valid_rejects_truncated_and_error_pages(tmp_path):
    assert raw.is_valid(_xml(tmp_path, "a.xml"))
    assert not raw.is_valid(_xml(tmp_path, "b.xml", GOOD[: len(GOOD) // 2]))
    assert not raw.is_valid(_xml(tmp_path, "c.xml", "<FlexStatementResponse><Status>Fail</Status></FlexStatementResponse>"))


def test_prune_is_a_dry_run_unless_applied(tmp_path):
    for n in ["20261001_091000_111.xml", "20261002_091000_111.xml", "20261120_091000_111.xml"]:
        _xml(tmp_path, n)
    (tmp_path / "notes.txt").write_text("mine")
    doomed = raw.prune(tmp_path, TODAY)
    assert [p.name for p in doomed] == ["20261002_091000_111.xml"]
    assert (tmp_path / "20261002_091000_111.xml").exists()
    raw.prune(tmp_path, TODAY, apply=True)
    assert sorted(p.name for p in tmp_path.iterdir()) == [
        "20261001_091000_111.xml", "20261120_091000_111.xml", "notes.txt"]


def test_fetch_prunes_raw_only_when_turned_on(data, monkeypatch):
    monkeypatch.setattr(settings, "query_ids", ["111"])
    monkeypatch.setattr(settings, "token", "t")
    monkeypatch.setattr(fetch, "fetch_statement", lambda *a, **k: GOOD)
    _xml(data / "raw", "20200101_091000_111.xml")
    _xml(data / "raw", "20200102_091000_111.xml")
    monkeypatch.setattr(settings, "raw_prune_after_fetch", False)
    assert fetch.run_fetch(log=lambda *_: None)[0]
    assert (data / "raw" / "20200102_091000_111.xml").exists()
    monkeypatch.setattr(settings, "raw_prune_after_fetch", True)
    assert fetch.run_fetch(log=lambda *_: None)[0]
    assert not (data / "raw" / "20200102_091000_111.xml").exists()
    assert (data / "raw" / "20200101_091000_111.xml").exists()


# ---------- raw 增量备份 ----------

def test_raw_copies_only_what_the_rule_keeps(data, tmp_path):
    for n in ["20261001_091000_111.xml", "20261002_091000_111.xml", "20261120_091000_111.xml"]:
        _xml(data / "raw", n)
    dest = tmp_path / "dest"
    dest.mkdir()
    res = backup.run([dest], keep=5, now=NOW)[str(dest)]
    assert res.errors == []
    assert res.copied == ["20261001_091000_111.xml", "20261120_091000_111.xml"]
    assert sorted(p.name for p in (dest / "raw").iterdir()) == res.copied
    again = backup.run([dest], keep=5, now=datetime(2026, 11, 30, 23, 40))[str(dest)]
    assert again.copied == [] and again.removed == []


def test_raw_backup_does_not_follow_local_deletions(data, tmp_path):
    local = _xml(data / "raw", "20261120_091000_111.xml")
    dest = tmp_path / "dest"
    dest.mkdir()
    backup.run([dest], keep=5, now=NOW)
    local.unlink()  # 本机被误删
    res = backup.run([dest], keep=5, now=datetime(2026, 11, 30, 23, 40))[str(dest)]
    assert res.removed == []
    assert (dest / "raw" / "20261120_091000_111.xml").read_text(encoding="utf-8") == GOOD


def test_raw_backup_ages_out_by_the_same_rule(data, tmp_path):
    for n in ["20261101_091000_111.xml", "20261102_091000_111.xml"]:
        _xml(data / "raw", n)
    dest = tmp_path / "dest"
    dest.mkdir()
    backup.run([dest], keep=5, now=datetime(2026, 11, 20, 12, 40))
    assert len(list((dest / "raw").iterdir())) == 2
    # 一个多月后，本机这两份已经清理成一份；目的地也只留 11 月最早那份
    (data / "raw" / "20261102_091000_111.xml").unlink()
    res = backup.run([dest], keep=5, now=datetime(2026, 12, 31, 12, 40))[str(dest)]
    assert res.removed == ["20261102_091000_111.xml"]
    assert [p.name for p in (dest / "raw").iterdir()] == ["20261101_091000_111.xml"]


def test_raw_backup_keeps_destination_copy_when_local_earliest_is_gone(data, tmp_path):
    """本机比目的地少了一个月里更早的那份时，目的地那份照样算数，不会反复复制和删除。"""
    dest = tmp_path / "dest"
    (dest / "raw").mkdir(parents=True)
    _xml(dest / "raw", "20261001_091000_111.xml")
    _xml(data / "raw", "20261002_091000_111.xml")
    for hour in (12, 23):
        res = backup.run([dest], keep=5, now=datetime(2026, 11, 30, hour, 40))[str(dest)]
        assert res.copied == [] and res.removed == []
    assert [p.name for p in (dest / "raw").iterdir()] == ["20261001_091000_111.xml"]


def test_raw_backup_recopies_a_cut_short_copy(data, tmp_path):
    _xml(data / "raw", "20261120_091000_111.xml")
    dest = tmp_path / "dest"
    (dest / "raw").mkdir(parents=True)
    _xml(dest / "raw", "20261120_091000_111.xml", GOOD[:100])
    res = backup.run([dest], keep=5, now=NOW)[str(dest)]
    assert res.copied == ["20261120_091000_111.xml"]
    assert (dest / "raw" / "20261120_091000_111.xml").read_text(encoding="utf-8") == GOOD


def test_raw_backup_deletes_nothing_when_a_copy_fails(data, tmp_path, monkeypatch):
    _xml(data / "raw", "20261120_091000_111.xml")
    dest = tmp_path / "dest"
    (dest / "raw").mkdir(parents=True)
    _xml(dest / "raw", "20261001_091000_111.xml")
    _xml(dest / "raw", "20261002_091000_111.xml")

    def boom(*_a, **_k):
        raise OSError("disk full")
    monkeypatch.setattr(backup.shutil, "copyfile", boom)
    res = backup.run([dest], keep=5, now=NOW)[str(dest)]
    assert res.errors and res.removed == []
    assert (dest / "raw" / "20261002_091000_111.xml").exists()
