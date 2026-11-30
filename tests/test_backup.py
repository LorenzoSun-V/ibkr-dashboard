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


# ---------- 第一轮审查补的情况 ----------

NAV_ONLY = GOOD[:GOOD.index("<CashTransactions>")] + GOOD[GOOD.index("</CashTransactions>") + len("</CashTransactions>"):]


def test_nav_only_report_is_not_kept_as_the_monthly_archive(tmp_path):
    """较早一份有 NAV 但缺 CashTransactions，较晚一份完整：月归档要留完整的那份。"""
    assert raw.is_valid(_xml(tmp_path, "full.xml"))
    assert not raw.is_valid(_xml(tmp_path, "navonly.xml", NAV_ONLY))
    folder = tmp_path / "raw"
    folder.mkdir()
    _xml(folder, "20261001_091000_111.xml", NAV_ONLY)
    _xml(folder, "20261002_091000_111.xml")
    raw.prune(folder, TODAY, apply=True)
    assert [p.name for p in folder.iterdir()] == ["20261002_091000_111.xml"]


def test_truncated_local_file_does_not_overwrite_a_good_backup(data, tmp_path):
    local = _xml(data / "raw", "20261120_091000_111.xml")
    dest = tmp_path / "dest"
    dest.mkdir()
    backup.run([dest], keep=5, now=NOW)
    local.write_text(GOOD[:300], encoding="utf-8")  # 本机这份坏了
    res = backup.run([dest], keep=5, now=datetime(2026, 11, 30, 23, 40))[str(dest)]
    assert res.copied == [] and res.errors == []
    assert (dest / "raw" / "20261120_091000_111.xml").read_text(encoding="utf-8") == GOOD


def test_bad_backup_copy_of_the_same_size_is_replaced_and_not_kept_as_archive(data, tmp_path):
    """目的地的坏副本和本机同样大小：要查出来、换成好的，而且不能因为它删掉同月另一份好文件。"""
    _xml(data / "raw", "20261001_091000_111.xml")
    dest = tmp_path / "dest"
    (dest / "raw").mkdir(parents=True)
    _xml(dest / "raw", "20261001_091000_111.xml", "x" * len(GOOD.encode()))
    _xml(dest / "raw", "20261002_091000_111.xml")
    res = backup.run([dest], keep=5, now=NOW)[str(dest)]
    assert res.errors == []
    assert res.copied == ["20261001_091000_111.xml"]
    assert (dest / "raw" / "20261001_091000_111.xml").read_text(encoding="utf-8") == GOOD
    assert res.removed == ["20261002_091000_111.xml"]  # 换好以后，同月较晚那份才可以清掉
    assert not list((dest / "raw").glob(".*partial*"))


def test_destination_cleanup_keeps_the_good_file_when_the_earliest_is_bad(data, tmp_path):
    """本机已经没有这些文件，目的地最早那份是坏的：只能留读得出的那份，不能把它删了。"""
    dest = tmp_path / "dest"
    (dest / "raw").mkdir(parents=True)
    _xml(dest / "raw", "20261001_091000_111.xml", GOOD[:300])
    _xml(dest / "raw", "20261002_091000_111.xml")
    _xml(dest / "raw", "20261003_091000_111.xml")
    res = backup.run([dest], keep=5, now=NOW)[str(dest)]
    assert sorted(res.removed) == ["20261001_091000_111.xml", "20261003_091000_111.xml"]
    assert raw.is_valid(dest / "raw" / "20261002_091000_111.xml")


def test_destination_group_without_a_good_file_is_left_alone(data, tmp_path):
    dest = tmp_path / "dest"
    (dest / "raw").mkdir(parents=True)
    _xml(dest / "raw", "20261001_091000_111.xml", GOOD[:300])
    _xml(dest / "raw", "20261002_091000_111.xml", NAV_ONLY)
    res = backup.run([dest], keep=5, now=NOW)[str(dest)]
    assert res.removed == []
    assert len(list((dest / "raw").iterdir())) == 2


def test_failed_replacement_keeps_the_old_copy(data, tmp_path, monkeypatch):
    _xml(data / "raw", "20261120_091000_111.xml")
    dest = tmp_path / "dest"
    (dest / "raw").mkdir(parents=True)
    old = _xml(dest / "raw", "20261120_091000_111.xml", GOOD[:300])

    def half(src, dst):
        Path(dst).write_bytes(Path(src).read_bytes()[:100])
    monkeypatch.setattr(backup.shutil, "copyfile", half)
    res = backup.run([dest], keep=5, now=NOW)[str(dest)]
    assert res.errors and res.copied == []
    assert old.read_text(encoding="utf-8") == GOOD[:300]  # 原来那份没被先毁掉
    assert not list((dest / "raw").glob(".*partial*"))


def _sqlite_hot_journal(db: Path) -> None:
    """模拟写到一半时崩溃：子进程改了一大批页面后直接退出，留下要回滚的 -journal。"""
    import os
    pid = os.fork()
    if pid == 0:
        conn = sqlite3.connect(db, isolation_level=None)
        conn.execute("PRAGMA cache_size=1")
        conn.execute("BEGIN")
        conn.execute("UPDATE t SET v = 'uncommitted'")
        conn.execute("INSERT INTO t SELECT 'x' || v FROM t")
        os._exit(0)
    os.waitpid(pid, 0)


def test_restore_moves_the_old_journal_aside(data, tmp_path):
    db = data / "ibkr.db"
    conn = sqlite3.connect(db)
    conn.executemany("INSERT INTO t VALUES (?)", [(f"old{i}",) for i in range(20000)])
    conn.commit()
    conn.close()
    dest = tmp_path / "dest"
    dest.mkdir()
    snap = backup.run([dest], keep=5, now=NOW)[str(dest)].snapshot
    conn = sqlite3.connect(db)
    conn.execute("UPDATE t SET v = 'after the backup'")
    conn.commit()
    conn.close()
    _sqlite_hot_journal(db)
    assert Path(f"{db}-journal").stat().st_size > 0

    aside = backup.restore(snap, db, now=datetime(2026, 12, 1, 9, 0))
    assert not Path(f"{db}-journal").exists()
    assert Path(f"{aside}-journal").exists() and aside.exists()
    rows = _rows(db)
    assert rows[0] == "committed" and "after the backup" not in rows and len(rows) == 20001


def test_restore_refuses_a_bad_snapshot_and_leaves_the_database(data, tmp_path):
    bad = tmp_path / "bad.zip"
    with zipfile.ZipFile(bad, "w") as zf:
        zf.writestr("ibkr.db", b"junk")
    with pytest.raises(backup.BackupError):
        backup.restore(bad, data / "ibkr.db")
    assert _rows(data / "ibkr.db") == ["committed"]


def test_interrupted_zip_does_not_take_a_slot(data, tmp_path):
    dest = tmp_path / "dest"
    dest.mkdir()
    first = backup.run([dest], keep=2, now=datetime(2026, 11, 1, 12, 40))[str(dest)].snapshot
    partial = dest / "ibkr-dashboard-20261101-234000.zip"
    with zipfile.ZipFile(first) as src, zipfile.ZipFile(partial, "w") as zf:
        zf.writestr("ibkr.db", src.read("ibkr.db"))  # 写清单前中断
    third = backup.run([dest], keep=2, now=datetime(2026, 11, 2, 12, 40))[str(dest)].snapshot
    assert first.exists() and third.exists()
    assert partial.exists()  # 还不到一小时，可能正在写，先不删


def test_old_interrupted_zip_is_cleaned_up(data, tmp_path):
    import os
    dest = tmp_path / "dest"
    dest.mkdir()
    partial = dest / "ibkr-dashboard-20261101-234000.zip"
    partial.write_bytes(b"PK\x03\x04 cut short")
    os.utime(partial, (0, 0))
    backup.run([dest], keep=2, now=NOW)
    assert not partial.exists()


def test_database_path_with_special_characters(tmp_path, monkeypatch):
    for name in ("db#history.sqlite", "db?x=1.sqlite", "db%20.sqlite"):
        folder = tmp_path / name.replace(".", "_")
        folder.mkdir()
        db = folder / name
        conn = sqlite3.connect(db)
        conn.execute("CREATE TABLE t (v TEXT)")
        conn.execute("INSERT INTO t VALUES ('real')")
        conn.commit()
        conn.close()
        dest = folder / "dest"
        dest.mkdir()
        res = backup.run([dest], keep=5, now=NOW, db_path=db, raw_dir=folder / "raw")[str(dest)]
        assert res.errors == []
        assert _rows(backup.unpack(res.snapshot, folder / "restore")) == ["real"]
        made = sorted(p.name for p in folder.iterdir() if p.name != backup.LOCK_NAME)
        assert made == sorted([name, "dest", "restore"])  # 没在别处建空库


def test_empty_database_is_not_a_backup(tmp_path):
    db = tmp_path / "empty.db"
    sqlite3.connect(db).close()
    dest = tmp_path / "dest"
    dest.mkdir()
    with pytest.raises(backup.BackupError):
        backup.run([dest], keep=5, now=NOW, db_path=db, raw_dir=tmp_path / "raw")


def test_destination_that_cannot_be_checked_does_not_stop_the_others(data, tmp_path, monkeypatch):
    broken = tmp_path / "nas"
    good = tmp_path / "local"
    good.mkdir()
    real_is_dir = Path.is_dir

    def is_dir(self):
        if self == broken:
            raise PermissionError(13, "Permission denied", str(self))
        return real_is_dir(self)
    monkeypatch.setattr(Path, "is_dir", is_dir)
    results = backup.run([broken, good], keep=5, now=NOW)
    assert "打不开" in results[str(broken)].errors[0]
    assert results[str(good)].snapshot.exists() and results[str(good)].errors == []


def test_destination_that_fails_while_listing_does_not_stop_the_others(data, tmp_path, monkeypatch):
    broken = tmp_path / "nas"
    broken.mkdir()
    good = tmp_path / "local"
    good.mkdir()
    real_iterdir = Path.iterdir

    def iterdir(self):
        if self == broken or broken in self.parents:
            raise OSError(5, "Input/output error", str(self))
        return real_iterdir(self)
    monkeypatch.setattr(Path, "iterdir", iterdir)
    results = backup.run([broken, good], keep=5, now=NOW)
    assert results[str(broken)].errors
    assert results[str(good)].snapshot.exists() and results[str(good)].errors == []


def test_manifest_must_list_the_database(data, tmp_path):
    for manifest in ('{"files": {}}', '{"files": {"ibkr.db": ""}}', '{}', '[]'):
        z = tmp_path / "fake.zip"
        z.unlink(missing_ok=True)
        with zipfile.ZipFile(z, "w") as zf:
            zf.writestr("ibkr.db", b"not a database")
            zf.writestr("manifest.json", manifest)
        assert backup.verify(z), manifest
        with pytest.raises(backup.BackupError):
            backup.unpack(z, tmp_path / f"restore{abs(hash(manifest))}")


def test_unpack_checks_the_database_itself(tmp_path):
    import hashlib
    junk = b"not a database" * 100
    z = tmp_path / "fake.zip"
    with zipfile.ZipFile(z, "w") as zf:
        zf.writestr("ibkr.db", junk)
        zf.writestr("manifest.json", '{"files": {"ibkr.db": "%s"}}' % hashlib.sha256(junk).hexdigest())
    assert backup.verify(z) == []
    with pytest.raises(backup.BackupError):
        backup.unpack(z, tmp_path / "restore")


def test_local_backups_folder_in_the_project_is_created(data, monkeypatch, tmp_path):
    monkeypatch.setattr(backup, "ROOT", tmp_path)
    local = tmp_path / "backups"
    nas = tmp_path.parent / f"{tmp_path.name}-nas"  # 项目外面、还没挂载
    results = backup.run([local, nas], keep=5, now=NOW)
    assert results[str(local)].snapshot.exists()
    assert "不存在" in results[str(nas)].errors[0] and not nas.exists()


# ---------- 第二轮审查补的情况 ----------

def _snap(data, dest, when):
    return backup.run([dest], keep=60, now=when)[str(dest)]


def test_unreadable_snapshot_is_not_deleted_or_counted(data, tmp_path, monkeypatch):
    import os
    dest = tmp_path / "dest"
    dest.mkdir()
    old = _snap(data, dest, datetime(2026, 11, 1, 12, 40)).snapshot
    os.utime(old, (0, 0))  # 很旧，超过一小时
    real_read = Path.read_bytes

    def read_bytes(self):
        if self == old:
            raise PermissionError(13, "Permission denied", str(self))
        return real_read(self)
    monkeypatch.setattr(Path, "read_bytes", read_bytes)
    res = backup.run([dest], keep=1, now=datetime(2026, 11, 2, 12, 40))[str(dest)]
    assert old.exists()
    assert any("读不了" in e for e in res.errors)
    assert res.snapshot.exists()


def test_zip_with_manifest_but_no_database_is_not_counted(data, tmp_path):
    import json, os
    dest = tmp_path / "dest"
    dest.mkdir()
    good = _snap(data, dest, datetime(2026, 11, 1, 12, 40)).snapshot
    hollow = dest / "ibkr-dashboard-20261101-234000.zip"
    with zipfile.ZipFile(good) as src, zipfile.ZipFile(hollow, "w") as zf:
        zf.writestr("manifest.json", src.read("manifest.json"))  # 清单在，数据库不在
    os.utime(hollow, (0, 0))
    third = backup.run([dest], keep=2, now=datetime(2026, 11, 2, 12, 40))[str(dest)].snapshot
    assert good.exists() and third.exists()
    assert not hollow.exists()  # 不算一份，过期后当坏包清掉


def test_second_backup_waits_for_the_first(data, tmp_path):
    import threading, time
    dest = tmp_path / "dest"
    dest.mkdir()
    done = []
    with backup.exclusive(data):
        t = threading.Thread(target=lambda: done.append(backup.run([dest], keep=5, now=NOW)))
        t.start()
        time.sleep(0.5)
        assert done == [] and list(dest.iterdir()) == []  # 第一轮还拿着锁，第二轮什么都没碰
    t.join(5)
    assert done and done[0][str(dest)].snapshot.exists()


def test_backup_gives_up_when_another_one_runs_too_long(data, tmp_path):
    dest = tmp_path / "dest"
    dest.mkdir()
    with backup.exclusive(data):
        with pytest.raises(backup.BackupError, match="还在进行"):
            backup.run([dest], keep=5, now=NOW, lock_timeout=0.2)
    assert list(dest.iterdir()) == []


def test_overlapping_runs_cannot_delete_each_others_raw_copies(data, tmp_path, monkeypatch):
    """审查里的场景：第一轮判定目标不存在后停住，第二轮复制并清理，第一轮再写入失败并清理。
    有锁以后第二轮要等第一轮整个做完，所以这个交错不会发生，同月至少留一份读得出的。"""
    import threading
    _xml(data / "raw", "20261001_091000_111.xml")
    dest = tmp_path / "dest"
    (dest / "raw").mkdir(parents=True)
    _xml(dest / "raw", "20261002_091000_111.xml")
    paused, resume = threading.Event(), threading.Event()
    real_copy = backup._copy_checked
    calls = []

    def copy(src, target, **k):
        calls.append(threading.current_thread().name)
        if threading.current_thread().name == "first":
            paused.set()
            resume.wait(5)
            raise OSError("NAS 断开")
        return real_copy(src, target, **k)
    monkeypatch.setattr(backup, "_copy_checked", copy)
    first = threading.Thread(target=lambda: backup.run([dest], keep=5, now=NOW), name="first")
    first.start()
    assert paused.wait(5)
    second = threading.Thread(target=lambda: backup.run([dest], keep=5, now=NOW), name="second")
    second.start()
    second.join(0.5)
    assert second.is_alive()  # 在等锁
    resume.set()
    first.join(5)
    second.join(5)
    assert calls == ["first", "second"]
    left = list((dest / "raw").iterdir())
    assert left and all(raw.is_valid(p) for p in left)


def test_raw_prune_command_waits_for_backup(data, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(backup, "LOCK_TIMEOUT_SECONDS", 0.2)
    _xml(data / "raw", "20200101_091000_111.xml")
    _xml(data / "raw", "20200102_091000_111.xml")
    with backup.exclusive(data):
        assert raw.main(["prune", "--apply"]) == 1
    assert (data / "raw" / "20200102_091000_111.xml").exists()
    assert raw.main(["prune", "--apply"]) == 0
    assert not (data / "raw" / "20200102_091000_111.xml").exists()


def test_failed_swap_puts_the_old_database_back(data, tmp_path, monkeypatch):
    db = data / "ibkr.db"
    dest = tmp_path / "dest"
    dest.mkdir()
    snap = backup.run([dest], keep=5, now=NOW)[str(dest)].snapshot
    conn = sqlite3.connect(db)
    conn.execute("INSERT INTO t VALUES ('newer')")
    conn.commit()
    conn.close()
    Path(f"{db}-journal").write_bytes(b"")  # 旁边还有个日志文件
    real_replace = backup.os.replace

    def replace(src, dst):
        if Path(dst) == db and ".restore-" in str(src):
            raise OSError(5, "Input/output error")
        return real_replace(src, dst)
    monkeypatch.setattr(backup.os, "replace", replace)
    with pytest.raises(backup.RestoreError, match="已放回"):
        backup.restore(snap, db, now=datetime(2026, 12, 1, 9, 0))
    assert _rows(db) == ["committed", "newer"]
    assert Path(f"{db}-journal").exists()
    assert not list(data.glob("ibkr.db.before-restore-*"))


def test_failed_swap_that_cannot_be_undone_says_where_the_old_database_is(data, tmp_path, monkeypatch):
    db = data / "ibkr.db"
    dest = tmp_path / "dest"
    dest.mkdir()
    snap = backup.run([dest], keep=5, now=NOW)[str(dest)].snapshot
    real_replace = backup.os.replace

    def replace(src, dst):
        if Path(dst) == db:  # 换上新库和挪回旧库都失败
            raise OSError(5, "Input/output error")
        return real_replace(src, dst)
    monkeypatch.setattr(backup.os, "replace", replace)
    with pytest.raises(backup.RestoreError) as err:
        backup.restore(snap, db, now=datetime(2026, 12, 1, 9, 0))
    aside = data / "ibkr.db.before-restore-20261201-090000"
    assert err.value.aside == aside and aside.exists()
    assert str(aside) in str(err.value) and "不要启动服务" in str(err.value)


def test_restore_command_prints_where_the_old_database_is_on_failure(data, tmp_path, monkeypatch, capsys):
    db = data / "ibkr.db"
    dest = tmp_path / "dest"
    dest.mkdir()
    snap = backup.run([dest], keep=5, now=NOW)[str(dest)].snapshot
    real_replace = backup.os.replace
    monkeypatch.setattr(backup.os, "replace",
                        lambda s, d: (_ for _ in ()).throw(OSError(5, "I/O")) if Path(d) == db else real_replace(s, d))
    assert backup.main(["restore", str(snap)]) == 1
    err = capsys.readouterr().err
    assert "before-restore-" in err


def test_report_without_account_id_is_not_complete(tmp_path):
    no_id = GOOD.replace('accountId="U0000038"', 'accountId=""', 1)
    assert no_id != GOOD
    assert not raw.is_valid(_xml(tmp_path, "noid.xml", no_id))
    folder = tmp_path / "raw"
    folder.mkdir()
    _xml(folder, "20261001_091000_111.xml", no_id)
    _xml(folder, "20261002_091000_111.xml")
    raw.prune(folder, TODAY, apply=True)
    assert [p.name for p in folder.iterdir()] == ["20261002_091000_111.xml"]


def test_restore_refuses_an_empty_database_snapshot(data, tmp_path):
    """旧版从带 # 的路径备份出的空库：校验值对得上，但不能拿来恢复。"""
    import hashlib, json
    empty = tmp_path / "empty.db"
    conn = sqlite3.connect(empty)
    conn.execute("PRAGMA user_version = 1")  # 让文件真的写出来
    conn.close()
    body = empty.read_bytes()
    z = tmp_path / "old-empty.zip"
    with zipfile.ZipFile(z, "w") as zf:
        zf.writestr("ibkr.db", body)
        zf.writestr("manifest.json", json.dumps({"files": {"ibkr.db": hashlib.sha256(body).hexdigest()}}))
    assert backup.verify(z) == []
    with pytest.raises(backup.BackupError, match="没有任何表"):
        backup.restore(z, data / "ibkr.db")
    assert _rows(data / "ibkr.db") == ["committed"]
    assert not list(data.glob("ibkr.db.before-restore-*"))


def test_only_our_own_stale_partials_are_cleaned(data, tmp_path):
    import os
    dest = tmp_path / "dest"
    (dest / "raw").mkdir(parents=True)
    mine_old = dest / "raw" / f".20261120_091000_111.xml{backup.PARTIAL_SUFFIX}"
    mine_new = dest / "raw" / f".20261121_091000_111.xml{backup.PARTIAL_SUFFIX}"
    note = dest / "raw" / ".manual-note.partial"
    other = dest / "raw" / f".notes{backup.PARTIAL_SUFFIX}"
    for p in (mine_old, mine_new, note, other):
        p.write_text("x")
    os.utime(mine_old, (0, 0))
    os.utime(mine_new, (NOW.timestamp() - 60,) * 2)  # 一分钟前建的，可能还在用
    os.utime(note, (0, 0))
    os.utime(other, (0, 0))
    backup.run([dest], keep=5, now=NOW)
    assert not mine_old.exists()
    assert mine_new.exists() and note.exists() and other.exists()


# ---------- 第三轮审查补的情况 ----------

REAL_READ = Path.read_bytes

def _fail_reading(monkeypatch, victim: Path, err: OSError):
    real_read = Path.read_bytes

    def read_bytes(self):
        if self == victim:
            raise err
        return real_read(self)
    monkeypatch.setattr(Path, "read_bytes", read_bytes)


@pytest.mark.parametrize("err", [OSError(5, "Input/output error"), PermissionError(13, "Permission denied")])
def test_io_error_while_reading_a_snapshot_keeps_it(data, tmp_path, monkeypatch, err):
    """读 zip 时的 EIO 以前会被 zipfile 转成 BadZipFile，当成坏包删掉。"""
    import os
    dest = tmp_path / "dest"
    dest.mkdir()
    old = _snap(data, dest, datetime(2026, 11, 1, 12, 40)).snapshot
    os.utime(old, (0, 0))
    _fail_reading(monkeypatch, old, err)
    res = backup.run([dest], keep=60, now=datetime(2026, 11, 2, 12, 40))[str(dest)]
    assert old.exists()
    assert any(old.name in e and "读不了" in e for e in res.errors)
    monkeypatch.setattr(Path, "read_bytes", REAL_READ)
    assert backup.verify(old) == []  # 那份确实是好的


def _corrupt_compressed_db(zip_path: Path) -> None:
    """改坏 zip 里 ibkr.db 的压缩数据，解压时 zlib 报错。"""
    data = bytearray(zip_path.read_bytes())
    with zipfile.ZipFile(zip_path) as zf:
        info = zf.getinfo("ibkr.db")
    start = info.header_offset + 30 + len(info.filename.encode()) + len(info.extra)
    for i in range(start + 2, start + 40):
        data[i] ^= 0xFF
    zip_path.write_bytes(bytes(data))


def test_corrupt_compressed_snapshot_does_not_stop_later_destinations(data, tmp_path):
    import os
    local = tmp_path / "local"
    nas = tmp_path / "nas"
    local.mkdir()
    nas.mkdir()
    old = _snap(data, local, datetime(2026, 11, 1, 12, 40)).snapshot
    _corrupt_compressed_db(old)
    os.utime(old, (0, 0))
    assert backup._snapshot_state(old) == "broken"
    results = backup.run([local, nas], keep=60, now=datetime(2026, 11, 2, 12, 40))
    assert results[str(local)].snapshot.exists()
    assert not old.exists()  # 确认内容坏了、又过期，才清掉
    assert results[str(nas)].snapshot.exists() and results[str(nas)].errors == []


def test_unexpected_error_in_one_destination_stays_there(data, tmp_path, monkeypatch):
    local = tmp_path / "local"
    nas = tmp_path / "nas"
    local.mkdir()
    nas.mkdir()
    real_publish = backup._publish

    def publish(staged, manifest, dest, *a):
        if dest == local:
            raise RuntimeError("没想到的错")
        return real_publish(staged, manifest, dest, *a)
    monkeypatch.setattr(backup, "_publish", publish)
    results = backup.run([local, nas], keep=5, now=NOW)
    assert "RuntimeError" in results[str(local)].errors[0]
    assert results[str(nas)].snapshot.exists()


def test_unreadable_raw_report_keeps_its_whole_month(data, tmp_path, monkeypatch):
    """目的地同月两份完整报表、本机没有副本，较早那份暂时读不了：两份都留，记一条错误。"""
    dest = tmp_path / "dest"
    (dest / "raw").mkdir(parents=True)
    early = _xml(dest / "raw", "20261001_091000_111.xml")
    later = _xml(dest / "raw", "20261002_091000_111.xml")
    _fail_reading(monkeypatch, early, PermissionError(13, "Permission denied"))
    res = backup.run([dest], keep=5, now=NOW)[str(dest)]
    assert res.removed == []
    assert early.exists() and later.exists()
    assert any("20261001_091000_111.xml" in e and "读不了" in e for e in res.errors)
    monkeypatch.setattr(Path, "read_bytes", REAL_READ)
    again = backup.run([dest], keep=5, now=datetime(2026, 11, 30, 23, 40))[str(dest)]
    assert again.removed == ["20261002_091000_111.xml"]  # 能读了，再按规则清理


def test_unreadable_backup_copy_is_not_overwritten(data, tmp_path, monkeypatch):
    _xml(data / "raw", "20261120_091000_111.xml", GOOD[:300])
    dest = tmp_path / "dest"
    (dest / "raw").mkdir(parents=True)
    there = _xml(dest / "raw", "20261120_091000_111.xml")
    _fail_reading(monkeypatch, there, OSError(5, "Input/output error"))
    res = backup.run([dest], keep=5, now=NOW)[str(dest)]
    assert res.copied == []
    monkeypatch.setattr(Path, "read_bytes", REAL_READ)
    assert there.read_text(encoding="utf-8") == GOOD


def test_local_prune_keeps_a_month_with_an_unreadable_file(tmp_path, monkeypatch, data, capsys):
    early = _xml(data / "raw", "20261001_091000_111.xml")
    _xml(data / "raw", "20261002_091000_111.xml")
    _fail_reading(monkeypatch, early, PermissionError(13, "Permission denied"))
    unreadable = []
    assert raw.prune(data / "raw", TODAY, apply=True, unreadable=unreadable) == []
    assert unreadable == ["20261001_091000_111.xml"]
    assert raw.main(["prune", "--apply"]) == 1
    assert "读不了" in capsys.readouterr().err
    assert len(list((data / "raw").iterdir())) == 2


def test_interrupt_during_swap_rolls_back(data, tmp_path, monkeypatch, capsys):
    db = data / "ibkr.db"
    dest = tmp_path / "dest"
    dest.mkdir()
    snap = backup.run([dest], keep=5, now=NOW)[str(dest)].snapshot
    conn = sqlite3.connect(db)
    conn.execute("INSERT INTO t VALUES ('newer')")
    conn.commit()
    conn.close()
    real_replace = backup.os.replace

    def replace(src, dst):
        if Path(dst) == db and ".restore-" in str(src):
            raise KeyboardInterrupt  # 旧库已挪走、新库还没放上时被中断
        return real_replace(src, dst)
    monkeypatch.setattr(backup.os, "replace", replace)
    assert backup.main(["restore", str(snap)]) == 1
    assert "被中断" in capsys.readouterr().err
    assert _rows(db) == ["committed", "newer"]
    assert not list(data.glob("ibkr.db.before-restore-*"))


def test_interrupt_that_cannot_be_undone_prints_where_the_old_database_is(data, tmp_path, monkeypatch, capsys):
    db = data / "ibkr.db"
    dest = tmp_path / "dest"
    dest.mkdir()
    snap = backup.run([dest], keep=5, now=NOW)[str(dest)].snapshot
    real_replace = backup.os.replace

    def replace(src, dst):
        if Path(dst) == db:
            if ".restore-" in str(src):
                raise KeyboardInterrupt
            raise OSError(5, "Input/output error")  # 挪回去也失败
        return real_replace(src, dst)
    monkeypatch.setattr(backup.os, "replace", replace)
    assert backup.main(["restore", str(snap)]) == 1
    err = capsys.readouterr().err
    (aside,) = data.glob("ibkr.db.before-restore-*")
    assert str(aside) in err and "不要启动服务" in err and "被中断" in err


def test_ctrl_c_during_swap_waits_until_the_swap_is_done(data, tmp_path, monkeypatch, capsys):
    import os, signal
    db = data / "ibkr.db"
    dest = tmp_path / "dest"
    dest.mkdir()
    snap = backup.run([dest], keep=5, now=NOW)[str(dest)].snapshot
    real_replace = backup.os.replace

    def replace(src, dst):
        if Path(dst) == db and ".restore-" in str(src):
            os.kill(os.getpid(), signal.SIGINT)  # 真按了 Ctrl+C
        return real_replace(src, dst)
    monkeypatch.setattr(backup.os, "replace", replace)
    aside = backup.restore(snap, db, now=datetime(2026, 12, 1, 9, 0))
    assert aside.exists() and _rows(db) == ["committed"]
    assert "收到 Ctrl+C" in capsys.readouterr().err
    assert signal.getsignal(signal.SIGINT) is not None  # 恢复了原来的处理


# ---------- 第四轮审查补的情况 ----------

def test_restore_uses_the_snapshot_it_checked(data, tmp_path, monkeypatch):
    """核对之后、解包之前同名 zip 被换掉：解出的必须是核对过的那份内容。"""
    import io
    import json
    dest = tmp_path / "dest"
    dest.mkdir()
    snap = backup.run([dest], keep=5, now=NOW)[str(dest)].snapshot
    # 另一份能通过 SQLite 完整性检查、但和清单校验值对不上的库
    other = tmp_path / "other.db"
    conn = sqlite3.connect(other)
    conn.execute("CREATE TABLE t (v TEXT)")
    conn.execute("INSERT INTO t VALUES ('swapped')")
    conn.commit()
    conn.close()
    with zipfile.ZipFile(snap) as src:
        manifest = src.read("manifest.json")
    swapped = tmp_path / "swapped.zip"
    with zipfile.ZipFile(swapped, "w") as zf:
        zf.writestr("ibkr.db", other.read_bytes())
        zf.writestr("manifest.json", manifest)
    assert json.loads(manifest)["files"]["ibkr.db"]

    reads = []
    real_read = Path.read_bytes

    def read_bytes(self):
        reads.append(self)
        if self == snap and len([r for r in reads if r == snap]) > 1:
            return real_read(swapped)  # 第二次读拿到的是换过的包
        return real_read(self)
    monkeypatch.setattr(Path, "read_bytes", read_bytes)
    real_zip = zipfile.ZipFile

    def zf_open(file, *a, **k):
        if not isinstance(file, io.BytesIO) and Path(file) == snap:
            return real_zip(swapped, *a, **k)  # 直接按路径打开的也拿到换过的包
        return real_zip(file, *a, **k)
    monkeypatch.setattr(backup.zipfile, "ZipFile", zf_open)
    db = data / "ibkr.db"
    backup.restore(snap, db, now=datetime(2026, 12, 1, 9, 0))
    assert _rows(db) == ["committed"]
    assert [r for r in reads if r == snap] == [snap]  # 只读了一次


def test_unpack_rejects_a_zip_whose_database_does_not_match_the_manifest(data, tmp_path):
    dest = tmp_path / "dest"
    dest.mkdir()
    snap = backup.run([dest], keep=5, now=NOW)[str(dest)].snapshot
    other = tmp_path / "other.db"
    conn = sqlite3.connect(other)
    conn.execute("CREATE TABLE t (v TEXT)")
    conn.commit()
    conn.close()
    bad = tmp_path / "bad.zip"
    with zipfile.ZipFile(snap) as src, zipfile.ZipFile(bad, "w") as zf:
        zf.writestr("ibkr.db", other.read_bytes())
        zf.writestr("manifest.json", src.read("manifest.json"))
    with pytest.raises(backup.BackupError, match="校验值"):
        backup.restore(bad, data / "ibkr.db")
    assert _rows(data / "ibkr.db") == ["committed"]


def test_new_snapshot_that_fails_to_read_back_is_kept(data, tmp_path, monkeypatch):
    dest = tmp_path / "dest"
    dest.mkdir()
    old = backup.run([dest], keep=1, now=datetime(2026, 11, 1, 12, 40))[str(dest)].snapshot
    new = dest / "ibkr-dashboard-20261102-124000.zip"
    _fail_reading(monkeypatch, new, OSError(5, "Input/output error"))
    res = backup.run([dest], keep=1, now=datetime(2026, 11, 2, 12, 40))[str(dest)]
    assert new.exists() and old.exists()  # 新的留着待复核，这次也不轮换掉旧的
    assert any("待下次复核" in e for e in res.errors)
    monkeypatch.setattr(Path, "read_bytes", REAL_READ)
    assert backup.verify(new) == []
    backup.run([dest], keep=2, now=datetime(2026, 11, 3, 12, 40))
    assert not old.exists() and new.exists()  # 能读了以后按正常规则轮换


def test_new_raw_copy_that_fails_to_read_back_is_kept(data, tmp_path, monkeypatch):
    _xml(data / "raw", "20261120_091000_111.xml")
    dest = tmp_path / "dest"
    (dest / "raw").mkdir(parents=True)
    target = dest / "raw" / "20261120_091000_111.xml"
    real_sha = backup._sha256
    calls = []

    def sha(path):
        if Path(path) == target and not calls:
            calls.append(path)
            raise OSError(5, "Input/output error")
        return real_sha(path)
    monkeypatch.setattr(backup, "_sha256", sha)
    res = backup.run([dest], keep=5, now=NOW)[str(dest)]
    assert any("待下次复核" in e for e in res.errors)
    assert target.read_text(encoding="utf-8") == GOOD
    again = backup.run([dest], keep=5, now=datetime(2026, 11, 30, 23, 40))[str(dest)]
    assert again.errors == [] and again.copied == []  # 下次读得到，是好的，就不再动它


def test_unreadable_recent_file_keeps_the_older_files_of_its_month(data, tmp_path, monkeypatch):
    """11 月 30 日运行，同一 Query 有 10/10、10/14、10/31 三份；10/31 在 30 天内但读不了。"""
    dest = tmp_path / "dest"
    (dest / "raw").mkdir(parents=True)
    names = ["20261010_091000_111.xml", "20261014_091000_111.xml", "20261031_091000_111.xml"]
    for n in names:
        _xml(dest / "raw", n)
    _fail_reading(monkeypatch, dest / "raw" / names[2], OSError(5, "Input/output error"))
    res = backup.run([dest], keep=5, now=NOW)[str(dest)]
    assert res.removed == []
    assert sorted(p.name for p in (dest / "raw").iterdir()) == names
    assert any(names[2] in e and "读不了" in e for e in res.errors)
    monkeypatch.setattr(Path, "read_bytes", REAL_READ)
    again = backup.run([dest], keep=5, now=datetime(2026, 11, 30, 23, 40))[str(dest)]
    assert again.removed == ["20261014_091000_111.xml"]


def test_plan_month_across_the_30_day_line():
    names = ["20261010_091000_111.xml", "20261014_091000_111.xml", "20261031_091000_111.xml"]
    assert raw.plan(names, TODAY, lambda n: True) == {names[0], names[2]}
    assert raw.plan(names, TODAY, lambda n: None if n == names[2] else True) == set(names)


# ---------- 第五轮审查补的情况 ----------

WRONG_NAV = GOOD.replace("10301.5", "10309.5", 1)
REAL_SHA = backup._sha256
shutil_copyfile = backup.shutil.copyfile


def _copy_wrong_then_fail_readback(monkeypatch, target: Path):
    """第一次复制到 target 时写进的内容不对（NAV 被改了一位），而且读回时 EIO。"""
    real_copy, real_sha = backup.shutil.copyfile, backup._sha256
    state = {"copied": False, "failed": False}

    def copyfile(src, dst):
        if Path(dst) == target and not state["copied"]:
            state["copied"] = True
            Path(dst).write_text(WRONG_NAV, encoding="utf-8")
            return dst
        return real_copy(src, dst)

    def sha(path):
        if Path(path) == target and not state["failed"]:
            state["failed"] = True
            raise OSError(5, "Input/output error")
        return real_sha(path)
    monkeypatch.setattr(backup.shutil, "copyfile", copyfile)
    monkeypatch.setattr(backup, "_sha256", sha)


def test_pending_copy_with_wrong_content_is_not_kept_as_the_archive(data, tmp_path, monkeypatch):
    assert WRONG_NAV != GOOD and raw.is_valid(_xml(tmp_path, "wrong.xml", WRONG_NAV))  # 内容错了但能解析、看着完整
    _xml(data / "raw", "20261010_091000_111.xml")
    dest = tmp_path / "dest"
    (dest / "raw").mkdir(parents=True)
    _xml(dest / "raw", "20261014_091000_111.xml")
    target = dest / "raw" / "20261010_091000_111.xml"
    _copy_wrong_then_fail_readback(monkeypatch, target)

    first = backup.run([dest], keep=5, now=NOW)[str(dest)]
    assert any("待下次复核" in e for e in first.errors) and first.removed == []
    assert (dest / "raw" / f".20261010_091000_111.xml{backup.PENDING_SUFFIX}").exists()

    monkeypatch.setattr(backup.shutil, "copyfile", shutil_copyfile)
    monkeypatch.setattr(backup, "_sha256", REAL_SHA)
    second = backup.run([dest], keep=5, now=datetime(2026, 11, 30, 23, 40))[str(dest)]
    assert any("校验值对不上" in e for e in second.errors)
    assert second.copied == ["20261010_091000_111.xml"]  # 删掉错的，从本机重新复制
    assert target.read_text(encoding="utf-8") == GOOD
    assert not list((dest / "raw").glob(f"*{backup.PENDING_SUFFIX}"))


def test_pending_copy_with_wrong_content_when_local_is_gone(data, tmp_path, monkeypatch):
    local = _xml(data / "raw", "20261010_091000_111.xml")
    dest = tmp_path / "dest"
    (dest / "raw").mkdir(parents=True)
    good_later = _xml(dest / "raw", "20261014_091000_111.xml")
    target = dest / "raw" / "20261010_091000_111.xml"
    _copy_wrong_then_fail_readback(monkeypatch, target)
    backup.run([dest], keep=5, now=NOW)
    monkeypatch.setattr(backup.shutil, "copyfile", shutil_copyfile)
    monkeypatch.setattr(backup, "_sha256", REAL_SHA)
    local.unlink()  # 本机已经清理掉了
    second = backup.run([dest], keep=5, now=datetime(2026, 11, 30, 23, 40))[str(dest)]
    assert not target.exists()  # 错的那份删了
    assert good_later.read_text(encoding="utf-8") == GOOD  # 正确的 10/14 留着
    assert second.removed == []


def test_pending_copy_that_still_cannot_be_read_keeps_its_month(data, tmp_path, monkeypatch):
    _xml(data / "raw", "20261010_091000_111.xml")
    dest = tmp_path / "dest"
    (dest / "raw").mkdir(parents=True)
    _xml(dest / "raw", "20261014_091000_111.xml")
    target = dest / "raw" / "20261010_091000_111.xml"
    _copy_wrong_then_fail_readback(monkeypatch, target)
    backup.run([dest], keep=5, now=NOW)

    def sha(path):
        if Path(path) == target:
            raise OSError(5, "Input/output error")
        return REAL_SHA(path)
    monkeypatch.setattr(backup, "_sha256", sha)
    second = backup.run([dest], keep=5, now=datetime(2026, 11, 30, 23, 40))[str(dest)]
    assert second.removed == [] and second.copied == []
    assert len(list((dest / "raw").glob("*.xml"))) == 2
    assert any("待复核" in e for e in second.errors)


def test_pending_copy_that_checks_out_joins_normally(data, tmp_path, monkeypatch):
    _xml(data / "raw", "20261010_091000_111.xml")
    dest = tmp_path / "dest"
    (dest / "raw").mkdir(parents=True)
    _xml(dest / "raw", "20261014_091000_111.xml")
    target = dest / "raw" / "20261010_091000_111.xml"
    calls = []

    def sha(path):
        if Path(path) == target and not calls:
            calls.append(path)
            raise OSError(5, "Input/output error")
        return REAL_SHA(path)
    monkeypatch.setattr(backup, "_sha256", sha)
    backup.run([dest], keep=5, now=NOW)
    second = backup.run([dest], keep=5, now=datetime(2026, 11, 30, 23, 40))[str(dest)]
    assert second.errors == [] and second.copied == []
    assert second.removed == ["20261014_091000_111.xml"]
    assert target.read_text(encoding="utf-8") == GOOD


def test_broken_new_snapshot_reports_why(data, tmp_path, monkeypatch):
    dest = tmp_path / "dest"
    dest.mkdir()
    old = backup.run([dest], keep=5, now=datetime(2026, 11, 1, 12, 40))[str(dest)].snapshot
    real_state = backup._snapshot_state

    def truncate_then_check(path):
        if path.name.endswith("20261102-124000.zip"):
            path.write_bytes(path.read_bytes()[:200])  # 写完以后被截断
        return real_state(path)
    monkeypatch.setattr(backup, "_snapshot_state", truncate_then_check)
    res = backup.run([dest], keep=5, now=datetime(2026, 11, 2, 12, 40))[str(dest)]
    err = " ".join(res.errors)
    assert "坏的" in err and "不是完整的快照" in err and "No such file" not in err
    assert old.exists()


# ---------- 第六轮审查补的情况 ----------

def _wrong_copy(monkeypatch, target: Path):
    real_copy = backup.shutil.copyfile
    done = []

    def copyfile(src, dst):
        if Path(dst) == target and not done:
            done.append(dst)
            Path(dst).write_text(WRONG_NAV, encoding="utf-8")
            return dst
        return real_copy(src, dst)
    monkeypatch.setattr(backup.shutil, "copyfile", copyfile)


def _two_months_setup(data, tmp_path):
    _xml(data / "raw", "20261010_091000_111.xml")
    dest = tmp_path / "dest"
    (dest / "raw").mkdir(parents=True)
    _xml(dest / "raw", "20261014_091000_111.xml")
    return dest, dest / "raw" / "20261010_091000_111.xml"


def _restore_io(monkeypatch):
    monkeypatch.setattr(backup.shutil, "copyfile", shutil_copyfile)
    monkeypatch.setattr(backup, "_sha256", REAL_SHA)
    monkeypatch.setattr(Path, "unlink", REAL_UNLINK)
    monkeypatch.setattr(Path, "write_text", REAL_WRITE_TEXT)


REAL_UNLINK = Path.unlink
REAL_WRITE_TEXT = Path.write_text


def test_marker_is_written_before_the_xml(data, tmp_path, monkeypatch):
    dest, target = _two_months_setup(data, tmp_path)
    seen = []
    real_copy = backup.shutil.copyfile

    def copyfile(src, dst):
        if Path(dst) == target:
            seen.append(backup._pending_marker(target).exists())
        return real_copy(src, dst)
    monkeypatch.setattr(backup.shutil, "copyfile", copyfile)
    backup.run([dest], keep=5, now=NOW)
    assert seen == [True]
    assert not backup._pending_marker(target).exists()  # 核对通过后去掉


def test_no_xml_is_created_when_the_marker_cannot_be_written(data, tmp_path, monkeypatch):
    dest, target = _two_months_setup(data, tmp_path)
    marker = backup._pending_marker(target)

    def write_text(self, *a, **k):
        if self == marker:
            raise OSError(5, "Input/output error")
        return REAL_WRITE_TEXT(self, *a, **k)
    monkeypatch.setattr(Path, "write_text", write_text)
    res = backup.run([dest], keep=5, now=NOW)[str(dest)]
    assert not target.exists() and not marker.exists()
    assert res.removed == [] and any("待复核标记" in e for e in res.errors)


def test_readback_marker_and_delete_all_failing_leave_no_unmarked_xml(data, tmp_path, monkeypatch):
    """审查里的场景：错的内容写进 10/10，读回、删除都 EIO。下一轮必须查出来，不能留错的、删对的。"""
    dest, target = _two_months_setup(data, tmp_path)
    _wrong_copy(monkeypatch, target)

    def sha(path):
        if Path(path) == target:
            raise OSError(5, "Input/output error")
        return REAL_SHA(path)

    def unlink(self, missing_ok=False):
        if self == target:
            raise OSError(5, "Input/output error")
        return REAL_UNLINK(self, missing_ok=missing_ok)
    marker = backup._pending_marker(target)

    def write_text(self, *a, **k):
        if self == marker:
            raise OSError(5, "Input/output error")
        return REAL_WRITE_TEXT(self, *a, **k)
    monkeypatch.setattr(backup, "_sha256", sha)
    monkeypatch.setattr(Path, "unlink", unlink)
    monkeypatch.setattr(Path, "write_text", write_text)
    first = backup.run([dest], keep=5, now=NOW)[str(dest)]
    assert first.removed == []
    assert not target.exists() or marker.exists()  # 不会留下一个没标记、没核对过的 XML

    _restore_io(monkeypatch)
    backup.run([dest], keep=5, now=datetime(2026, 11, 30, 23, 40))
    assert target.read_text(encoding="utf-8") == GOOD  # 留下的 10/10 是正确的
    assert not marker.exists()


def test_ctrl_c_before_the_first_check_leaves_a_marker(data, tmp_path, monkeypatch):
    dest, target = _two_months_setup(data, tmp_path)
    _wrong_copy(monkeypatch, target)

    def sha(path):
        if Path(path) == target:
            raise KeyboardInterrupt
        return REAL_SHA(path)
    monkeypatch.setattr(backup, "_sha256", sha)
    with pytest.raises(KeyboardInterrupt):
        backup.run([dest], keep=5, now=NOW)
    assert target.read_text(encoding="utf-8") == WRONG_NAV
    assert backup._pending_marker(target).exists()

    _restore_io(monkeypatch)
    second = backup.run([dest], keep=5, now=datetime(2026, 11, 30, 23, 40))[str(dest)]
    assert any("校验值对不上" in e for e in second.errors)
    assert target.read_text(encoding="utf-8") == GOOD


def test_wrong_copy_with_local_gone_does_not_replace_the_good_archive(data, tmp_path, monkeypatch):
    dest, target = _two_months_setup(data, tmp_path)
    _wrong_copy(monkeypatch, target)

    def sha(path):
        if Path(path) == target:
            raise KeyboardInterrupt
        return REAL_SHA(path)
    monkeypatch.setattr(backup, "_sha256", sha)
    with pytest.raises(KeyboardInterrupt):
        backup.run([dest], keep=5, now=NOW)
    _restore_io(monkeypatch)
    (data / "raw" / "20261010_091000_111.xml").unlink()
    backup.run([dest], keep=5, now=datetime(2026, 11, 30, 23, 40))
    assert not target.exists()
    assert (dest / "raw" / "20261014_091000_111.xml").read_text(encoding="utf-8") == GOOD


# ---------- 第七轮审查补的情况（Python 3.14 的 is_file/exists 把 EIO 当成 False） ----------

@pytest.fixture
def py314(monkeypatch):
    """按 Python 3.14 的行为改写 Path.exists/is_file/is_dir：stat 出任何 OSError 都返回 False。
    再让指定路径的下一次 stat 返回 EIO。"""
    import os
    import stat as st
    real_stat = os.stat
    once: set[str] = set()

    def fake_stat(path, *a, **k):
        key = os.fspath(path)
        if key in once:
            once.discard(key)
            raise OSError(5, "Input/output error", key)
        return real_stat(path, *a, **k)

    def quiet(check):
        def f(self, *a, **k):
            try:
                return check(os.stat(self).st_mode)
            except OSError:
                return False
        return f
    monkeypatch.setattr(os, "stat", fake_stat)
    monkeypatch.setattr(Path, "exists", quiet(lambda m: True))
    monkeypatch.setattr(Path, "is_file", quiet(st.S_ISREG))
    monkeypatch.setattr(Path, "is_dir", quiet(st.S_ISDIR))
    return lambda path: once.add(os.fspath(path))


def test_eio_during_scan_does_not_let_a_truncated_local_file_overwrite_the_backup(data, tmp_path, py314):
    _xml(data / "raw", "20261120_091000_111.xml", GOOD[:200])
    dest = tmp_path / "dest"
    (dest / "raw").mkdir(parents=True)
    there = _xml(dest / "raw", "20261120_091000_111.xml")
    py314(there)
    backup.run([dest], keep=5, now=NOW)
    assert there.read_text(encoding="utf-8") == GOOD


def test_replacing_rechecks_that_the_backup_copy_is_really_bad(data, tmp_path, monkeypatch):
    """扫描漏掉了目的地已有的好副本：复制时发现它在，就当场核对，好的不替换。"""
    _xml(data / "raw", "20261120_091000_111.xml", GOOD[:200])
    dest = tmp_path / "dest"
    (dest / "raw").mkdir(parents=True)
    there = _xml(dest / "raw", "20261120_091000_111.xml")
    real_files = raw.xml_files
    monkeypatch.setattr(raw, "xml_files", lambda folder: {} if folder == dest / "raw" else real_files(folder))
    res = backup.run([dest], keep=5, now=NOW)[str(dest)]
    assert there.read_text(encoding="utf-8") == GOOD
    assert res.copied == [] and any("不替换" in e for e in res.errors)


def test_replacement_must_itself_be_a_complete_report(data, tmp_path):
    _xml(data / "raw", "20261120_091000_111.xml", NAV_ONLY)
    dest = tmp_path / "dest"
    (dest / "raw").mkdir(parents=True)
    there = _xml(dest / "raw", "20261120_091000_111.xml", GOOD[:300])
    backup.run([dest], keep=5, now=NOW)
    assert there.read_text(encoding="utf-8") == GOOD[:300]  # 本机这份也不完整，不拿它替换


def test_eio_while_checking_a_pending_copy_keeps_the_marker(data, tmp_path, py314):
    dest = tmp_path / "dest"
    (dest / "raw").mkdir(parents=True)
    wrong = _xml(dest / "raw", "20261010_091000_111.xml", WRONG_NAV)
    marker = backup._pending_marker(wrong)
    marker.write_text(REAL_SHA(FIXTURES / "ledger_a.xml"), encoding="ascii")
    good = _xml(dest / "raw", "20261014_091000_111.xml")
    py314(wrong)
    first = backup.run([dest], keep=5, now=NOW)[str(dest)]
    assert marker.exists() and wrong.exists() and good.exists()
    assert first.removed == [] and any("待复核" in e for e in first.errors)
    second = backup.run([dest], keep=5, now=datetime(2026, 11, 30, 23, 40))[str(dest)]
    assert not wrong.exists() and not marker.exists()
    assert good.read_text(encoding="utf-8") == GOOD
    assert any("校验值对不上" in e for e in second.errors)


def test_scan_counts_a_file_it_cannot_stat_and_keeps_its_month(data, tmp_path, py314):
    dest = tmp_path / "dest"
    (dest / "raw").mkdir(parents=True)
    early = _xml(dest / "raw", "20261001_091000_111.xml")
    _xml(dest / "raw", "20261002_091000_111.xml")
    py314(early)
    assert set(raw.xml_files(dest / "raw")) == {"20261001_091000_111.xml", "20261002_091000_111.xml"}
