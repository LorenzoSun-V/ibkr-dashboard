"""数据问题：哪类数据没更新、影响哪些日期，供网页提示并把那段收益标为「待核对」。

- 没更新（stale）：报表里没有这一类，或明细读不全。受影响的日期 = 报表区间里这一类还从来没有完整导入过的部分；
  之后有完整的报表覆盖到，就自动消掉。
- 没导入（skipped）/ 可能重复（doubtful）：某一笔出入金或成交分不清是不是旧记录的更正，要人来核对，核对后在网页上关掉。
"""
import json
from datetime import date, datetime, timedelta

SCHEMA = """
CREATE TABLE IF NOT EXISTS coverage (  -- 每一类数据完整导入过的日期区间（含两端）
    account_id TEXT NOT NULL,
    kind       TEXT NOT NULL,
    start      TEXT NOT NULL,
    end        TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS issues (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id TEXT NOT NULL,
    kind       TEXT NOT NULL,              -- nav / cash / transfer / trades
    reason     TEXT NOT NULL,              -- missing / unreadable / gap / skipped / doubtful
    key        TEXT NOT NULL,              -- 同一个问题只记一条：'stale'，或那一笔的内容
    ranges     TEXT NOT NULL,              -- 受影响的日期区间，JSON [[start, end], ...]
    date       TEXT,                       -- skipped / doubtful 的那一笔
    amount     REAL,
    dismissed  INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    UNIQUE (account_id, kind, key)
);
"""

KINDS = ("nav", "cash", "transfer", "trades")
FLOW_KINDS = ("cash", "transfer")
DAY = timedelta(days=1)

Range = tuple[date, date]


def merge(ranges: list[Range]) -> list[Range]:
    out: list[Range] = []
    for s, e in sorted(ranges):
        if out and s <= out[-1][1] + DAY:
            out[-1] = (out[-1][0], max(out[-1][1], e))
        else:
            out.append((s, e))
    return out


def subtract(ranges: list[Range], cut: list[Range]) -> list[Range]:
    for cs, ce in cut:
        left = []
        for s, e in ranges:
            if ce < s or cs > e:
                left.append((s, e))
                continue
            if s < cs:
                left.append((s, cs - DAY))
            if e > ce:
                left.append((ce + DAY, e))
        ranges = left
    return ranges


def _dump(ranges: list[Range]) -> str:
    return json.dumps([[s.isoformat(), e.isoformat()] for s, e in ranges])


def _load(raw: str) -> list[Range]:
    return [(date.fromisoformat(s), date.fromisoformat(e)) for s, e in json.loads(raw)]


def seed_coverage(conn, account_id: str) -> None:
    """旧版数据库没有覆盖记录：把已有数据的区间当作完整导入过，免得升级后把全部历史都标成待核对。写入新数据前调用。"""
    if conn.execute("SELECT 1 FROM coverage WHERE account_id = ? LIMIT 1", (account_id,)).fetchone():
        return
    lo, hi = conn.execute("SELECT MIN(date), MAX(date) FROM nav WHERE account_id = ?", (account_id,)).fetchone()
    if not lo:
        return
    kinds = ["nav"]
    if conn.execute("SELECT 1 FROM flows WHERE account_id = ? LIMIT 1", (account_id,)).fetchone():
        kinds += FLOW_KINDS
    if conn.execute("SELECT 1 FROM trades WHERE account_id = ? LIMIT 1", (account_id,)).fetchone():
        kinds.append("trades")
    conn.executemany("INSERT INTO coverage VALUES (?, ?, ?, ?)", [(account_id, k, lo, hi) for k in kinds])


def update_stale(conn, st) -> None:
    """按这份报表更新每一类的覆盖区间和「没更新」的问题。"""
    start = st.from_date or min(st.nav, default=None)
    end = st.to_date or max(st.nav, default=None)
    if start is None or end is None:
        return
    period = [(start, end)]
    for kind in KINDS:
        covered = [(date.fromisoformat(r["start"]), date.fromisoformat(r["end"])) for r in conn.execute(
            "SELECT start, end FROM coverage WHERE account_id = ? AND kind = ?", (st.account_id, kind))]
        row = conn.execute("SELECT * FROM issues WHERE account_id = ? AND kind = ? AND key = 'stale'",
                           (st.account_id, kind)).fetchone()
        open_ranges = _load(row["ranges"]) if row else []
        if kind in st.complete:
            conn.execute("DELETE FROM coverage WHERE account_id = ? AND kind = ?", (st.account_id, kind))
            conn.executemany("INSERT INTO coverage VALUES (?, ?, ?, ?)",
                             [(st.account_id, kind, s.isoformat(), e.isoformat()) for s, e in merge(covered + period)])
            # 那一笔的日期现在有完整的报表了，以报表为准
            conn.execute("DELETE FROM issues WHERE account_id = ? AND kind = ? AND reason = 'skipped' AND date BETWEEN ? AND ?",
                         (st.account_id, kind, start.isoformat(), end.isoformat()))
            ranges, reason = subtract(open_ranges, period), "gap"
            if not ranges:
                conn.execute("DELETE FROM issues WHERE account_id = ? AND kind = ? AND key = 'stale'",
                             (st.account_id, kind))
                continue
        else:
            new = subtract(period, covered)
            if kind in st.unreadable:
                reason = "unreadable"
            else:
                # 没有这一类：带来了净值却没有出入金，收益就不可信；净值和成交则是以前一直有、最近没了才算问题。
                # 单独补录一份只有成交的旧 XML 不算
                reason = "missing"
                if kind in FLOW_KINDS:
                    new = new if "nav" in st.complete else []
                else:
                    new = subtract(new, [(date.min, max(e for _, e in covered))]) if covered else []
                if not new:
                    continue
            ranges = merge(open_ranges + new)
        conn.execute("INSERT INTO issues (account_id, kind, reason, key, ranges, created_at) VALUES (?, ?, ?, 'stale', ?, ?) "
                     "ON CONFLICT (account_id, kind, key) DO UPDATE SET reason = excluded.reason, ranges = excluded.ranges",
                     (st.account_id, kind, reason, _dump(ranges), datetime.now().isoformat(timespec="seconds")))


def add_row_issue(conn, account_id: str, kind: str, reason: str, key: tuple, d: str, amount: float | None,
                  related: list[str]) -> None:
    """记下一笔需要人核对的记录。related 是可能的旧版本所在的日期。已经关掉的不会再次出现。"""
    days = [(x, x) for x in sorted({date.fromisoformat(x) for x in [d, *related]})]
    conn.execute("INSERT OR IGNORE INTO issues (account_id, kind, reason, key, ranges, date, amount, created_at) "
                 "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                 (account_id, kind, reason, json.dumps([reason, *key], ensure_ascii=False), _dump(merge(days)), d, amount,
                  datetime.now().isoformat(timespec="seconds")))


def load_open(conn) -> list[dict]:
    return [{"id": r["id"], "account_id": r["account_id"], "kind": r["kind"], "reason": r["reason"],
             "ranges": json.loads(r["ranges"]), "date": r["date"], "amount": r["amount"],
             "dismissable": r["key"] != "stale"}
            for r in conn.execute("SELECT * FROM issues WHERE dismissed = 0 ORDER BY account_id, kind, date, id")]


def dismiss(conn, issue_id: int) -> bool:
    return conn.execute("UPDATE issues SET dismissed = 1 WHERE id = ? AND key <> 'stale'", (issue_id,)).rowcount > 0


def pending_ranges(conn) -> dict[str, list[Range]]:
    """每个账户里盈亏靠不住的日期区间：出入金或划转没更新、没导入或可能重复。"""
    out: dict[str, list[Range]] = {}
    for r in conn.execute("SELECT account_id, ranges FROM issues WHERE dismissed = 0 AND kind IN ('cash', 'transfer')"):
        out.setdefault(r["account_id"], []).extend(_load(r["ranges"]))
    return {a: merge(v) for a, v in out.items()}
