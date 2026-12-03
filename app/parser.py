"""解析 Activity Flex Query 的 XML。

用到的 section：
- EquitySummaryInBase / EquitySummaryByReportDateInBase：每日 NAV（账户基础货币）
- CashTransactions / CashTransaction：出入金（type 为 Deposits/Withdrawals）
- Transfers / Transfer：持仓转入转出（只取持仓市值部分，现金部分已在 CashTransactions 中）
- ConversionRates / ConversionRate：汇率（多币种账户合并时使用）
- Trades / Trade（levelOfDetail=EXECUTION）：逐笔成交，用于订单查询与已实现盈亏排行
"""
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import date, datetime

DATE_FORMATS = ("%Y%m%d", "%Y-%m-%d", "%m/%d/%Y", "%Y/%m/%d", "%d-%b-%y", "%m/%d/%y")


def parse_date(raw: str | None) -> date | None:
    if not raw:
        return None
    # dateTime 形如 "20250102;101500" / "2025-01-02, 10:15:00" / "20250102 101500"
    s = raw.strip()
    for sep in (";", ",", " ", "T"):
        s = s.split(sep)[0]
    for fmt in DATE_FORMATS:
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    raise ValueError(f"无法识别的日期格式: {raw!r}（建议在 Flex Query 中把 Date Format 设为 yyyyMMdd）")


def _num(raw: str | None) -> float:
    if raw in (None, "", "--"):
        return 0.0
    return float(raw.replace(",", ""))


def _time(raw: str | None) -> str:
    """从 dateTime（如 "20260922;100249"）中取出 "10:02:49"。"""
    if not raw:
        return ""
    for sep in (";", ",", " ", "T"):
        if sep in raw:
            digits = "".join(c for c in raw.split(sep, 1)[1] if c.isdigit())
            if len(digits) >= 4:
                digits = digits.ljust(6, "0")
                return f"{digits[:2]}:{digits[2:4]}:{digits[4:6]}"
    return ""


def _exec_date(row: ET.Element, trade_date: date) -> date:
    """实际成交日期。夜盘成交会记入下一个交易日，所以 dateTime 的日期可能和 tradeDate 不同。
    缺成交时间的报表不会用来更新成交（见 _trade_readable），这里退回交易日只是兜底。"""
    try:
        return parse_date(row.get("dateTime")) or trade_date
    except ValueError:
        return trade_date


def _parse_trade(row: ET.Element) -> dict | None:
    d = parse_date(row.get("tradeDate") or row.get("dateTime") or row.get("reportDate"))
    qty = _num(row.get("quantity"))
    if d is None or not qty:
        return None
    side = (row.get("buySell") or ("BUY" if qty > 0 else "SELL")).upper()
    expiry = parse_date(row.get("expiry"))
    trade_id = row.get("transactionID") or row.get("tradeID") or row.get("ibExecID")
    has_id = bool(trade_id)
    if not has_id:
        trade_id = f"{row.get('conid')}-{row.get('dateTime')}-{qty}-{row.get('tradePrice')}"
    return {
        "trade_id": trade_id,
        "has_id": has_id,
        "order_id": row.get("ibOrderID") or row.get("orderID") or trade_id,
        "trade_date": d.isoformat(),
        "exec_date": _exec_date(row, d).isoformat(),
        "time": _time(row.get("dateTime")),
        "asset": (row.get("assetCategory") or "").upper(),
        "conid": row.get("conid") or row.get("symbol") or "",
        "symbol": row.get("symbol") or "",
        "underlying": row.get("underlyingSymbol") or "",
        "description": row.get("description") or "",
        "put_call": (row.get("putCall") or "").upper(),
        "strike": _num(row.get("strike")),
        "expiry": expiry.isoformat() if expiry else "",
        "multiplier": _num(row.get("multiplier")) or 1.0,
        "currency": row.get("currency") or "",
        "fx": _num(row.get("fxRateToBase")) or 1.0,
        "side": "SELL" if side.startswith("SELL") else "BUY",
        "cancelled": "CA." in side,
        "quantity": abs(qty),
        "price": _num(row.get("tradePrice")),
        "proceeds": _num(row.get("proceeds")),
        "commission": _num(row.get("ibCommission")),
        "realized": _num(row.get("fifoPnlRealized")),
        "open_close": (row.get("openCloseIndicator") or "").upper(),
        "order_type": row.get("orderType") or "",
        "exchange": row.get("exchange") or row.get("listingExchange") or "",
    }


def _is_detail(el: ET.Element) -> bool:
    """同时勾选了 Summary 时会多出汇总行，这里只保留明细（Transfers 的明细行 levelOfDetail 为 TRANSFER）。"""
    lod = (el.get("levelOfDetail") or "DETAIL").upper()
    return "SUMMARY" not in lod and el.get("currency") != "BASE_SUMMARY"


@dataclass
class AccountStatement:
    account_id: str
    from_date: date | None
    to_date: date | None
    base_currency: str | None = None
    period: str | None = None
    sections: list[str] = field(default_factory=list)
    nav: dict[date, float] = field(default_factory=dict)
    # (date, amount_in_base, kind, description, transaction_id)；没有 ID 时为空字符串
    flows: list[tuple[date, float, str, str, str]] = field(default_factory=list)
    # (date, from_ccy, to_ccy, rate)
    fx: list[tuple[date, str, str, float]] = field(default_factory=list)
    # IBKR Change in NAV 汇总里的外部资金流（入金+内部划转+转仓），用于对账；未勾选该 section 时为 None
    expected_flow: float | None = None
    warnings: list[str] = field(default_factory=list)
    # 这份报表能完整给出哪几类数据（"nav" / "cash" / "transfer" / "trades"），只有这几类会覆盖已有数据。
    # 勾选了 section 但期间内没有记录（空标签）也算完整，NAV 除外；没勾选，或有任何一条明细读不全的不算
    complete: set[str] = field(default_factory=set)
    # 报表里有、但读不全的那几类
    unreadable: set[str] = field(default_factory=set)
    # 逐笔成交；None 表示没有勾选 Trades section，或明细读不全（此时不应覆盖已有成交数据）
    trades: list[dict] | None = None


def _blank(raw: str | None) -> bool:
    return raw in (None, "", "--")


def _fx(row: ET.Element, base: str | None) -> float | None:
    """折算到基础货币的汇率；外币记录没有汇率时返回 None，不能当成 1 来算。"""
    if not _blank(row.get("fxRateToBase")):
        return _num(row.get("fxRateToBase")) or None
    return 1.0 if base and row.get("currency") == base else None


def _cash_flow(row: ET.Element, base: str | None) -> tuple | None:
    """一条银行出入金；字段不全返回 None。"""
    d = parse_date(row.get("reportDate") or row.get("settleDate") or row.get("dateTime"))
    fx = _fx(row, base)
    if d is None or fx is None or _blank(row.get("amount")):
        return None
    return d, _num(row.get("amount")) * fx, "cash", row.get("description") or "", row.get("transactionID") or ""


def _transfer_flow(row: ET.Element, base: str | None) -> tuple | None:
    """一条划转/转仓；字段不全返回 None。"""
    d = parse_date(row.get("reportDate") or row.get("date") or row.get("dateTime"))
    category = (row.get("assetCategory") or "").upper()
    if d is None or not category:
        return None
    fx = _fx(row, base)
    if category == "CASH":
        # 账户间现金划转：不在 CashTransactions 的 Deposits/Withdrawals 里，需要单独计入
        raw, rate = row.get("cashTransfer"), fx
    elif not _blank(row.get("positionAmountInBase")) and _num(row.get("positionAmountInBase")):
        raw, rate = row.get("positionAmountInBase"), 1.0
    else:
        raw, rate = row.get("positionAmount"), fx
        if _blank(raw):
            raw = row.get("positionAmountInBase")  # 明确写了 0 的持仓，金额就是 0
    if _blank(raw) or (_num(raw) and rate is None):
        return None
    value = _num(raw) * (rate or 1.0)
    direction = (row.get("direction") or "").upper()
    if direction in ("IN", "OUT"):
        value = abs(value) if direction == "IN" else -abs(value)
    desc = f"{row.get('type', '')} {row.get('symbol', '')} {direction}".strip()
    return d, value, "transfer", desc, row.get("transactionID") or ""


def _trade_readable(row: ET.Element) -> bool:
    try:
        # 没有实际成交时间，就分不出夜盘成交是哪天的，不能拿来覆盖已有记录
        if parse_date(row.get("dateTime")) is None or not _time(row.get("dateTime")):
            return False
    except ValueError:
        return False
    return (any(not _blank(row.get(k)) for k in ("tradeDate", "dateTime", "reportDate"))
            and any(not _blank(row.get(k)) for k in ("conid", "symbol"))
            and not _blank(row.get("quantity")) and not _blank(row.get("tradePrice"))
            and row.get("proceeds") is not None and row.get("fifoPnlRealized") is not None)


def parse_flex_xml(text: str) -> list[AccountStatement]:
    root = ET.fromstring(text)
    statements = root.findall(".//FlexStatement")
    if not statements:
        raise ValueError("XML 中没有 FlexStatement 节点，确认下载的是 Activity Flex Query 的 XML")

    result = []
    for st in statements:
        acct = AccountStatement(
            account_id=st.get("accountId", ""),
            from_date=parse_date(st.get("fromDate")),
            to_date=parse_date(st.get("toDate")),
            period=st.get("period"),
            sections=[child.tag for child in st],
        )

        def check(kind: str, tag: str, label: str, readable: int, unreadable: int, hint: str) -> None:
            """有一条明细读不全，或有记录却没有明细，就不覆盖这一类的已有数据。"""
            section = st.find(tag)
            if section is None:
                return
            if unreadable or (len(section) and not readable):
                acct.unreadable.add(kind)
                what = f"有 {unreadable} 条明细读不全" if unreadable else "有记录但没有明细"
                acct.warnings.append(f"{label} {what}，这一类这次没有更新，已有数据保持不变。请在该 section 中{hint}")
            else:
                acct.complete.add(kind)

        bad = 0
        for row in st.iter("EquitySummaryByReportDateInBase"):
            acct.base_currency = acct.base_currency or row.get("currency")
            d = parse_date(row.get("reportDate"))
            if d is None or _blank(row.get("total")):
                bad += 1
                continue
            acct.nav[d] = _num(row.get("total"))
        if acct.nav or bad:
            check("nav", "EquitySummaryInBase", "Net Asset Value (NAV) in Base", len(acct.nav), bad, " Select All 字段")

        good = bad = 0
        for row in st.iter("CashTransaction"):
            if not _is_detail(row):
                continue
            kind = row.get("type")
            if not _blank(kind) and "deposit" not in kind.lower():
                good += 1  # 股息、利息等，不是出入金
                continue
            flow = None if _blank(kind) else _cash_flow(row, acct.base_currency)
            if flow is None:
                bad += 1
                continue
            good += 1
            acct.flows.append(flow)
        check("cash", "CashTransactions", "Cash Transactions", good, bad, "勾选 Detail 并 Select All 字段")
        if "CashTransactions" not in acct.sections:
            acct.warnings.append("未包含 Cash Transactions section，银行出入金无法剔除")

        good = bad = 0
        for row in st.iter("Transfer"):
            if not _is_detail(row):
                continue
            flow = _transfer_flow(row, acct.base_currency)
            if flow is None:
                bad += 1
                continue
            good += 1
            acct.flows.append(flow)  # 金额为 0 的也留着：可能是把原来那笔更正为 0
        check("transfer", "Transfers", "Transfers", good, bad, " Select All 字段")

        good = bad = 0
        trades = []
        for row in st.iter("Trade"):
            # 同时勾选了 Order / Closed Lots / Symbol Summary 等选项时，只取逐笔成交
            if (row.get("levelOfDetail") or "EXECUTION").upper() != "EXECUTION":
                continue
            if not _trade_readable(row):
                bad += 1
                continue
            good += 1
            t = _parse_trade(row)
            if t:
                trades.append(t)
        check("trades", "Trades", "Trades", good, bad, "勾选 Execution 并 Select All 字段"
              "（成交时间 Date/Time 也要有，日期和时间之间用分号等分隔符）")
        if "trades" in acct.complete:
            acct.trades = trades

        for row in st.iter("ChangeInNAV"):
            acct.expected_flow = sum(_num(row.get(k)) for k in (
                "depositsWithdrawals", "internalCashTransfers", "assetTransfers"))

        for row in st.iter("ConversionRate"):
            d = parse_date(row.get("reportDate"))
            if d and row.get("fromCurrency") and row.get("toCurrency"):
                acct.fx.append((d, row.get("fromCurrency"), row.get("toCurrency"), _num(row.get("rate"))))

        result.append(acct)
    return result
