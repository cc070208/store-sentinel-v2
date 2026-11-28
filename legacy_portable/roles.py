"""
人名与工号按角色显示（进阶方向 04）

老师的原话
----------
「由后端按角色决定返回人名还是工号，而不是前端隐藏。」

为什么「前端隐藏」不算数
------------------------
前端隐藏 = 数据已经发到浏览器了，只是 CSS 不显示。
打开开发者工具、或者抓一下 WebSocket 帧，姓名照样能拿到。
所以这里把判断放在**取值函数**里：低权限角色走的代码路径压根不查姓名表，
拿到手的就只有工号，前端想显示也没有东西可显示。

三档角色
--------
| 角色 | 可见范围 | 显示 | 理由 |
|---|---|---|---|
| 店长 store_manager | 本店 | 人名 | 是本店员工，派活要认人 |
| 区域经理 regional   | 多店 | 人名（工号） | 管理需要，但保留工号便于追责 |
| 审计 auditor        | 多店只读 | 仅工号 | 最小必要原则，只看行为不看人 |

姓名从哪来
----------
优先查 `dim_employee_name`（受控表，生产环境由 HR 系统同步）。
查不到且是演示模式时，用**工号派生的稳定假名**（同一工号永远得到同一个名字），
避免演示时满屏 S09-T05 看不出人味儿。假名表会标 `is_demo=1`，
生产接真实名单后按 is_demo 清掉即可，不会和真名混在一起。
"""

from __future__ import annotations

import sqlite3
import zlib
from datetime import datetime
from typing import Iterable

import sentinel_db as db

ROLE_LABELS = {
    "store_manager": "店长（本店）",
    "regional": "区域经理（多店）",
    "auditor": "审计（只读工号）",
    "hq": "总部管理员（全局配置）",
}
# 顺序 = 权限从窄到宽，选择器里也按这个顺序排（店长在最前，避免默认落到高权限）
ROLE_ORDER = ["store_manager", "regional", "auditor", "hq"]
DEFAULT_ROLE = "store_manager"

# 演示姓名素材。只在没有真实名单时使用，且写入 is_demo=1
_SURNAME = "陈林黄张李王吴刘蔡杨许郑谢洪曾廖赖徐周叶苏"
_GIVEN = ["伟", "芳", "娜", "敏", "静", "强", "磊", "洋", "艳", "勇",
          "军", "杰", "娟", "涛", "明", "超", "秀英", "霞", "平", "刚",
          "丽", "鹏", "宇", "婷", "浩", "雪", "斌", "琳", "峰", "梅"]


def can_see_name(role: str) -> bool:
    """审计角色永远看不到姓名 —— 这是权限判断，不是样式开关。"""
    return role in ("store_manager", "regional")


def can_see_all_stores(role: str) -> bool:
    """能切店 = 能看到多家店的经营数据。总部也在此列。"""
    return role in ("regional", "auditor", "hq")


def can_edit_thresholds(role: str) -> bool:
    """
    能不能改算法参数（报警线 / 地板 / α / 基线窗口）。

    为什么单独一个函数，而不是在页面里写 `if role == "hq"`：
        判断一旦散落在多处，就一定会出现"这里拦了、那里忘了"。
        阈值现在有三个入口（侧边栏表单、恢复默认、未来的审批流），
        全部调这个函数，改规则时只改一处。

    为什么店长不能改：阈值是**全店共用的一份配置**（存在 dim_param），
    店长改一下会影响同区域其他门店的报警灵敏度 —— 这不是本店权限范围内的事。
    """
    return role == "hq"


def can_edit_own_store_only(role: str) -> bool:
    """只有一个门店的可见范围（用于侧边栏的锁定提示）。"""
    return not can_see_all_stores(role)


_TABLE_READY = False


def _ensure_table() -> None:
    global _TABLE_READY
    if _TABLE_READY:
        return
    with db.tx() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS dim_employee_name (
              emp_id   TEXT PRIMARY KEY,
              name     TEXT NOT NULL,
              is_demo  INTEGER DEFAULT 0,
              source   TEXT,
              synced_at TEXT
            )
        """)
    _TABLE_READY = True


def _demo_name(emp_id: str) -> str:
    """
    工号 → 稳定假名。用 crc32 而不是内置 hash()：
    hash() 每个进程加盐，重启就换名字，演示时会「同一个人变了名」。
    """
    h = zlib.crc32(emp_id.encode("utf-8"))
    return _SURNAME[h % len(_SURNAME)] + _GIVEN[(h // 7) % len(_GIVEN)]


def seed_demo_names(emp_ids: Iterable[str], overwrite: bool = False) -> int:
    """给还没有姓名的工号补演示姓名，返回新增条数。"""
    _ensure_table()
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    n = 0
    with db.tx() as conn:
        for eid in emp_ids:
            eid = str(eid or "").strip()
            if not eid:
                continue
            if not overwrite:
                if conn.execute("SELECT 1 FROM dim_employee_name WHERE emp_id=?",
                                (eid,)).fetchone():
                    continue
            conn.execute(
                "INSERT INTO dim_employee_name(emp_id, name, is_demo, source, synced_at) "
                "VALUES(?,?,?,?,?) ON CONFLICT(emp_id) DO UPDATE SET "
                "name=excluded.name, is_demo=excluded.is_demo, synced_at=excluded.synced_at",
                (eid, _demo_name(eid), 1, "demo-generator", now),
            )
            n += 1
    return n


def name_of(emp_id: str) -> str:
    """查姓名。**只有拿到姓名的调用方才应该调它**，权限判断在 display() 里。"""
    if not emp_id:
        return ""
    try:
        _ensure_table()
        with db.tx() as conn:
            row = conn.execute(
                "SELECT name, is_demo FROM dim_employee_name WHERE emp_id=?", (emp_id,)
            ).fetchone()
        if row:
            return row["name"]
    except (sqlite3.Error, Exception):
        pass
    return ""


def display(emp_id: str, role: str = DEFAULT_ROLE, fallback: str = "—") -> str:
    """
    按角色决定显示什么。这是**唯一**应该被前端调用的入口。

    审计角色直接返回工号并提前 return，下面的姓名查询根本不会执行 ——
    这就是「前端隐藏」和「后端裁剪」的区别。
    """
    eid = str(emp_id or "").strip()
    if not eid:
        return fallback
    if not can_see_name(role):
        return eid
    nm = name_of(eid)
    if not nm:
        return eid
    return f"{nm}（{eid}）" if role == "regional" else nm


def scope_stores(role: str, all_stores: list[str], current: str) -> list[str]:
    """
    店长只能看本店；其余角色可切店。
    current 为空时，店长落到第一家（演示里就是 S01）。
    """
    if can_see_all_stores(role):
        return list(all_stores)
    return [current] if current in all_stores else list(all_stores[:1])


def role_label(role: str) -> str:
    return ROLE_LABELS.get(role, role)


if __name__ == "__main__":
    print(db.init_db())
    ids = ["S09-T05", "S09-T04", "S01-T01"]
    print("补姓名:", seed_demo_names(ids))
    for r in ROLE_ORDER:
        print(f"{role_label(r):<16} ->", [display(i, r) for i in ids])
