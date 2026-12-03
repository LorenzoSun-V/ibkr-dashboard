"""SQLite 存储。每次导入按 (账户, 日期区间) 先删后写，IBKR 修正历史数据时会被自动覆盖。
每一类（净值、银行出入金、划转、成交）各自覆盖；报表里没有或读不全的那一类，不动已有数据。"""
import sqlite3
import xml.etree.ElementTree as ET
from collections import Counter
from contextlib import contextmanager
from datetime import date, datetime
from pathlib import Path

from . import issues, ledger
from .config import settings
from .parser import AccountStatement, parse_flex_xml

SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
    account_id    TEXT PRIMARY KEY,
    base_currency TEXT
);
CREATE TABLE IF NOT EXISTS nav (
    account_id TEXT NOT NULL,
    date       TEXT NOT NULL,
    nav        REAL NOT NULL,
    PRIMARY KEY (account_id, date)
);
CREATE TABLE IF NOT EXISTS flows (
    account_id  TEXT NOT NULL,
    date        TEXT NOT NULL,
    amount      REAL NOT NULL,
    kind        TEXT NOT NULL,
    description TEXT,
    transaction_id TEXT  -- IBKR 的 transactionID，更正同一笔时按它替换；旧版导入的或报表没给的为空
);
CREATE INDEX IF NOT EXISTS idx_flows ON flows (account_id, date);
CREATE TABLE IF NOT EXISTS fx (
    date     TEXT NOT NULL,
    from_ccy TEXT NOT NULL,
    to_ccy   TEXT NOT NULL,
    rate     REAL NOT NULL,
    PRIMARY KEY (date, from_ccy, to_ccy)
);
CREATE TABLE IF NOT EXISTS trades (
    account_id  TEXT NOT NULL,
    trade_id    TEXT NOT NULL,
    order_id    TEXT,
    trade_date  TEXT NOT NULL,
    time        TEXT,
    asset       TEXT,
    conid       TEXT,
    symbol      TEXT,
    underlying  TEXT,
    description TEXT,
    put_call    TEXT,
    strike      REAL,
    expiry      TEXT,
    multiplier  REAL,
    currency    TEXT,
    fx          REAL,
    side        TEXT,
    cancelled   INTEGER,
    quantity    REAL,
    price       REAL,
    proceeds    REAL,
    commission  REAL,
    realized    REAL,
    open_close  TEXT,
    order_type  TEXT,
    exchange    TEXT,
    exec_date   TEXT,  -- 实际成交日期，和 time 配对；trade_date 是 IBKR 记入的交易日，夜盘成交两者不同
    PRIMARY KEY (account_id, trade_id)
);
CREATE INDEX IF NOT EXISTS idx_trades_date ON trades (trade_date);
CREATE TABLE IF NOT EXISTS fetch_log (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    at      TEXT NOT NULL,
    ok      INTEGER NOT NULL,
    message TEXT
);
"""


TRADE_COLUMNS = (
    "trade_id", "order_id", "trade_date", "time", "asset", "conid", "symbol", "underlying", "description",
    "put_call", "strike", "expiry", "multiplier", "currency", "fx", "side", "cancelled", "quantity", "price",
    "proceeds", "commission", "realized", "open_close", "order_type", "exchange",
    "exec_date",
)


def _migrate(conn: sqlite3.Connection) -> None:
    """给旧数据库补上后来新增的列。旧记录的这些列为空，重新拉取或导入后填上。"""
    for table, column in (("trades", "exec_date"), ("flows", "transaction_id")):
        if any(r["name"] == column for r in conn.execute(f"PRAGMA table_info({table})")):
            continue
        try:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} TEXT")
        except sqlite3.OperationalError as e:
            if "duplicate column" not in str(e):  # 另一个线程或进程刚好先加上了
                raise


def backfill_flow_ids(conn: sqlite3.Connection, raw_dir: Path) -> int:
    """升级后第一次导入前，用保存的原始 XML 给旧流水补上 transactionID，返回补上的条数。只做一次。

    按账户、类别、日期、金额、说明完全一致来对；同样内容的旧流水和 ID 数量对不上时不猜，留空。"""
    if conn.execute("PRAGMA user_version").fetchone()[0] >= 1:
        return 0
    missing: dict[tuple, list[int]] = {}
    for r in conn.execute("SELECT rowid, * FROM flows WHERE COALESCE(transaction_id, '') = ''"):
        missing.setdefault((r["account_id"], r["kind"], r["date"], r["amount"], r["description"]), []).append(r["rowid"])
    found: dict[tuple, set[str]] = {}
    unreadable = False
    for path in sorted(raw_dir.glob("*.xml")) if missing else []:
        try:
            statements = parse_flex_xml(path.read_text(encoding="utf-8"))
        except OSError:
            unreadable = True  # 可能只是暂时读不了，下次导入再试
            continue
        except (ValueError, ET.ParseError):
            continue  # 坏文件
        for st in statements:
            for d, amt, kind, desc, tid in st.flows:
                key = (st.account_id, kind, d.isoformat(), amt, desc)
                if tid and key in missing:
                    found.setdefault(key, set()).add(tid)
    filled = 0
    for key, ids in found.items():
        used = {r[0] for r in conn.execute("SELECT transaction_id FROM flows WHERE account_id = ? AND kind = ? "
                                           "AND transaction_id IS NOT NULL", key[:2])}
        ids = sorted(ids - used)
        if len(ids) == len(missing[key]):
            conn.executemany("UPDATE flows SET transaction_id = ? WHERE rowid = ?", list(zip(ids, missing[key])))
            filled += len(ids)
    if not unreadable:
        conn.execute("PRAGMA user_version = 1")
    return filled


def _save_flows(conn: sqlite3.Connection, st: AccountStatement, kind: str, inside, clear) -> tuple[list, list]:
    """替换一类资金流，返回（跳过的，导入了但可能重复的），每项是（流水，可能的旧版本所在的日期）。

    有 transactionID 的按 ID 替换，不管旧的那笔在哪天，所以更正金额或日期不会变成两笔。
    区间外的行如果没有 ID，或库里还有没 ID 的旧记录可能就是它的更正前版本，就不追加，免得重复入账。
    区间内的行以报表为准，一定导入；第一次出现、又排除不了是区间外某笔旧记录的更正时，计入可能重复。
    金额为 0 的也一样处理并存下来：它可能是在撤销某笔旧记录，存下来才知道提醒过了。"""
    # 有 ID 的先处理，没有 ID 的再去认剩下的旧记录，结果就和 XML 里的顺序无关
    flows = sorted((f for f in st.flows if f[2] == kind), key=lambda f: not f[4])
    ids = {f[4] for f in flows if f[4]}
    before = conn.execute("SELECT date, amount, description, transaction_id FROM flows WHERE account_id = ? AND kind = ?",
                          (st.account_id, kind)).fetchall()
    known = {r["transaction_id"] for r in before if r["transaction_id"]}
    # 有 ID 的旧记录只按 ID 认；内容相同只能说明没有 ID 的那些（或这次报表没给 ID 的）是同一笔
    seen = Counter((r["date"], r["amount"], r["description"]) for r in before if not r["transaction_id"])
    seen_by_id = Counter((r["date"], r["amount"], r["description"]) for r in before
                         if r["transaction_id"] and r["transaction_id"] not in ids)

    clear("flows", "date", [f[0].isoformat() for f in flows], " AND kind = ?", (kind,))
    conn.executemany("DELETE FROM flows WHERE account_id = ? AND kind = ? AND transaction_id = ?",
                     [(st.account_id, kind, f[4]) for f in flows if f[4]])
    # 区间内的、ID 对得上的都清掉了，剩下的都在区间外
    outside = conn.execute("SELECT date, amount, description, transaction_id FROM flows WHERE account_id = ? AND kind = ?",
                           (st.account_id, kind)).fetchall()
    old = Counter((r["date"], r["amount"], r["description"]) for r in outside if not r["transaction_id"])
    has_old = bool(old)
    # 有 ID 的只可能是没有 ID 的旧记录的更正；没有 ID 的，哪条都有可能
    no_id_days = [r["date"] for r in outside if not r["transaction_id"]]
    all_days = [r["date"] for r in outside]
    skipped, doubtful = [], []
    for flow in flows:
        d, amt, _, desc, tid = flow
        related = no_id_days if tid else all_days
        key = (d.isoformat(), amt, desc)
        if inside(d):
            if tid in known:
                pass
            elif seen[key]:
                seen[key] -= 1  # 上次导入时就有
            elif not tid and seen_by_id[key]:
                seen_by_id[key] -= 1
            elif related:
                doubtful.append((flow, related))
        elif tid not in known:
            if old[key]:  # 和没有 ID 的旧记录完全相同，就是同一笔：补上 ID
                old[key] -= 1
                if tid:
                    conn.execute("UPDATE flows SET transaction_id = ? WHERE rowid = (SELECT rowid FROM flows WHERE "
                                 "account_id = ? AND kind = ? AND date = ? AND amount = ? AND description = ? "
                                 "AND COALESCE(transaction_id, '') = '' LIMIT 1)", (tid, st.account_id, kind, *key))
                continue
            if not tid or has_old:
                skipped.append((flow, related))
                continue
        conn.execute("INSERT INTO flows (account_id, date, amount, kind, description, transaction_id) "
                     "VALUES (?, ?, ?, ?, ?, ?)", (st.account_id, key[0], amt, kind, desc, tid or None))
    return skipped, doubtful


@contextmanager
def connect():
    settings.db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(settings.db_path)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    conn.executescript(ledger.SCHEMA)
    conn.executescript(issues.SCHEMA)
    try:
        _migrate(conn)
        yield conn
        conn.commit()
    finally:
        conn.close()


def save_statement(conn: sqlite3.Connection, st: AccountStatement) -> None:
    if not st.account_id:
        return
    conn.execute(
        "INSERT INTO accounts (account_id, base_currency) VALUES (?, ?) "
        "ON CONFLICT(account_id) DO UPDATE SET base_currency = COALESCE(excluded.base_currency, base_currency)",
        (st.account_id, st.base_currency),
    )

    issues.seed_coverage(conn, st.account_id)
    before = issues.Before(conn, st.account_id)

    def clear(table: str, column: str, own_dates: list[str], extra: str = "", args: tuple = ()) -> None:
        """删掉这一类在报表声明的区间（fromDate~toDate）里的旧数据。

        不用任何一行数据的日期去扩大区间：NAV 段会多给一行 fromDate 前一天的期初净值，出入金也可能落在区间外，
        拿它们来算，会删掉报表并没有重新给出的记录。报表没写区间时，才用这一类自己的日期。"""
        lo = st.from_date.isoformat() if st.from_date else min(own_dates, default=None)
        hi = st.to_date.isoformat() if st.to_date else max(own_dates, default=None)
        if lo is None or hi is None:
            return
        conn.execute(f"DELETE FROM {table} WHERE account_id = ? AND {column} BETWEEN ? AND ?{extra}",
                     (st.account_id, lo, hi, *args))

    def inside(d: date) -> bool:
        return (st.from_date is None or d >= st.from_date) and (st.to_date is None or d <= st.to_date)

    def warn_skipped(label: str, n: int) -> None:
        if n:
            st.warnings.append(f"{label} 有 {n} 条记录在报表区间之外，又无法确认是不是已有记录的更正，没有导入")

    if "nav" in st.complete:
        clear("nav", "date", [d.isoformat() for d in st.nav])
        conn.executemany("INSERT OR REPLACE INTO nav (account_id, date, nav) VALUES (?, ?, ?)",
                         [(st.account_id, d.isoformat(), v) for d, v in st.nav.items()])
    for kind in sorted(st.complete & {"cash", "transfer"}):
        label = "Cash Transactions" if kind == "cash" else "Transfers"
        skipped, doubtful = _save_flows(conn, st, kind, inside, clear)
        warn_skipped(label, len(skipped))
        for reason, found in (("skipped", skipped), ("doubtful", doubtful)):
            for (d, amt, _, desc, tid), related in found:
                issues.add_row_issue(conn, st.account_id, kind, reason, (d.isoformat(), amt, desc, tid),
                                     d.isoformat(), amt, related)
        if doubtful:
            st.warnings.append(f"{label} 新导入的 {len(doubtful)} 条记录可能是报表区间外某笔旧记录的更正，"
                               "缺少交易 ID 无法确认，请核对那笔旧记录有没有重复入账、该不该撤掉")
    if st.trades is not None:
        clear("trades", "trade_date", [t["trade_date"] for t in st.trades])
        # 没有 ID 的成交用内容拼出标识，更正后标识会变：区间外的只更新认得出的，不追加
        rows = [t for t in st.trades if t["has_id"] or inside(date.fromisoformat(t["trade_date"])) or conn.execute(
            "SELECT 1 FROM trades WHERE account_id = ? AND trade_id = ?", (st.account_id, t["trade_id"])).fetchone()]
        warn_skipped("Trades", len(st.trades) - len(rows))
        kept = {t["trade_id"] for t in rows}
        for t in st.trades:
            if t["trade_id"] not in kept:
                issues.add_row_issue(conn, st.account_id, "trades", "skipped", (t["trade_id"],), t["trade_date"], None, [])
        cols = TRADE_COLUMNS
        conn.executemany(
            f"INSERT OR REPLACE INTO trades (account_id, {', '.join(cols)}) VALUES (?, {', '.join('?' * len(cols))})",
            [(st.account_id, *(t[c] for c in cols)) for t in rows],
        )
    conn.executemany(
        "INSERT OR REPLACE INTO fx (date, from_ccy, to_ccy, rate) VALUES (?, ?, ?, ?)",
        [(d.isoformat(), f, t, r) for d, f, t, r in st.fx if r],
    )
    issues.update_stale(conn, st, before)


def log_fetch(conn: sqlite3.Connection, ok: bool, message: str) -> None:
    conn.execute("INSERT INTO fetch_log (at, ok, message) VALUES (?, ?, ?)",
                 (datetime.now().isoformat(timespec="seconds"), int(ok), message))


def load_all(conn: sqlite3.Connection):
    accounts = {r["account_id"]: r["base_currency"] for r in conn.execute("SELECT * FROM accounts")}
    nav: dict[str, dict[date, float]] = {}
    for r in conn.execute("SELECT account_id, date, nav FROM nav ORDER BY date"):
        nav.setdefault(r["account_id"], {})[date.fromisoformat(r["date"])] = r["nav"]
    flows: dict[str, list[tuple[date, float]]] = {}
    for r in conn.execute("SELECT account_id, date, amount FROM flows ORDER BY date"):
        flows.setdefault(r["account_id"], []).append((date.fromisoformat(r["date"]), r["amount"]))
    fx = [(date.fromisoformat(r["date"]), r["from_ccy"], r["to_ccy"], r["rate"])
          for r in conn.execute("SELECT * FROM fx ORDER BY date")]
    return accounts, nav, flows, fx


def load_trades(conn: sqlite3.Connection, accounts: list[str] | None, start: str | None, end: str | None):
    sql = "SELECT * FROM trades WHERE cancelled = 0"
    args: list = []
    if accounts:
        sql += f" AND account_id IN ({','.join('?' * len(accounts))})"
        args += accounts
    if start:
        sql += " AND trade_date >= ?"
        args.append(start)
    if end:
        sql += " AND trade_date <= ?"
        args.append(end)
    return [dict(r) for r in conn.execute(sql + " ORDER BY trade_date, time", args)]
