"""SQLite 存储。每次导入按 (账户, 日期区间) 先删后写，IBKR 修正历史数据时会被自动覆盖。
每一类（净值、银行出入金、划转、成交）各自覆盖；报表里没有或读不全的那一类，不动已有数据。"""
import sqlite3
from collections import Counter
from contextlib import contextmanager
from datetime import date, datetime

from . import ledger
from .config import settings
from .parser import AccountStatement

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


def _save_flows(conn: sqlite3.Connection, st: AccountStatement, kind: str, inside) -> int:
    """写入一类资金流（区间内的旧数据已经清掉），返回跳过的条数。

    有 transactionID 的按 ID 替换，不管旧的那笔在哪天，所以更正金额或日期不会变成两笔。
    区间外的行如果没有 ID，或库里还有没 ID 的旧记录可能就是它的更正前版本，就不追加，免得重复入账。"""
    flows = [f for f in st.flows if f[2] == kind]
    ids = {f[4] for f in flows if f[4]}
    known = {i for i in ids if conn.execute(
        "SELECT 1 FROM flows WHERE account_id = ? AND kind = ? AND transaction_id = ?",
        (st.account_id, kind, i)).fetchone()}
    conn.executemany("DELETE FROM flows WHERE account_id = ? AND kind = ? AND transaction_id = ?",
                     [(st.account_id, kind, i) for i in ids])
    # 区间内的旧记录已经清掉，剩下没有 ID 的都在区间外
    old = Counter((r["date"], r["amount"], r["description"]) for r in conn.execute(
        "SELECT date, amount, description FROM flows WHERE account_id = ? AND kind = ? "
        "AND COALESCE(transaction_id, '') = ''", (st.account_id, kind)))
    has_old = bool(old)
    skipped = 0
    for d, amt, _, desc, tid in flows:
        key = (d.isoformat(), amt, desc)
        if not inside(d) and tid not in known:
            if old[key]:  # 和没有 ID 的旧记录完全相同，就是同一笔：补上 ID
                old[key] -= 1
                if tid:
                    conn.execute("UPDATE flows SET transaction_id = ? WHERE rowid = (SELECT rowid FROM flows WHERE "
                                 "account_id = ? AND kind = ? AND date = ? AND amount = ? AND description = ? "
                                 "AND COALESCE(transaction_id, '') = '' LIMIT 1)", (tid, st.account_id, kind, *key))
                continue
            if not tid or has_old:
                skipped += 1
                continue
        if amt:
            conn.execute("INSERT INTO flows (account_id, date, amount, kind, description, transaction_id) "
                         "VALUES (?, ?, ?, ?, ?, ?)", (st.account_id, key[0], amt, kind, desc, tid or None))
    return skipped


@contextmanager
def connect():
    settings.db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(settings.db_path)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    conn.executescript(ledger.SCHEMA)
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
        clear("flows", "date", [f[0].isoformat() for f in st.flows if f[2] == kind], " AND kind = ?", (kind,))
        warn_skipped("Cash Transactions" if kind == "cash" else "Transfers", _save_flows(conn, st, kind, inside))
    if st.trades is not None:
        clear("trades", "trade_date", [t["trade_date"] for t in st.trades])
        # 没有 ID 的成交用内容拼出标识，更正后标识会变：区间外的只更新认得出的，不追加
        rows = [t for t in st.trades if t["has_id"] or inside(date.fromisoformat(t["trade_date"])) or conn.execute(
            "SELECT 1 FROM trades WHERE account_id = ? AND trade_id = ?", (st.account_id, t["trade_id"])).fetchone()]
        warn_skipped("Trades", len(st.trades) - len(rows))
        cols = TRADE_COLUMNS
        conn.executemany(
            f"INSERT OR REPLACE INTO trades (account_id, {', '.join(cols)}) VALUES (?, {', '.join('?' * len(cols))})",
            [(st.account_id, *(t[c] for c in cols)) for t in rows],
        )
    conn.executemany(
        "INSERT OR REPLACE INTO fx (date, from_ccy, to_ccy, rate) VALUES (?, ?, ?, ?)",
        [(d.isoformat(), f, t, r) for d, f, t, r in st.fx if r],
    )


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
