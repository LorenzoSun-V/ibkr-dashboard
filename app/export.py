"""备份后导出明文 CSV，给打不开 zip 的工具（比如经网盘读文件的 AI 助手、Excel）读。

zip 快照照旧是用来恢复的；这些 CSV 只用来读。数据来自本次备份刚做好、检查过的数据库副本（只读打开），
持仓来自本机 data/raw 里最新一份带 Open Positions 的报表（只读）。不碰运行中的数据库。

每个账户一个文件夹，方便只把其中一个共享出去：

    <导出目录>/<账户号>/每日净值.csv 出入金.csv 成交.csv 持仓.csv 说明.json    最新一份，名字固定
    <导出目录>/<账户号>/按日期/<YYYY-MM-DD>_每日净值.csv …                     每天一套，保留最近 EXPORT_KEEP 天

每个文件先写成同一文件夹里的 .名字.tmp，写完再整体换上去，读的人看到的要么是旧文件、要么是新文件。
说明.json 最后写。按日期/ 里只清理这里起名的文件，别的不碰。
"""
import csv
import io
import json
import os
import re
import sqlite3
import xml.etree.ElementTree as ET
from collections import defaultdict
from datetime import date
from pathlib import Path

from .calc import account_daily

FORMAT_VERSION = 1
DATED_DIR = "按日期"
NAMES = ("每日净值.csv", "出入金.csv", "成交.csv", "持仓.csv", "说明.json")
DATED_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})_(?:" + "|".join(re.escape(n) for n in NAMES) + r")$")
FLOW_KIND = {"cash": "银行出入金", "transfer": "划转/转仓"}
STALE_POSITION_DAYS = 7


class ExportError(Exception):
    pass


def _cell(value) -> str:
    """文本原样输出；以 = + - @ 开头的加一个 '，免得 Excel 当成公式。"""
    if value is None:
        return ""
    text = str(value)
    return "'" + text if text[:1] in ("=", "+", "-", "@", "\t", "\r") else text


def _num(value) -> str:
    """数字的原样文本：浮点不用科学计数法，整数不带 .0。"""
    if value is None or value == "":
        return ""
    if isinstance(value, float):
        text = repr(value)
        if "e" in text or "E" in text:
            text = format(value, ".12f").rstrip("0").rstrip(".")
        return text[:-2] if text.endswith(".0") else text
    return str(value)


def _csv(head: list[str], rows: list[list]) -> bytes:
    out = io.StringIO()
    w = csv.writer(out, lineterminator="\r\n")
    w.writerow(head)
    w.writerows(rows)
    return ("﻿" + out.getvalue()).encode("utf-8")  # 带 BOM，Excel 才按 UTF-8 打开


# ---------- 持仓（从原始报表里读） ----------

def latest_positions(raw_dir: Path, accounts: set[str]) -> tuple[dict[str, dict], list[str]]:
    """{账户: {"file", "date", "rows"}}，每个账户取文件名最新、带 OpenPositions 的那份报表；以及读不了的文件。

    文件名是 日期_时间_QueryID.xml，按名字倒序就是从新到旧。不含 OpenPositions 的报表跳过，
    所以 Flex Query 没勾选 Open Positions 时这里什么也找不到。"""
    found: dict[str, dict] = {}
    unreadable: list[str] = []
    if not raw_dir.is_dir():
        return found, unreadable
    for path in sorted(raw_dir.glob("*.xml"), key=lambda p: p.name, reverse=True):
        if accounts and accounts <= found.keys():
            break
        try:
            data = path.read_bytes()
        except OSError:
            unreadable.append(path.name)
            continue
        if b"<OpenPositions" not in data:
            continue
        try:
            root = ET.fromstring(data)
        except ET.ParseError:
            unreadable.append(path.name)
            continue
        for st in root.iter("FlexStatement"):
            acct = st.get("accountId") or ""
            section = st.find("OpenPositions")
            if not acct or acct in found or section is None or (accounts and acct not in accounts):
                continue
            rows = [p for p in section.findall("OpenPosition")
                    if "SUMMARY" in (p.get("levelOfDetail") or "SUMMARY").upper()]  # 有 LOT 明细时只取汇总行
            day = next((p.get("reportDate") for p in rows if p.get("reportDate")), None) or st.get("toDate") or ""
            found[acct] = {"file": path.name, "date": _iso(day), "rows": rows}
    return found, unreadable


def _iso(raw: str) -> str:
    raw = (raw or "").strip()
    if re.fullmatch(r"\d{8}", raw):
        return f"{raw[:4]}-{raw[4:6]}-{raw[6:]}"
    return raw


def _float(raw) -> float | None:
    try:
        return float(str(raw).replace(",", ""))
    except (TypeError, ValueError):
        return None


# ---------- 组装 ----------

def build(db_path: Path, raw_dir: Path, *, today: str, aliases: dict[str, str] | None = None) -> dict[str, dict[str, bytes]]:
    """{账户: {文件名: 内容}}。数据库只读打开。"""
    conn = sqlite3.connect(f"file:{db_path}?mode=ro&immutable=1", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        return _build(conn, raw_dir, today=today, aliases=aliases or {})
    finally:
        conn.close()


def _build(conn: sqlite3.Connection, raw_dir: Path, *, today: str, aliases: dict[str, str]) -> dict[str, dict[str, bytes]]:
    accounts = {r["account_id"]: r["base_currency"] or "" for r in conn.execute("SELECT * FROM accounts")}
    nav: dict[str, dict[date, float]] = defaultdict(dict)
    for r in conn.execute("SELECT account_id, date, nav FROM nav ORDER BY date"):
        nav[r["account_id"]][date.fromisoformat(r["date"])] = r["nav"]
    flows: dict[str, list] = defaultdict(list)
    for r in conn.execute("SELECT rowid, * FROM flows ORDER BY date, rowid"):
        flows[r["account_id"]].append(r)
    trades: dict[str, list] = defaultdict(list)
    for r in conn.execute("SELECT * FROM trades ORDER BY trade_date, exec_date, time, trade_id"):
        trades[r["account_id"]].append(r)
    ids = sorted(set(accounts) | set(nav) | set(flows) | set(trades))
    positions, unreadable = latest_positions(raw_dir, set(ids))

    out = {}
    for acct in ids:
        base = accounts.get(acct, "")
        name = aliases.get(acct, "")

        # 每日净值：第一天只有净值；之后按 calc 的口径算当日盈亏和收益率，再连乘出累计（时间加权）
        daily_head = ["日期", "账户", "别名", "基础货币", "净值", "当日净流入", "当日盈亏", "当日收益率", "累计收益率"]
        daily = []
        days = sorted(nav.get(acct, {}))
        if days:
            daily.append([days[0].isoformat(), acct, _cell(name), base, _num(nav[acct][days[0]]), "", "", "", ""])
        growth = 1.0
        flow_pairs = [(date.fromisoformat(f["date"]), f["amount"]) for f in flows.get(acct, [])]
        for row in account_daily(nav.get(acct, {}), flow_pairs):
            ret = row["pnl"] / row["denom"] if row["denom"] > 0 else None
            if ret is not None:
                growth *= 1 + ret
            daily.append([row["date"].isoformat(), acct, _cell(name), base, _num(row["nav"]), _num(round(row["flow"], 6)),
                          _num(round(row["pnl"], 6)), "" if ret is None else f"{ret:.8f}", f"{growth - 1:.8f}"])

        flow_head = ["日期", "账户", "类型", "金额（基础货币）", "基础货币", "说明", "IBKR交易ID"]
        flow_rows = [[f["date"], acct, FLOW_KIND.get(f["kind"], f["kind"]), _num(f["amount"]), base,
                      _cell(f["description"]), f["transaction_id"] or ""] for f in flows.get(acct, [])]

        trade_head = ["成交日期", "成交时间", "交易日", "账户", "订单ID", "成交ID", "品种", "代码", "标的", "名称",
                      "看涨看跌", "行权价", "到期日", "乘数", "买卖", "开平", "数量", "成交价", "成交金额", "佣金",
                      "已实现盈亏", "币种", "折算基础货币汇率", "已取消", "订单类型", "交易所", "conid"]
        trade_rows = []
        for t in trades.get(acct, []):
            trade_rows.append([t["exec_date"] or t["trade_date"], t["time"] or "", t["trade_date"], acct, t["order_id"] or "",
                               t["trade_id"], t["asset"] or "", _cell(t["symbol"]), _cell(t["underlying"]),
                               _cell(t["description"]), t["put_call"] or "", _num(t["strike"]) if t["strike"] else "",
                               t["expiry"] or "", _num(t["multiplier"]), "买" if t["side"] == "BUY" else "卖",
                               t["open_close"] or "", _num(t["quantity"]), _num(t["price"]), _num(t["proceeds"]),
                               _num(t["commission"]), _num(t["realized"]), t["currency"] or "", _num(t["fx"]),
                               "是" if t["cancelled"] else "", _cell(t["order_type"]), _cell(t["exchange"]), t["conid"] or ""])

        pos_head = ["报表日期", "账户", "品种", "代码", "标的", "名称", "看涨看跌", "行权价", "到期日", "乘数", "数量",
                    "市价", "市值", "成本价", "成本", "未实现盈亏", "币种", "折算基础货币汇率", "市值（基础货币）",
                    "占净值百分比", "conid"]
        pos = positions.get(acct)
        pos_rows = []
        for p in pos["rows"] if pos else []:
            value, fx = _float(p.get("positionValue")), _float(p.get("fxRateToBase"))
            pos_rows.append([pos["date"], acct, p.get("assetCategory") or "", _cell(p.get("symbol")),
                             _cell(p.get("underlyingSymbol")), _cell(p.get("description")), p.get("putCall") or "",
                             p.get("strike") or "", _iso(p.get("expiry") or ""), p.get("multiplier") or "",
                             p.get("position") or "", p.get("markPrice") or "", p.get("positionValue") or "",
                             p.get("costBasisPrice") or "", p.get("costBasisMoney") or "", p.get("fifoPnlUnrealized") or "",
                             p.get("currency") or "", p.get("fxRateToBase") or "",
                             "" if value is None or fx is None else _num(round(value * fx, 6)),
                             p.get("percentOfNAV") or "", p.get("conid") or ""])

        if pos:
            age = (date.fromisoformat(today) - date.fromisoformat(pos["date"])).days if re.fullmatch(r"\d{4}-\d{2}-\d{2}", pos["date"]) else None
            pos_note = {"来源报表": pos["file"], "报表日期": pos["date"], "条数": len(pos_rows),
                        "提醒": f"持仓已经是 {age} 天前的，近期报表里没有 Open Positions" if age is not None and age > STALE_POSITION_DAYS else ""}
        else:
            pos_note = {"来源报表": None, "报表日期": None, "条数": 0,
                        "提醒": "data/raw 里没有这个账户带 Open Positions 的报表：在 IBKR 的 Flex Query 里勾选 Open Positions 后，下次拉取起才有持仓"}
        info = {
            "格式版本": FORMAT_VERSION,
            "账户": acct,
            "别名": name,
            "基础货币": base,
            "导出日期": today,
            "净值日期范围": [days[0].isoformat(), days[-1].isoformat()] if days else None,
            "成交日期范围": [trades[acct][0]["trade_date"], trades[acct][-1]["trade_date"]] if trades.get(acct) else None,
            "持仓": pos_note,
            "读不了的原始报表": unreadable,
            "文件": {
                "每日净值.csv": "每个有净值的日子一行，金额是账户基础货币。当日盈亏 = 当日净值 − 上一个净值日的净值 − 期间净流入；"
                              "当日收益率 = 当日盈亏 ÷（上一日净值 + 当日净流入中为正的部分）；累计收益率是从第一天起逐日连乘的时间加权收益率，"
                              "不受出入金影响。第一行只有净值。周末、节假日的出入金算在下一个净值日。",
                "出入金.csv": "银行出入金和账户间划转、转仓（转入为正，转出为负），金额已折算成基础货币。买卖股票不在这里。",
                "成交.csv": "逐笔成交（同一订单可能有多笔），含已取消的（已取消列为「是」，分析时应排除）。成交日期是实际成交日，"
                          "交易日是 IBKR 记账的日期（夜盘成交两者不同）。已实现盈亏是 IBKR 的 FIFO 口径、已扣佣金，单位是成交币种。",
                "持仓.csv": "最近一份带 Open Positions 的 IBKR 报表里的持仓，报表日期那天收盘的数量和市值；不是实时的。",
            },
            "注意": "数字是原样文本；以 ' 开头的文本是为了防止 Excel 当成公式，原文不带这个 '。",
        }
        out[acct] = {
            "每日净值.csv": _csv(daily_head, daily),
            "出入金.csv": _csv(flow_head, flow_rows),
            "成交.csv": _csv(trade_head, trade_rows),
            "持仓.csv": _csv(pos_head, pos_rows),
            "说明.json": json.dumps(info, ensure_ascii=False, indent=2).encode("utf-8"),
        }
    return out


# ---------- 写出 ----------

def _write_atomic(target: Path, payload: bytes) -> None:
    tmp = target.with_name(f".{target.name}.tmp")
    with open(tmp, "wb") as fh:
        fh.write(payload)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, target)


def publish(files: dict[str, bytes], dest: Path, account: str, day: str, keep: int) -> Path:
    if not dest.parent.is_dir():
        raise ExportError(f"{dest.parent} 不存在（NAS 共享挂载了吗？）")
    if not re.fullmatch(r"[A-Za-z0-9_-]+", account):
        raise ExportError(f"账户号 {account!r} 不能用作文件夹名")
    folder = dest / account
    dated = folder / DATED_DIR
    dated.mkdir(parents=True, exist_ok=True)
    order = [n for n in NAMES if n != "说明.json"] + ["说明.json"]
    for name in order:
        _write_atomic(dated / f"{day}_{name}", files[name])
    for name in order:
        _write_atomic(folder / name, files[name])
    prune(dated, keep)
    return folder


def prune(dated: Path, keep: int) -> list[Path]:
    """按日期/ 里只留最近 keep 天；只删这里起名的文件。"""
    by_day: dict[str, list[Path]] = defaultdict(list)
    for p in dated.iterdir():
        m = DATED_RE.match(p.name)
        if m and p.is_file():
            by_day[m.group(1)].append(p)
    removed = []
    for day in sorted(by_day)[:-keep] if keep > 0 else []:
        for p in by_day[day]:
            p.unlink()
            removed.append(p)
    return removed


def export_all(db_path: Path, raw_dir: Path, dests: list[Path], *, today: str, keep: int,
               aliases: dict[str, str] | None = None) -> dict[str, dict[str, Path | Exception]]:
    """{导出目录: {账户: 写到的文件夹或错误}}。一个账户或一个目录出错不影响别的。"""
    try:
        built: dict[str, dict[str, bytes]] | Exception = build(db_path, raw_dir, today=today, aliases=aliases)
    except Exception as exc:  # noqa: BLE001 - 导出出错只报告，不影响备份
        built = exc
    results: dict[str, dict[str, Path | Exception]] = {}
    for dest in dests:
        res = results[str(dest)] = {}
        if isinstance(built, Exception):
            res["*"] = built
            continue
        for acct, files in built.items():
            try:
                res[acct] = publish(files, dest, acct, today, keep)
            except Exception as exc:  # noqa: BLE001
                res[acct] = exc
    return results
