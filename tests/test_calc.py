from datetime import date

import pytest

from app import calc
from app.parser import parse_flex_xml

XML = """<FlexQueryResponse><FlexStatements count="1">
<FlexStatement accountId="U1" fromDate="20260801" toDate="20260805">
<EquitySummaryInBase>
  <EquitySummaryByReportDateInBase accountId="U1" currency="USD" reportDate="20260803" total="1000" />
  <EquitySummaryByReportDateInBase accountId="U1" currency="USD" reportDate="20260804" total="1100" />
  <EquitySummaryByReportDateInBase accountId="U1" currency="USD" reportDate="20260805" total="1650" />
</EquitySummaryInBase>
<CashTransactions>
  <CashTransaction accountId="U1" currency="USD" fxRateToBase="1" type="Deposits/Withdrawals" amount="500" reportDate="20260805" levelOfDetail="DETAIL" />
  <CashTransaction accountId="U1" currency="USD" fxRateToBase="1" type="Dividends" amount="3" reportDate="20260805" levelOfDetail="DETAIL" />
  <CashTransaction accountId="U1" currency="BASE_SUMMARY" type="Deposits/Withdrawals" amount="500" reportDate="20260805" levelOfDetail="SUMMARY" />
</CashTransactions>
</FlexStatement></FlexStatements></FlexQueryResponse>"""


def test_daily_pnl_excludes_deposits():
    (st,) = parse_flex_xml(XML)
    assert st.flows == [(date(2026, 8, 5), 500.0, "cash", "", "")]
    rows = calc.account_daily(st.nav, [(d, a) for d, a, *_ in st.flows])
    assert [r["pnl"] for r in rows] == [100.0, 50.0]
    # 8/05：入金 500 视为开盘前到账，分母 = 1100 + 500
    assert rows[1]["denom"] == 1600.0

    fx = calc.FxConverter([], "USD")
    combined = calc.combined_daily({"U1": "USD"}, {"U1": st.nav}, {"U1": [(d, a) for d, a, *_ in st.flows]}, fx, None)
    s = calc.summarize(combined)
    assert s["pnl"] == 150.0
    assert abs(s["twr"] - ((1 + 0.1) * (1 + 50 / 1600) - 1)) < 1e-12


def test_transfers_and_reconciliation():
    xml = """<FlexQueryResponse><FlexStatements count="1">
<FlexStatement accountId="U1" fromDate="20260803" toDate="20260805">
<ChangeInNAV accountId="U1" depositsWithdrawals="500" internalCashTransfers="-200" assetTransfers="1000" />
<EquitySummaryInBase>
  <EquitySummaryByReportDateInBase accountId="U1" currency="USD" reportDate="20260803" total="1000" />
</EquitySummaryInBase>
<CashTransactions />
<Transfers>
  <Transfer accountId="U1" assetCategory="CASH" currency="USD" fxRateToBase="1" type="INTERNAL" direction="OUT" cashTransfer="-200" reportDate="20260804" levelOfDetail="TRANSFER" />
  <Transfer accountId="U1" assetCategory="STK" symbol="AAPL" currency="USD" fxRateToBase="1" type="ACATS" direction="IN" positionAmount="1000" positionAmountInBase="1000" reportDate="20260805" levelOfDetail="TRANSFER" />
  <Transfer levelOfDetail="TRANSFER" />
</Transfers>
</FlexStatement></FlexStatements></FlexQueryResponse>"""
    (st,) = parse_flex_xml(xml)
    assert [(d.day, a) for d, a, *_ in st.flows] == [(4, -200.0), (5, 1000.0)]
    assert st.expected_flow == 1300.0
    assert any("Select All" in w for w in st.warnings)


def test_trades_orders_and_ranking():
    from app import trades

    xml = """<FlexQueryResponse><FlexStatements count="1">
<FlexStatement accountId="U1" fromDate="20260701" toDate="20260930">
<Trades>
  <Trade accountId="U1" currency="USD" fxRateToBase="1" assetCategory="STK" symbol="TSLA" description="TESLA INC" conid="76792991"
    tradeDate="20260730" dateTime="20260730;110150" buySell="BUY" quantity="300" tradePrice="303.00" proceeds="-90900"
    ibCommission="-1.5" fifoPnlRealized="0" openCloseIndicator="O" ibOrderID="1001" transactionID="1" levelOfDetail="EXECUTION" />
  <Trade accountId="U1" currency="USD" fxRateToBase="1" assetCategory="STK" symbol="TSLA" description="TESLA INC" conid="76792991"
    tradeDate="20260730" dateTime="20260730;110152" buySell="BUY" quantity="200" tradePrice="304.75" proceeds="-60950"
    ibCommission="-1" fifoPnlRealized="0" openCloseIndicator="O" ibOrderID="1001" transactionID="2" levelOfDetail="EXECUTION" />
  <Trade accountId="U1" currency="USD" fxRateToBase="1" assetCategory="OPT" symbol="TSLA  270617C00400000" underlyingSymbol="TSLA"
    description="TSLA 17JUN27 400 C" conid="999" putCall="C" strike="400" expiry="20270617" multiplier="100"
    tradeDate="20260922" dateTime="20260922;100249" buySell="SELL" quantity="-5" tradePrice="55.04" proceeds="27520"
    ibCommission="-3.5" fifoPnlRealized="12138.5" openCloseIndicator="C" ibOrderID="2002" transactionID="3" levelOfDetail="EXECUTION" />
  <Trade accountId="U1" symbol="TSLA" levelOfDetail="ORDER" quantity="500" tradeDate="20260730" />
</Trades>
</FlexStatement></FlexStatements></FlexQueryResponse>"""
    (st,) = parse_flex_xml(xml)
    assert len(st.trades) == 3  # ORDER 汇总行被忽略
    rows = [dict(t, account_id="U1") for t in st.trades]
    fx = calc.FxConverter([], "USD")

    orders = trades.build_orders(rows, fx, {"U1": "USD"})
    assert len(orders) == 2
    opt, stk = orders  # 按时间倒序
    assert (opt["name"], opt["code"], opt["side"], opt["quantity"]) == ("TSLA Call", "270617 400", "SELL", 5)
    assert (stk["quantity"], stk["fills"], stk["time"]) == (500, 2, "11:01:50")
    assert abs(stk["avg_price"] - (300 * 303 + 200 * 304.75) / 500) < 1e-9

    ranking = trades.build_ranking(rows, fx, {"U1": "USD"})
    assert [(r["name"], r["pnl"]) for r in ranking] == [("TSLA Call", 12138.5)]


def test_rolling_window_keeps_deposit_on_starting_nav_day(tmp_path, monkeypatch):
    """IBKR 的 NAV 段会带一行 fromDate 前一天的期初净值。窗口滑过入金日后，
    那天的入金不能被删掉（否则入金会被算成盈利）。"""
    from app import db
    from app.config import settings

    monkeypatch.setattr(settings, "db_path", tmp_path / "t.db")

    def stmt(frm, navs, deposits):
        nav = "".join(f'<EquitySummaryByReportDateInBase currency="USD" reportDate="{d}" total="{v}" />' for d, v in navs)
        cash = "".join(f'<CashTransaction currency="USD" fxRateToBase="1" type="Deposits/Withdrawals" amount="{a}" '
                       f'reportDate="{d}" levelOfDetail="DETAIL" />' for d, a in deposits)
        return (f'<FlexQueryResponse><FlexStatements count="1"><FlexStatement accountId="U1" fromDate="{frm}" '
                f'toDate="20260806"><EquitySummaryInBase>{nav}</EquitySummaryInBase>'
                f'<CashTransactions>{cash}</CashTransactions></FlexStatement></FlexStatements></FlexQueryResponse>')

    first = stmt("20260804", [("20260803", 1000), ("20260804", 1500), ("20260805", 1500), ("20260806", 1500)],
                 [("20260804", 500)])
    # 第二天窗口前移一天：期初净值行落在 8/04（入金日），但流水只从 8/05 起
    second = stmt("20260805", [("20260804", 1500), ("20260805", 1500), ("20260806", 1500)], [])
    with db.connect() as conn:
        for xml in (first, second):
            (st,) = parse_flex_xml(xml)
            db.save_statement(conn, st)
        accounts, nav, flows, fx_rows = db.load_all(conn)
    assert flows["U1"] == [(date(2026, 8, 4), 500.0)]
    rows = calc.combined_daily(accounts, nav, flows, calc.FxConverter(fx_rows, "USD"), None)
    assert calc.summarize(rows)["pnl"] == 0.0


OVERNIGHT_XML = """<FlexQueryResponse><FlexStatements count="1">
<FlexStatement accountId="U1" fromDate="20261116" toDate="20261117"><Trades>""" + "".join(
    f'<Trade currency="USD" assetCategory="STK" symbol="GOOG" conid="1" tradeDate="20261117" dateTime="{dt}" '
    f'buySell="BUY" quantity="1" tradePrice="100" proceeds="-100" fifoPnlRealized="0" ibOrderID="{order}" transactionID="{i}" levelOfDetail="EXECUTION" />'
    for i, (dt, order) in enumerate([
        ("20261117;105549", "day"), ("20261116;221535", "night"),
        ("20261117;000105", "midnight"), ("20261116;235950", "midnight")])
) + "</Trades></FlexStatement></FlexStatements></FlexQueryResponse>"


def test_overnight_orders_use_execution_date(tmp_path, monkeypatch):
    """夜盘成交记入下一个交易日，订单要按实际成交时间显示和排序，区间筛选仍按交易日。"""
    from app import db, trades
    from app.config import settings

    monkeypatch.setattr(settings, "db_path", tmp_path / "t.db")
    (st,) = parse_flex_xml(OVERNIGHT_XML)
    with db.connect() as conn:
        db.save_statement(conn, st)
        rows = db.load_trades(conn, None, "2026-11-17", "2026-11-17")
        assert db.load_trades(conn, None, "2026-11-16", "2026-11-16") == []
    orders = trades.build_orders(rows, calc.FxConverter([], "USD"), {"U1": "USD"})
    assert [(o["date"], o["time"], o["last_date"]) for o in orders] == [
        ("2026-11-17", "10:55:49", "2026-11-17"),
        ("2026-11-16", "23:59:50", "2026-11-17"),
        ("2026-11-16", "22:15:35", "2026-11-16"),
    ]
    assert {o["trade_date"] for o in orders} == {"2026-11-17"}


def test_old_database_gets_exec_date_column(tmp_path, monkeypatch):
    import sqlite3

    from app import db, trades
    from app.config import settings

    path = tmp_path / "old.db"
    monkeypatch.setattr(settings, "db_path", path)
    (st,) = parse_flex_xml(OVERNIGHT_XML)
    with db.connect() as conn:
        db.save_statement(conn, st)
    old = sqlite3.connect(path)
    old.execute("ALTER TABLE trades DROP COLUMN exec_date")
    old.commit()
    old.close()

    fx = calc.FxConverter([], "USD")
    with db.connect() as conn:  # 旧记录没有实际日期，退回交易日
        rows = db.load_trades(conn, None, None, None)
        assert len(rows) == 4
        assert {o["date"] for o in trades.build_orders(rows, fx, {})} == {"2026-11-17"}
        db.save_statement(conn, st)  # 重新导入后补上
        rows = db.load_trades(conn, None, None, None)
        assert trades.build_orders(rows, fx, {})[-1]["date"] == "2026-11-16"


def _section_stmt(body):
    return parse_flex_xml('<FlexQueryResponse><FlexStatements count="1"><FlexStatement accountId="U1" '
                          f'fromDate="20260803" toDate="20260805">{body}</FlexStatement></FlexStatements>'
                          '</FlexQueryResponse>')[0]


NAV = ('<EquitySummaryInBase><EquitySummaryByReportDateInBase currency="USD" reportDate="20260804" total="1000" />'
       '</EquitySummaryInBase>')
CASH = ('<CashTransactions><CashTransaction currency="USD" fxRateToBase="1" type="Deposits/Withdrawals" amount="500" '
        'reportDate="20260804" levelOfDetail="DETAIL" /></CashTransactions>')
TRANSFERS = ('<Transfers><Transfer assetCategory="CASH" currency="USD" fxRateToBase="1" type="INTERNAL" direction="IN" '
             'cashTransfer="200" reportDate="20260804" levelOfDetail="TRANSFER" /></Transfers>')
TRADES = ('<Trades><Trade symbol="A" conid="1" tradeDate="20260804" dateTime="20260804;100000" quantity="1" '
          'tradePrice="1" proceeds="-1" fifoPnlRealized="0" transactionID="1" levelOfDetail="EXECUTION" /></Trades>')


@pytest.mark.parametrize("body, expected", [
    # (净值, 银行出入金, 划转, 成交) 的剩余条数
    ("", (1, 1, 1, 1)),
    (NAV, (1, 1, 1, 1)),
    (CASH, (1, 1, 1, 1)),
    (TRANSFERS, (1, 1, 1, 1)),
    (TRADES, (1, 1, 1, 1)),
    # 勾选了但期间内没有记录：IBKR 撤销了那笔，应该删掉
    ("<CashTransactions />", (1, 0, 1, 1)),
    ("<Transfers />", (1, 1, 0, 1)),
    ("<Trades />", (1, 1, 1, 0)),
    # 有记录但没勾字段或只勾了汇总，读不出来：保留已有的
    ('<CashTransactions><CashTransaction levelOfDetail="DETAIL" /></CashTransactions>', (1, 1, 1, 1)),
    ('<CashTransactions><CashTransaction type="Deposits/Withdrawals" amount="500" levelOfDetail="SUMMARY" />'
     '</CashTransactions>', (1, 1, 1, 1)),
    ('<Transfers><Transfer levelOfDetail="TRANSFER" /></Transfers>', (1, 1, 1, 1)),
    ('<Trades><Trade levelOfDetail="ORDER" quantity="1" tradeDate="20260804" /></Trades>', (1, 1, 1, 1)),
    ('<EquitySummaryInBase><EquitySummaryByReportDateInBase reportDate="20260804" /></EquitySummaryInBase>',
     (1, 1, 1, 1)),
])
def test_import_only_replaces_sections_it_contains(tmp_path, monkeypatch, body, expected):
    from app import db
    from app.config import settings

    monkeypatch.setattr(settings, "db_path", tmp_path / "t.db")
    with db.connect() as conn:
        db.save_statement(conn, _section_stmt(NAV + CASH + TRANSFERS + TRADES))
        db.save_statement(conn, _section_stmt(body))
        got = tuple(conn.execute(f"SELECT COUNT(*) FROM {q}").fetchone()[0] for q in (
            "nav", "flows WHERE kind = 'cash'", "flows WHERE kind = 'transfer'", "trades"))
    assert got == expected


def _save_both(tmp_path, monkeypatch, first, second):
    """依次导入两份报表，返回剩下的 (净值, 银行出入金, 划转, 成交)。"""
    from app import db
    from app.config import settings

    monkeypatch.setattr(settings, "db_path", tmp_path / "t.db")
    with db.connect() as conn:
        db.save_statement(conn, first)
        db.save_statement(conn, second)
        return tuple([tuple(r) for r in conn.execute(q)] for q in (
            "SELECT date, nav FROM nav ORDER BY 1",
            "SELECT date, amount FROM flows WHERE kind = 'cash' ORDER BY 1, 2",
            "SELECT date, amount FROM flows WHERE kind = 'transfer' ORDER BY 1, 2",
            "SELECT trade_date, trade_id FROM trades ORDER BY 1, 2"))


def _append(section, row):
    """在 section 末尾再加一条记录。"""
    i = section.rindex("</")
    return section[:i] + row + section[i:]


GOOD = {"nav": NAV, "cash": CASH, "transfer": TRANSFERS, "trades": TRADES}


@pytest.mark.parametrize("kind, bad_row", [
    ("nav", '<EquitySummaryByReportDateInBase reportDate="20260805" total="" />'),
    ("nav", '<EquitySummaryByReportDateInBase total="5" />'),
    ("cash", '<CashTransaction type="Deposits/Withdrawals" fxRateToBase="1" amount="500" />'),
    ("cash", '<CashTransaction type="Deposits/Withdrawals" fxRateToBase="1" amount="" reportDate="20260804" />'),
    ("cash", '<CashTransaction amount="500" fxRateToBase="1" reportDate="20260804" />'),
    ("cash", '<CashTransaction type="Deposits/Withdrawals" currency="CNH" amount="500" reportDate="20260804" />'),
    ("transfer", '<Transfer assetCategory="CASH" fxRateToBase="1" direction="IN" reportDate="20260804" />'),
    ("transfer", '<Transfer assetCategory="CASH" fxRateToBase="1" direction="IN" cashTransfer="200" />'),
    ("transfer", '<Transfer assetCategory="STK" fxRateToBase="1" direction="IN" reportDate="20260804" />'),
    ("transfer", '<Transfer assetCategory="STK" currency="HKD" direction="IN" positionAmount="9" reportDate="20260804" />'),
    ("trades", '<Trade symbol="B" conid="2" tradeDate="20260804" levelOfDetail="EXECUTION" />'),
    ("trades", '<Trade symbol="B" conid="2" dateTime="20260804;100000" quantity="1" tradePrice="1" proceeds="-1" />'),
    ("trades", '<Trade symbol="B" conid="2" quantity="1" tradePrice="1" proceeds="-1" fifoPnlRealized="0" />'),
    ("trades", '<Trade symbol="B" conid="2" tradeDate="20260804" quantity="1" tradePrice="1" proceeds="-1" '
               'fifoPnlRealized="0" />'),
    ("trades", '<Trade symbol="B" conid="2" tradeDate="20260804" dateTime="20260804" quantity="1" tradePrice="1" '
               'proceeds="-1" fifoPnlRealized="0" />'),
])
@pytest.mark.parametrize("with_readable_row", [False, True])
def test_one_unreadable_row_keeps_existing_data_of_that_kind(tmp_path, monkeypatch, kind, bad_row, with_readable_row):
    section = GOOD[kind]
    if with_readable_row:
        # 报表里另有一条能读出来的记录，内容和已有的不同，也不能拿它覆盖
        body = _append(section, bad_row).replace('amount="500" reportDate="20260804" levelOfDetail="DETAIL"',
                                                 'amount="7" reportDate="20260804" levelOfDetail="DETAIL"')
    else:
        tag = section[1:section.index(">")]
        body = f"<{tag}>{bad_row}</{tag}>"
    second = _section_stmt(body)
    assert kind not in second.complete
    assert any("已有数据保持不变" in w for w in second.warnings)
    assert _save_both(tmp_path, monkeypatch, _section_stmt(NAV + CASH + TRANSFERS + TRADES), second) == (
        [("2026-08-04", 1000.0)], [("2026-08-04", 500.0)], [("2026-08-04", 200.0)], [("2026-08-04", "1")])


@pytest.mark.parametrize("kind", ["nav", "cash", "transfer", "trades"])
def test_a_row_outside_the_period_does_not_widen_any_deletion(tmp_path, monkeypatch, kind):
    """报表只覆盖 8/05~8/06，某一类带了一条 8/04 的记录：8/04 的其他旧数据都要留着，重复导入也不会变成两条。"""
    first = _section_stmt(NAV + _append(CASH, '<CashTransaction type="Deposits/Withdrawals" fxRateToBase="1" '
                                              'amount="30" reportDate="20260804" />')
                          + _append(TRANSFERS, '<Transfer assetCategory="CASH" fxRateToBase="1" direction="IN" '
                                               'cashTransfer="20" reportDate="20260804" />')
                          + _append(TRADES, TRADES[len("<Trades>"):-len("</Trades>")]
                                    .replace('transactionID="1"', 'transactionID="2"')))
    empty = {"nav": "", "cash": "<CashTransactions />", "transfer": "<Transfers />", "trades": "<Trades />"}
    second = _section_stmt("".join(GOOD[k] if k == kind else empty[k] for k in empty))
    second.from_date, second.to_date = date(2026, 8, 5), date(2026, 8, 6)
    assert second.complete >= {kind, "cash", "transfer", "trades"}
    assert _save_both(tmp_path, monkeypatch, first, second) == (
        [("2026-08-04", 1000.0)], [("2026-08-04", 30.0), ("2026-08-04", 500.0)],
        [("2026-08-04", 20.0), ("2026-08-04", 200.0)], [("2026-08-04", "1"), ("2026-08-04", "2")])


def test_identical_deposits_on_one_day_are_both_kept(tmp_path, monkeypatch):
    st = _section_stmt(_append(CASH, CASH[len("<CashTransactions>"):-len("</CashTransactions>")]))
    assert _save_both(tmp_path, monkeypatch, st, st)[1] == [("2026-08-04", 500.0)] * 2


def _flow_stmt(kind, rows, first_day="05"):
    """只有一类资金流的报表，rows 为 (日, 金额, transactionID)，区间到 8/06。"""
    if kind == "cash":
        body = "".join(f'<CashTransaction type="Deposits/Withdrawals" fxRateToBase="1" amount="{a}" '
                       f'reportDate="202608{d}" transactionID="{i}" />' for d, a, i in rows)
        st = _section_stmt(f"<CashTransactions>{body}</CashTransactions>")
    else:
        body = "".join(f'<Transfer assetCategory="CASH" fxRateToBase="1" direction="IN" cashTransfer="{a}" '
                       f'reportDate="202608{d}" transactionID="{i}" />' for d, a, i in rows)
        st = _section_stmt(f"<Transfers>{body}</Transfers>")
    st.from_date, st.to_date = date(2026, 8, int(first_day)), date(2026, 8, 6)
    return st


@pytest.mark.parametrize("kind", ["cash", "transfer"])
@pytest.mark.parametrize("old, new, expected, warned", [
    # 同一个 ID 在区间外更正：替换，不变成两笔
    ([("04", 500, "a")], [("04", 700, "a")], [("04", 700)], False),
    ([("04", 500, "a"), ("04", 30, "b")], [("04", 700, "a")], [("04", 30), ("04", 700)], False),
    ([("04", 500, "a")], [("03", 500, "a")], [("03", 500)], False),
    ([("04", 500, "a")], [("04", 0, "a")], [("04", 0)], False),
    # 日期从区间外改到区间内
    ([("04", 500, "a")], [("05", 500, "a")], [("05", 500)], False),
    # 区间外、ID 是新的：确实是另一笔
    ([("04", 500, "a")], [("04", 500, "b")], [("04", 500), ("04", 500)], False),
    # 区间外、没有 ID：不追加
    ([("04", 500, "")], [("04", 700, "")], [("04", 500)], True),
    ([("04", 500, "a")], [("04", 700, "")], [("04", 500)], True),
    ([("04", 500, "")], [("04", 500, "")], [("04", 500)], False),
    # 旧记录没有 ID：分不清是不是同一笔，不追加；完全相同的认得出来
    ([("04", 500, "")], [("04", 700, "a")], [("04", 500)], True),
    ([("04", 500, "")], [("04", 500, "a")], [("04", 500)], False),
    # 区间内照常整段替换，没有 ID 也行
    ([("05", 500, "")], [("05", 700, "")], [("05", 700)], False),
])
def test_corrected_flows_are_not_booked_twice(tmp_path, monkeypatch, kind, old, new, expected, warned):
    second = _flow_stmt(kind, new)
    got = _save_both(tmp_path, monkeypatch, _flow_stmt(kind, old, first_day="01"), second)
    assert got[1 if kind == "cash" else 2] == [(f"2026-08-{d}", float(a)) for d, a in expected]
    assert any("没有导入" in w for w in second.warnings) == warned


def test_matching_old_flow_learns_its_id(tmp_path, monkeypatch):
    from app import db

    _save_both(tmp_path, monkeypatch, _flow_stmt("cash", [("04", 500, "")], "01"), _flow_stmt("cash", [("04", 500, "a")]))
    with db.connect() as conn:
        db.save_statement(conn, _flow_stmt("cash", [("04", 700, "a")]))
        assert [tuple(r) for r in conn.execute("SELECT amount, transaction_id FROM flows")] == [(700.0, "a")]


def test_old_database_gets_flow_transaction_id(tmp_path, monkeypatch):
    import sqlite3

    from app import db

    st = _flow_stmt("cash", [("05", 500, "a")])
    _save_both(tmp_path, monkeypatch, st, st)
    old = sqlite3.connect(tmp_path / "t.db")
    old.execute("ALTER TABLE flows DROP COLUMN transaction_id")
    old.commit()
    old.close()
    with db.connect() as conn:
        db.save_statement(conn, st)
        assert [tuple(r) for r in conn.execute("SELECT amount, transaction_id FROM flows")] == [(500.0, "a")]


def test_corrected_trade_without_id_outside_the_period_is_not_added(tmp_path, monkeypatch):
    no_id = TRADES.replace('transactionID="1" ', "")
    second = _section_stmt(no_id.replace('tradePrice="1"', 'tradePrice="2"'))
    second.from_date, second.to_date = date(2026, 8, 5), date(2026, 8, 6)
    assert len(_save_both(tmp_path, monkeypatch, _section_stmt(no_id), second)[3]) == 1
    assert any("没有导入" in w for w in second.warnings)


def test_trades_without_execution_time_keep_the_overnight_record(tmp_path, monkeypatch):
    from app import db

    night = TRADES.replace('tradeDate="20260804" dateTime="20260804;100000"', 'tradeDate="20260805" dateTime="20260804;221500"')
    second = _section_stmt(night.replace(' dateTime="20260804;221500"', ""))
    _save_both(tmp_path, monkeypatch, _section_stmt(night), second)
    with db.connect() as conn:
        assert [tuple(r) for r in conn.execute("SELECT exec_date, time, trade_date FROM trades")] == [
            ("2026-08-04", "22:15:00", "2026-08-05")]
    assert any("Date/Time" in w for w in second.warnings)


def _raw_xml(rows, frm="20260801", to="20260804"):
    body = "".join(f'<CashTransaction type="Deposits/Withdrawals" fxRateToBase="1" amount="{a}" reportDate="202608{d}" '
                   f'transactionID="{i}" levelOfDetail="DETAIL" />' for d, a, i in rows)
    return (f'<FlexQueryResponse><FlexStatements count="1"><FlexStatement accountId="U1" fromDate="{frm}" toDate="{to}">'
            f'<CashTransactions>{body}</CashTransactions></FlexStatement></FlexStatements></FlexQueryResponse>')


def _upgrade(tmp_path, monkeypatch, old, raw):
    """造一个旧版数据库（流水没有 ID）和 data/raw，返回导入一份新报表的函数。"""
    from app import db, fetch
    from app.config import settings

    monkeypatch.setattr(settings, "db_path", tmp_path / "t.db")
    monkeypatch.setattr(settings, "raw_dir", tmp_path / "raw")
    settings.raw_dir.mkdir()
    for i, text in enumerate(raw):
        (settings.raw_dir / f"{i}.xml").write_text(text, encoding="utf-8")
    with db.connect() as conn:
        conn.executemany("INSERT INTO flows (account_id, date, amount, kind, description) VALUES ('U1', ?, ?, 'cash', '')",
                         [(f"2026-08-{d}", a) for d, a in old])

    def run(text):
        logs = []
        fetch.import_xml(text, "t", log=logs.append)
        with db.connect() as conn:
            return [tuple(r) for r in conn.execute("SELECT date, amount, transaction_id FROM flows ORDER BY 1, 2, 3")], \
                "\n".join(logs)
    return run


CORRECTED = _raw_xml([("05", 700, "a")], "20260805", "20260806")


def test_upgrade_backfills_ids_so_a_redated_correction_replaces_the_old_row(tmp_path, monkeypatch):
    run = _upgrade(tmp_path, monkeypatch, [("04", 500)], ["<broken", _raw_xml([("04", 500, "a")])])
    flows, logs = run(CORRECTED)
    assert flows == [("2026-08-05", 700.0, "a")]
    assert "补上了交易 ID" in logs and "重复入账" not in logs


def test_upgrade_without_raw_warns_once_about_a_possible_duplicate(tmp_path, monkeypatch):
    run = _upgrade(tmp_path, monkeypatch, [("04", 500)], [])
    flows, logs = run(CORRECTED)
    assert flows == [("2026-08-04", 500.0, None), ("2026-08-05", 700.0, "a")]
    assert "重复入账" in logs
    assert "重复入账" not in run(CORRECTED)[1]


def test_upgrade_does_not_warn_about_rows_already_imported(tmp_path, monkeypatch):
    run = _upgrade(tmp_path, monkeypatch, [("04", 500), ("05", 700)], [])
    flows, logs = run(CORRECTED)
    assert flows == [("2026-08-04", 500.0, None), ("2026-08-05", 700.0, "a")]
    assert "重复入账" not in logs


def test_backfill_does_not_guess_between_identical_flows(tmp_path, monkeypatch):
    both = _raw_xml([("04", 500, "a"), ("04", 500, "b")])
    flows, _ = _upgrade(tmp_path, monkeypatch, [("04", 500)], [both])(_raw_xml([], "20260805", "20260806"))
    assert flows == [("2026-08-04", 500.0, None)]


def test_backfill_gives_identical_flows_their_own_ids(tmp_path, monkeypatch):
    both = _raw_xml([("04", 500, "a"), ("04", 500, "b")])
    flows, _ = _upgrade(tmp_path, monkeypatch, [("04", 500)] * 2, [both])(_raw_xml([], "20260805", "20260806"))
    assert flows == [("2026-08-04", 500.0, "a"), ("2026-08-04", 500.0, "b")]


@pytest.mark.parametrize("order", [1, -1])
def test_a_known_id_does_not_silence_the_warning_for_another_flow(tmp_path, monkeypatch, order):
    """同日同金额的两笔，一笔以前导入过、一笔是新的：不管 XML 里谁在前，都要提醒。"""
    from app import db

    run = _upgrade(tmp_path, monkeypatch, [("04", 500)], [])
    with db.connect() as conn:
        conn.execute("INSERT INTO flows VALUES ('U1', '2026-08-05', 700, 'cash', '', 'a')")
    xml = _raw_xml([("05", 700, "a"), ("05", 700, "b")][::order], "20260805", "20260806")
    flows, logs = run(xml)
    assert flows == [("2026-08-04", 500.0, None), ("2026-08-05", 700.0, "a"), ("2026-08-05", 700.0, "b")]
    assert "新导入的 1 条" in logs
    assert "重复入账" not in run(xml)[1]


@pytest.mark.parametrize("order", [1, -1])
def test_flows_with_and_without_id_match_old_rows_in_any_order(tmp_path, monkeypatch, order):
    from app import db

    run = _upgrade(tmp_path, monkeypatch, [("04", 500), ("05", 700)], [])
    with db.connect() as conn:
        conn.execute("INSERT INTO flows VALUES ('U1', '2026-08-05', 700, 'cash', '', 'a')")
    # 没有 ID 的那条就是旧的 a，带 ID 的 b 就是没有 ID 的旧记录
    _, logs = run(_raw_xml([("05", 700, "b"), ("05", 700, "")][::order], "20260805", "20260806"))
    assert "重复入账" not in logs


def _transfer_xml(amount, tid):
    return (f'<FlexQueryResponse><FlexStatements count="1"><FlexStatement accountId="U1" fromDate="20260805" '
            f'toDate="20260806"><Transfers><Transfer assetCategory="CASH" fxRateToBase="1" direction="IN" '
            f'cashTransfer="{amount}" reportDate="20260805" transactionID="{tid}" /></Transfers>'
            f'</FlexStatement></FlexStatements></FlexQueryResponse>')


@pytest.mark.parametrize("kind, xml", [
    ("cash", _raw_xml([("05", 0, "a")], "20260805", "20260806")),
    ("cash", _raw_xml([("05", 0, "")], "20260805", "20260806")),
    ("transfer", _transfer_xml(0, "a")),
    ("transfer", _transfer_xml(0, "")),
])
def test_a_correction_to_zero_also_warns_once(tmp_path, monkeypatch, kind, xml):
    from app import db

    run = _upgrade(tmp_path, monkeypatch, [("04", 500)], [])
    with db.connect() as conn:
        conn.execute("UPDATE flows SET kind = ?", (kind,))
    flows, logs = run(xml)
    assert [f[:2] for f in flows] == [("2026-08-04", 500.0), ("2026-08-05", 0.0)]
    assert "该不该撤掉" in logs
    assert "该不该撤掉" not in run(xml)[1]
