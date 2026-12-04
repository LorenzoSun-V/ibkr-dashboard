"""备份后导出明文 CSV。"""
import csv
import hashlib
import io
import json
import sqlite3
from datetime import datetime
from pathlib import Path

import pytest

from app import backup, db, export
from app.config import ROOT, settings

NOW = datetime(2026, 12, 4, 12, 40)

POSITIONS_OLD = """<FlexQueryResponse><FlexStatements count="1">
<FlexStatement accountId="U111" fromDate="20261201" toDate="20261201">
<OpenPositions><OpenPosition accountId="U111" assetCategory="STK" symbol="OLD" position="1" reportDate="20261201"/></OpenPositions>
</FlexStatement></FlexStatements></FlexQueryResponse>"""
POSITIONS_NEW = """<FlexQueryResponse><FlexStatements count="1">
<FlexStatement accountId="U111" fromDate="20261203" toDate="20261203">
<OpenPositions>
<OpenPosition accountId="U111" levelOfDetail="SUMMARY" assetCategory="STK" symbol="TSLA" description="TESLA INC" conid="76792991"
  currency="USD" fxRateToBase="1" position="10" markPrice="400" positionValue="4000" costBasisPrice="300"
  costBasisMoney="3000" fifoPnlUnrealized="1000" percentOfNAV="40" reportDate="20261203"/>
<OpenPosition accountId="U111" levelOfDetail="LOT" assetCategory="STK" symbol="TSLA" position="10" reportDate="20261203"/>
<OpenPosition accountId="U111" levelOfDetail="SUMMARY" assetCategory="STK" symbol="700" description="=TENCENT" conid="1"
  currency="HKD" fxRateToBase="0.128" position="100" markPrice="500" positionValue="50000" reportDate="20261203"/>
</OpenPositions></FlexStatement></FlexStatements></FlexQueryResponse>"""
NO_POSITIONS = """<FlexQueryResponse><FlexStatements count="1">
<FlexStatement accountId="U111" fromDate="20261204" toDate="20261204"><Trades/></FlexStatement>
</FlexStatements></FlexQueryResponse>"""


@pytest.fixture
def data(tmp_path, monkeypatch):
    d = tmp_path / "data"
    (d / "raw").mkdir(parents=True)
    monkeypatch.setattr(settings, "db_path", d / "ibkr.db")
    monkeypatch.setattr(settings, "raw_dir", d / "raw")
    monkeypatch.setattr(settings, "aliases", {"U111": "Lorenzo"})
    with db.connect() as conn:
        conn.executemany("INSERT INTO accounts VALUES (?, ?)", [("U111", "USD"), ("U222", "USD")])
        conn.executemany("INSERT INTO nav VALUES (?, ?, ?)", [
            ("U111", "2026-12-01", 1000.0), ("U111", "2026-12-02", 1100.0), ("U111", "2026-12-03", 1650.0),
            ("U222", "2026-12-01", 500.0),
        ])
        conn.executemany("INSERT INTO flows VALUES (?, ?, ?, ?, ?, ?)", [
            ("U111", "2026-12-03", 500.0, "cash", "Deposit", "T1"),
            ("U111", "2026-12-02", -0.0, "transfer", "-weird", ""),
        ])
        conn.execute(
            "INSERT INTO trades (account_id, trade_id, order_id, trade_date, exec_date, time, asset, conid, symbol,"
            " description, currency, fx, side, cancelled, quantity, price, proceeds, commission, realized, multiplier)"
            " VALUES ('U111', 'X1', 'O1', '2026-12-02', '2026-12-01', '20:15:00', 'STK', '76792991', 'TSLA',"
            " 'TESLA INC', 'USD', 1.0, 'BUY', 0, 10, 300.5, -3005, -1.0, 0, 1)")
    return d


def rows(path: Path) -> list[dict]:
    raw = path.read_bytes()
    assert raw.startswith("﻿".encode())
    return list(csv.DictReader(io.StringIO(raw.decode("utf-8-sig"))))


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_backup_exports_csv_per_account(data, tmp_path):
    (data / "raw/20261201_090000_111.xml").write_text(POSITIONS_OLD)
    (data / "raw/20261203_090000_111.xml").write_text(POSITIONS_NEW)
    (data / "raw/20261204_090000_111.xml").write_text(NO_POSITIONS)  # newest has no positions: skipped
    nas = tmp_path / "nas"
    nas.mkdir()
    before = sha(data / "ibkr.db")
    results = backup.run([nas], keep=5, now=NOW, export_dirs=[nas / "export"])
    assert results[str(nas)].errors == [] and backup.verify(results[str(nas)].snapshot) == []
    exp = results[f"{nas / 'export'}（CSV 导出）"]
    assert exp.errors == [] and sorted(exp.exported) == [str(nas / "export/U111"), str(nas / "export/U222")]
    assert sha(data / "ibkr.db") == before
    out = nas / "export/U111"
    assert sorted(p.name for p in out.iterdir()) == sorted([*export.NAMES, "按日期"])
    for name in export.NAMES:
        assert (out / name).read_bytes() == (out / "按日期" / f"2026-12-04_{name}").read_bytes()
    assert not list(nas.rglob(".*.tmp"))

    daily = rows(out / "每日净值.csv")
    assert [(r["日期"], r["净值"], r["当日净流入"], r["当日盈亏"], r["当日收益率"], r["累计收益率"]) for r in daily] == [
        ("2026-12-01", "1000", "", "", "", ""),
        ("2026-12-02", "1100", "0", "100", "0.10000000", "0.10000000"),
        ("2026-12-03", "1650", "500", "50", "0.03125000", "0.13437500"),  # 50 / (1100 + 500); 1.1 × 1.03125 − 1
    ]
    assert daily[0]["别名"] == "Lorenzo" and daily[0]["基础货币"] == "USD"

    flows = rows(out / "出入金.csv")
    assert [(r["日期"], r["类型"], r["金额（基础货币）"], r["说明"]) for r in flows] == [
        ("2026-12-02", "划转/转仓", "0", "'-weird"), ("2026-12-03", "银行出入金", "500", "Deposit")]

    trades = rows(out / "成交.csv")
    assert [(t["成交日期"], t["交易日"], t["买卖"], t["数量"], t["成交价"], t["佣金"]) for t in trades] == [
        ("2026-12-01", "2026-12-02", "买", "10", "300.5", "-1")]

    pos = rows(out / "持仓.csv")
    assert [(p["报表日期"], p["代码"], p["数量"], p["市值（基础货币）"]) for p in pos] == [
        ("2026-12-03", "TSLA", "10", "4000"), ("2026-12-03", "700", "100", "6400")]  # LOT rows left out
    assert pos[1]["名称"] == "'=TENCENT"

    info = json.loads((out / "说明.json").read_text(encoding="utf-8"))
    assert info["持仓"]["来源报表"] == "20261203_090000_111.xml" and info["持仓"]["提醒"] == ""
    assert info["净值日期范围"] == ["2026-12-01", "2026-12-03"] and info["成交日期范围"] == ["2026-12-02", "2026-12-02"]

    other = json.loads((nas / "export/U222/说明.json").read_text(encoding="utf-8"))
    assert other["持仓"]["来源报表"] is None and "Open Positions" in other["持仓"]["提醒"]
    assert rows(nas / "export/U222/持仓.csv") == [] and len(rows(nas / "export/U222/每日净值.csv")) == 1


def test_stale_positions_are_flagged(data, tmp_path):
    (data / "raw/20261201_090000_111.xml").write_text(POSITIONS_OLD)
    files = export.build(settings.db_path, data / "raw", today="2026-12-20")
    info = json.loads(files["U111"]["说明.json"])
    assert info["持仓"]["报表日期"] == "2026-12-01" and "19 天前" in info["持仓"]["提醒"]


def test_broken_raw_files_are_reported_not_fatal(data, tmp_path):
    (data / "raw/20261203_090000_111.xml").write_text(POSITIONS_NEW)
    (data / "raw/20261204_090000_111.xml").write_text("<OpenPositions><broken")
    files = export.build(settings.db_path, data / "raw", today="2026-12-04")
    info = json.loads(files["U111"]["说明.json"])
    assert info["读不了的原始报表"] == ["20261204_090000_111.xml"] and info["持仓"]["报表日期"] == "2026-12-03"


def test_export_failure_never_undoes_the_backup(data, tmp_path, monkeypatch, capsys):
    nas = tmp_path / "nas"
    nas.mkdir()
    # 导出目录的上一级不在（NAS 没挂载）：快照照写，导出报错，不凭空建目录
    results = backup.run([nas], keep=5, now=NOW, export_dirs=[tmp_path / "gone/export"])
    assert results[str(nas)].snapshot is not None and results[str(nas)].errors == []
    errs = results[f"{tmp_path / 'gone/export'}（CSV 导出）"].errors
    assert len(errs) == 2 and all("挂载" in e for e in errs)
    assert not (tmp_path / "gone").exists()

    # 组装时出了意外的错：快照照样在
    monkeypatch.setattr(export, "build", lambda *a, **k: 1 / 0)
    nas2 = tmp_path / "nas2"
    nas2.mkdir()
    monkeypatch.setattr(settings, "export_dirs", [nas2 / "export"])
    assert backup.main(["--to", str(nas2)]) == 1
    err = capsys.readouterr().err
    assert "CSV 导出 *：ZeroDivisionError" in err
    assert len(list(nas2.glob("ibkr-dashboard-*.zip"))) == 1

    # 连 export_all 本身都出错也一样
    monkeypatch.setattr(export, "export_all", lambda *a, **k: 1 / 0)
    results = backup.run([nas2], keep=5, now=NOW, export_dirs=[nas2 / "export"])
    assert results[str(nas2)].snapshot is not None
    assert "ZeroDivisionError" in results[f"{nas2 / 'export'}（CSV 导出）"].errors[0]


def test_default_export_dirs(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "export_dirs", None)
    nas = tmp_path / "nas"
    assert backup.default_export_dirs([ROOT / "backups", nas]) == [nas / "export"]  # 本机 backups/ 不导出
    monkeypatch.setattr(settings, "export_dirs", [])
    assert backup.default_export_dirs([nas]) == []  # EXPORT_DIRS= 关掉
    monkeypatch.setattr(settings, "export_dirs", [tmp_path / "x"])
    assert backup.default_export_dirs([nas]) == [tmp_path / "x"]


def test_main_prints_exports(data, tmp_path, monkeypatch, capsys):
    nas = tmp_path / "nas"
    nas.mkdir()
    monkeypatch.setattr(settings, "export_dirs", None)
    assert backup.main(["--to", str(nas)]) == 0
    out = capsys.readouterr().out
    assert f"CSV 已导出：{nas / 'export/U111'}" in out
    assert (nas / "export/U111/成交.csv").exists()


def test_same_day_replaces_and_old_days_are_pruned(data, tmp_path):
    nas = tmp_path / "nas"
    nas.mkdir()
    dated = nas / "export/U111/按日期"
    dated.mkdir(parents=True)
    (dated / "notes.txt").write_text("mine")
    for day, hour in ((1, 12), (2, 12), (3, 12), (3, 23), (4, 12)):
        backup.run([nas], keep=60, now=datetime(2026, 12, day, hour, 40), export_dirs=[nas / "export"], export_keep=2)
    assert sorted({p.name[:10] for p in dated.iterdir() if p.name.startswith("2026")}) == ["2026-12-03", "2026-12-04"]
    assert (dated / "notes.txt").exists()
    assert len(list(dated.glob("2026-12-04_*"))) == len(export.NAMES)


def test_files_are_replaced_by_moving_a_finished_copy(data, tmp_path, monkeypatch):
    nas = tmp_path / "nas"
    nas.mkdir()
    moved = []
    real = export.os.replace
    monkeypatch.setattr(export.os, "replace", lambda a, b: moved.append((Path(a).name, Path(b))) or real(a, b))
    backup.run([nas], keep=5, now=NOW, export_dirs=[nas / "export"])
    assert all(a == f".{b.name}.tmp" for a, b in moved)
    latest = [b.name for _, b in moved if b.parent.name == "U111"]
    assert latest[-1] == "说明.json"


def test_export_reads_the_snapshot_not_the_live_db(data, tmp_path, monkeypatch):
    seen = []
    real = export.build
    monkeypatch.setattr(export, "build", lambda db_path, *a, **k: seen.append(db_path) or real(db_path, *a, **k))
    nas = tmp_path / "nas"
    nas.mkdir()
    backup.run([nas], keep=5, now=NOW, export_dirs=[nas / "export"])
    assert seen and seen[0] != settings.db_path and seen[0].name == "ibkr.db"
    conn = sqlite3.connect(settings.db_path)
    assert conn.execute("SELECT count(*) FROM nav").fetchone()[0] == 4
    conn.close()
