"""
OA 回传 · 先跑通一个动作（进阶方向 05）

老师的要求
----------
「先选一个动作（如处理结果推送到飞书群或待办），跑通后再扩展。」

这里只做一件事：**把处置结果推到飞书群**。
不做待办、不做审批、不做双向同步 —— 那些需要企业自建应用和权限审核（3~5 个工作日），
一上来就做全，最容易卡在权限上，最后一条消息都发不出去。

为什么用群机器人 Webhook 而不是自建应用
--------------------------------------
· 群机器人：群设置里点两下就有地址，当天能用，只要发消息这一个权限
· 自建应用：要管理员审核、要申请 im:message 权限、要走发布流程
先用前者跑通闭环，验证「推了之后店长真的会看」，再谈要不要升级成待办。

可靠性的三条底线
----------------
1. **失败不阻塞处置**：消息发不出去，处置状态该改还是改。日志写 fact_push_log，可重试。
2. **重试有上限、有退避**：3 次，1s/2s/4s。无脑死循环会把飞书限流。
3. **内容里不带该角色看不到的字段**：调用方传进来的是已经按角色处理过的文案，
   这里不再碰姓名/工号，避免权限判断散落在两个地方。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import time
import urllib.error
import urllib.request
from datetime import datetime

import sentinel_db as db

DEFAULT_TIMEOUT = 8
MAX_RETRY = 3


def webhook() -> str:
    """
    飞书 Webhook 地址。取值优先级：环境变量 > 界面配置（fact_ui_state）。

    为什么环境变量优先：部署环境里 Webhook 是运维统一管的，
    店长在页面上随手改一下就把全公司的推送搞停，比不给改更糟。
    只有在没人配环境变量时（本地试用、单店部署），界面才说了算。
    """
    env = (os.environ.get("SENTINEL_FEISHU_WEBHOOK") or "").strip()
    if env:
        return env
    try:
        val = (db.load_ui_state() or {}).get("feishu_webhook")
        return str(val or "").strip()
    except Exception:
        return ""


def secret() -> str:
    """
    加签密钥。优先级同 webhook：环境变量 > 界面配置。

    为什么必须支持界面配置：飞书群机器人可以打开「签名校验」，
    开了之后请求不带正确 sign 会被服务端拒（返回 sign match fail）。
    之前只读环境变量，等于"开了校验的群在界面上永远配不通"。
    """
    env = (os.environ.get("SENTINEL_FEISHU_SECRET") or "").strip()
    if env:
        return env
    try:
        return str((db.load_ui_state() or {}).get("feishu_secret") or "").strip()
    except Exception:
        return ""


def enabled() -> bool:
    return webhook().startswith("https://")


def test() -> dict:
    """
    发一条测试消息，验证 Webhook 到底通不通。

    为什么需要它：Webhook 配错（少一位、群机器人被停用、开了签名校验没填 secret）
    的表现都是"点了推送没反应"，日志里只有 status=failed。
    让人能在配置现场立刻验证，比事后翻 fact_push_log 快得多。
    """
    if not enabled():
        return {"ok": False, "msg": "还没配置有效的 Webhook（需 https:// 开头）"}
    payload = {"msg_type": "text",
               "content": {"text": "✅ 门店经营异常哨兵：Webhook 配置成功，"
                                   f"这条是测试消息（{datetime.now():%Y-%m-%d %H:%M}）"}}
    sec = secret()
    if sec:
        payload["timestamp"] = str(int(time.time()))
        payload["sign"] = _sign(sec, payload["timestamp"])
    t0 = time.perf_counter()
    ok, msg = _post(webhook(), payload)
    latency = int((time.perf_counter() - t0) * 1000)
    if ok:
        return {"ok": True, "latency_ms": latency,
                "msg": f"测试消息已发送（{latency}ms），去群里确认是否收到"}
    return {"ok": False, "latency_ms": latency,
            "msg": f"发送失败（{latency}ms）：{msg}"}


def _sign(sec: str, timestamp: str) -> str:
    """
    飞书自定义机器人签名：以 "{timestamp}\\n{secret}" 为密钥，
    对空串做 HMAC-SHA256，再 base64。
    注意 timestamp 用的是**秒**，不是毫秒 —— 用错会被判 sign invalid。
    """
    key = f"{timestamp}\n{sec}".encode("utf-8")
    digest = hmac.new(key, b"", digestmod=hashlib.sha256).digest()
    return base64.b64encode(digest).decode("utf-8")


def build_message(anomaly: dict, action: str, owner_label: str,
                  note: str = "", store_label: str = "") -> dict:
    """
    组织一条纯文本消息。

    为什么用 text 而不是 interactive 卡片：
    卡片要维护 template 结构，字段一改就要调；文本在手机端预览也完整。
    等闭环跑稳了再升级成卡片，不影响现在的调用方。
    """
    lines = [
        f"【异常处置】{action}",
        f"门店：{store_label or anomaly.get('门店编号', '—')}",
        f"日期：{anomaly.get('日期', '—')}",
        f"异常：{anomaly.get('异常编号', '—')} · {anomaly.get('类型', '—')}"
        f"（{anomaly.get('严重度', '—')}）",
    ]
    if owner_label:
        lines.append(f"处理人：{owner_label}")
    if anomaly.get("触发依据"):
        lines.append(f"触发依据：{anomaly['触发依据']}")
    if note:
        lines.append(f"说明：{note}")
    lines.append(f"时间：{datetime.now():%Y-%m-%d %H:%M:%S}")
    return {"msg_type": "text", "content": {"text": "\n".join(lines)}}


def _post(url: str, payload: dict, timeout: int = DEFAULT_TIMEOUT) -> tuple[bool, str]:
    """返回 (是否成功, 服务端原话)。飞书成功时 code=0。"""
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url, data=body,
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
        try:
            data = json.loads(raw)
            code = data.get("code", data.get("StatusCode", 0))
            if code not in (0, None):
                return False, f"code={code} msg={data.get('msg', raw[:120])}"
        except json.JSONDecodeError:
            pass
        return True, raw[:200]
    except urllib.error.HTTPError as exc:
        return False, f"HTTP {exc.code}: {exc.reason}"
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"


def push(anomaly: dict, action: str, owner_label: str = "",
         note: str = "", store_label: str = "",
         dry_run: bool = False) -> dict:
    """
    推一条处置结果。返回：

        {"ok", "status": "success"|"failed"|"skipped", "retry", "msg", "latency_ms"}

    `dry_run=True` 只组装消息、不发请求，用于「预览」按钮和自检。
    """
    msg = build_message(anomaly, action, owner_label, note, store_label)
    aid = str(anomaly.get("异常编号", "") or "")

    if dry_run:
        return {"ok": True, "status": "preview", "retry": 0,
                "msg": msg["content"]["text"], "latency_ms": 0}

    if not enabled():
        db.log_push(aid, msg, "skipped", msg="未配置 SENTINEL_FEISHU_WEBHOOK")
        return {"ok": False, "status": "skipped", "retry": 0,
                "msg": "未配置飞书 Webhook（在 deploy/.env 里设置 SENTINEL_FEISHU_WEBHOOK 后重启）",
                "latency_ms": 0}

    url = webhook()
    sec = secret()
    t0 = time.perf_counter()
    err = ""

    for attempt in range(MAX_RETRY):
        payload = dict(msg)
        if sec:
            ts = str(int(time.time()))
            payload["timestamp"] = ts
            payload["sign"] = _sign(sec, ts)
        ok, info = _post(url, payload)
        if ok:
            latency = int((time.perf_counter() - t0) * 1000)
            db.log_push(aid, msg, "success", msg=info, retry=attempt)
            return {"ok": True, "status": "success", "retry": attempt,
                    "msg": "已推送到飞书群", "latency_ms": latency}
        err = info
        # 401/403 这类鉴权错误重试也没用，直接退出，省得刷日志
        if "HTTP 401" in err or "HTTP 403" in err or "sign" in err.lower():
            break
        time.sleep(1.5 ** attempt)      # 1s / 1.5s / 2.25s，够用且不会把对方打挂

    latency = int((time.perf_counter() - t0) * 1000)
    # 记真实尝试次数，不是 MAX_RETRY：鉴权类错误会提前 break，
    # 记成 3 会让人以为"重试了三次都失败"，实际只试了一次。
    db.log_push(aid, msg, "failed", msg=err, retry=attempt)
    return {"ok": False, "status": "failed", "retry": attempt,
            "msg": f"推送失败：{err}", "latency_ms": latency}


def recent(limit: int = 20) -> list[dict]:
    return db.push_history(limit)


if __name__ == "__main__":
    print(db.init_db())
    demo = {"异常编号": "ANM-20261103-S01-01", "门店编号": "S01",
            "日期": "2026-11-03", "类型": "交付超时", "严重度": "高",
            "触发依据": "交付周期 17.8 天，高于基线 12.2 天 +5.5 天"}
    print("预览：")
    print(push(demo, "派给 陈伟", "陈伟", "已电话通知", dry_run=True)["msg"])
    print("\n实发（未配置时）：")
    print(push(demo, "派给 陈伟", "陈伟"))
