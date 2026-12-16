"""飞书交互卡片构造与回调解析（本地测试版）。

设计取舍：
- 只用标准库。卡片是纯 JSON，发送走 webhook，回调由 FastAPI 收，
  不引入飞书官方 SDK —— 本地测试版没必要为 3 张卡背一个 SDK。
- 卡片里的按钮 value 全部是**字符串字典**（飞书强制的类型），
  并且**自带 anomaly_id / store_id / biz_date / expected**。
  回调时不需要再查一次"这条消息对应哪条异常"，也就不会因为
  消息与数据库不同步而改错对象。
- expected 是页面渲染时的状态，沿用 POST /api/dispositions 的乐观锁语义：
  飞书卡片点得慢（可能停留几小时），点的时候异常可能已经被人改过，
  这时应该拒绝并提示，而不是覆盖。

加密说明：飞书后台若开启了 Encrypt Key，回调体是密文，本模块**不解密**。
本地测试请在飞书开放平台把 Encrypt Key 留空，仅用 Verification Token 校验。
"""
from __future__ import annotations

import json
import os
import threading
import time
from datetime import datetime
from typing import Any, Callable
from urllib.parse import quote

# 卡片文案也用同一份大白话口径：异常依据是规则引擎产的，本体带 σ/基线 这类词，
# 直接贴进群里等于让店长再看一遍天书。
try:
    from engine.plain_cn import plain_term, plain_reason, fix_subject
except ImportError:                                   # 以顶层模块方式导入时
    from plain_cn import plain_term, plain_reason, fix_subject

# 允许单独 import 本模块（跑脚本/发测试卡片）时也能读到 .env；
# 不依赖调用方先去 import shared.database 顺带触发 load_dotenv
try:
    from pathlib import Path as _Path

    from dotenv import load_dotenv as _load_dotenv
    _load_dotenv(_Path(__file__).resolve().parent.parent / ".env")
except Exception:                               # 没装 dotenv 也不影响卡片构造
    pass

# 卡片按钮的动作码：回调里原样带回，服务端再映射成处置动作
ACT_ASSIGN = "assign"
ACT_IGNORE = "ignore"
ACT_DETAIL = "detail"

# 动作码 -> 处置动作（与 backend/main.py 的 ACTION_TO_STATUS 对齐）
ACTION_MAP = {ACT_ASSIGN: "已指派", ACT_IGNORE: "已忽略"}

SEV_TEMPLATE = {"高": "red", "中": "orange", "低": "blue"}


def web_url(path: str = "/") -> str:
    """Web 端地址。本地测试默认本机，部署后改 SENTINEL_WEB_BASE。"""
    base = (os.getenv("SENTINEL_WEB_BASE") or "http://127.0.0.1:8501").rstrip("/")
    return f"{base}{path}"


def entry_url(path: str = "/", anomaly: str = "", store: str = "") -> str:
    """卡片按钮专用的入口链接。

    口令链接模式下（SENTINEL_WEB_ENTRY）必须走 /k?k=xxx：
    直接给根地址会因为没 cookie 被 403，用户看到的是"需要访问口令"。
    带 anomaly 时拼成深链，前端会自动展开那一条异常。
    """
    entry = (os.getenv("SENTINEL_WEB_ENTRY") or "").strip()
    if not entry:
        base = web_url(path)
        if not anomaly:
            return base
        sep = "&" if "?" in base else "?"
        q = f"anomaly={quote(anomaly)}"
        if store:
            q += f"&store={quote(store)}"
        return f"{base}{sep}{q}"

    if not anomaly:
        return entry
    sep = "&" if "?" in entry else "?"
    q = f"anomaly={quote(anomaly)}"
    if store:
        q += f"&store={quote(store)}"
    return f"{entry}{sep}{q}"


def _md(content: str) -> dict:
    return {"tag": "div", "text": {"tag": "lark_md", "content": content}}


def _btn(text: str, kind: str, value: dict[str, str] | None = None,
         url: str | None = None) -> dict:
    """飞书按钮。value 必须是 map<string,string>，且只能是字符串。"""
    item: dict[str, Any] = {
        "tag": "button",
        "text": {"tag": "plain_text", "content": text},
        "type": kind,          # primary / danger / default
    }
    if url:
        item["url"] = url
        item["type"] = "default"
    if value:
        item["value"] = {k: str(v) for k, v in value.items()}
    return item


def _note(text: str) -> dict:
    return {"tag": "note", "elements": [{"tag": "plain_text", "content": text}]}


def _clip(text: Any, limit: int = 60) -> str:
    """截断到整句/整分句，不在话说到一半时切断（"…逾期"这种尾巴最难看）。"""
    s = str(text or "").strip()
    if len(s) <= limit:
        return s
    head = s[:limit]
    for mark in ("。", "；", "，", "、"):
        pos = head.rfind(mark)
        if pos >= limit // 2:
            return head[:pos]
    return head.rstrip() + "…"


def _num(v: Any) -> str:
    """5.0 -> 5；0.85 保留原样。卡片里出现"5.0 件"会显得系统在显示浮点数。"""
    if v is None:
        return ""
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return str(v)


# 单位 → (数值格式, 差值措辞)
# pct 的原始值是比率（0.846），必须乘 100 才是百分比 —— 之前晨报直接打印
# 原始浮点，出来是「0.8461538461538461」，等于把数据库里的数贴给了店长。
_UNIT_FMT: dict[str, tuple[str, str, float]] = {
    "pct":   ("{:.1%}", " 个百分点", 100.0),
    "day":   ("{:.1f} 天", " 天", 1.0),
    "rate":  ("{:.1f} 件/百单", " 件/百单", 1.0),
    "count": ("{:.0f} 件", " 件", 1.0),
    "%":     ("{:.0f}%", " 个百分点", 1.0),   # 已经换算过的百分比
}


def fmt_value(v: Any, unit: str = "") -> str:
    """把指标值写成店长看得懂的数：84.6% / 21.5 天 / 5.0 件/百单。"""
    if v is None:
        return "—"
    spec = _UNIT_FMT.get(str(unit or ""))
    if not spec:
        return _num(v)
    try:
        return spec[0].format(float(v))
    except (TypeError, ValueError):
        return _num(v)


def fmt_gap(value: Any, baseline: Any, unit: str = "") -> str:
    """写「比平时差多少」：多 10.6 天 / 少 5.2 个百分点。

    比率用「百分点」而不是百分比：「少了 5.2 个百分点」店长一听就懂，
    「-5.6%」还得在脑子里换算一次。
    """
    spec = _UNIT_FMT.get(str(unit or ""))
    if not spec or value is None or baseline is None:
        return ""
    try:
        gap = (float(value) - float(baseline)) * spec[2]
    except (TypeError, ValueError):
        return ""
    if abs(gap) < (0.05 if spec[2] == 100.0 else 0.05):
        return "基本没变"
    return f"{'多' if gap > 0 else '少'} {abs(gap):.1f}{spec[1]}"


def alert_card(*, anomaly_id: str, store_id: str, day: str, type_: str,
               severity: str, reason: str, value: float | None = None,
               baseline: float | None = None, z: float | None = None,
               delta_pct: float | None = None, unit: str = "",
               recommend_id: str = "", recommend_name: str = "",
               status: str = "待处理", web_path: str = "/",
               link_mode: bool = False, advice: str = "",
               team_text: str = "", plain: str = "",
               streak_days: int = 1) -> dict:
    """高危告警卡片：三个按钮（指派 / 忽略 / 去 Web 端）。

    业务口径是 T-1：门店闭店后才能汇总完整数据，所以文案一律写"昨日"，
    不写"今日"——否则店长会以为这是实时告警，跑到店里才发现来不及。
    """
    _pct = (f"{delta_pct:+.0f}%" if delta_pct is not None
            else (f"{z:+.2f}σ" if z is not None else ""))
    _gap = fmt_gap(value, baseline, unit)
    _val = fmt_value(value, unit) if value is not None else ""
    headline = f"{store_id} 门店昨日{type_} {_val}".strip()
    if _gap and _gap != "基本没变":
        # 不要再把"多 /少"后面的空格删掉：拼出来是"比平时少46.4 个百分点"，
        # 中文和数字挤在一起，群里一眼扫过去容易看错小数点。
        headline += f"，比平时{_gap}"
    elif _pct:
        headline += f"（偏离平时 {_pct}）"
    # 建议动作独立成行：原来拼在标题末尾，群里一眼扫过去只看到一长串结论，
    # "下一步做什么"被埋在句尾，等于没给动作。
    headline += "。"

    lines = [
        f"**{headline}**",
        # 连报 ≥2 天才标出来：群里每天一条"第 1 天"会把真正的慢性问题淹掉
        (f"**经营日**：{day}　**严重度**：{severity}　`{anomaly_id}`"
         + (f"　**连续第 {int(streak_days)} 天**" if int(streak_days or 1) >= 2 else "")),
    ]
    # 群里第一眼要看到"到底怎么回事"，所以大白话放在触发依据前面；
    # 触发依据是复核用的数字，往下放一行。
    if plain:
        # 模型偶尔会把报警主语写错（投诉激增写成"投诉处理变慢"），
        # 进群前按本次告警类型纠正，和页面结论条保持同一句话。
        lines.append(f"**最可能的原因**：{fix_subject(plain, type_)}")
    if advice:
        lines.append(f"**建议动作**：{_clip(advice, 80)}")
    # 原文里的 σ 是给复核报警线的人看的，群里没人看得懂；洗完还可能只剩空串
    _reason = plain_reason(reason)
    if _reason:
        lines.append(f"**触发依据**：{_reason}")
    if value is not None or baseline is not None:
        # 不写「偏离 -6%」这种要二次换算的写法：直接说"平时多少、差多少"
        lines.append(f"**昨天** {fmt_value(value, unit)}　**平时** {fmt_value(baseline, unit)}"
                     + (f"　**差** {_gap}" if _gap else ""))
    if recommend_id:
        lines.append(f"**推荐处理人**：{recommend_id} {recommend_name}".rstrip())
    # 一条异常可能有多人。这里必须写清"主责是谁"——
    # 写成"处理组：A、B"等于没有责任人，超时了谁都不认。
    if team_text:
        lines.append(f"**当前处理组**：{team_text}")

    base_value = {"action": ACT_ASSIGN, "anomaly_id": anomaly_id,
                  "store_id": store_id, "biz_date": day,
                  "owner": recommend_id, "expected": status}

    if link_mode:
        # 自定义机器人（个人版）没有回调通道，按钮只能是跳转链接。
        # 处置动作回到 Web 端完成，审计也能记到真人和真设备上。
        # 深链带上 anomaly，点开直接展开这一条，不用在列表里找。
        _deep = entry_url(web_path, anomaly=anomaly_id, store=store_id)
        actions = [
            _btn("去 Web 端处理", "primary", url=_deep),
            _btn("查看详情与轨迹", "default", url=_deep),
        ]
    else:
        actions = [
            _btn(f"一键指派给{recommend_name or '推荐人'}", "primary", base_value),
            _btn("忽略 / 误报", "danger",
                 {"action": ACT_IGNORE, "anomaly_id": anomaly_id,
                  "store_id": store_id, "biz_date": day,
                  "owner": "", "expected": status}),
            _btn("去 Web 端查看详情", "default", url=entry_url(web_path)),
        ]

    return {
        "config": {"wide_screen_mode": True},
        "header": {
            "template": SEV_TEMPLATE.get(severity, "red"),
            "title": {"tag": "plain_text",
                      "content": f"🚨 昨日异常 · {store_id} · {str(day)[5:]}"},
        },
        "elements": [
            _md("\n".join(lines)),
            {"tag": "hr"},
            {"tag": "action", "actions": actions},
            _note(f"数据截止至昨日（T-1），用于晨会预警与复盘 · {datetime.now():%Y-%m-%d %H:%M}"),
        ],
    }


# 异常类型/指标键（中文）→ 指标 key（英文），用于把「哪件事」对到「哪一行数值」
_KEY_ALIAS = {
    "到店率": "arrival", "真实到店率": "arrival",
    "成交率": "deal",
    "交付周期": "cycle", "平均交付天数": "cycle",
    "投诉率": "rate", "投诉处理时长": "duration",
    "投诉件数": "count", "投诉滞留": "linger",
}


def daily_card(*, store_id: str, day: str, metrics: list[dict],
               anomalies: list[dict] | None = None,
               anomaly_count: int | None = None, web_path: str = "/") -> dict:
    """每日早报卡片：一句话说清昨天怎样、今天要做什么。

    为什么不用表格：
    群里那张「指标 | 本期 | 基线 | 变化」的表，一是飞书 markdown 根本渲染不了表格，
    二是把 5 项指标连浮点尾巴一起贴出来 —— 店长得自己找哪一行有问题。
    成熟做法是结论先行：
      ① 第一句给判断（几件事 / 都正常）；
      ② 只展开真正越界的那 1~2 项，写「现在是 X，平时 Y，差多少」；
      ③ 其余收成一行，只报数不带表；
      ④ 主按钮直达要处理的那条，副按钮看全量。

    metrics 每项：{label, value, baseline, unit, z, better, key}
    anomalies：快照里的异常卡（取 metric_key 判断哪些指标真的越界）
    """
    ms = [m for m in metrics if m.get("value") is not None
          and m.get("available", True)]
    alarms = [a for a in (anomalies or [])]
    n = len(alarms) if anomalies is not None else int(anomaly_count or 0)

    # 异常卡里的「指标键」是中文（到店率/交付周期/投诉件数），
    # 指标列表里的 key 是英文（arrival/cycle/count）。不归一化就一条都对不上，
    # 卡片会变成"有 2 件事"却不知道是哪两件。
    def _key(raw: Any) -> str:
        k = str(raw or "").strip()
        return _KEY_ALIAS.get(k, k)

    alarm_keys = {_key(a.get("metric_key")) for a in alarms if a.get("metric_key")}

    def _line(m: dict, mark: str) -> str:
        gap = fmt_gap(m.get("value"), m.get("baseline"), str(m.get("unit") or ""))
        base = fmt_value(m.get("baseline"), str(m.get("unit") or ""))
        head = f"{mark} **{m.get('label') or ''}** {fmt_value(m.get('value'), str(m.get('unit') or ''))}"
        if gap and gap != "基本没变":
            return f"{head}　—　平时 {base}，{gap}"
        return f"{head}　—　与平时持平（{base}）"

    def _worse(m: dict) -> bool:
        """数值往坏的方向走了吗？better=up 的指标跌了算坏，down 的反之。"""
        try:
            v, b = float(m.get("value")), float(m.get("baseline"))
        except (TypeError, ValueError):
            return False
        return v < b if str(m.get("better") or "up") == "up" else v > b

    picks = [m for m in ms if _key(m.get("key")) in alarm_keys][:2]
    if not picks and ms:
        # 没有异常卡（或卡片没带指标键）时，退一步取偏离最大的一项，
        # 保证"今天要看什么"永远是具体某一行，而不是一句"一切正常"。
        top = sorted(ms, key=lambda x: -abs(float(x.get("z") or 0)))[0]
        if abs(float(top.get("z") or 0)) >= 2:
            picks = [top]
    rest = [m for m in ms if all(m is not p for p in picks)]

    if n:
        head = f"**昨天有 {n} 件事要今天处理。**"
    else:
        head = "**昨天各指标都在平时范围内，今天按常规节奏走。**"

    blocks = [head]
    if picks:
        blocks.append("\n".join(_line(m, "⚠️" if _worse(m) else "✅") for m in picks))
    elif alarms:
        # 有些异常不对应上面那五个指标（如「投诉滞留」看的是工单天数），
        # 这时只写"有 1 件事"却不说是哪件，等于让店长自己去翻 —— 用异常本身的依据补一行。
        for a in alarms[:2]:
            # 异常依据来自规则引擎，里面可能带 σ/基线 这类词，先过一遍大白话口径
            reason = _clip(plain_reason(str(a.get("reason") or "")), 64)
            line = f"⚠️ **{a.get('type') or '经营异常'}**"
            if reason:
                line += f"　—　{reason}"
            blocks.append(line)
    if rest:
        brief = "、".join(f"{m.get('label')} {fmt_value(m.get('value'), str(m.get('unit') or ''))}"
                         for m in rest)
        blocks.append(f"其他 {len(rest)} 项：{brief}")
    if n:
        blocks.append("点下面按钮直接进入处置页，指派、限期、复盘都在里面完成。")

    first = alarms[0] if alarms else {}
    action = (_btn(f"去处理这 {n} 件事", "primary",
                   url=entry_url(web_path, anomaly=str(first.get("id") or ""),
                                 store=store_id))
              if n else _btn("查看完整看板", "primary", url=entry_url(web_path)))
    actions = [action]
    if n:
        actions.append(_btn("查看完整看板", "default", url=entry_url(web_path)))

    return {
        "config": {"wide_screen_mode": True},
        "header": {
            "template": "blue",
            "title": {"tag": "plain_text",
                      "content": f"☀️ 【晨会提示】{store_id} · {str(day)[5:]}"},
        },
        "elements": [
            _md("\n".join(blocks)),
            {"tag": "hr"},
            {"tag": "action", "actions": actions},
            _note(f"对比基准：该店过去 7 天的平时水平（不含当天）· 数据截止 {str(day)[5:]}（T-1）"),
        ],
    }


def urge_card(*, anomaly_id: str, store_id: str, day: str, type_: str,
              assignee: str, assigned_at: str, waited_minutes: int,
              web_path: str = "/") -> dict:
    """超时催办卡片：针对已指派未完成（昨日遗留、今天还没闭环的那批）。"""
    return {
        "config": {"wide_screen_mode": True},
        "header": {
            "template": "yellow",
            "title": {"tag": "plain_text",
                      "content": f"⏰ 处置超时 · {store_id} · {str(day)[5:]}"},
        },
        "elements": [
            _md(f"**异常**：{type_}　`{anomaly_id}`\n"
                f"**处理组**：{assignee}\n"
                f"**指派时间**：{assigned_at}\n"
                f"**指派后已过**：{waited_minutes} 分钟（阈值 30 分钟）"
                + ("\n**催办对象**：以上主责，协同仅知会" if "协同" in assignee else "")),
            {"tag": "action", "actions": [
                _btn("去 Web 端处理", "primary", url=entry_url(web_path)),
                _btn("催一下处理人", "default",
                     {"action": "urge", "anomaly_id": anomaly_id,
                      "store_id": store_id, "biz_date": day,
                      "owner": assignee, "expected": "已指派"}),
            ]},
            _note("催办只提醒，不改变处置状态；如需改派请到 Web 端操作"),
        ],
    }


def webhook_payload(card: dict) -> dict:
    """自定义机器人 webhook 的请求体。"""
    return {"msg_type": "interactive", "card": card}


# ---------------------------------------------------------------- 处置同步卡片
def assignment_card(*, anomaly_id: str, store_id: str, day: str, type_: str,
                    owner_name: str, team_names: list[str], operator: str,
                    reason: str = "", web_path: str = "/",
                    person_actions: list[dict] | None = None) -> dict:
    """指派成功后发到群的卡片。

    为什么单独做一张，而不是复用告警卡片：
      告警卡片说「这条异常需要人处理」，指派卡片说「现在谁在处理」。
      混在一起会让群里同时存在两张状态矛盾的卡，店长不知道该看哪张。

    person_actions：给每位被指派的人附上他该做的动作（按岗位匹配建议动作），
    这样群里看到卡片的人不用回系统查自己该干什么。没传时退回只列姓名。
    """
    lines = [
        f"**已指派**：{type_}　`{anomaly_id}`",
        f"**门店**：{store_id}　**经营日**：{day}",
    ]
    if person_actions:
        leads = [p for p in person_actions if p.get("lead")]
        mates = [p for p in person_actions if not p.get("lead")]
        for p in leads:
            post = f"（{p['post']}）" if p.get("post") else ""
            lines.append(f"**主责**：{p.get('name') or '未登记'}{post}")
            if p.get("action"):
                lines.append(f"**{p.get('name') or '主责'}要做**：{_clip(p['action'], 110)}")
        if mates:
            lines.append("**协同**：" + "、".join(
                f"{p.get('name') or '未登记'}" + (f"（{p['post']}）" if p.get("post") else "")
                for p in mates))
            for p in mates:
                if p.get("action"):
                    lines.append(f"**{p.get('name') or '协同'}要做**：{_clip(p['action'], 110)}")
    else:
        team = "　".join(team_names or ([owner_name] if owner_name else []))
        lines.append(f"**主责**：{owner_name or '未登记'}")
        if len(team_names) > 1:
            lines.append(f"**协同**：{'、'.join(team_names[1:])}")
    if reason:
        lines.append(f"**指派依据**：{reason[:120]}")
    lines.append(f"**操作人**：{operator or '未知'}")
    return {
        "config": {"wide_screen_mode": True},
        "header": {"template": "blue",
                   "title": {"tag": "plain_text",
                             "content": f"👤 已指派 · {store_id} · {str(day)[5:]}"}},
        "elements": [
            _md("\n".join(lines)),
            {"tag": "action", "actions": [
                _btn("去 Web 端跟进", "primary",
                     url=entry_url(web_path, anomaly=anomaly_id, store=store_id)),
            ]},
            _note(f"指派状态变更同步 · {datetime.now():%Y-%m-%d %H:%M}"),
        ],
    }


def unassign_card(*, anomaly_id: str, store_id: str, day: str, type_: str,
                  owner_name: str, operator: str, reason: str = "",
                  original_message_id: str = "", web_path: str = "/") -> dict:
    """撤销指派后的覆盖声明。

    webhook 通道发出的消息**没有 message_id，无法真正删除**，
    所以只能再发一张显式声明「刚才那条指派作废」——
    这样群里后看到的人不会按旧卡片去执行。
    应用 API 通道会先尝试真撤回原消息，成功时这张卡就不发。
    """
    lines = [
        f"**已撤销指派**：{type_}　`{anomaly_id}`",
        f"**门店**：{store_id}　**经营日**：{day}",
        f"**原主责**：{owner_name or '未登记'}　→　**现状态**：待处理",
    ]
    if reason:
        lines.append(f"**撤销理由**：{reason[:120]}")
    lines.append(f"**操作人**：{operator or '未知'}")
    if original_message_id:
        lines.append(f"_（原指派消息 `…{original_message_id[-6:]}` 已作废）_")
    return {
        "config": {"wide_screen_mode": True},
        "header": {"template": "grey",
                   "title": {"tag": "plain_text",
                             "content": f"↩ 已撤销指派 · {store_id} · {str(day)[5:]}"}},
        "elements": [
            _md("\n".join(lines)),
            {"tag": "action", "actions": [
                _btn("去 Web 端重新指派", "primary",
                     url=entry_url(web_path, anomaly=anomaly_id, store=store_id)),
            ]},
            _note(f"状态回滚同步 · {datetime.now():%Y-%m-%d %H:%M}"),
        ],
    }


def recall_message(message_id: str, chat_id: str = "") -> dict:
    """应用 API 撤回一条自己发的消息（webhook 通道不支持）。

    失败不抛给调用方 —— 通知是辅助链路，不能因为撤回失败让撤销指派回滚。
    """
    mid = (message_id or "").strip()
    if not mid:
        return {"ok": False, "reason": "no_message_id"}
    try:
        from lark_oapi.api.im.v1 import DeleteMessageRequest
        req = DeleteMessageRequest.builder().message_id(mid).build()
        resp = get_client().im.v1.message.delete(req)
        if not resp.success():
            return {"ok": False, "reason": f"code={resp.code} msg={resp.msg}"}
        return {"ok": True, "message_id": mid}
    except Exception as exc:
        return {"ok": False, "reason": f"{type(exc).__name__}: {exc}"}


# ---------------------------------------------------------------- 回调解析
class CallbackError(ValueError):
    """回调体不认识。带中文原因，直接可以写进日志。"""


def verify_token(payload: dict) -> None:
    """校验 Verification Token（配了才校验）。

    飞书后台的 token 是给"事件订阅"用的；本地测试不填就跳过。
    """
    expect = (os.getenv("SENTINEL_FEISHU_VERIFY_TOKEN") or "").strip()
    if not expect:
        return
    got = str(payload.get("token")
              or (payload.get("header") or {}).get("token") or "")
    if got and got != expect:
        raise CallbackError("Verification Token 不匹配")


def parse_callback(payload: dict) -> tuple[str, dict]:
    """把两种飞书回调归一成 (kind, data)。

    kind == "challenge"：首次配置 URL 时的校验，必须原样回 challenge
    kind == "action"   ：卡片按钮点击，data 是待落库的处置请求

    兼容两代回调：
      · 旧版卡片回调：{"action": {"value": {...}}, "open_id": "..."}
      · 事件订阅 v2 ：{"header": {"event_type": "card.action.trigger"},
                       "event": {"action": {"value": {...}}, "operator": {...}}}
    """
    if payload.get("type") == "url_verification" or "challenge" in payload:
        challenge = payload.get("challenge")
        if not challenge:
            raise CallbackError("url_verification 缺少 challenge 字段")
        return "challenge", {"challenge": challenge}

    verify_token(payload)

    header = payload.get("header") or {}
    event = payload.get("event") or {}
    event_type = str(header.get("event_type") or "")
    if event_type and event_type != "card.action.trigger":
        # 其他事件（进群、消息已读…）一律 200 忽略，否则飞书会一直重推
        return "ignore", {"event_type": event_type}

    action = (event.get("action") or payload.get("action") or {})
    value = action.get("value")
    if not isinstance(value, dict) or not value:
        raise CallbackError("回调里没有按钮 value（卡片按钮必须带 value 字段）")

    operator = ""
    if isinstance(event.get("operator"), dict):
        op = event["operator"]
        operator = str(op.get("user_id") or op.get("open_id") or op.get("union_id") or "")
    operator = operator or str(payload.get("open_id") or payload.get("user_id") or "")

    act = str(value.get("action") or "")
    if act == ACT_DETAIL:
        return "ignore", {"reason": "detail 按钮是纯跳转，无副作用"}

    anomaly_id = str(value.get("anomaly_id") or "").strip()
    store_id = str(value.get("store_id") or "").strip()
    biz_date = str(value.get("biz_date") or "").strip()
    if not (anomaly_id and store_id and biz_date):
        raise CallbackError("按钮 value 缺 anomaly_id / store_id / biz_date")

    return "action", {
        "event_id": str(header.get("event_id") or payload.get("event_id") or ""),
        "action_code": act,
        "disposition": ACTION_MAP.get(act, ""),
        "anomaly_id": anomaly_id,
        "store_id": store_id,
        "biz_date": biz_date,
        "owner": str(value.get("owner") or ""),
        "expected": str(value.get("expected") or "") or None,
        "operator": operator,
    }


# ============================================================
# 自建应用：发消息（lark-oapi）
# ------------------------------------------------------------
# 懒加载 + 缺配置只告警：没装 lark-oapi 或没填 App ID 时，
# Web 端其余功能必须照常可用，不能因为飞书配置没到位就起不来。
# ============================================================
def _app_id() -> str:
    return (os.getenv("SENTINEL_FEISHU_APP_ID") or "").strip()


def _app_secret() -> str:
    return (os.getenv("SENTINEL_FEISHU_APP_SECRET") or "").strip()


def default_chat_id() -> str:
    return (os.getenv("SENTINEL_FEISHU_CHAT_ID") or "").strip()


def _log(msg: str) -> None:
    """统一的日志前缀，方便在 uvicorn 那一屏里 grep。"""
    print(f"[feishu] {datetime.now():%H:%M:%S} {msg}", flush=True)


_client = None
_client_lock = threading.Lock()


def get_client():
    """lark.Client 单例。SDK 内部维护 token 缓存，重复建会重复换 token。"""
    global _client
    if _client is not None:
        return _client
    with _client_lock:
        if _client is not None:
            return _client
        if not (_app_id() and _app_secret()):
            raise RuntimeError(
                "未配置 SENTINEL_FEISHU_APP_ID / SENTINEL_FEISHU_APP_SECRET")
        try:
            import lark_oapi as lark
        except ImportError:
            raise RuntimeError("未安装 lark-oapi：pip install lark-oapi")
        _client = (lark.Client.builder()
                   .app_id(_app_id())
                   .app_secret(_app_secret())
                   .log_level(_sdk_log_level())
                   .build())
        return _client


def _sdk_log_level():
    import lark_oapi as lark
    raw = (os.getenv("SENTINEL_FEISHU_LOG") or "WARNING").upper()
    return {"DEBUG": lark.LogLevel.DEBUG, "INFO": lark.LogLevel.INFO,
            "WARNING": lark.LogLevel.WARNING,
            "ERROR": lark.LogLevel.ERROR}.get(raw, lark.LogLevel.WARNING)


def send_card(chat_id: str, card: dict) -> dict:
    """发一张交互卡片到群（chat_id）或个人（open_id 需另传 receive_id_type）。"""
    from lark_oapi.api.im.v1 import CreateMessageRequest, CreateMessageRequestBody

    chat_id = (chat_id or "").strip() or default_chat_id()
    if not chat_id:
        raise RuntimeError("缺少 chat_id（参数或 SENTINEL_FEISHU_CHAT_ID）")

    req = (CreateMessageRequest.builder()
           .receive_id_type("chat_id")
           .request_body(CreateMessageRequestBody.builder()
                         .receive_id(chat_id)
                         .msg_type("interactive")
                         .content(json.dumps(card, ensure_ascii=False))
                         .build())
           .build())
    resp = get_client().im.v1.message.create(req)
    if not resp.success():
        raise RuntimeError(f"飞书拒收：code={resp.code} msg={resp.msg}")
    mid = getattr(resp.data, "message_id", "") if resp.data else ""
    _log(f"卡片已发送 chat={chat_id} message_id={mid}")
    return {"ok": True, "chat_id": chat_id, "message_id": mid}


def test_card(anomaly_id: str = "", store_id: str = "", biz_date: str = "",
              title: str = "飞书长连接测试", link_mode: bool = False) -> dict:
    """联调专用卡片：只验证「发得出 + 点得回」，不绑定真实异常也行。

    anomaly_id 留空时，点击后服务端只回一条 toast，不碰数据库 ——
    方便先确认链路，再去点真实告警卡片。
    link_mode=True 时按钮改成跳转（自定义机器人没有回调通道）。
    """
    value_base = {"anomaly_id": anomaly_id, "store_id": store_id,
                  "biz_date": biz_date, "expected": "待处理"}
    body = ("**这是一张测试卡片**\n"
            + ("点下面的按钮会跳到 Web 端（当前通道：自定义机器人，单向推送）"
               if link_mode else
               "点下面的按钮，如果服务端终端出现 `[feishu] 收到卡片回调`，说明双向链路已通。")
            + "\n\n"
            + (f"绑定异常：`{anomaly_id}`（{store_id} · {biz_date}）"
               if anomaly_id else "未绑定异常：点击只回 toast，不会改数据"))
    if link_mode:
        actions = [_btn("打开 Web 端", "primary", url=entry_url("/"))]
    else:
        actions = [
            _btn("确认指派", "primary", {**value_base, "action": ACT_ASSIGN,
                                         "owner": ""}),
            _btn("忽略", "danger", {**value_base, "action": ACT_IGNORE,
                                    "owner": ""}),
        ]
    return {
        "config": {"wide_screen_mode": True},
        "header": {"template": "turquoise",
                   "title": {"tag": "plain_text", "content": f"🔌 {title}"}},
        "elements": [
            _md(body),
            {"tag": "hr"},
            {"tag": "action", "actions": actions},
            _note("测试卡片 · 可重复点击，不会重复落库（event_id 幂等）"),
        ],
    }


# ---------------------------------------------------------------- 自定义机器人
def webhook_url() -> str:
    return (os.getenv("SENTINEL_FEISHU_WEBHOOK") or "").strip()


HOOK_PREFIX = "https://open.feishu.cn/open-apis/bot/v2/hook/"


def webhooks() -> dict[str, str]:
    """别名 -> 地址。别名直接用群名，配置里怎么写，日志里就怎么显示。

    SENTINEL_FEISHU_WEBHOOKS=S02=https://…,S01=https://…
    一条地址对应一个群（自定义机器人生来如此），所以多群就是多条地址。
    """
    raw = (os.getenv("SENTINEL_FEISHU_WEBHOOKS") or "").strip()
    out: dict[str, str] = {}
    for chunk in raw.split(","):
        chunk = chunk.strip()
        if not chunk or "=" not in chunk:
            continue
        alias, url = chunk.split("=", 1)
        alias, url = alias.strip(), url.strip()
        if not alias:
            continue
        if not url.startswith(HOOK_PREFIX):
            _log(f"忽略无效群配置：{alias}（地址不是 webhook 前缀）")
            continue
        out[alias] = url
    return out


class GroupNotBound(RuntimeError):
    """该门店没有绑定群。故意抛错而不是偷偷发到别的群。"""


def push_stores() -> list[str]:
    """允许推送到群里的门店白名单。

    不配 = 只推「已绑定群」的门店；配了就严格按配置来（与已绑定群取交集，
    配错店号不会把消息发到不存在的群）。
    """
    raw = (os.getenv("SENTINEL_PUSH_STORES") or "").strip()
    bound = [k.strip().upper() for k in webhooks().keys()
             if k.strip().upper().startswith("S")]
    if not raw:
        return bound
    want = [x.strip().upper() for x in raw.split(",") if x.strip()]
    return [s for s in want if s in bound]


def webhook_for(store_id: str = "", alias: str = "",
                allow_default: bool = False) -> tuple[str, str]:
    """按门店找群：精确别名命中即返回，找不到就返回空 —— **绝不回落别的门店群**。

    之前回落 DEFAULT 是为了「消息不丢」，代价是 S03 的单店明细被发进 S02 群，
    等于绕过了门店隔离。宁可漏发并在日志里报「未绑定」，也不能串群。
    只有显式要默认群（alias=DEFAULT/HQ，或没有门店上下文的系统通知）才走默认群。
    """
    groups = webhooks()
    want = (alias or store_id or "").strip().upper()
    if want and want not in ("DEFAULT", "HQ"):
        for k, v in groups.items():
            if k.strip().upper() == want:
                return k, v
        return "", ""

    if allow_default or want in ("DEFAULT", "HQ") or not want:
        default = webhook_url()
        if default:
            return "DEFAULT", default
        hq = groups.get("HQ")
        if hq:
            return "HQ", hq
    return "", ""


def send_card_webhook(card: dict, hook: str = "", alias: str = "") -> dict:
    """自定义机器人 webhook：个人版唯一可用的通道，单向推送。

    只依赖 requests，不需要 tenant_access_token —— 也就绕开了
    个人版的 21001 限制。代价：收不到按钮回调。
    """
    import requests

    if not hook and alias:
        a, hook = webhook_for(alias=alias, allow_default=alias.upper() in ("DEFAULT", "HQ"))
        alias = a or alias
    hook = (hook or "").strip()
    if not hook:
        raise GroupNotBound(f"群 {alias or '—'} 未配置 webhook 地址")

    try:
        resp = requests.post(hook, json={"msg_type": "interactive", "card": card},
                             timeout=10)
    except requests.RequestException as exc:
        raise RuntimeError(f"webhook 请求失败：{type(exc).__name__}: {exc}")

    try:
        data = resp.json()
    except ValueError:
        raise RuntimeError(f"webhook 返回非 JSON（HTTP {resp.status_code}）：{resp.text[:120]}")

    # 飞书 webhook 有两种返回格式，都要认
    code = data.get("code", data.get("StatusCode"))
    if code not in (0, None):
        raise RuntimeError(f"飞书拒收：code={code} msg={data.get('msg') or data.get('StatusMessage')}")
    _log(f"卡片已发送 群={alias or '默认'} 尾号={hook[-8:]}（HTTP {resp.status_code}）")
    return {"ok": True, "channel": "webhook", "alias": alias or "DEFAULT",
            "hook_tail": hook[-8:]}


def deliver(card: dict, chat_id: str = "", store_id: str = "",
            alias: str = "") -> dict:
    """按门店发到对应群。

    带 store_id 时必须命中该门店自己的群；没命中就抛 GroupNotBound，
    **不再回落默认群** —— 跨店数据串群比漏发严重得多。
    只有不带门店上下文（或显式 alias=DEFAULT）的系统通知才走默认群。
    """
    groups = webhooks()
    if groups or alias:
        a, hook = webhook_for(store_id=store_id, alias=alias,
                              allow_default=not store_id)
        if not hook:
            raise GroupNotBound(
                f"门店 {store_id or '—'} 未绑定飞书群，已跳过（不回落其他门店群）")
        return send_card_webhook(card, hook=hook, alias=a)
    # 兼容老配置：只配了 SENTINEL_FEISHU_WEBHOOK 的单群模式，全部发那一个群
    if webhook_url():
        return send_card_webhook(card, alias="DEFAULT")
    return send_card(chat_id, card)


def send_test_card(chat_id: str = "", alias: str = "", **kw) -> dict:
    """给群里发测试卡片。有 webhook 自动切成链接模式（按钮改跳转）。"""
    link = bool(webhook_url() or webhooks())
    return deliver(test_card(link_mode=link, **kw), chat_id, alias=alias)


# ============================================================
# 长连接（WebSocket）双向交互
# ------------------------------------------------------------
# 为什么用长连接而不是 HTTP 回调：本地开发没有公网地址，飞书的回调
# 根本打不进来；长连接是我们主动连出去，本机也能收 card.action.trigger。
#
# 三条工程约束：
#  1. 飞书要求 3 秒内响应 —— 落库必须甩给线程，回调立刻回 toast，
#     否则飞书会判定超时并重推（表现为"点一次，处理两次"）
#  2. 断线必须自愈 —— SDK 自带 auto_reconnect，外面再套一层指数退避兜底
#  3. 缺配置/缺依赖只告警 —— 不能让飞书配错把整个 Web 服务拖死
# ============================================================
_ws_lock = threading.Lock()
_ws_started = False
_ws_state: dict[str, Any] = {
    "started": False, "connected": False, "started_at": None,
    "last_event_at": None, "last_event": None, "last_error": None,
    "events": 0,
}
# main.py 启动时注入：fn(parsed_dict) -> str（返回一句结果，用于日志）
_action_handler: Callable[[dict], str] | None = None


def set_action_handler(fn: Callable[[dict], str]) -> None:
    """把「写库」这一步交给调用方，避免 feishu_service 反向依赖 main。"""
    global _action_handler
    _action_handler = fn


def _toast(kind: str, content: str):
    """回给飞书的 toast（卡片右上角/底部的小提示）。"""
    from lark_oapi.event.callback.model.p2_card_action_trigger import (
        P2CardActionTriggerResponse)
    return P2CardActionTriggerResponse({"toast": {"type": kind, "content": content}})


def _run_action_async(ev: dict) -> None:
    """后台线程落库。这里绝不能抛异常，否则线程静默死掉、事件丢失。"""
    try:
        if _action_handler is None:
            _log("收到回调但未注册处理器，已忽略")
            return
        result = _action_handler(ev)
        _log(f"写入结果：{result}")
    except Exception as exc:
        _log(f"写入失败：{type(exc).__name__}: {exc}")


def _on_card_action(data) -> Any:
    """lark_oapi 的 card.action.trigger 回调。必须秒回，不能在这里查库。"""
    try:
        header = getattr(data, "header", None)
        event = getattr(data, "event", None)
        action = getattr(event, "action", None) if event else None
        value = (getattr(action, "value", None) or {}) if action else {}
        operator = ""
        if event is not None and getattr(event, "operator", None) is not None:
            operator = str(getattr(event.operator, "open_id", "") or "")
        token = str(getattr(event, "token", "") or "") if event else ""

        _ws_state["last_event_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        _ws_state["events"] = int(_ws_state.get("events") or 0) + 1
        _log(f"收到卡片回调 action={value.get('action')} "
             f"anomaly={value.get('anomaly_id') or '(未绑定)'} operator={operator or '-'}")

        # 未绑定异常的测试卡片：只证明链路通，不落库。
        # 这一步必须放在 parse_callback 之前 —— 它会把"缺 anomaly_id"当错误抛，
        # 而测试卡片本来就是故意不带异常的。
        if not (value.get("anomaly_id") and value.get("store_id")
                and value.get("biz_date")):
            _ws_state["last_event"] = {"action": value.get("action") or "",
                                       "anomaly_id": "", "operator": operator}
            return _toast("success", "链路正常：服务端已收到点击")

        payload = {"header": {"event_id": str(getattr(header, "event_id", "") or ""),
                              "event_type": "card.action.trigger", "token": token},
                   "event": {"operator": {"open_id": operator},
                             "action": {"value": value}}}
        kind, parsed = parse_callback(payload)
        _ws_state["last_event"] = {"action": value.get("action"),
                                   "anomaly_id": value.get("anomaly_id") or "",
                                   "operator": operator}

        if kind == "ignore":
            return _toast("success", "已收到")
        if not parsed.get("disposition"):
            return _toast("error", f"不支持的动作 {parsed.get('action_code')}")

        threading.Thread(target=_run_action_async, args=(parsed,),
                         name="feishu-action", daemon=True).start()
        return _toast("success", "已收到，正在写入")
    except CallbackError as exc:
        _log(f"回调解析失败：{exc}")
        return _toast("error", str(exc))
    except Exception as exc:                      # 兜底：绝不让 SDK 线程崩掉
        _log(f"回调异常：{type(exc).__name__}: {exc}")
        return _toast("error", "服务端处理异常，请查看后端日志")


def _lark_available() -> bool:
    """只探测包在不在，**不 import**。

    lark_oapi 的 ws 模块在 import 时会执行 `loop = asyncio.get_event_loop()`。
    如果在 FastAPI 的 lifespan（主线程、事件循环正在跑）里 import，
    它就把 SDK 的模块级 loop 绑到了 uvicorn 的 loop 上，
    之后 `loop.run_until_complete(...)` 必然抛
    "This event loop is already running"。所以这里只用 find_spec。
    """
    import importlib.util
    try:
        return importlib.util.find_spec("lark_oapi") is not None
    except (ImportError, ValueError):
        return False


def init_ws_client(block: bool = True):
    """建立长连接。block=True 时会一直阻塞（SDK 内部维持心跳）。"""
    import asyncio

    if not (_app_id() and _app_secret()):
        raise RuntimeError("未配置 SENTINEL_FEISHU_APP_ID / SENTINEL_FEISHU_APP_SECRET")

    import lark_oapi as lark
    from lark_oapi.ws import Client as WSClient

    # SDK 用的是模块级 loop（不是传参），必须把它指到本线程这个还没跑的 loop，
    # 否则就会去 run 主线程那个正在跑的 loop，直接报 already running。
    import lark_oapi.ws.client as _wsmod
    loop = asyncio.get_event_loop()
    if getattr(_wsmod, "loop", None) is not loop:
        _wsmod.loop = loop

    handler = (lark.EventDispatcherHandler.builder("", "")
               .register_p2_card_action_trigger(_on_card_action)
               .build())

    ws = WSClient(_app_id(), _app_secret(),
                  event_handler=handler,
                  log_level=_sdk_log_level(),
                  auto_reconnect=True)
    _log("长连接握手…（这一步没有输出通常是在等飞书分配网关）")

    # SDK 不暴露 on_connected 回调，用轮询 _conn 判断真实连接状态，
    # 免得状态接口一直显示 connected=false 让人误判。
    def _watch(w):
        for _ in range(30):
            time.sleep(1)
            if getattr(w, "_conn", None) is not None:
                _ws_state["connected"] = True
                _log("长连接已建立，可以点卡片按钮了")
                return

    threading.Thread(target=_watch, args=(ws,), name="feishu-ws-watch",
                     daemon=True).start()

    if not block:
        return ws
    ws.start()                                   # 阻塞直到连接断开
    _ws_state["connected"] = False


def _ws_loop() -> None:
    """外层自愈：SDK 自带重连，这里再兜一层，防止 start() 抛异常后彻底失联。

    必须先给本线程装一个**自己的** event loop 再 import SDK：
    SDK 取的是 get_event_loop()，拿到 uvicorn 那个正在跑的 loop 就废了。
    """
    import asyncio

    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)

    delay = 3
    while True:
        try:
            init_ws_client(block=True)
            _log("长连接已断开（SDK 返回），5 秒后重连")
            delay = 5
        except Exception as exc:
            _ws_state["last_error"] = f"{type(exc).__name__}: {exc}"
            _ws_state["connected"] = False
            _log(f"长连接异常：{type(exc).__name__}: {exc}；{delay}s 后重试")
        time.sleep(delay)
        delay = min(delay * 2, 60)


def start_ws_background() -> bool:
    """FastAPI 启动时调用。返回是否真的拉起了线程（便于日志说明原因）。"""
    global _ws_started
    with _ws_lock:
        if _ws_started:
            return False
        if not (_app_id() and _app_secret()):
            _log("未配置 APP_ID/SECRET，长连接未启动（Web 端功能不受影响）")
            return False
        if not _lark_available():
            _log("未安装 lark-oapi，长连接未启动：pip install lark-oapi")
            return False
        _ws_started = True
        _ws_state["started"] = True
        _ws_state["started_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    threading.Thread(target=_ws_loop, name="feishu-ws", daemon=True).start()
    _log(f"长连接线程已启动 app_id={_app_id()[:8]}…　"
         f"（终端出现「收到卡片回调」即代表双向打通）")
    return True


def ws_status() -> dict:
    """给 /api/feishu/status 用：一眼看出卡在哪一环。"""
    return {
        "sdk_installed": _lark_available(),
        "app_id_configured": bool(_app_id()),
        "app_secret_configured": bool(_app_secret()),
        "chat_id_configured": bool(default_chat_id()),
        "webhook_configured": bool(webhook_url()),
        "handler_registered": _action_handler is not None,
        **_ws_state,
    }
