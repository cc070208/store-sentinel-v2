"""幂等迁移：新增系统管理员账号 sysadmin@local。

为什么要单独脚本：线上 dim_employee 是已有数据的表，不能靠重建表加人。
本脚本重复执行安全：账号已存在就补角色/状态，不覆盖已有密码。

职责边界（和总经理 hq 分开）：
  hq      业务侧 —— 复核关单、阈值审批、跨店比较，不碰系统配置
  sysadmin 技术侧 —— 数据体检、飞书通道、系统配置，不做业务决定

用法：python migrate_sysadmin.py
"""
from __future__ import annotations

import os
import sqlite3
import sys
from pathlib import Path

DB = Path(os.getenv("SENTINEL_DB_PATH") or Path(__file__).parent / "data" / "sentinel.db")
EMAIL = "sysadmin@local"
PASSWORD = os.getenv("SENTINEL_INIT_PASSWORD") or "Sentinel@2026"

sys.path.insert(0, str(Path(__file__).parent))
from backend.auth import hash_password  # noqa: E402


def main() -> None:
    if not DB.exists():
        print(f"数据库不存在，跳过：{DB}")
        return
    conn = sqlite3.connect(str(DB))
    row = conn.execute(
        "SELECT email, role, active, password_hash FROM dim_employee WHERE email=?",
        (EMAIL,)).fetchone()
    if row is None:
        conn.execute(
            "INSERT INTO dim_employee(email,name,role,store_id,active,password_hash) "
            "VALUES(?,?,?,?,?,?)",
            (EMAIL, "系统管理员", "sysadmin", None, 1, hash_password(PASSWORD)))
        print(f"已新增 {EMAIL}（初始密码与现有演示账号一致）")
    else:
        # 已存在只纠正角色/启用状态，绝不覆盖密码：
        # 用户可能已经改过密码，覆盖会让他的账号突然登不进去。
        conn.execute(
            "UPDATE dim_employee SET role='sysadmin', active=1 WHERE email=?", (EMAIL,))
        print(f"{EMAIL} 已存在，已确保角色为 sysadmin、状态启用（密码未改动）")
    conn.commit()
    print("当前账号：")
    for r in conn.execute(
            "SELECT email, role FROM dim_employee ORDER BY role, email").fetchall():
        print("  ", r[0], r[1])
    conn.close()


if __name__ == "__main__":
    main()
