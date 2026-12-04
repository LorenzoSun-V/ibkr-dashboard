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
import fcntl
import hashlib
import io
import json
import os
import re
import shutil
import signal
import sqlite3
import sys
import tempfile
import threading
import time
import zipfile
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from urllib.parse import quote

from . import raw
from .config import ROOT, settings

PREFIX = "ibkr-dashboard-"
DB_NAME = "ibkr.db"
SIDECARS = ("-journal", "-wal", "-shm")  # SQLite 放在数据库旁边的日志文件
STALE_PARTIAL_SECONDS = 3600  # 比这更早、还没写完的快照或临时文件算中断留下的，可以清掉
PARTIAL_SUFFIX = ".ibkr-backup-partial"  # 替换 raw 副本时用的临时文件后缀
PENDING_SUFFIX = ".ibkr-backup-pending"  # 读回失败、待复核的 raw 副本旁边记预期 SHA-256 的文件
PENDING = "pending"
LOCK_NAME = ".backup.lock"
LOCK_TIMEOUT_SECONDS = 600


class BackupError(Exception):
    pass


@dataclass
class Result:
    reached: bool = False
    snapshot: Path | None = None
    removed_snapshots: list[str] = field(default_factory=list)
    copied: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    exported: list[str] = field(default_factory=list)  # 明文 CSV 导出：写好的账户文件夹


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


def _snapshot_state(path: Path) -> str:
    """"complete"：清单列了数据库和校验值，zip 里的数据库和校验值对得上。
    "broken"：确认内容坏了（中断的 zip、清单不对、解压出错、校验值不符）。
    "unreadable"：读文件时出了系统错误（没权限、I/O 错误），文件本身可能是好的，不能当坏的删。

    先把整个文件读进内存再解析：读的那一步出的 OSError 一定是 I/O 问题；之后解析时出的任何错
    都只可能是内容问题。直接让 zipfile 读文件的话，底层 I/O 错误会被它转成 BadZipFile，分不清。"""
    try:
        data = path.read_bytes()
    except OSError:
        return "unreadable"
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            return "complete" if not _zip_problems(zf) else "broken"
    except Exception:  # noqa: BLE001  数据已在内存里，这里的任何错都是内容坏了（BadZipFile、zlib.error……）
        return "broken"


def _rotate(dest: Path, keep: int, now: datetime, result: "Result") -> None:
    """只把完整的快照计入保留份数，最旧的多出来的才删。
    坏掉且超过一小时的半成品清掉；读不了的一律不动，记一条错误。"""
    snapshots = sorted(p for p in dest.iterdir() if p.is_file() and p.name.startswith(PREFIX) and p.suffix == ".zip")
    complete = []
    for p in snapshots:
        state = _snapshot_state(p)
        if state == "complete":
            complete.append(p)
        elif state == "unreadable":
            result.errors.append(f"{p.name} 读不了（权限或 I/O 错误），没有动它，也不算在保留份数里")
        elif now.timestamp() - p.stat().st_mtime > STALE_PARTIAL_SECONDS:
            p.unlink()
            result.removed_snapshots.append(p.name)
    for old in complete[:-keep] if keep > 0 else []:
        old.unlink()
        result.removed_snapshots.append(old.name)


def _publish(staged_db: Path, manifest: dict, dest: Path, stamp: str, keep: int, now: datetime,
             result: "Result") -> Path:
    """在目的地直接用最终名字写一个 zip（不改名、不建文件夹），manifest.json 最后写，写完复核。

    群晖 Cloud Sync 遇到经 SMB 新建的文件夹树会报「同步文件夹不存在」，单个新文件没问题；
    没写完的 zip 没有 manifest.json，verify() 会查出来，轮换时也不算一份。"""
    final = dest / f"{PREFIX}{stamp}.zip"
    with zipfile.ZipFile(final, "x", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.write(staged_db, DB_NAME)
        zf.writestr("manifest.json", json.dumps(manifest, indent=2))
    state = _snapshot_state(final)
    if state == "unreadable":
        # 读回时出了 I/O 错误，内容可能是好的：留着，下次轮换时能读了自然会核对；这次不轮换
        raise BackupError(f"{final.name} 写完读回时出错，先留着待下次复核，这次没有清理旧快照")
    if state == "broken":
        detail = "，".join(verify(final)) or "核对没通过"  # 先取原因再删，删了就读不到了
        final.unlink(missing_ok=True)
        raise BackupError(f"写到 {dest} 的快照是坏的：{detail}")
    _rotate(dest, keep, now, result)
    return final


class _Validity:
    """一次同步里每个文件只解析一次。返回 True（完整）、False（确认坏了或不存在）、None（这次读不了）。"""

    def __init__(self):
        self._seen: dict[Path, str] = {}

    def __call__(self, path: Path | None) -> bool | None:
        if path is None:
            return False
        if path not in self._seen:
            self._seen[path] = raw.check(path)
        state = self._seen[path]
        return None if state in (raw.UNREADABLE, PENDING) else state == raw.OK

    def hold(self, path: Path) -> None:
        """待复核的副本：校验值还没对上，当作这次判断不了——不覆盖、不选来留档，同组整组留着。"""
        self._seen[path] = PENDING

    def unreadable(self) -> list[Path]:
        return sorted(p for p, st in self._seen.items() if st == raw.UNREADABLE)

    def forget(self, path: Path) -> None:
        self._seen.pop(path, None)


def _copy_checked(src: Path, target: Path, *, require_valid: bool, valid: _Validity) -> None:
    """复制到 target。目的地已有文件时，先写到旁边的临时文件、校验通过才替换，原来那份不会先被毁掉。

    替换前当场重新确认目的地那份确实坏了（读得出、内容不完整）；它是好的或者读不了，都不替换。
    判断在不在只认 FileNotFoundError，别的 I/O 错误直接放弃这次复制。"""
    if raw.present(target):
        state = raw.check(target)
        if state != raw.BAD:
            if state == raw.UNREADABLE:
                valid.hold(target)
            raise BackupError("目的地已有这个文件，而且没能确认它是坏的，不替换"
                              + ("（这次读不了）" if state == raw.UNREADABLE else ""))
        tmp = target.with_name(_partial_name(target.name))
        try:
            shutil.copyfile(src, tmp)
            if _sha256(tmp) != _sha256(src):
                raise BackupError("复制后校验值不一致")
            if not raw.is_valid(tmp):
                raise BackupError("复制出来的文件不是完整的报表，不拿它替换")
            os.replace(tmp, target)
        finally:
            tmp.unlink(missing_ok=True)
    else:
        # 先把预期校验值写进待复核标记，成功了才建正式文件：之后无论读回失败、NAS 断线还是被中断，
        # 目的地都不会出现一个没标记、没核对过的 XML（下次同步会先拿标记复核它）
        marker = _pending_marker(target)
        expected = _sha256(src)
        try:
            marker.write_text(expected, encoding="ascii")
        except OSError as exc:
            marker.unlink(missing_ok=True)
            raise BackupError(f"写不了待复核标记（{exc}），这次没有复制") from None
        try:
            shutil.copyfile(src, target)
        except OSError:
            target.unlink(missing_ok=True)  # 没写完的新文件：源文件还在本机，删了不丢东西；删不掉的留给标记复核
            raise
        try:
            ok = _sha256(target) == expected
        except OSError as exc:
            valid.hold(target)  # 读回出错，不能确认内容：留着，标记也留着，下次再核对
            raise BackupError(f"复制完读回时出错（{exc}），先留着待下次复核") from None
        if not ok:
            target.unlink(missing_ok=True)
            marker.unlink(missing_ok=True)
            raise BackupError("复制后校验值不一致")
        try:
            marker.unlink()
        except OSError:
            pass  # 内容已经核对过；标记删不掉也没关系，下次复核对上了会再删
    valid.forget(target)


def _pending_marker(target: Path) -> Path:
    return target.with_name(f".{target.name}{PENDING_SUFFIX}")


def _resolve_pending(dest: Path, valid: "_Validity", result: "Result") -> None:
    """上次读回失败留下的副本，先和记下的预期校验值比：
    对上了就去掉标记、正常参与；对不上（内容不对）就删掉，本机还有的会重新复制；
    这次还是读不了，就继续当待复核，不覆盖、不选来留档、同组整组留着。"""
    for marker in sorted(dest.iterdir()):
        name = marker.name
        if not (name.startswith(".") and name.endswith(PENDING_SUFFIX)):
            continue
        target_name = name[1:-len(PENDING_SUFFIX)]
        if raw.parse_name(target_name) is None:
            continue
        target = dest / target_name
        try:
            gone = not raw.present(target)
        except OSError as exc:
            valid.hold(target)
            result.errors.append(f"raw/{target_name} 还在待复核，这次查不了它在不在（{exc}），标记留着，同月整组不清理")
            continue
        if gone:
            marker.unlink(missing_ok=True)
            continue
        try:
            expected = marker.read_text(encoding="ascii").strip()
            got = _sha256(target)
        except (OSError, UnicodeDecodeError) as exc:
            valid.hold(target)
            result.errors.append(f"raw/{target_name} 还在待复核，这次读不了（{exc}），它所在的那个月整组不清理")
            continue
        if not re.fullmatch(r"[0-9a-f]{64}", expected):
            valid.hold(target)
            result.errors.append(f"raw/{target_name} 的待复核记录坏了，没有动它，请手动核对后删掉 {name}")
            continue
        if got == expected:
            marker.unlink()
            valid.forget(target)
        else:
            target.unlink()
            marker.unlink()
            valid.forget(target)
            result.errors.append(f"raw/{target_name} 复核时校验值对不上，已删掉这份，本机还有的话会重新复制")


def _partial_name(name: str) -> str:
    return f".{name}{PARTIAL_SUFFIX}"


def _clean_partials(dest: Path, now: datetime) -> None:
    """只清程序自己建的临时文件（.日期_时间_QueryID.xml.ibkr-backup-partial），而且要超过一小时，
    别的以点开头的文件一律不动。"""
    for p in dest.iterdir():
        name = p.name
        if not (name.startswith(".") and name.endswith(PARTIAL_SUFFIX)):
            continue
        if raw.parse_name(name[1:-len(PARTIAL_SUFFIX)]) is None or not p.is_file():
            continue
        if now.timestamp() - p.stat().st_mtime > STALE_PARTIAL_SECONDS:
            p.unlink(missing_ok=True)


def sync_raw(local: Path, dest: Path, today: date | datetime, result: Result) -> None:
    """把该留的 XML 复制到 dest，再只按 dest 里文件本身的情况清理 dest。

    - 目的地那份是完整的报表，就不再动它，本机同名文件变了（比如被截断）也不覆盖。
    - 目的地那份不完整而本机的完整，才替换，而且先校验新副本再替换。
    - 清理时每组（月份 + Query）要留的那份必须是目的地里读得出的完整报表；一份都没有就整组不删。
    - 读文件时出系统错误（没权限、I/O 错误）的，不当坏文件处理：不覆盖、不删，它所在的那组整组留着，记一条错误。
    - 复制完读回失败的副本旁边记着预期校验值，对上之前不覆盖、不选来留档、同组整组留着。
    - 只要这次有一份没复制成功，就不删任何东西。
    """
    now = today if isinstance(today, datetime) else datetime.combine(today, datetime.min.time())
    today = now.date()
    dest.mkdir(exist_ok=True)
    _clean_partials(dest, now)
    valid = _Validity()
    _resolve_pending(dest, valid, result)
    mine, theirs = raw.xml_files(local), raw.xml_files(dest)

    def either(name: str) -> bool | None:
        states = (valid(theirs.get(name)), valid(mine.get(name)))
        return True if True in states else None if None in states else False

    # 两边合起来看该留哪些：本机清掉的、目的地还有的早期副本照样算数，不会反复复制又删除
    wanted = raw.plan(set(mine) | set(theirs), today, either)
    failed = False
    for name in sorted(wanted & set(mine)):
        there = theirs.get(name)
        if there is not None and valid(there) is not False:
            continue  # 目的地那份是好的，或者这次读不了：都不动它
        if there is not None and not valid(mine[name]):
            continue  # 本机这份也不比它强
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
    for path in valid.unreadable():
        result.errors.append(f"raw/{path.name} 读不了（权限或 I/O 错误），没有动它，它所在的那个月这次整组不清理"
                             if path.parent == dest else f"本机 {path} 读不了（权限或 I/O 错误），这次没有复制")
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


@contextmanager
def exclusive(data_dir: Path, timeout: float | None = None):
    """同一份数据同时只跑一个备份、恢复或 raw 清理。锁文件在本机数据目录里（不放 NAS 上，
    SMB 上的文件锁不可靠）；定时和手动的重叠时，后来的那个等前一个做完再开始。"""
    timeout = LOCK_TIMEOUT_SECONDS if timeout is None else timeout
    data_dir.mkdir(parents=True, exist_ok=True)
    fh = open(data_dir / LOCK_NAME, "a+")
    try:
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise BackupError(f"另一次备份、恢复或清理还在进行（等了 {timeout:g} 秒），这次不做") from None
                time.sleep(0.1)
        yield
    finally:
        fh.close()  # 关闭就释放锁


def run(dests: list[Path], *, keep: int, now: datetime | None = None,
        db_path: Path | None = None, raw_dir: Path | None = None,
        lock_timeout: float | None = None, export_dirs: list[Path] = (), export_keep: int = 30) -> dict[str, Result]:
    """先在本机临时文件夹做好并检查数据库快照，再分别写到每个目的地。一个目的地出任何错都不影响别的。
    整个过程拿着数据目录的锁，和别的备份、恢复、raw 清理串行。

    给了 export_dirs 时，所有目的地都写完后，再用同一份检查过的副本导出明文 CSV（见 app.export）。
    导出的结果记在以导出目录为键的 Result 里（exported、errors），出错不影响已经写好的快照。"""
    db_path = db_path or settings.db_path
    with exclusive(db_path.parent, lock_timeout):
        return _run(dests, keep=keep, now=now or datetime.now(), db_path=db_path, raw_dir=raw_dir or settings.raw_dir,
                    export_dirs=list(export_dirs), export_keep=export_keep)


def default_export_dirs(dests: list[Path]) -> list[Path]:
    """.env 没写 EXPORT_DIRS 时：项目目录以外的每个备份目的地（NAS）下的 export/。本机 backups/ 不导出。"""
    if settings.export_dirs is not None:
        return settings.export_dirs
    return [d / "export" for d in dests if not d.resolve().is_relative_to(ROOT)]


def _run(dests: list[Path], *, keep: int, now: datetime, db_path: Path, raw_dir: Path,
         export_dirs: list[Path] = (), export_keep: int = 30) -> dict[str, Result]:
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
            except Exception as exc:  # noqa: BLE001
                res.errors.append(str(exc) if isinstance(exc, BackupError) else f"{dest} 打不开：{exc}")
                continue
            res.reached = True
            # 一个目的地里出任何错（包括意料之外的，比如坏包解压时的 zlib.error）都只记在这个目的地
            try:
                res.snapshot = _publish(staged, manifest, dest, stamp, keep, now, res)
            except Exception as exc:  # noqa: BLE001
                res.errors.append(f"数据库快照：{type(exc).__name__}: {exc}")
            try:
                sync_raw(raw_dir, dest / "raw", now, res)
            except Exception as exc:  # noqa: BLE001
                res.errors.append(f"raw：{type(exc).__name__}: {exc}")
        if export_dirs:
            _export(staged, raw_dir, export_dirs, now, export_keep, results)
    return results


def _export(staged: Path, raw_dir: Path, export_dirs: list[Path], now: datetime, keep: int,
            results: dict[str, Result]) -> None:
    from . import export

    try:
        out = export.export_all(staged, raw_dir, export_dirs, today=now.date().isoformat(), keep=keep,
                                aliases=settings.aliases)
    except Exception as exc:  # noqa: BLE001 - 导出出任何错都不能连累备份
        out = {str(d): {"*": exc} for d in export_dirs}
    for dest, accounts in out.items():
        res = results.setdefault(f"{dest}（CSV 导出）", Result())
        for acct, r in accounts.items():
            if isinstance(r, Exception):
                res.errors.append(f"CSV 导出 {acct}：{type(r).__name__}: {r}")
            else:
                res.exported.append(str(r))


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


def _zip_problems(zf: zipfile.ZipFile) -> list[str]:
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


def verify(path: Path) -> list[str]:
    """按 manifest.json 核对快照 zip；返回空列表表示没问题。"""
    try:
        data = path.read_bytes()
    except OSError as exc:
        return [f"读不了：{exc}"]
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            return _zip_problems(zf)
    except Exception as exc:  # noqa: BLE001  内容坏了：BadZipFile、zlib.error、清单格式不对……
        return [f"不是完整的快照：{type(exc).__name__}: {exc}"]


def _check_db(path: Path) -> None:
    conn = sqlite3.connect(_readonly_uri(path), uri=True)
    try:
        result = conn.execute("PRAGMA integrity_check").fetchone()[0]
        has_tables = conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' LIMIT 1").fetchone() is not None
    except sqlite3.DatabaseError as exc:
        raise BackupError(f"解出的 {DB_NAME} 打不开：{exc}") from None
    finally:
        conn.close()
    if result != "ok":
        raise BackupError(f"解出的 {DB_NAME} 完整性检查没通过：{result}")
    if not has_tables:
        raise BackupError(f"解出的 {DB_NAME} 里没有任何表（可能是旧版从带 # 的路径备份出的空库），不能用来恢复")


def unpack(snapshot: Path, into: Path) -> Path:
    """核对后把快照里的 ibkr.db 解到一个新的空文件夹，返回解出的数据库路径。

    快照只读一次：核对和解包用的是内存里同一份内容，核对完以后文件被换掉也不影响；
    写出来的数据库再和清单里的校验值比一遍。"""
    if raw.present(into) and any(into.iterdir()):
        raise BackupError(f"{into} 不是空文件夹")
    try:
        data = snapshot.read_bytes()
    except OSError as exc:
        raise BackupError(f"{snapshot} 读不了：{exc}") from None
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            problems = _zip_problems(zf)
            if problems:
                raise BackupError(f"{snapshot}：{'，'.join(problems)}")
            digest = _manifest_files(zf)[DB_NAME]
            body = zf.read(DB_NAME)
    except BackupError:
        raise
    except Exception as exc:  # noqa: BLE001  内容坏了
        raise BackupError(f"{snapshot}：不是完整的快照：{type(exc).__name__}: {exc}") from None
    into.mkdir(parents=True, exist_ok=True)
    out = into / DB_NAME
    out.write_bytes(body)
    if _sha256(out) != digest:
        out.unlink(missing_ok=True)
        raise BackupError(f"解出的 {DB_NAME} 和清单的校验值对不上")
    _check_db(out)
    return out


class RestoreError(BackupError):
    """换库没完成。aside 是旧库留底的位置（可能已经挪回去了），message 里写了现在的状态和该怎么做。"""

    def __init__(self, message: str, aside: Path):
        super().__init__(message)
        self.aside = aside


def restore(snapshot: Path, db_path: Path, now: datetime | None = None,
            lock_timeout: float | None = None) -> Path:
    """用快照替换 db_path。先停掉服务再用。

    旧数据库连同旁边的 -journal、-wal、-shm 一起改名留底：只换主库的话，旧库崩溃时留下的
    -journal 会在第一次打开时被 SQLite 当成要回滚的日志，写进恢复出来的库里。
    换的过程中任何一步出错，都把已经挪走的文件挪回原位；挪不回去时，错误里写明留底在哪、怎么手动放回。
    返回留底文件的前缀路径（旧库是这个路径本身，日志文件在它后面加同样的后缀）。"""
    with exclusive(db_path.parent, lock_timeout):
        return _restore(snapshot, db_path, now or datetime.now())


def _restore(snapshot: Path, db_path: Path, now: datetime) -> Path:
    stamp = now.strftime("%Y%m%d-%H%M%S")
    aside = db_path.with_name(f"{db_path.name}.before-restore-{stamp}")
    if any(raw.present(Path(f"{aside}{suffix}")) for suffix in ("", *SIDECARS)):
        raise BackupError(f"{aside} 已经存在")
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".restore-", dir=db_path.parent) as tmp:
        fresh = unpack(snapshot, Path(tmp))  # 读一次快照，核对校验值、完整性和非空后才解出
        with _hold_sigint():
            _swap(db_path, fresh, aside)
    return aside


@contextmanager
def _hold_sigint():
    """换库那几步改名期间先不理 Ctrl+C，做完（或回滚完）再说，免得停在旧库挪走、新库没放上的中间状态。"""
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    pressed = []
    previous = signal.signal(signal.SIGINT, lambda *_: pressed.append(True))
    try:
        yield
    finally:
        signal.signal(signal.SIGINT, previous)
        if pressed:
            print("收到 Ctrl+C：换库的几步已经做完或已回滚，没有停在中间", file=sys.stderr)


def _swap(db_path: Path, fresh: Path, aside: Path) -> None:
    """旧库和日志文件挪到留底的名字，换上新库。任何一步出错或被中断都回滚。"""
    moved: list[tuple[Path, Path]] = []
    placed = False
    try:
        for suffix in ("", *SIDECARS):
            old = Path(f"{db_path}{suffix}")
            if raw.present(old):
                target = Path(f"{aside}{suffix}")
                os.replace(old, target)
                moved.append((old, target))
        os.replace(fresh, db_path)
        placed = True
        _check_db(db_path)
    except BaseException as exc:  # 包括 KeyboardInterrupt、SystemExit：任何中断都要回滚
        _undo_restore(db_path, moved, placed, aside, exc)


def _describe(exc: BaseException) -> str:
    if isinstance(exc, KeyboardInterrupt):
        return "被中断"
    return f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__


def _undo_restore(db_path: Path, moved: list[tuple[Path, Path]], placed: bool, aside: Path, cause: Exception):
    """把换库前挪走的文件放回原位。放不回去的，告诉用户留底在哪、怎么手动放回。"""
    stuck = []
    if placed:
        try:
            os.replace(db_path, db_path.with_name(f"{aside.name}.restored-but-failed"))
        except OSError:
            pass
    for original, target in reversed(moved):
        try:
            if raw.present(original):
                raise OSError(f"{original} 已经有文件")
            os.replace(target, original)
        except OSError as exc:
            stuck.append((original, target, exc))
    if not stuck:
        raise RestoreError(f"换库没成功（{_describe(cause)}），原来的库和日志文件都已放回 {db_path}，什么都没变",
                           aside) from cause
    lines = [f"换库没成功（{_describe(cause)}），而且有文件没能放回原位。现在 {db_path} 可能不存在，"
             f"不要启动服务（它会在那里新建一个空库）。原来的文件留底在："]
    for original, target, exc in stuck:
        lines.append(f"  {target}  →  应该放回 {original}（{exc}）")
    lines.append("请手动把它们改回原来的名字（比如 mv 留底文件 原文件名），确认后再启动服务")
    raise RestoreError("\n".join(lines), aside) from cause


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
        dests = args.to or settings.backup_dirs
        results = run(dests, keep=args.keep, export_dirs=default_export_dirs(dests), export_keep=settings.export_keep)
    except (BackupError, OSError, sqlite3.Error) as exc:
        print(f"{stamp} error: 做不了数据库快照：{exc}", file=sys.stderr)
        return 1
    failed = False
    for dest, res in results.items():
        if res.snapshot:
            print(f"{stamp} 快照已写入：{res.snapshot}")
        if res.reached:
            print(f"{stamp} {dest}/raw：新复制 {len(res.copied)} 个，按规则清理 {len(res.removed)} 个")
        for folder in res.exported:
            print(f"{stamp} CSV 已导出：{folder}")
        for err in res.errors:
            failed = True
            print(f"{stamp} error: {dest}：{err}", file=sys.stderr)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
