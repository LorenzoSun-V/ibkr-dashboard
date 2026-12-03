"""SQLite 存储。每次导入按 (账户, 日期区间) 先删后写，IBKR 修正历史数据时会被自动覆盖。
报表里没有的部分（Flex Query 没勾选，或读不出来）不动已有数据。"""
import sqlite3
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
    description TEXT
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
    """给旧数据库补上后来新增的列。旧记录的 exec_date 为空，重新拉取或导入后填上。"""
    if any(r["name"] == "exec_date" for r in conn.execute("PRAGMA table_info(trades)")):
        return
    try:
        conn.execute("ALTER TABLE trades ADD COLUMN exec_date TEXT")
    except sqlite3.OperationalError as e:
        if "duplicate column" not in str(e):  # 另一个线程或进程刚好先加上了
            raise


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

    dates = [d for d in [st.from_date, st.to_date, *st.nav, *(f[0] for f in st.flows)] if d]
    if not dates:
        return
    lo, hi = min(dates).isoformat(), max(dates).isoformat()
    # NAV 段会多给一行 fromDate 前一天的期初净值，但流水和成交只覆盖 fromDate 起的区间。
    # 删除流水/成交时不能用 NAV 的最早日期，否则滚动的 365 天窗口每天都会把
    # 刚滑出窗口那天的入金删掉，入金被算成盈利。
    period = [d for d in [st.from_date, st.to_date, *(f[0] for f in st.flows)] if d] or dates
    f_lo, f_hi = min(period).isoformat(), max(period).isoformat()

    if st.nav:
        conn.execute("DELETE FROM nav WHERE account_id = ? AND date BETWEEN ? AND ?", (st.account_id, lo, hi))
    for kind in st.flow_kinds:
        conn.execute("DELETE FROM flows WHERE account_id = ? AND kind = ? AND date BETWEEN ? AND ?",
                     (st.account_id, kind, f_lo, f_hi))
    conn.executemany(
        "INSERT INTO nav (account_id, date, nav) VALUES (?, ?, ?)",
        [(st.account_id, d.isoformat(), v) for d, v in st.nav.items()],
    )
    conn.executemany(
        "INSERT INTO flows (account_id, date, amount, kind, description) VALUES (?, ?, ?, ?, ?)",
        [(st.account_id, d.isoformat(), amt, kind, desc) for d, amt, kind, desc in st.flows
         if d and kind in st.flow_kinds],
    )
    if st.trades is not None:
        t_dates = [t["trade_date"] for t in st.trades]
        t_lo = min([f_lo, *t_dates])
        t_hi = max([f_hi, *t_dates])
        conn.execute("DELETE FROM trades WHERE account_id = ? AND trade_date BETWEEN ? AND ?",
                     (st.account_id, t_lo, t_hi))
        cols = TRADE_COLUMNS
        conn.executemany(
            f"INSERT OR REPLACE INTO trades (account_id, {', '.join(cols)}) VALUES (?, {', '.join('?' * len(cols))})",
            [(st.account_id, *(t[c] for c in cols)) for t in st.trades],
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
