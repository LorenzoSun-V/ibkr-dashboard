"""网页上的数据问题提示和「待核对」。"""
from datetime import date

import pytest
from fastapi.testclient import TestClient

from app import db, issues
from app.config import settings
from app.parser import parse_flex_xml
from app.server import app

web = TestClient(app)


@pytest.fixture(autouse=True)
def _db(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "db_path", tmp_path / "t.db")


def stmt(start, end, navs, cash=(), transfers=(), trades=(), acct="U1"):
    """navs / cash / transfers / trades 为 None 表示报表里没有这一部分；日期写 "MMDD"。"""
    def section(tag, rows):
        return "" if rows is None else f"<{tag}>{''.join(rows)}</{tag}>"
    nav = None if navs is None else [
        f'<EquitySummaryByReportDateInBase currency="USD" reportDate="2026{d}" total="{v}" />' for d, v in navs]
    cash = cash if cash is None else [
        f'<CashTransaction type="Deposits/Withdrawals" fxRateToBase="1" amount="{a}" reportDate="{d and "2026" + d}" '
        f'transactionID="{i}" />' for d, a, i in cash]
    transfers = transfers if transfers is None else [
        f'<Transfer assetCategory="CASH" fxRateToBase="1" direction="IN" cashTransfer="{a}" reportDate="2026{d}" '
        f'transactionID="{i}" />' for d, a, i in transfers]
    xml = (f'<FlexQueryResponse><FlexStatements count="1"><FlexStatement accountId="{acct}" fromDate="2026{start}" '
           f'toDate="2026{end}">{section("EquitySummaryInBase", nav)}{section("CashTransactions", cash)}'
           f'{section("Transfers", transfers)}{section("Trades", trades)}</FlexStatement></FlexStatements></FlexQueryResponse>')
    return parse_flex_xml(xml)[0]


def save(*statements):
    with db.connect() as conn:
        for st in statements:
            db.save_statement(conn, st)


def shown():
    return [(i["account_id"], i["kind"], i["reason"], i["ranges"]) for i in web.get("/api/meta").json()["issues"]]


def pending(**params):
    return [r["date"] for r in web.get("/api/daily", params=params).json()["rows"] if r["pending"]]


# 8/03 是周一
OK = stmt("0803", "0805", [("0803", 1000), ("0804", 1000), ("0805", 1000)])
NAV2 = [("0805", 1000), ("0806", 1500), ("0807", 1500)]


def test_complete_statements_show_nothing():
    save(OK, stmt("0804", "0806", [("0803", 1000), ("0804", 1000), ("0805", 1000), ("0806", 1010)]))
    assert shown() == [] and pending() == []


@pytest.mark.parametrize("kind", ["cash", "transfers"])
def test_missing_flows_mark_only_the_new_days_and_clear_when_fixed(kind):
    name = {"cash": "cash", "transfers": "transfer"}[kind]
    save(OK, stmt("0804", "0807", NAV2, **{kind: None}))
    assert shown() == [("U1", name, "missing", [["2026-08-06", "2026-08-07"]])]
    assert pending() == ["2026-08-06", "2026-08-07"]
    s = web.get("/api/summary").json()
    assert s["pending_days"] == 2 and s["best"] == {"date": "2026-08-06", "pnl": 500.0, "pending": True}
    assert web.get("/api/summary", params={"end": "2026-08-05"}).json()["pending_days"] == 0
    assert web.get("/api/periods").json()[0]["pending_days"] == 2

    save(stmt("0804", "0807", NAV2, cash=[("0806", 500, "a")]))
    assert shown() == [] and pending() == []
    assert web.get("/api/summary").json()["pnl"] == 0.0


def test_unreadable_flows_are_shown_even_before_any_new_day():
    bad = [("", 500, "a")]
    save(OK, stmt("0803", "0805", [("0805", 1000)], cash=bad))
    assert shown() == [("U1", "cash", "unreadable", [])] and pending() == []
    save(stmt("0804", "0806", [("0805", 1000), ("0806", 1500)], cash=bad))
    assert shown() == [("U1", "cash", "unreadable", [["2026-08-06", "2026-08-06"]])]
    # 问题拖了几天，日期接着往后延
    save(stmt("0805", "0807", NAV2, cash=bad))
    assert shown() == [("U1", "cash", "unreadable", [["2026-08-06", "2026-08-07"]])]


def test_weekend_gap_marks_the_monday_that_contains_it():
    save(stmt("0803", "0807", [("0803", 1000), ("0807", 1000)]))
    save(stmt("0808", "0809", [("0807", 1000)], cash=None))
    assert pending() == []  # 周末还没有新的净值
    save(stmt("0810", "0810", [("0807", 1000), ("0810", 1500)]))
    assert shown()[0][2:] == ("gap", [["2026-08-08", "2026-08-09"]]) and pending() == ["2026-08-10"]


def test_days_outside_a_later_statement_stay_marked():
    save(OK, stmt("0804", "0807", NAV2, cash=None), stmt("0807", "0810", [("0806", 1500), ("0807", 1500), ("0810", 1500)]))
    assert shown() == [("U1", "cash", "gap", [["2026-08-06", "2026-08-06"]])]
    assert pending() == ["2026-08-06"]


def test_trades_and_nav_problems_do_not_mark_profit():
    trade = ['<Trade symbol="A" conid="1" tradeDate="20260803" dateTime="20260803;100000" quantity="1" tradePrice="1" '
             'proceeds="-1" fifoPnlRealized="0" transactionID="1" />']
    save(stmt("0803", "0805", [("0803", 1), ("0805", 1)], trades=trade), stmt("0804", "0807", NAV2, trades=None))
    assert shown() == [("U1", "trades", "missing", [["2026-08-06", "2026-08-07"]])] and pending() == []
    save(stmt("0804", "0810", [("0810", "")]))
    assert ("U1", "nav", "unreadable", [["2026-08-08", "2026-08-10"]]) in shown() and pending() == []


def test_query_without_trades_and_old_trades_only_files_are_fine():
    save(stmt("0803", "0805", [("0803", 1), ("0805", 1)], trades=None), stmt("0804", "0807", NAV2, trades=None))
    assert shown() == []
    save(stmt("0105", "0130", None, cash=None, transfers=None))
    assert shown() == []


def test_only_the_affected_account_is_marked():
    save(OK, stmt("0803", "0805", [("0803", 1), ("0804", 1), ("0805", 1)], acct="U2"),
         stmt("0804", "0806", [("0805", 1), ("0806", 9)], cash=None, acct="U2"))
    assert pending() == ["2026-08-06"] and pending(accounts="U1") == [] and pending(accounts="U2") == ["2026-08-06"]


def _old_flow(day, amount):
    with db.connect() as conn:
        conn.execute("INSERT INTO flows (account_id, date, amount, kind, description) VALUES ('U1', ?, ?, 'cash', '')",
                     (f"2026-08-{day}", amount))


def test_possible_duplicate_marks_both_days_until_dismissed():
    save(OK)
    _old_flow("04", 500)
    second = stmt("0805", "0806", [("0804", 1000), ("0805", 1000), ("0806", 1000)], cash=[("0806", 700, "a")])
    save(second)
    (issue,) = web.get("/api/meta").json()["issues"]
    assert (issue["reason"], issue["date"], issue["amount"], issue["dismissable"]) == ("doubtful", "2026-08-06", 700.0, True)
    assert pending() == ["2026-08-04", "2026-08-06"]
    assert web.post(f"/api/issues/{issue['id']}/dismiss").status_code == 200
    assert shown() == [] and pending() == []
    save(second)  # 重新导入也不再出现
    assert shown() == []


def test_skipped_row_is_shown_once_and_stays_dismissed():
    save(OK)
    _old_flow("04", 500)
    second = stmt("0805", "0806", [("0804", 1000), ("0806", 1000)], cash=[("0804", 700, "a")])
    save(second, second)
    (issue,) = web.get("/api/meta").json()["issues"]
    assert (issue["reason"], issue["ranges"]) == ("skipped", [["2026-08-04", "2026-08-04"]])
    web.post(f"/api/issues/{issue['id']}/dismiss")
    save(second)
    assert shown() == [] and pending() == []


def test_skipped_row_clears_when_a_statement_covers_its_day():
    save(OK)
    _old_flow("04", 500)
    save(stmt("0805", "0806", [("0804", 1000), ("0806", 1000)], cash=[("0804", 700, "a")]))
    save(stmt("0803", "0806", [("0803", 1000), ("0804", 1700), ("0806", 1700)], cash=[("0804", 700, "a")]))
    assert shown() == []


def test_missing_data_cannot_be_dismissed():
    save(OK, stmt("0804", "0807", NAV2, cash=None))
    issue = web.get("/api/meta").json()["issues"][0]
    assert not issue["dismissable"]
    assert web.post(f"/api/issues/{issue['id']}/dismiss").status_code == 404
    assert pending()


def test_upgraded_database_does_not_mark_its_whole_history():
    save(stmt("0803", "0805", [("0803", 1000), ("0805", 1500)], cash=[("0804", 500, "a")]))
    with db.connect() as conn:
        conn.execute("DROP TABLE coverage")
        conn.execute("DROP TABLE issues")
    save(stmt("0803", "0806", [("0805", 1500), ("0806", 1500)], cash=None))
    assert shown() == [("U1", "cash", "missing", [["2026-08-06", "2026-08-06"]])]


def test_range_arithmetic():
    def d(*days):
        return [(date(2026, 8, a), date(2026, 8, b)) for a, b in days]
    assert issues.merge(d((5, 6), (1, 2), (3, 3), (9, 9))) == d((1, 3), (5, 6), (9, 9))
    assert issues.subtract(d((1, 10)), d((3, 4), (10, 12))) == d((1, 2), (5, 9))
    assert issues.subtract(d((1, 2)), d((1, 2))) == []


REVISED = [("0803", 1000), ("0804", 1500), ("0805", 1500)]  # 8/04 补记了一笔 500 的入金


@pytest.mark.parametrize("kind", ["cash", "transfers"])
@pytest.mark.parametrize("bad", ["missing", "unreadable"])
def test_revised_nav_without_its_flows_is_marked(kind, bad):
    """同一区间的新报表修订了净值，但出入金没跟上：只标盈亏变了的那天。"""
    name = {"cash": "cash", "transfers": "transfer"}[kind]
    second = stmt("0803", "0805", REVISED, **{kind: None if bad == "missing" else [("", 500, "a")]}) \
        if kind == "cash" or bad == "missing" else stmt("0803", "0805", REVISED, transfers=[("0804", "", "a")])
    save(OK, second)
    assert shown() == [("U1", name, bad, [["2026-08-04", "2026-08-04"]])]
    assert pending() == ["2026-08-04"]
    save(second)  # 同一份再导入一次，净值没再变，提示也不能消失
    assert pending() == ["2026-08-04"]
    save(stmt("0803", "0805", REVISED, **{kind: [("0804", 500, "a")]}))
    assert shown() == [] and pending() == []
    assert web.get("/api/summary").json()["pnl"] == 0.0


def test_unchanged_nav_with_missing_flows_marks_nothing():
    save(OK, stmt("0803", "0805", [("0803", 1000), ("0804", 1000), ("0805", 1000)], cash=None))
    assert shown() == [] and pending() == []


def test_revision_explained_by_the_flows_that_did_update_is_not_marked():
    save(OK, stmt("0803", "0805", REVISED, cash=[("0804", 500, "a")], transfers=None))
    assert shown() == [] and pending() == []


@pytest.mark.parametrize("navs, reason", [(None, "missing"), ([("0804", "")], "unreadable")])
def test_revised_flows_without_their_nav_are_marked(navs, reason):
    """反过来：出入金更正了，净值没更新，会算出一笔假的亏损。"""
    save(OK, stmt("0803", "0805", navs, cash=[("0804", 500, "a")]))
    assert shown() == [("U1", "nav", reason, [["2026-08-04", "2026-08-04"]])]
    assert pending() == ["2026-08-04"]
    save(stmt("0803", "0805", REVISED, cash=[("0804", 500, "a")]))
    assert shown() == [] and pending() == []


def test_filling_in_flows_for_pending_days_does_not_blame_nav():
    save(OK, stmt("0804", "0807", NAV2, cash=None))
    save(stmt("0806", "0807", None, cash=[("0806", 500, "a")]))
    assert shown() == [] and pending() == []


def test_revised_starting_nav_is_marked_because_its_flows_are_not_in_the_statement():
    save(OK, stmt("0805", "0806", [("0804", 1500), ("0805", 1500), ("0806", 1500)]))
    assert [x[1:] for x in shown()] == [(k, "gap", [["2026-08-04", "2026-08-04"]]) for k in ("cash", "transfer")]
    assert pending() == ["2026-08-04"]


WEEKEND = stmt("0807", "0810", [("0807", 1000), ("0810", 1000)])


def test_revised_monday_is_marked_when_the_weekend_flows_are_not_in_the_statement():
    """周一的盈亏包含周末的流水。报表只给了周一，周六那笔入金就会被算成盈利。"""
    save(WEEKEND, stmt("0810", "0810", [("0807", 1000), ("0810", 1500)]))
    gap = [["2026-08-08", "2026-08-09"]]
    assert shown() == [("U1", "cash", "gap", gap), ("U1", "transfer", "gap", gap)]
    assert pending() == ["2026-08-10"]
    # 只补周六，周日还不知道
    save(stmt("0808", "0808", None, cash=[("0808", 500, "a")]))
    assert pending() == ["2026-08-10"] and shown()[0] == ("U1", "cash", "gap", [["2026-08-09", "2026-08-09"]])
    # 补齐后清掉，也不会反过来说净值没更新
    save(stmt("0808", "0809", None, cash=[("0808", 500, "a")]))
    assert shown() == [] and pending() == []
    assert web.get("/api/summary").json()["pnl"] == 0.0


def test_revised_monday_with_the_whole_window_is_not_marked():
    save(WEEKEND, stmt("0808", "0810", [("0807", 1000), ("0810", 1500)], cash=[("0808", 500, "a")]))
    assert shown() == [] and pending() == []


def test_revised_monday_with_missing_flows_marks_the_whole_window():
    save(WEEKEND, stmt("0808", "0810", [("0807", 1000), ("0810", 1500)], cash=None))
    assert shown() == [("U1", "cash", "missing", [["2026-08-08", "2026-08-10"]])]
    assert pending() == ["2026-08-10"]


def test_new_day_after_a_hole_between_statements_is_marked():
    """隔了几天才拉取、报表又没覆盖中间那几天：中间的入金会算进下一个净值日。"""
    save(OK, stmt("0810", "0810", [("0810", 1500)]))
    assert shown()[0] == ("U1", "cash", "gap", [["2026-08-06", "2026-08-09"]])
    assert pending() == ["2026-08-10"]


def test_new_nav_uses_flows_that_were_already_imported():
    save(OK, stmt("0806", "0809", None, cash=[("0808", 500, "a")]), stmt("0810", "0810", [("0810", 1500)]))
    assert not [x for x in shown() if x[1] != "nav"] and pending() == []
    assert web.get("/api/summary").json()["pnl"] == 0.0


def test_new_flat_monday_is_marked_when_the_weekend_is_not_covered():
    """周一净值和周五持平，也可能是周末入金 500、同时亏了 500。"""
    save(stmt("0803", "0807", [("0803", 1000), ("0807", 1000)]), stmt("0810", "0810", [("0807", 1000), ("0810", 1000)]))
    gap = [["2026-08-08", "2026-08-09"]]
    assert shown() == [("U1", "cash", "gap", gap), ("U1", "transfer", "gap", gap)]
    assert pending() == ["2026-08-10"]
    save(stmt("0808", "0809", None, cash=[("0808", 500, "a")]))
    assert shown() == [] and pending() == []
    assert web.get("/api/summary").json()["pnl"] == -500.0


def test_new_flat_monday_with_the_weekend_covered_is_not_marked():
    save(stmt("0803", "0807", [("0803", 1000), ("0807", 1000)]), stmt("0804", "0810", [("0807", 1000), ("0810", 1000)]))
    assert shown() == [] and pending() == []
