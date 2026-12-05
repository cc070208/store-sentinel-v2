"""定时推送：每日晨报、超时催办、高危补发。

为什么手写线程而不是 APScheduler：
- 只有三个固定节奏，部署是单进程（uvicorn --workers 1），多一个依赖不划算；
- 状态落 `data/jobs_state.json`，重启不会重复发，也不会因为一次异常把服务带崩；
- 所有任务都在后台线程里跑，失败只写日志 —— 推送挂了，Web 必须照常可用。

时间口径用本机时间（服务器设 Asia/Shanghai），不做时区换算：
门店在国内，跨时区反而让"早上 8:30"变成需要解释的概念。
"""
from __future__ import annotations

import json
import os
import threading
from datetime import datetime, timedelta
from pathlib import Path

from backend import feishu_service as fs

_STATE = Path(__file__).resolve().parent.parent / "data" / "jobs_state.json"
_lock = threading.Lock()
_started = False


def _load() -> dict:
    try:
        return json.loads(_STATE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _save(state: dict) -> None:
    try:
        _STATE.parent.mkdir(parents=True, exist_ok=True)
        _STATE.write_text(json.dumps(state, ensure_ascii=False, indent=1),
                          encoding="utf-8")
    except Exception as exc:
        print(f"[jobs] 状态写入失败：{exc}", flush=True)


def _flag(name: str, default: str = "true") -> bool:
    return (os.getenv(name) or default).strip().lower() not in ("0", "false", "no")


def _push_stores() -> list[str]:
    """本次接管的门店：白名单 ∩ 已绑定群，再 ∩ 库里真实存在的门店。

    三层都要过一遍 —— 只按库里的门店遍历，就会把 S03/S05 的数据也推出去；
    只按配置走，写错店号又会对着不存在的门店空跑。
    """
    from backend.main import _store_ids

    try:
        exists = {str(x).upper() for x in _store_ids()}
    except Exception:
        exists = set()
    out = [s for s in fs.push_stores() if not exists or s in exists]
    if not out:
        print("[jobs] 没有可推送的门店：检查 SENTINEL_PUSH_STORES 与群绑定", flush=True)
    return out


# ---------------------------------------------------------------- 每日晨报
def job_daily(force: bool = False, stores: list[str] | None = None) -> dict:
    """08:30 给每个门店群发当日晨报。

    一次只发本店的数字 —— 门店群里出现别店数据，等于破了现在的权限边界。
    遍历范围是 _push_stores()（白名单 ∩ 已绑定群），不是全部门店。
    """
    from backend.main import _build_snapshot

    today = datetime.now().strftime("%Y-%m-%d")
    state = _load()
    sent = state.setdefault("daily", {})
    if not force and sent.get(today):
        return {"skipped": "today-sent"}

    done, failed = [], []
    for store in (stores or _push_stores()):
        try:
            snap = _build_snapshot(store, None, 7)
            cards = snap["anomalies"]
            metrics = [{"name": m.get("label") or m.get("key"),
                        "value": m.get("value"), "baseline": m.get("baseline"),
                        "delta_pct": m.get("delta_pct"), "issue": ""}
                       for m in snap.get("metrics", [])]
            card = fs.daily_card(store_id=store, day=str(snap["day"]),
                                 metrics=metrics, anomaly_count=len(cards))
            out = fs.deliver(card, store_id=store)
            done.append({"store": store, "alias": out.get("alias")})
        except Exception as exc:
            failed.append({"store": store, "error": f"{type(exc).__name__}: {exc}"})
    sent[today] = True
    _save(state)
    print(f"[jobs] 晨报 成功{len(done)} 失败{len(failed)}", flush=True)
    return {"ok": not failed, "done": done, "failed": failed}


# ---------------------------------------------------------------- 超时催办
def job_urge(force: bool = False) -> dict:
    """每 10 分钟扫一次：已指派超过 SLA 仍未收口的，回原群催办。

    webhook 通道拿不到 open_id，@ 不到具体人，所以卡片上写"请主责跟进"；
    真 @ 要等应用通道。
    """
    from sqlalchemy import text
    from backend.main import SessionLocal, _staff_names, SLA_MINUTES

    now = datetime.now()
    state = _load()
    urged = state.setdefault("urge", {})
    allow = set(_push_stores())
    done = []
    with SessionLocal() as db:
        rows = db.execute(text(
            "SELECT anomaly_id, store_id, biz_date, action, status_after, at "
            "FROM t_disposition ORDER BY id")).fetchall()
        latest: dict[str, dict] = {}
        first_assign: dict[str, str] = {}
        for r in rows:
            aid = str(r[0])
            latest[aid] = {"store": r[1], "day": r[2],
                           "status": r[4], "at": str(r[5] or "")}
            if str(r[4] or "").startswith("已指派") and aid not in first_assign:
                first_assign[aid] = str(r[5] or "")
        for aid, info in latest.items():
            if not str(info["status"] or "").startswith("已指派"):
                continue
            # 只管白名单里的门店；S03 这类没群也没人接管的店，不催办也不发群
            if str(info["store"] or "").upper() not in allow:
                continue
            started = first_assign.get(aid)
            if not started:
                continue
            try:
                waited = int((now - datetime.fromisoformat(started)).total_seconds() // 60)
            except Exception:
                continue
            if waited <= SLA_MINUTES:
                continue
            last = urged.get(aid)
            if last and not force:
                try:
                    if (now - datetime.fromisoformat(last)).total_seconds() < 7200:
                        continue        # 同一条两小时内只催一次，避免刷屏
                except Exception:
                    pass
            title = ""
            try:
                with SessionLocal() as db:
                    t = db.execute(text(
                        "SELECT title FROM t_anomaly_log WHERE anomaly_id=:a LIMIT 1"),
                        {"a": aid}).scalar()
                    title = str(t or "")
            except Exception:
                pass
            names = _staff_names(str(info["store"]))
            owner = ""
            try:
                with SessionLocal() as db:
                    o = db.execute(text(
                        "SELECT owner FROM t_disposition WHERE anomaly_id=:a "
                        "ORDER BY id DESC LIMIT 1"), {"a": aid}).scalar()
                    owner = names.get(str(o or ""), "") or str(o or "未指派")
            except Exception:
                pass
            card = fs.urge_card(anomaly_id=aid, store_id=str(info["store"]),
                                day=str(info["day"]), type_=title or "经营异常",
                                assignee=owner, assigned_at=started[:16],
                                waited_minutes=waited)
            try:
                fs.deliver(card, store_id=str(info["store"]))
                urged[aid] = now.isoformat(timespec="seconds")
                done.append({"anomaly": aid, "waited": waited})
            except Exception as exc:
                print(f"[jobs] 催办失败 {aid}: {exc}", flush=True)
    _save(state)
    if done:
        print(f"[jobs] 催办 {len(done)} 条", flush=True)
    return {"ok": True, "urged": done}


# ---------------------------------------------------------------- 高危补发
def job_high(force: bool = False) -> dict:
    """每 30 分钟扫一次「高」且未收口的异常，没通知过的补一条。

    为什么不在检出瞬间发：检测在每次页面加载时都会跑一遍，
    接在检出点上会重复推送；用状态文件去重更稳。
    """
    from backend.main import _build_snapshot

    state = _load()
    seen = state.setdefault("high", {})
    # 第一次跑（状态文件里没有记录）只登记不发送 —— 否则新部署/重启后
    # 会把库里积压的所有高危一次性补发，群里直接炸。之后只发新出现的。
    first_run = not seen and not force
    sent, marked = [], 0
    for store in _push_stores():
        try:
            snap = _build_snapshot(store, None, 7)
        except Exception:
            continue
        picks = [c for c in snap["anomalies"]
                 if str(c.get("severity")) == "高"
                 and not str(c.get("status") or "").startswith(("已完成", "已忽略"))
                 and str(c["id"]) not in seen]
        if first_run:
            for c in picks:
                seen[str(c["id"])] = datetime.now().isoformat(timespec="seconds")
                marked += 1
            continue
        # 每轮每店最多补一条：宁可慢一轮，也不要在群里连发
        for c in picks[:1]:
            try:
                card = fs.alert_card(
                    anomaly_id=str(c["id"]), store_id=store, day=str(snap["day"]),
                    type_=str(c.get("type") or "经营异常"), severity="高",
                    reason=str(c.get("reason") or ""), value=c.get("value"),
                    baseline=c.get("baseline"), z=c.get("z"),
                    delta_pct=c.get("delta_pct"), status=str(c.get("status") or "待处理"),
                    recommend_id=str(c.get("assignee") or ""),
                    recommend_name=str(c.get("assignee_name") or ""),
                    link_mode=True)
                fs.deliver(card, store_id=store)
                seen[str(c["id"])] = datetime.now().isoformat(timespec="seconds")
                sent.append(str(c["id"]))
            except Exception as exc:
                print(f"[jobs] 高危推送失败 {c.get('id')}: {exc}", flush=True)
    _save(state)
    if marked:
        print(f"[jobs] 高危首轮登记 {marked} 条（不发送，避免补发积压）", flush=True)
    if sent:
        print(f"[jobs] 高危推送 {len(sent)} 条", flush=True)
    return {"ok": True, "sent": sent, "marked": marked}


# ---------------------------------------------------------------- 调度循环
def _loop() -> None:
    daily_at = (os.getenv("SENTINEL_DAILY_AT") or "08:30").strip()
    try:
        hh, mm = [int(x) for x in daily_at.split(":")]
    except Exception:
        hh, mm = 8, 30
    # 从"现在"起算，而不是 datetime.min：否则服务一重启就立刻发一轮催办/高危，
    # 用户会以为系统在刷屏。首轮等一个周期再跑。
    last_urge = datetime.now()
    last_high = datetime.now()
    print(f"[jobs] 调度已启动：晨报 {hh:02d}:{mm:02d}，催办每 10 分钟，高危每 30 分钟",
          flush=True)
    while True:
        try:
            now = datetime.now()
            if _flag("SENTINEL_DAILY_PUSH") and (now.hour, now.minute) >= (hh, mm):
                job_daily()
            if (now - last_urge).total_seconds() >= 600:
                job_urge()
                last_urge = now
            if _flag("SENTINEL_HIGH_ALERT") and (now - last_high).total_seconds() >= 1800:
                job_high()
                last_high = now
        except Exception as exc:
            print(f"[jobs] 调度异常：{type(exc).__name__}: {exc}", flush=True)
        threading.Event().wait(60)


def start() -> None:
    """幂等启动。压测/多进程下最多起一个线程（进程内单例）。"""
    global _started
    with _lock:
        if _started:
            return
        _started = True
    if not _flag("SENTINEL_JOBS"):
        print("[jobs] 已通过 SENTINEL_JOBS=false 关闭", flush=True)
        return
    threading.Thread(target=_loop, name="sentinel-jobs", daemon=True).start()
