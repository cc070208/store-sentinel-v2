"""初始化登录凭据（幂等，可反复执行）。

做三件事：
1. 给 dim_employee 补 password_hash 列（SQLite 用 ALTER TABLE，老库也能升）
2. 给还没有密码的账号设初始密码
3. 打印一张"谁可以登录"的清单，方便确认没有漏账号

用法：
    python migrate_auth.py                      # 用默认密码
    INIT_PASSWORD='xxx' python migrate_auth.py  # 指定初始密码
    python migrate_auth.py --reset  # 重置所有人的密码为初始密码（忘记密码时用）

为什么要有这个脚本而不是在应用启动时自动建：
    给账号批量设密码是个**写操作**，不该在每次重启时偷偷发生。
    跑一次、看清楚、确认，比"启动时顺手改库"安全。
"""
from __future__ import annotations

import argparse
import os
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "backend"))

DB = ROOT / "data" / "sentinel.db"
DEFAULT_PASSWORD = (os.getenv("INIT_PASSWORD") or "Sentinel@2026").strip()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=str(DB))
    ap.add_argument("--reset", action="store_true",
                    help="把所有人的密码重置为初始密码")
    args = ap.parse_args()

    db = Path(args.db)
    if not db.exists():
        print(f"❌ 数据库不存在：{db}")
        return 1

    from auth import hash_password        # backend/auth.py

    conn = sqlite3.connect(db)
    cur = conn.cursor()

    cols = [r[1] for r in cur.execute("PRAGMA table_info(dim_employee)")]
    if "password_hash" not in cols:
        cur.execute("ALTER TABLE dim_employee ADD COLUMN password_hash VARCHAR(255)")
        conn.commit()
        print("✅ 已加列 dim_employee.password_hash")
    else:
        print("· 列 password_hash 已存在，跳过")

    rows = list(cur.execute(
        "SELECT email, name, role, active, password_hash FROM dim_employee ORDER BY role, email"))
    if not rows:
        print("❌ dim_employee 为空，先跑 migrate_business.py 建种子数据")
        return 1

    changed: set[str] = set()
    for email, name, role, active, pwd in rows:
        if pwd and not args.reset:
            continue
        cur.execute("UPDATE dim_employee SET password_hash = ? WHERE email = ?",
                    (hash_password(DEFAULT_PASSWORD), email))
        changed.add(email)
    conn.commit()

    print(f"✅ 设置/重置密码 {len(changed)} 个账号"
          + ("" if changed else "（都已有密码，未改动）"))

    print("\n可登录账号：")
    print(f"  {'邮箱':<22s} {'姓名':<12s} {'角色':<16s} 密码")
    for email, name, role, active, pwd in cur.execute(
            "SELECT email, name, role, active, password_hash FROM dim_employee ORDER BY role, email"):
        state = "" if active else "  ← 已停用，不能登录"
        shown = "（本次已设）" if email in changed else "（原有）"
        print(f"  {email:<22s} {name or '':<12s} {role:<16s} {shown}{state}")

    print(f"\n初始密码：{DEFAULT_PASSWORD}")
    print("⚠️  上线前务必逐个改成真实密码：容器内执行 "
          "`python migrate_auth.py --reset` 前先改 INIT_PASSWORD")
    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
