"""备份 data/ibkr.db 和 data/raw，适合放进 NAS 或网盘同步的文件夹。

    python -m app.backup                          # 备份到 .env 里 BACKUP_DIRS 列的每个目的地
    python -m app.backup --to /Volumes/x/y        # 临时指定目的地，可以重复
    python -m app.backup restore 快照.zip                 # 先停服务；核对后换上快照里的库，旧库连日志一起留底
    python -m app.backup unpack 快照.zip --into 新文件夹   # 只核对并解开，不动现在的库

不要直接同步运行中的数据库：同步工具可能在写入一半时复制，复制出来的文件是坏的。
数据库用 SQLite 的在线备份接口复制，`PRAGMA integrity_check` 检查过，校验值记在
manifest.json 里，打成一个 ibkr-dashboard-日期-时间.zip，每个目的地留最近 BACKUP_KEEP 份
（按份数算，只算写完的快照；手动跑的也算一份）。

原始 XML 不进 zip（每份都带上会越来越大、几乎全是重复的），而是增量复制到目的地的 raw/：
只复制那边还没有、且按 app.raw 的规则该留的文件；目的地已有的完整副本不会被本机的同名文件覆盖。
目的地的 raw/ 按同一条规则、只看那边文件本身的情况单独清理，不跟着本机删：
本机 data/raw 被误删或改坏时，备份那份不受影响。
"""
import argparse
import hashlib
import json
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import zipfile
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from urllib.parse import quote

from . import raw
from .config import ROOT, settings

PREFIX = "ibkr-dashboard-"
DB_NAME = "ibkr.db"
SIDECARS = ("-journal", "-wal", "-shm")  # SQLite 放在数据库旁边的日志文件
STALE_PARTIAL_SECONDS = 3600  # 比这更早、还没写完的快照算中断留下的，可以清掉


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


def _readonly_uri(path: Path) -> str:
    """只读打开用的 URI。路径里的 #、?、% 等要转义，否则 SQLite 会截断路径，在别处新建一个空库。"""
    return f"file:{quote(str(path.resolve()))}?mode=ro"


def _copy_db(src: Path, dst: Path) -> None:
    if not src.is_file():
        raise BackupError(f"{src} 不存在")
    source = sqlite3.connect(_readonly_uri(src), uri=True, timeout=30)
    target = sqlite3.connect(dst)
    try:
        source.backup(target)
        result = target.execute("PRAGMA integrity_check").fetchone()[0]
        if result != "ok":
            raise BackupError(f"完整性检查没通过：{result}")
        if not target.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' LIMIT 1").fetchone():
            raise BackupError(f"{src} 里没有任何表，不像是 dashboard 的数据库")
    finally:
        source.close()
        target.close()


def _complete(path: Path) -> bool:
    """写完的快照：zip 能打开（中断的 zip 没有目录区），清单在里面，而且清单列了数据库。
    只读 zip 目录和清单，不重算校验值，所以每次轮换都检查一遍也不慢。"""
    try:
        with zipfile.ZipFile(path) as zf:
            return DB_NAME in _manifest_files(zf)
    except (zipfile.BadZipFile, OSError, ValueError, KeyError):
        return False


def _rotate(dest: Path, keep: int, now: datetime) -> None:
    """只把写完的快照计入保留份数；中断留下的、超过一小时的半成品直接清掉。"""
    snapshots = sorted(p for p in dest.iterdir() if p.is_file() and p.name.startswith(PREFIX) and p.suffix == ".zip")
    complete = []
    for p in snapshots:
        if _complete(p):
            complete.append(p)
        elif now.timestamp() - p.stat().st_mtime > STALE_PARTIAL_SECONDS:
            p.unlink()
    for old in complete[:-keep] if keep > 0 else []:
        old.unlink()


def _publish(staged_db: Path, manifest: dict, dest: Path, stamp: str, keep: int, now: datetime) -> Path:
    """在目的地直接用最终名字写一个 zip（不改名、不建文件夹），manifest.json 最后写，写完复核。

    群晖 Cloud Sync 遇到经 SMB 新建的文件夹树会报「同步文件夹不存在」，单个新文件没问题；
    没写完的 zip 没有 manifest.json，verify() 会查出来，轮换时也不算一份。"""
    final = dest / f"{PREFIX}{stamp}.zip"
    with zipfile.ZipFile(final, "x", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.write(staged_db, DB_NAME)
        zf.writestr("manifest.json", json.dumps(manifest, indent=2))
    problems = verify(final)
    if problems:
        final.unlink(missing_ok=True)
        raise BackupError(f"写到 {dest} 的快照是坏的：{'，'.join(problems)}")
    _rotate(dest, keep, now)
    return final


class _Validity:
    """一次同步里每个文件只解析一次。"""

    def __init__(self):
        self._seen: dict[Path, bool] = {}

    def __call__(self, path: Path | None) -> bool:
        if path is None:
            return False
        if path not in self._seen:
            self._seen[path] = raw.is_valid(path)
        return self._seen[path]

    def forget(self, path: Path) -> None:
        self._seen.pop(path, None)


def _copy_checked(src: Path, target: Path, *, require_valid: bool, valid: _Validity) -> None:
    """复制到 target。目的地已有文件时，先写到旁边的临时文件、校验通过才替换，原来那份不会先被毁掉。"""
    if target.exists():
        tmp = target.with_name(f".{target.name}.partial")
        try:
            shutil.copyfile(src, tmp)
            if _sha256(tmp) != _sha256(src):
                raise BackupError("复制后校验值不一致")
            if require_valid and not raw.is_valid(tmp):
                raise BackupError("复制出来的文件不是完整的报表")
            os.replace(tmp, target)
        finally:
            tmp.unlink(missing_ok=True)
    else:
        try:
            shutil.copyfile(src, target)
            if _sha256(target) != _sha256(src):
                raise BackupError("复制后校验值不一致")
        except BaseException:
            target.unlink(missing_ok=True)
            raise
    valid.forget(target)


def sync_raw(local: Path, dest: Path, today: date, result: Result) -> None:
    """把该留的 XML 复制到 dest，再只按 dest 里文件本身的情况清理 dest。

    - 目的地那份是完整的报表，就不再动它，本机同名文件变了（比如被截断）也不覆盖。
    - 目的地那份不完整而本机的完整，才替换，而且先校验新副本再替换。
    - 清理时每组（月份 + Query）要留的那份必须是目的地里读得出的完整报表；一份都没有就整组不删。
    - 只要这次有一份没复制成功，就不删任何东西。
    """
    dest.mkdir(exist_ok=True)
    for stale in dest.glob(".*.partial"):
        stale.unlink(missing_ok=True)
    mine, theirs = raw.xml_files(local), raw.xml_files(dest)
    valid = _Validity()

    # 两边合起来看该留哪些：本机清掉的、目的地还有的早期副本照样算数，不会反复复制又删除
    wanted = raw.plan(set(mine) | set(theirs), today, lambda n: valid(theirs.get(n)) or valid(mine.get(n)))
    failed = False
    for name in sorted(wanted & set(mine)):
        there = theirs.get(name)
        if there is not None and (valid(there) or not valid(mine[name])):
            continue  # 目的地那份是好的，或者本机这份也不比它强
        try:
            _copy_checked(mine[name], dest / name, require_valid=there is not None, valid=valid)
        except (BackupError, OSError) as exc:
            failed = True
            result.errors.append(f"raw/{name}：{exc}")
            continue
        result.copied.append(name)
    if failed:
        return

    theirs = raw.xml_files(dest)
    keep = raw.plan(theirs, today, lambda n: valid(theirs[n]))
    for name in sorted(set(theirs) - keep):
        try:
            theirs[name].unlink()
        except OSError as exc:
            result.errors.append(f"raw/{name} 删不掉：{exc}")
            continue
        result.removed.append(name)


def _prepare(dest: Path) -> None:
    """项目目录里的目的地（默认的 backups/）第一次用时自动建；外面的（NAS）必须已经在，
    不然 NAS 没挂载时会在本机凭空建出 /Volumes/... 下的文件夹。"""
    if not dest.is_dir() and dest.resolve().is_relative_to(ROOT):
        dest.mkdir(parents=True, exist_ok=True)
    if not dest.is_dir():
        raise BackupError(f"{dest} 不存在（NAS 共享挂载了吗？）")


def run(dests: list[Path], *, keep: int, now: datetime | None = None,
        db_path: Path | None = None, raw_dir: Path | None = None) -> dict[str, Result]:
    """先在本机临时文件夹做好并检查数据库快照，再分别写到每个目的地。一个目的地出任何错都不影响别的。"""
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
            try:
                _prepare(dest)
            except (BackupError, OSError) as exc:
                res.errors.append(str(exc) if isinstance(exc, BackupError) else f"{dest} 打不开：{exc}")
                continue
            res.reached = True
            try:
                res.snapshot = _publish(staged, manifest, dest, stamp, keep, now)
            except (BackupError, OSError) as exc:
                res.errors.append(f"数据库快照：{exc}")
            try:
                sync_raw(raw_dir, dest / "raw", now.date(), res)
            except (BackupError, OSError) as exc:
                res.errors.append(f"raw：{exc}")
    return results


def _manifest_files(zf: zipfile.ZipFile) -> dict[str, str]:
    """清单里的文件和校验值。清单必须列出数据库和它的 SHA-256，空清单不算。"""
    manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
    files = manifest.get("files") if isinstance(manifest, dict) else None
    if not isinstance(files, dict):
        raise ValueError("manifest.json 没有 files")
    digest = files.get(DB_NAME)
    if not (isinstance(digest, str) and re.fullmatch(r"[0-9a-f]{64}", digest)):
        raise ValueError(f"manifest.json 没有 {DB_NAME} 的校验值")
    return files


def verify(path: Path) -> list[str]:
    """按 manifest.json 核对快照 zip；返回空列表表示没问题。"""
    try:
        with zipfile.ZipFile(path) as zf:
            names = set(zf.namelist())
            if "manifest.json" not in names:
                return ["没有 manifest.json：快照没写完"]
            problems = []
            for rel, digest in _manifest_files(zf).items():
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
    except (zipfile.BadZipFile, OSError, ValueError, KeyError, AttributeError) as exc:
        return [f"不是完整的快照：{exc}"]


def _check_db(path: Path) -> None:
    conn = sqlite3.connect(_readonly_uri(path), uri=True)
    try:
        result = conn.execute("PRAGMA integrity_check").fetchone()[0]
    except sqlite3.DatabaseError as exc:
        raise BackupError(f"解出的 {DB_NAME} 打不开：{exc}") from None
    finally:
        conn.close()
    if result != "ok":
        raise BackupError(f"解出的 {DB_NAME} 完整性检查没通过：{result}")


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
    _check_db(into / DB_NAME)
    return into / DB_NAME


def restore(snapshot: Path, db_path: Path, now: datetime | None = None) -> Path:
    """用快照替换 db_path。先停掉服务再用。

    旧数据库连同旁边的 -journal、-wal、-shm 一起改名留底：只换主库的话，旧库崩溃时留下的
    -journal 会在第一次打开时被 SQLite 当成要回滚的日志，写进恢复出来的库里。
    返回留底文件的前缀路径（旧库是这个路径本身，日志文件在它后面加同样的后缀）。"""
    problems = verify(snapshot)
    if problems:
        raise BackupError(f"{snapshot}：{'，'.join(problems)}")
    stamp = (now or datetime.now()).strftime("%Y%m%d-%H%M%S")
    aside = db_path.with_name(f"{db_path.name}.before-restore-{stamp}")
    if any(Path(f"{aside}{suffix}").exists() for suffix in ("", *SIDECARS)):
        raise BackupError(f"{aside} 已经存在")
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".restore-", dir=db_path.parent) as tmp:
        fresh = unpack(snapshot, Path(tmp))
        for suffix in ("", *SIDECARS):
            old = Path(f"{db_path}{suffix}")
            if old.exists():
                os.replace(old, f"{aside}{suffix}")
        os.replace(fresh, db_path)
    _check_db(db_path)
    return aside


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="备份 data/ibkr.db 和 data/raw")
    ap.add_argument("--to", type=Path, action="append", help="目的地文件夹，可以重复；不给就用 .env 的 BACKUP_DIRS")
    ap.add_argument("--keep", type=int, default=settings.backup_keep, help="每个目的地保留几份数据库快照")
    sub = ap.add_subparsers(dest="cmd")
    p = sub.add_parser("unpack", help="核对快照并解开到一个新文件夹（用来恢复）")
    p.add_argument("snapshot", type=Path)
    p.add_argument("--into", type=Path, required=True, help="一个新的空文件夹")
    p = sub.add_parser("restore", help="先停服务；核对快照，把旧库和 -journal/-wal/-shm 改名留底，换上快照里的库")
    p.add_argument("snapshot", type=Path)
    args = ap.parse_args(argv)

    if args.cmd == "restore":
        try:
            aside = restore(args.snapshot, settings.db_path)
        except (BackupError, OSError, sqlite3.Error) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        print(f"已恢复：{settings.db_path}")
        print(f"原来的库（和它的 -journal、-wal、-shm，如果有）留底在：{aside}")
        return 0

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
