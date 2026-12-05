"""给 t_feishu_message 补 channel_ref 列（多群路由用）。

为什么需要：webhook 通道拿不到 chat_id，撤销指派时只能靠"上次发到哪个群"
把覆盖声明送回原群。没有这一列，覆盖卡会发到默认群，别的群还停留在旧卡上。

可重复执行：已存在就跳过。
"""
from __future__ import annotations

from sqlalchemy import inspect, text

from shared.database import engine


def main() -> None:
    insp = inspect(engine)
    if "t_feishu_message" not in insp.get_table_names():
        print("表 t_feishu_message 不存在，跳过（首次 init_db 会自动建表）")
        return
    cols = {c["name"] for c in insp.get_columns("t_feishu_message")}
    if "channel_ref" in cols:
        print("channel_ref 已存在，无需迁移")
        return
    with engine.begin() as conn:
        conn.execute(text("ALTER TABLE t_feishu_message ADD COLUMN channel_ref VARCHAR(64)"))
    print("已新增列 t_feishu_message.channel_ref")


if __name__ == "__main__":
    main()
