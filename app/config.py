"""从 .env 读取配置。"""
import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")


def _parse_aliases(raw: str) -> dict[str, str]:
    aliases = {}
    for item in raw.split(","):
        if ":" in item:
            acct, name = item.split(":", 1)
            aliases[acct.strip()] = name.strip()
    return aliases


@dataclass
class Settings:
    token: str = os.getenv("IBKR_FLEX_TOKEN", "").strip()
    query_ids: list[str] = field(default_factory=lambda: [
        q.strip() for q in os.getenv("IBKR_FLEX_QUERY_ID", "").split(",") if q.strip()
    ])
    display_currency: str = os.getenv("DISPLAY_CURRENCY", "USD").strip().upper() or "USD"
    aliases: dict[str, str] = field(default_factory=lambda: _parse_aliases(os.getenv("ACCOUNT_ALIASES", "")))
    auto_fetch_time: str = os.getenv("AUTO_FETCH_TIME", "").strip()
    db_path: Path = ROOT / os.getenv("DB_PATH", "data/ibkr.db")
    raw_dir: Path = ROOT / "data" / "raw"
    host: str = os.getenv("HOST", "127.0.0.1")
    port: int = int(os.getenv("PORT", "8000"))
    demo_mode: bool = os.getenv("DEMO_MODE") == "1"
    # 备份目的地，逗号分隔；相对路径相对项目目录。每个目的地放数据库快照 zip 和 raw/ 文件夹
    backup_dirs: list[Path] = field(default_factory=lambda: [
        ROOT / d.strip() for d in os.getenv("BACKUP_DIRS", "backups").split(",") if d.strip()
    ])
    backup_keep: int = int(os.getenv("BACKUP_KEEP", "60") or "60")
    # 备份后导出明文 CSV 的目录，逗号分隔。不写时：每个项目目录以外的备份目的地（NAS）下的 export/；
    # 写成空（EXPORT_DIRS=）就不导出
    export_dirs: list[Path] | None = field(default_factory=lambda: None if os.getenv("EXPORT_DIRS") is None else [
        ROOT / d.strip() for d in os.getenv("EXPORT_DIRS", "").split(",") if d.strip()
    ])
    export_keep: int = int(os.getenv("EXPORT_KEEP", "30") or "30")  # 按日期/ 里保留几天
    # 1：每次拉取成功后按规则清理 data/raw（最近 30 天全留，更早的每个 Query 每月留最早一份完整的报表）
    raw_prune_after_fetch: bool = os.getenv("RAW_PRUNE_AFTER_FETCH") == "1"


settings = Settings()
