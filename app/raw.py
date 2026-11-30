"""data/raw 里原始 Flex XML 的保留规则：最近 30 天全留，更早的每个 Query 每月留最早一份完整的报表。

    python -m app.raw prune           # 只列出会删哪些，不删
    python -m app.raw prune --apply   # 真删

程序运行不读 data/raw，但它是数据库之外唯一的历史副本：IBKR 只给最近 365 天，
数据库坏了或被 bug 改错时，更早的数据只能从旧 XML 重放。每份 XML 都含完整的 365 天，
所以更早的每月留一份就能保住全部历史；最近 30 天全留，方便按天重放。

只认程序自己存的文件名（日期_时间_QueryID.xml），别的文件一律不动。
同一组（月份 + Query）里一份完整的都没有时，整组都留着。
"""
import argparse
import os
import re
import stat
import sys
from collections import defaultdict
from collections.abc import Callable, Iterable
from datetime import date, datetime, timedelta
from pathlib import Path

from . import ledger
from .config import settings
from .parser import parse_flex_xml

KEEP_DAYS = 30
NAME = re.compile(r"^(\d{8})_(\d{6})_(.+)\.xml$")


def parse_name(name: str) -> tuple[date, str] | None:
    """文件名里的日期和 Query ID；不是程序存的文件返回 None。"""
    m = NAME.match(name)
    if not m:
        return None
    try:
        return datetime.strptime(m.group(1), "%Y%m%d").date(), m.group(3)
    except ValueError:
        return None


OK, BAD, UNREADABLE = "ok", "bad", "unreadable"


def check(path: Path) -> str:
    """OK：完整的报表。BAD：确认内容有问题（截断、错误页、缺字段）。
    UNREADABLE：读文件时出了系统错误（没权限、I/O 错误），内容可能是好的，这次判断不了。"""
    try:
        data = path.read_bytes()
    except OSError:
        return UNREADABLE
    return OK if _complete(data) else BAD


def is_valid(path: Path) -> bool:
    return check(path) == OK


def _complete(data: bytes) -> bool:
    """能用来恢复的报表：网页能读出 NAV，而且每个账户都通过记账接口的完整性检查
    （有账户 ID、section 齐全、NAV 和资金流水的必需字段都在、Change in NAV 对得上）。
    只有 NAV、缺 CashTransactions 的报表重放后，算盘拿不到这份报表的净值和资金流水，不算。"""
    try:
        text = data.decode("utf-8")
        statements = parse_flex_xml(text)
        records = ledger.parse_records(text)
    except Exception:  # noqa: BLE001  截断的文件、错误页、编码问题都算不能用
        return False
    # 没有 accountId 的报表重放时写不进任何账户（0 条报表），不能拿来顶替同月的好报表
    return (bool(statements) and all(st.account_id.strip() for st in statements)
            and any(st.nav for st in statements) and bool(records)
            and all(r.account_id.strip() and not r.problems for r in records))


def plan(names: Iterable[str], today: date, valid: Callable[[str], bool | None]) -> set[str]:
    """按规则应该留下的文件名。不认识的文件名不在结果里，调用方也不该删它们。

    valid 返回 True（完整）、False（确认坏了）或 None（这次读不了）。一组里只要有一份读不了，
    就整组都留：读不了的那份可能正是该留的最早一份，等下次能读了再判断。"""
    cutoff = today - timedelta(days=KEEP_DAYS)
    keep: set[str] = set()
    groups: dict[tuple[str, str], list[tuple[str, bool]]] = defaultdict(list)
    for name in names:
        parsed = parse_name(name)
        if parsed is None:
            continue
        day, qid = parsed
        recent = day >= cutoff
        if recent:
            keep.add(name)
        # 最近 30 天的也进分组：跨 30 天分界的月份里，它读不了同样要让同月更早的文件整组留着
        groups[(day.strftime("%Y-%m"), qid)].append((name, recent))
    for members in groups.values():
        older = sorted(n for n, recent in members if not recent)  # 文件名以日期时间开头，按名字排就是按时间排
        if not older:
            continue
        states = [valid(n) for n in older]
        if None in states or True not in states or any(valid(n) is None for n, recent in members if recent):
            keep.update(older)  # 有读不了的，或者没有一份能用：宁可多留
        else:
            keep.add(older[states.index(True)])
    return keep


def present(path: Path) -> bool:
    """文件在不在。只有 FileNotFoundError 才算不在；别的 I/O 错误照样抛出，交给调用方当「这次判断不了」。
    不用 Path.exists() / is_file()：Python 3.14 起它们把 EIO 之类的错误也当成 False。"""
    try:
        os.stat(path)
    except FileNotFoundError:
        return False
    return True


def xml_files(folder: Path) -> dict[str, Path]:
    """文件夹里程序存的 XML，按文件名。

    列得出名字、但 stat 时出 I/O 错误的照样算在里面：之后读它会得到「读不了」，
    于是不覆盖、不删，同月整组保留。只有确实不存在或不是普通文件的才不算。"""
    try:
        entries = list(folder.iterdir())
    except FileNotFoundError:
        return {}
    out = {}
    for p in entries:
        if not parse_name(p.name):
            continue
        try:
            mode = p.stat().st_mode
        except FileNotFoundError:
            continue
        except OSError:
            out[p.name] = p
            continue
        if stat.S_ISREG(mode):
            out[p.name] = p
    return out


def prune(folder: Path, today: date | None = None, *, apply: bool = False,
          unreadable: list[str] | None = None) -> list[Path]:
    """按规则清理一个文件夹，返回要删（apply 时是已删）的文件。读不了的文件名放进 unreadable。"""
    files = xml_files(folder)
    seen: dict[str, str] = {}

    def valid(name: str) -> bool | None:
        state = seen.setdefault(name, check(files[name]))
        return None if state == UNREADABLE else state == OK
    keep = plan(files, today or date.today(), valid)
    if unreadable is not None:
        unreadable.extend(sorted(n for n, st in seen.items() if st == UNREADABLE))
    doomed = [files[n] for n in sorted(files) if n not in keep]
    if apply:
        for p in doomed:
            p.unlink()
    return doomed


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="按规则清理 data/raw 里的原始 XML")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("prune", help="最近 30 天全留，更早的每个 Query 每月留最早一份完整的报表")
    p.add_argument("--apply", action="store_true", help="真删；不加只列出")
    args = ap.parse_args(argv)

    from .backup import BackupError, exclusive  # 和备份共用一把锁：备份复制 raw 时不清理
    try:
        with exclusive(settings.db_path.parent):
            doomed = prune(settings.raw_dir, apply=args.apply, unreadable=(unreadable := []))
    except BackupError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    for p in doomed:
        print(("已删 " if args.apply else "会删 ") + p.name)
    for name in unreadable:
        print(f"error: {name} 读不了（权限或 I/O 错误），它所在的那个月这次整组不清理", file=sys.stderr)
    total = len(xml_files(settings.raw_dir))
    if args.apply:
        print(f"删了 {len(doomed)} 个，留下 {total} 个")
    else:
        print(f"会删 {len(doomed)} 个，留下 {total - len(doomed)} 个。确认无误后加 --apply 真删")
    return 1 if unreadable else 0


if __name__ == "__main__":
    sys.exit(main())
