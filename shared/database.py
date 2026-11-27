"""SQLAlchemy + SQLite 基础设施：连接、PRAGMA、建表、依赖。"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Iterator

from dotenv import load_dotenv
from sqlalchemy import create_engine, event, func, select, text
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")

DATA_DIR = ROOT / "data"
DATA_DIR.mkdir(parents=True, exist_ok=True)


def _resolve_url(url: str) -> str:
    """把 sqlite 相对路径按项目根目录展开，避免不同 cwd 各建一个库。"""
    prefix = "sqlite:///"
    if not url.startswith(prefix):
        return url
    raw = url[len(prefix):]
    if raw in ("", ":memory:") or raw.startswith("file:"):
        return url
    p = Path(raw)
    if not p.is_absolute():
        p = (ROOT / raw).resolve()
    p.parent.mkdir(parents=True, exist_ok=True)
    return f"{prefix}{p.as_posix()}"


DATABASE_URL = _resolve_url(
    os.getenv("DATABASE_URL") or f"sqlite:///{(DATA_DIR / 'sentinel.db').as_posix()}"
)
IS_SQLITE = DATABASE_URL.startswith("sqlite")

# check_same_thread=False：FastAPI 的同步端点跑在线程池，连接会跨线程复用
engine = create_engine(
    DATABASE_URL,
    connect_args={"check_same_thread": False} if IS_SQLITE else {},
    pool_pre_ping=True,
    future=True,
)


@event.listens_for(engine, "connect")
def _set_sqlite_pragma(dbapi_conn, _record) -> None:
    """每条新连接都要设：PRAGMA 是连接级的，不是库级的。"""
    if not IS_SQLITE:
        return
    cur = dbapi_conn.cursor()
    try:
        cur.execute("PRAGMA journal_mode=WAL")
        cur.execute("PRAGMA synchronous=NORMAL")
        cur.execute("PRAGMA foreign_keys=ON")
        cur.execute("PRAGMA busy_timeout=8000")
    finally:
        cur.close()


SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False, class_=Session)


class Base(DeclarativeBase):
    pass


def _add_missing_columns() -> None:
    """create_all 只建表、不改表。老库升级时把新增列补上。"""
    wanted = {
        "fact_approval": {
            "param_key": "TEXT", "new_value": "REAL",
            "store_id": "TEXT", "applied_at": "TEXT",
        },
        # 多人指派：owner 仍是主责，owner_team 存 JSON 数组（首位=主责）
        "t_disposition": {"owner_team": "TEXT"},
    }
    with engine.begin() as conn:
        for table, cols in wanted.items():
            exists = conn.execute(
                text("SELECT name FROM sqlite_master WHERE type='table' AND name=:t"),
                {"t": table}).scalar()
            if not exists:
                continue
            have = {r[1] for r in conn.exec_driver_sql(f'PRAGMA table_info("{table}")')}
            for col, decl in cols.items():
                if col not in have:
                    conn.exec_driver_sql(f'ALTER TABLE "{table}" ADD COLUMN {col} {decl}')


def _seed_employees() -> None:
    """身份表为空时给一套能演示的角色。上线换成 SSO 同步。"""
    from shared.models import Employee

    rows = [
        ("hq@local", "总部管理员", "hq", None),
        ("region@local", "区域经理", "regional", None),
        ("audit@local", "审计", "auditor", None),
        ("s01@local", "S01 店长", "store_manager", "S01"),
        ("s03@local", "S03 店长", "store_manager", "S03"),
    ]
    with SessionLocal() as db:
        if db.scalar(select(func.count()).select_from(Employee)):
            return
        db.add_all([Employee(email=e, name=n, role=r, store_id=s, active=1)
                    for e, n, r, s in rows])
        db.commit()


def init_db() -> int:
    """建表 → 补列 → 播身份。模型在 shared.models 里，延迟导入避免循环依赖。"""
    import shared.models  # noqa: F401  注册所有表到 Base.metadata

    Base.metadata.create_all(bind=engine)
    _add_missing_columns()
    _seed_employees()
    with engine.begin() as conn:
        conn.execute(text('DROP TABLE IF EXISTS "anomalies"'))   # 阶段一脚手架表
    return 0


def get_db() -> Iterator[Session]:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def pragma_status() -> dict:
    if not IS_SQLITE:
        return {"engine": "non-sqlite"}
    with engine.connect() as conn:
        return {
            "journal_mode": str(conn.execute(text("PRAGMA journal_mode")).scalar()).lower(),
            "synchronous": int(conn.execute(text("PRAGMA synchronous")).scalar()),
            "foreign_keys": int(conn.execute(text("PRAGMA foreign_keys")).scalar()),
            "busy_timeout": int(conn.execute(text("PRAGMA busy_timeout")).scalar()),
        }


def log_access(email: str, source: str, role: str, store_id: str,
               path: str, method: str, status: int, ip: str = "") -> None:
    """写一条访问审计。

    刻意不接受 Session：中间件里拿不到依赖注入的会话，而且审计必须独立短事务。
    任何异常都在这里吞掉 —— 审计写失败不能把用户的请求也带崩。
    """
    from datetime import datetime

    try:
        with engine.begin() as conn:
            conn.execute(
                text("INSERT INTO t_access_log(at,email,source,role,store_id,path,method,status,ip) "
                     "VALUES(:at,:e,:s,:r,:st,:p,:m,:code,:ip)"),
                {"at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                 "e": (email or "")[:64], "s": (source or "")[:16], "r": (role or "")[:24],
                 "st": (store_id or "")[:16], "p": (path or "")[:96],
                 "m": (method or "")[:8], "code": int(status), "ip": (ip or "")[:64]})
    except Exception:
        pass
