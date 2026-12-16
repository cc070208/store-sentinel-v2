"""数据体量治理（选项2的分母部分）：旧备份归档 + WAL 回收 + 访问日志保留期。

为什么需要：data/sentinel.db 本身才 2~3MB，体量主要是"历次改库手动留的 .bak"
加 WAL 文件。不治理就会看起来"数据库一直变大"。

做什么（幂等，可重复执行）：
  1) 旧备份归档：data/sentinel.db.bak* 只留最新 1 份，其余移到项目外的归档目录
     （默认 ../sentinel-data-archive，不删除，想回滚还能拿回来）
  2) WAL checkpoint(TRUNCATE) + VACUUM：把 -wal 收回到主库并压实
  3) t_access_log 保留 30 天：更早的访问记录删除（审计只需要最近窗口）
  4) t_disposition / t_anomaly_log / 事实表永远不删 —— 删了就没法追溯

建议在服务停止时跑（SQLite VACUUM 需要独占）；
运行：python cleanup_data.py
"""
from __future__ import annotations

import shutil
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
DB = DATA / "sentinel.db"
ARCHIVE = ROOT.parent / "sentinel-data-archive"
ACCESS_DAYS = 30


def _size(p: Path) -> int:
    return p.stat().st_size if p.exists() else 0


def _mb(n: int) -> str:
    return f"{n / 1024 / 1024:.1f}MB"


def archive_old_backups() -> list[str]:
    """只留最新 1 份备份，其余移到项目外（不删除）。"""
    if not DATA.exists():
        return []
    baks = sorted(DATA.glob("sentinel.db.bak*"), key=lambda p: p.stat().st_mtime,
                  reverse=True)
    if len(baks) <= 1:
        return []
    ARCHIVE.mkdir(parents=True, exist_ok=True)
    moved = []
    for p in baks[1:]:
        dst = ARCHIVE / p.name
        # 同名冲突时加时间戳，避免覆盖已有归档
        if dst.exists():
            stem = dst.name + "." + datetime.now().strftime("%H%M%S")
            dst = ARCHIVE / stem
        shutil.move(str(p), str(dst))
        moved.append(f"{p.name} -> {dst}")
    return moved


def cleanup_db() -> dict:
    if not DB.exists():
        print(f"数据库不存在，跳过：{DB}")
        return {}
    conn = sqlite3.connect(str(DB), isolation_level=None)
    try:
        # 1) 访问日志保留期（30 天）
        cutoff = (datetime.now() - timedelta(days=ACCESS_DAYS)).strftime(
            "%Y-%m-%d %H:%M:%S")
        before = conn.execute("SELECT COUNT(*) FROM t_access_log").fetchone()[0]
        conn.execute("DELETE FROM t_access_log WHERE at < ?", (cutoff,))
        after = conn.execute("SELECT COUNT(*) FROM t_access_log").fetchone()[0]
        deleted_logs = before - after

        # 2) WAL 收回主库（TRUNCATE 会把 -wal 文件截为 0）
        ck = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()

        # 3) 压实主库（VACUUM 不能在事务内、需要独占）
        conn.execute("VACUUM")
        return {"access_before": before, "access_after": after,
                "access_deleted": deleted_logs, "checkpoint": ck}
    finally:
        conn.close()


def main() -> None:
    before_db = _size(DB)
    before_wal = _size(DATA / "sentinel.db-wal")
    before_all = sum(_size(p) for p in DATA.iterdir() if p.is_file())

    moved = archive_old_backups()
    for m in moved:
        print("归档备份:", m)

    res = cleanup_db()
    if res:
        print(f"访问日志：{res['access_before']} → {res['access_after']} 行"
              f"（删除早于 {ACCESS_DAYS} 天的 {res['access_deleted']} 行）")
        print("WAL checkpoint:", res["checkpoint"])

    after_db = _size(DB)
    after_wal = _size(DATA / "sentinel.db-wal")
    after_all = sum(_size(p) for p in DATA.iterdir() if p.is_file())
    print(f"主库 {_mb(before_db)} → {_mb(after_db)}　"
          f"WAL {_mb(before_wal)} → {_mb(after_wal)}　"
          f"data 目录文件合计 {_mb(before_all)} → {_mb(after_all)}")
    if ARCHIVE.exists():
        print(f"归档目录：{ARCHIVE}")


if __name__ == "__main__":
    main()
