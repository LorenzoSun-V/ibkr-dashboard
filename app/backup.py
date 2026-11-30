"""备份 data/ibkr.db 和 data/raw，适合放进 NAS 或网盘同步的文件夹。

    python -m app.backup                          # 备份到 .env 里 BACKUP_DIRS 列的每个目的地
    python -m app.backup --to /Volumes/x/y        # 临时指定目的地，可以重复
    python -m app.backup unpack 快照.zip --into 新文件夹   # 核对后解开，用来恢复

不要直接同步运行中的数据库：同步工具可能在写入一半时复制，复制出来的文件是坏的。
数据库用 SQLite 的在线备份接口复制，`PRAGMA integrity_check` 检查过，校验值记在
manifest.json 里，打成一个 ibkr-dashboard-日期-时间.zip，每个目的地留最近 BACKUP_KEEP 份。

原始 XML 不进 zip（每份都带上会越来越大、几乎全是重复的），而是增量复制到目的地的 raw/：
只复制那边还没有、且按 app.raw 的规则该留的文件。目的地的 raw/ 按同一条规则单独清理，
只看文件名里的日期，不跟着本机删：本机 data/raw 被误删时，备份那份不受影响。
"""
import argparse
import hashlib
import json
import shutil
import sqlite3
import sys
import tempfile
import zipfile
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path

from . import raw
from .config import settings

PREFIX = "ibkr-dashboard-"
DB_NAME = "ibkr.db"


class BackupError(Exception):
    pass


@dataclass
class Result:
    reached: bool = False
    snapshot: Path | None = None
    copied: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _copy_db(src: Path, dst: Path) -> None:
    if not src.exists():
        raise BackupError(f"{src} 不存在")
    source = sqlite3.connect(f"file:{src}?mode=ro", uri=True, timeout=30)
    target = sqlite3.connect(dst)
    try:
        source.backup(target)
        result = target.execute("PRAGMA integrity_check").fetchone()[0]
        if result != "ok":
            raise BackupError(f"完整性检查没通过：{result}")
    finally:
        source.close()
        target.close()


def _publish(staged_db: Path, manifest: dict, dest: Path, stamp: str, keep: int) -> Path:
    """在目的地直接用最终名字写一个 zip（不改名、不建文件夹），manifest.json 最后写，写完复核。

    群晖 Cloud Sync 遇到经 SMB 新建的文件夹树会报「同步文件夹不存在」，单个新文件没问题；
    没写完的 zip 没有 manifest.json，verify() 会查出来。"""
    final = dest / f"{PREFIX}{stamp}.zip"
    with zipfile.ZipFile(final, "x", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.write(staged_db, DB_NAME)
        zf.writestr("manifest.json", json.dumps(manifest, indent=2))
    problems = verify(final)
    if problems:
        final.unlink(missing_ok=True)
        raise BackupError(f"写到 {dest} 的快照是坏的：{'，'.join(problems)}")
    snapshots = sorted(p for p in dest.iterdir() if p.is_file() and p.name.startswith(PREFIX) and p.suffix == ".zip")
    for old in snapshots[:-keep] if keep > 0 else []:
        old.unlink()
    return final


def sync_raw(local: Path, dest: Path, today: date, result: Result) -> None:
    """把该留的 XML 复制到 dest，再按规则清理 dest。只要有一份没复制成功，这次就不删任何东西。"""
    dest.mkdir(exist_ok=True)
    mine, theirs = raw.xml_files(local), raw.xml_files(dest)

    def valid(name: str) -> bool:
        # 本机有就读本机的（目的地那份可能没复制完），本机已经清掉的才读目的地的
        return raw.is_valid(mine.get(name) or theirs[name])

    keep = raw.plan(set(mine) | set(theirs), today, valid)
    failed = False
    for name in sorted(keep & set(mine)):
        src = mine[name]
        there = theirs.get(name)
        if there is not None and there.stat().st_size == src.stat().st_size:
            continue
        target = dest / name
        try:
            shutil.copyfile(src, target)
            if _sha256(target) != _sha256(src):
                target.unlink(missing_ok=True)
                raise BackupError("复制后校验值不一致")
        except (BackupError, OSError) as exc:
            failed = True
            result.errors.append(f"raw/{name}：{exc}")
            continue
        result.copied.append(name)
    if failed:
        return
    for name in sorted(set(theirs) - keep):
        try:
            theirs[name].unlink()
        except OSError as exc:
            result.errors.append(f"raw/{name} 删不掉：{exc}")
            continue
        result.removed.append(name)


def run(dests: list[Path], *, keep: int, now: datetime | None = None,
        db_path: Path | None = None, raw_dir: Path | None = None) -> dict[str, Result]:
    """先在本机临时文件夹做好并检查数据库快照，再分别写到每个目的地。一个目的地失败不影响别的。"""
    now = now or datetime.now()
    db_path = db_path or settings.db_path
    raw_dir = raw_dir or settings.raw_dir
    stamp = now.strftime("%Y%m%d-%H%M%S")
    results: dict[str, Result] = {}
    with tempfile.TemporaryDirectory(prefix="ibkr-dashboard-backup-") as tmp:
        staged = Path(tmp) / DB_NAME
        _copy_db(db_path, staged)  # 失败直接抛出：数据库都读不了，哪个目的地也没意义
        manifest = {"created": stamp, "files": {DB_NAME: _sha256(staged)}}
        for dest in dests:
            res = results[str(dest)] = Result()
            if not dest.is_dir():
                res.errors.append(f"{dest} 不存在（NAS 共享挂载了吗？）")
                continue
            res.reached = True
            try:
                res.snapshot = _publish(staged, manifest, dest, stamp, keep)
            except (BackupError, OSError) as exc:
                res.errors.append(f"数据库快照：{exc}")
            try:
                sync_raw(raw_dir, dest / "raw", now.date(), res)
            except OSError as exc:
                res.errors.append(f"raw：{exc}")
    return results


def verify(path: Path) -> list[str]:
    """按 manifest.json 核对快照 zip；返回空列表表示没问题。"""
    try:
        with zipfile.ZipFile(path) as zf:
            names = set(zf.namelist())
            if "manifest.json" not in names:
                return ["没有 manifest.json：快照没写完"]
            manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
            problems = []
            for rel, digest in manifest["files"].items():
                if rel not in names:
                    problems.append(f"{rel} 缺失")
                    continue
                h = hashlib.sha256()
                with zf.open(rel) as fh:
                    for chunk in iter(lambda: fh.read(1 << 20), b""):
                        h.update(chunk)
                if h.hexdigest() != digest:
                    problems.append(f"{rel} 校验值不符")
            return problems
    except (zipfile.BadZipFile, OSError, ValueError, KeyError) as exc:
        return [f"不是完整的快照：{exc}"]


def unpack(snapshot: Path, into: Path) -> Path:
    """核对后把快照里的 ibkr.db 解到一个新的空文件夹，返回解出的数据库路径。"""
    problems = verify(snapshot)
    if problems:
        raise BackupError(f"{snapshot}：{'，'.join(problems)}")
    if into.exists() and any(into.iterdir()):
        raise BackupError(f"{into} 不是空文件夹")
    into.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(snapshot) as zf:
        zf.extract(DB_NAME, into)
    return into / DB_NAME


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="备份 data/ibkr.db 和 data/raw")
    ap.add_argument("--to", type=Path, action="append", help="目的地文件夹，可以重复；不给就用 .env 的 BACKUP_DIRS")
    ap.add_argument("--keep", type=int, default=settings.backup_keep, help="每个目的地保留几份数据库快照")
    sub = ap.add_subparsers(dest="cmd")
    p = sub.add_parser("unpack", help="核对快照并解开到一个新文件夹（用来恢复）")
    p.add_argument("snapshot", type=Path)
    p.add_argument("--into", type=Path, required=True, help="一个新的空文件夹")
    args = ap.parse_args(argv)

    if args.cmd == "unpack":
        try:
            out = unpack(args.snapshot, args.into)
        except BackupError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        print(f"已解开：{out}")
        return 0

    stamp = datetime.now().isoformat(timespec="seconds")
    try:
        results = run(args.to or settings.backup_dirs, keep=args.keep)
    except (BackupError, OSError, sqlite3.Error) as exc:
        print(f"{stamp} error: 做不了数据库快照：{exc}", file=sys.stderr)
        return 1
    failed = False
    for dest, res in results.items():
        if res.snapshot:
            print(f"{stamp} 快照已写入：{res.snapshot}")
        if res.reached:
            print(f"{stamp} {dest}/raw：新复制 {len(res.copied)} 个，按规则清理 {len(res.removed)} 个")
        for err in res.errors:
            failed = True
            print(f"{stamp} error: {dest}：{err}", file=sys.stderr)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
