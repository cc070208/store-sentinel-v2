# -*- coding: utf-8 -*-
"""
app.py
======
【第三步】「门店经营异常哨兵 Agent」Streamlit 前端

页面结构（严格对齐 PRD 第 5 节）：
    侧边栏  ① 数据上传区（4 张 CSV / 内置样例）  ② 门店筛选（店长数据隔离）  ③ 日期
    主区域  ③ 经营看板（三大指标 + 偏离度 + 14 日趋势与滑动基线）
            ④ 异常清单表格（异常编号/类型/触发依据/AI归因/AI建议/状态）
            ⑤ 处置交互（指派跟进 / 填理由忽略 → 状态变更 + 留痕）
            ⑥ 缺数据兜底（指标置灰 + 红字警告，但不阻塞其他指标）

启动：
    streamlit run app.py
"""

from __future__ import annotations

import json
import os
import sys
import time
from datetime import date, datetime, timedelta
from html import escape as _esc

# ---- 阶段计时（只读诊断，SENTINEL_TIMING=1 才有输出）----
# 为什么留在这里而不是临时加：Streamlit 的 rerun 会把整个脚本重跑一遍，
# 「哪一段慢」必须用数据说话，靠猜会改错地方。
_T0 = time.perf_counter()
_TIMING = os.environ.get("SENTINEL_TIMING") == "1"
_LAST = [0.0]


def _mark(label: str) -> None:
    if not _TIMING:
        return
    now = time.perf_counter()
    print(f"[timing] {label:<28} +{now - _LAST[0]:6.3f}s  "
          f"(累计 {now - _T0:6.3f}s)", file=sys.stderr, flush=True)
    _LAST[0] = now

import pandas as pd
import streamlit as st

from agent_logic import (
    TABLE_SPECS,
    analyze_anomaly,
    available_dates,
    available_stores,
    build_daily_metrics,
    check_schedule_coverage,
    detect_anomalies,
    load_demo_sources,
    load_tables,
    recommend_assignees,
)
import health as _health
from privacy import overall_clean, redact_sources, total_residual
from llm_provider import (
    PROTOCOL_HINTS,
    PROTOCOLS,
    PROVIDERS,
    PROVIDER_ORDER,
    Account,
    LLMClient,
    LLMConfig,
    account_to_config,
    load_config,
    make_account_from_preset,
    save_config,
    slugify_id,
)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
LOG_PATH = os.path.join(BASE_DIR, "disposition_log.csv")   # 处置留痕的 CSV 备份（导出用）

# ============================================================
# 数据层接入
# ------------------------------------------------------------
# 处置留痕、界面状态、反馈、追问全部落到 data/sentinel.db。
#
# 设计原则：**库永远不是单点**。
#   库能用 → 读写库，CSV/json 退化成导出与备份；
#   库不可用（没装依赖、权限不足、文件损坏）→ 自动回退到原来的 CSV/json 路径，
#   页面照常可用，只在侧边栏显示一行「降级运行」提示。
# 一个内部工具不该因为数据库建表失败就整站打不开。
# ============================================================
try:
    import ask
    import feedback as _fb
    import notify
    import review
    import roles
    import sentinel_db as _db
    import rule_config as _rcfg
    _DB_IMPORT_ERROR = ""
except Exception as _exc:                      # 依赖缺失 / 语法错误都兜住
    _db = None
    _fb = None
    ask = None
    notify = None
    review = None
    roles = None
    _rcfg = None
    _DB_IMPORT_ERROR = f"{type(_exc).__name__}: {_exc}"

# 阈值：一次读盘，全页共用。
# 为什么不每次用时现读：一页里要读十几处（判定、文案、滑块默认值、缓存 key），
# 每次都查库既慢又可能出现"滑块显示 3.0、判定用 3.5"的撕裂。
try:
    _THR = _rcfg.load() if _rcfg is not None else {}
except Exception:
    _THR = {}
if not _THR and _rcfg is not None:
    _THR = _rcfg.defaults()


@st.cache_resource(show_spinner=False)
def _boot_db() -> dict:
    """建库+建表只做一次（跨会话共享），失败返回 error 而不抛异常。"""
    if _db is None:
        return {"ok": False, "error": _DB_IMPORT_ERROR or "数据层未加载"}
    try:
        return _db.init_db()
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


_DB_INFO = _boot_db()
DB_READY = bool(_DB_INFO.get("ok"))

# ============================================================
# 界面状态持久化
# ------------------------------------------------------------
# Streamlit 的 session_state 是**会话级**的：刷新页面 = 新会话 = 全部回到默认值。
# 对一个要演示、要反复切日期的看板来说这是硬伤 —— 每次刷新都得重新选门店、
# 选日期、重传 5 张表。
#
# 业界常见两条路：
#   ① st.query_params：把状态放进 URL（可分享、刷新不丢），但只适合少量短值，
#      且会把地址栏搞得很脏，文件更是放不进去；
#   ② 本地状态文件 + 上传文件落盘：**单机工具**的标准做法，刷新/关标签/重开浏览器
#      都能恢复，也不用引入数据库。
# 这里选 ②。多用户部署时把它换成 Redis/DB + 会话 cookie 即可，接口形状不用变。
# ============================================================
UI_STATE_PATH = os.path.join(BASE_DIR, "ui_state.json")
UPLOAD_DIR = os.path.join(BASE_DIR, "uploads")


def _load_ui_state_json() -> dict:
    """老路径：读 ui_state.json。现在只在库不可用时兜底。"""
    try:
        with open(UI_STATE_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


_UI_BIZ_KEYS = ("store", "day", "source_mode", "baseline_mode", "uploads")


def load_ui_state() -> dict:
    """
    读上次的界面状态。优先读库，但**不能因为库里有别的键就丢掉 json 里的业务状态**。

    这里踩过一个坑：第一次升级时，库里已经有 `_disposition_csv_migrated_at`
    这种标记键，如果只判断「库非空就用库」，旧 ui_state.json 里的门店/日期
    会被整体丢弃 —— 用户看到的就是「升级完门店跳了、日期跳了」，等于又重置了一次。

    正确做法：库里没有业务键时，把 json 整体回填进库，再返回合并结果。
    回填只发生一次，之后以库为准。
    """
    db_data = {}
    if DB_READY:
        try:
            db_data = _db.load_ui_state() or {}
        except Exception:
            db_data = {}

    if any(k in db_data for k in _UI_BIZ_KEYS):
        return db_data

    legacy = _load_ui_state_json()
    if legacy:
        if DB_READY:
            try:
                _db.save_ui_state(legacy)     # 一次性回填，之后以库为准
            except Exception:
                pass
        return {**legacy, **db_data}          # 库里的标记键优先，业务键来自 json
    return db_data


def _save_ui_state_json(patch: dict) -> None:
    try:
        cur = _load_ui_state_json()
        cur.update(patch)
        with open(UI_STATE_PATH, "w", encoding="utf-8") as f:
            json.dump(cur, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


def save_ui_state(patch: dict) -> None:
    """
    只更新变化的键。写库失败自动落到 json，两边都失败就静默（只读目录也能跑）。
    """
    if not patch:
        return
    try:
        cur = load_ui_state()
        if all(cur.get(k) == v for k, v in patch.items()):
            return
    except Exception:
        pass
    if DB_READY:
        try:
            if _db.save_ui_state(patch):
                return
        except Exception:
            pass
    _save_ui_state_json(patch)


def _upload_path(key: str, name: str) -> str:
    """上传文件在磁盘上的落点：同名覆盖，避免越存越多。"""
    safe = "".join(ch for ch in str(name) if ch not in '\\/:*?"<>|')
    return os.path.join(UPLOAD_DIR, f"{key}__{safe}")


def persist_upload(key: str, file) -> None:
    """把上传的文件落到 uploads/，并登记到 ui_state，刷新后还能读回来。"""
    try:
        os.makedirs(UPLOAD_DIR, exist_ok=True)
        name = str(getattr(file, "name", "") or f"{key}.dat")
        data = file.getvalue() if hasattr(file, "getvalue") else file.read()
        with open(_upload_path(key, name), "wb") as f:
            f.write(data)

        reg = dict(load_ui_state().get("uploads") or {})
        names = reg.get(key) or []
        if isinstance(names, str):
            names = [names]
        if name not in names:
            names.append(name)
        reg[key] = names
        save_ui_state({"uploads": reg})
    except Exception:
        pass


def load_saved_uploads(key: str) -> list:
    """
    读回上次保存的上传文件，包成带 .name 的 BytesIO。

    为什么是 BytesIO：下游 read_uploaded_csv / read_schedule_file 只要求
    「有 .name、能 seek」，补个 name 就完全兼容，不用改解析逻辑。
    """
    import io

    reg = load_ui_state().get("uploads") or {}
    names = reg.get(key) or []
    if isinstance(names, str):
        names = [names]

    class _Saved(io.BytesIO):
        def __init__(self, path: str, n: str):
            with open(path, "rb") as f:
                super().__init__(f.read())
            self.name = n

    out = []
    for n in names:
        path = _upload_path(key, n)
        if os.path.exists(path):
            try:
                out.append(_Saved(path, n))
            except Exception:
                continue
    return out


def clear_saved_uploads(key: str | None = None) -> None:
    """清空已保存的上传（想换一套表、或回到内置数据时用）。"""
    reg = dict(load_ui_state().get("uploads") or {})
    keys = [key] if key else list(reg)
    for k in keys:
        names = reg.get(k) or []
        if isinstance(names, str):
            names = [names]
        for n in names:
            try:
                os.remove(_upload_path(k, n))
            except Exception:
                pass
        reg.pop(k, None)
    save_ui_state({"uploads": reg})


def _stretch_kwargs() -> dict:
    """
    组件宽度参数的版本兼容垫片。

    Streamlit 1.49 起把 `**STRETCH` 改成了 `width="stretch"`，
    旧参数会在 2025-12-31 后移除。这里按版本自动选，两边都能跑。
    """
    try:
        from streamlit import __version__

        cur = tuple(int(x) for x in __version__.split(".")[:2])
        if cur >= (1, 49):
            return {"width": "stretch"}
    except Exception:
        pass
    return {"use_container_width": True}


def _st_version() -> tuple[int, ...]:
    try:
        from streamlit import __version__

        return tuple(int(x) for x in __version__.split(".")[:2])
    except Exception:
        return (0, 0)


STRETCH = _stretch_kwargs()

# ---------- 日期中文化（全站统一走这里，避免各处各写一套格式）----------
_CN_WEEK = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")


def cn_date(d, with_week: bool = False, short: bool = False) -> str:
    """
    日期统一显示成中文。

        2026-10-24                → 2026年10月24日
        2026-10-24, short=True    → 10月24日
        2026-10-24, with_week     → 2026年10月24日 周六

    传进来 None / NaT / 非法字符串时降级成原样文本，绝不抛异常
    （表格里某行日期脏掉不该把整页搞崩）。
    """
    try:
        ts = pd.Timestamp(d)
        if pd.isna(ts):
            return "—"
    except Exception:
        return str(d)
    txt = f"{ts.month}月{ts.day}日" if short else f"{ts.year}年{ts.month}月{ts.day}日"
    if with_week:
        txt += " " + _CN_WEEK[ts.weekday()]
    return txt


def _live_kwargs() -> dict:
    """
    st.text_input 默认只在回车/失焦时提交，搜索框要"边打边筛"就得开 live=True。
    老版本没有这个参数，按签名探测一下再决定。
    """
    try:
        import inspect

        return {"live": True} if "live" in inspect.signature(st.text_input).parameters else {}
    except Exception:
        return {}


LIVE = _live_kwargs()

# 思考模式 / 思考强度的「中文标签 → API 取值」映射
THINK_OPTIONS: dict[str, str] = {"默认": "", "开启": "enabled", "关闭": "disabled"}
EFFORT_OPTIONS: dict[str, str] = {"默认": "", "低": "low", "高": "high", "最高": "max"}

st.set_page_config(
    page_title="门店经营异常哨兵 Agent",
    page_icon="🛰️",
    layout="wide",
    initial_sidebar_state="expanded",
)


# ============================================================
# 1. 样式（浅色主题；指标卡片置灰靠 .grey 类）
# ============================================================
st.markdown("""
<style>
  .block-container { padding-top: 1.6rem; max-width: 1320px; }

  /* 指标卡片 */
  .metric-card {
      border: 1px solid #E4E7EC; border-radius: 14px; padding: 16px 18px;
      background: #FFFFFF; box-shadow: 0 1px 2px rgba(16,24,40,.05); height: 100%;
  }
  .metric-card.grey { background: #F7F8FA; border: 1px dashed #D0D5DD; }
  .metric-label { font-size: 13px; color: #667085; font-weight: 600; letter-spacing: .2px; }
  .metric-value { font-size: 30px; font-weight: 700; color: #101828; margin: 8px 0 4px; line-height: 1.1; }
  .metric-card.grey .metric-value { color: #98A2B3; }
  .metric-delta { font-size: 13px; font-weight: 600; }
  .delta-bad  { color: #D92D20; }
  .delta-good { color: #067647; }
  .delta-flat { color: #667085; }
  .metric-sub { font-size: 12px; color: #98A2B3; margin-top: 6px; line-height: 1.5; }
  /* 老师要求「小字默认折叠」：口径与基线不该占首屏高度，
     但也不该藏起来 —— 用原生 details，点一下就看，不依赖 JS。 */
  .metric-fold { margin-top: 8px; }
  .metric-fold > summary {
      font-size: 11.5px; color: #98A2B3; cursor: pointer; list-style: none;
      user-select: none; display: inline-block;
  }
  .metric-fold > summary::-webkit-details-marker { display: none; }
  .metric-fold > summary::before { content: "▸ "; }
  .metric-fold[open] > summary::before { content: "▾ "; }
  .metric-fold > summary:hover { color: #667085; }

  /* 状态徽章 */
  .badge { display: inline-block; padding: 2px 10px; border-radius: 999px; font-size: 12px; font-weight: 600; }
  .b-wait  { background: #FEF3F2; color: #B42318; }
  .b-done  { background: #ECFDF3; color: #067647; }
  .b-ignore{ background: #F2F4F7; color: #475467; }
  .b-high  { background: #FEF3F2; color: #B42318; }
  .b-mid   { background: #FFFAEB; color: #B54708; }

  /* 切片 JSON 展示 */
  .slice-box { background:#F9FAFB; border:1px solid #EAECF0; border-radius:10px;
               padding:12px 14px; font-size:12px; color:#344054; overflow-x:auto; }

  /* 模型选择弹层：把 tertiary 按钮做成左对齐的列表项，而不是居中的按钮 */
  [data-testid="stPopoverBody"] [data-testid="stBaseButton-tertiary"] {
      justify-content: flex-start !important;
      text-align: left !important;
      padding: 6px 10px !important;
      border-radius: 8px !important;
      min-height: 34px;
  }
  /* 真正让文字居中/靠左的是按钮里那层 flex 容器，必须打在它身上 */
  [data-testid="stPopoverBody"] [data-testid="stBaseButton-tertiary"] > div {
      justify-content: flex-start !important;
      width: 100% !important;
  }
  [data-testid="stPopoverBody"] [data-testid="stBaseButton-tertiary"] p {
      text-align: left !important;
      font-size: 14px !important;
      font-weight: 500 !important;
      color: #101828 !important;   /* 避免点击后继承主题色，看起来像报错 */
  }
  [data-testid="stPopoverBody"] [data-testid="stBaseButton-tertiary"]:hover {
      background: #F2F4F7 !important;
  }
  /* 分组标题再淡一点，接近参考图的灰字分组 */
  [data-testid="stPopoverBody"] [data-testid="stCaptionContainer"] p {
      font-size: 12px !important;
      color: #98A2B3 !important;
      margin: 6px 0 2px 2px !important;
  }

  /* ------------------------------------------------------------------
     隐藏 Streamlit 内置的英文工具栏（Download as CSV / Download as PNG /
     Search / Fullscreen …）。
     Streamlit 前端把这些文案硬编码在 JS 里，没有任何 locale 配置项，
     改不了文字就只能藏掉；下载功能改由各区块下方的中文按钮提供。
     ------------------------------------------------------------------ */
  [data-testid="stElementToolbar"] { display: none !important; }

  /* ==================================================================
     v3 主题：对齐《异常哨兵_原型v3.html》
     --------------------------------------------------------------
     令牌直接抄 v3 的 :root，不再自己调色 —— 两版看起来要是同一个产品，
     而不是"参考了某个风格"。
     覆盖 Streamlit 默认值时必须带 !important：它的样式是运行时注入的，
     优先级比页面里的 style 高。
     ================================================================== */
  :root{
    --v3-bg:#f2f5f9; --v3-card:#ffffff; --v3-ink:#1a2433; --v3-sub:#6b7a90;
    --v3-line:#e2e8f1; --v3-red:#d92d20; --v3-orange:#c77700; --v3-blue:#2b5bd7;
    --v3-green:#1a7f4b; --v3-purple:#5b3fd6; --v3-gray:#8b97a8; --v3-radius:12px;
  }
  .stApp{ background:var(--v3-bg) !important; }
  html, body, [class*="css"]{
    font-family:-apple-system,BlinkMacSystemFont,"PingFang SC","Microsoft YaHei",sans-serif;
  }
  /* Streamlit 的 header 是 fixed 的，不处理会把页面标题盖住一半 */
  [data-testid="stHeader"]{ background:transparent !important; }
  /* 紧凑：压缩主区顶部留白（3.4rem → 1.5rem）+ 底部 */
  .block-container{ padding-top:1.5rem !important; padding-bottom:1rem !important; max-width:1180px !important; }

  /* 侧栏：白底 + 右侧细线，v3 的 header 也是白底细线 */
  [data-testid="stSidebar"]{ background:var(--v3-card) !important;
                             border-right:1px solid var(--v3-line); }
  [data-testid="stSidebar"] .block-container{ padding-top:.9rem; }

  /* 紧凑：全局压缩垂直元素间距（大片留白的元凶之一） */
  [data-testid="stVerticalBlock"] > div { gap: 0.4rem !important; }
  /* 紧凑：压缩折叠面板内外边距 */
  div[data-testid="stExpander"] { margin-bottom: 0.5rem !important; }
  .streamlit-expanderHeader { padding-top: 0.3rem !important; padding-bottom: 0.3rem !important; }

  /* 标题 */
  h2{ font-size:17px !important; font-weight:700 !important; color:var(--v3-ink) !important; }
  h3{ font-size:14px !important; font-weight:600 !important; color:var(--v3-ink) !important;
      margin:14px 0 6px !important; }
  h4{ font-size:13.5px !important; font-weight:600 !important; color:var(--v3-ink) !important;
      margin:12px 0 5px !important; }

  /* 按钮：v3 的 .btn / .btn.primary / .btn.ghost */
  .stButton>button, .stDownloadButton>button, .stFormSubmitButton>button{
    border-radius:8px !important; border:1px solid var(--v3-line) !important;
    background:#fff !important; color:var(--v3-ink) !important;
    font-size:13px !important; font-weight:500 !important;
    padding:7px 13px !important; box-shadow:none !important;
    min-height:36px;
  }
  .stButton>button:hover, .stDownloadButton>button:hover{
    border-color:#c9d4e3 !important; background:#fafbfd !important; color:var(--v3-ink) !important;
  }
  .stButton>button[kind="primary"], .stFormSubmitButton>button[kind="primary"]{
    background:var(--v3-blue) !important; border-color:var(--v3-blue) !important; color:#fff !important;
  }
  .stButton>button[kind="primary"]:hover{
    background:#24499f !important; border-color:#24499f !important;
  }

  /* 输入类 */
  .stTextInput input, .stTextArea textarea, .stNumberInput input, .stDateInput input{
    border-radius:8px !important; font-size:13px !important;
  }
  .stTextInput>div>div, .stTextArea>div>div, .stSelectbox>div>div, .stDateInput>div>div{
    border-radius:8px !important; border-color:var(--v3-line) !important;
  }

  /* 带边框容器 → v3 的 .row / .card */
  [data-testid="stVerticalBlockBorderWrapper"]{
    border-radius:var(--v3-radius) !important;
    border-color:var(--v3-line) !important;
    background:var(--v3-card) !important;
  }

  /* expander → v3 的 .fold */
  [data-testid="stExpander"] details{
    border:1px solid var(--v3-line) !important; border-radius:8px !important;
    background:#fff !important;
  }
  [data-testid="stExpander"] summary{ font-size:13px !important; font-weight:500 !important; }

  /* 顶部导航 → v3 的 pill 药丸
     st.segmented_control 的 DOM 是 [data-testid="stButtonGroup"] 里一排 button，
     原生样式是"连体按钮 + 主题色描边"，和设计稿的独立白药丸不是一回事，
     所以圆角/间距/选中态都要重写。选中态靠 aria-checked，不是 aria-selected。 */
  [data-testid="stButtonGroup"] > div { gap:6px !important; flex-wrap:wrap; }
  [data-testid="stButtonGroup"] button{
    border:1px solid var(--v3-line) !important; border-radius:999px !important;
    background:#fff !important; color:var(--v3-sub) !important;
    font-size:13px !important; font-weight:500 !important;
    min-height:32px !important; padding:4px 15px !important;
    box-shadow:none !important; white-space:nowrap;
  }
  [data-testid="stButtonGroup"] button:hover{
    border-color:#c9d4e3 !important; color:var(--v3-ink) !important;
  }
  [data-testid="stButtonGroup"] button[aria-checked="true"]{
    background:var(--v3-ink) !important; border-color:var(--v3-ink) !important;
  }
  [data-testid="stButtonGroup"] button[aria-checked="true"] *{ color:#fff !important; }

  /* 表格 */
  [data-testid="stDataFrame"]{
    border:1px solid var(--v3-line); border-radius:10px; overflow:hidden;
  }

  /* metric → v3 的 .card */
  [data-testid="stMetric"]{
    background:#fff; border:1px solid var(--v3-line);
    border-radius:var(--v3-radius); padding:12px 14px;
  }
  [data-testid="stMetricLabel"] p{ font-size:12px !important; color:var(--v3-sub) !important; }
  [data-testid="stMetricValue"]{ font-size:25px !important; font-weight:700 !important; }

  /* ---------- v3 组件类 ---------- */
  /* 行卡片：左侧严重度色条 + 标题 + 右侧偏离值 + 状态标签 */
  .v3-sev{ width:8px; border-radius:4px; }
  .v3-sev.high{ background:var(--v3-red); }
  .v3-sev.mid { background:var(--v3-orange); }
  .v3-sev.low { background:var(--v3-blue); }
  .v3-row-title{ font-weight:600; font-size:14px; color:var(--v3-ink); line-height:1.45; }
  .v3-row-sub{ font-size:12px; color:var(--v3-sub); margin-top:2px; line-height:1.5; }
  .v3-delta{ font-weight:700; font-size:15px; }
  .v3-delta.high{ color:var(--v3-red); }
  .v3-delta.mid { color:var(--v3-orange); }
  .v3-delta.low { color:var(--v3-blue); }

  /* 标签：v3 的 .tag */
  .v3-tag{ display:inline-block; font-size:11px; padding:2px 8px;
           border-radius:999px; border:1px solid; white-space:nowrap; }
  .v3-tag.pending { background:#fff4e5; color:#a35c00; border-color:#f6dfb3; }
  .v3-tag.done    { background:#eefaf3; color:var(--v3-green); border-color:#bfe3cf; }
  .v3-tag.assigned{ background:#f3f7ff; color:var(--v3-blue); border-color:#cfdcf9; }
  .v3-tag.degraded{ background:#f4f5f7; color:var(--v3-gray); border-color:#dde2ea; }

  /* 触发依据：v3 的 .reason-chip */
  .v3-chip{ background:#f3f7ff; border:1px solid #d6e2ff; color:#24468f;
            border-radius:8px; padding:8px 10px; font-size:13px; line-height:1.6; }
  /* AI 归因：v3 的 .ai-suggest */
  .v3-ai{ background:#f7f4ff; border:1px solid #e0d7ff; color:#3f2e96;
          border-radius:8px; padding:8px 10px; font-size:13px; line-height:1.6; }
  /* 键值行：v3 的 .kv */
  .v3-kv{ display:flex; flex-wrap:wrap; gap:6px 18px; font-size:12.5px;
          color:var(--v3-sub); margin-top:4px; }
  .v3-kv b{ color:var(--v3-ink); font-weight:600; }
  /* 提示条：v3 的 .tip */
  .v3-tip{ background:#f3f7ff; border:1px solid #d6e2ff; border-radius:10px;
           padding:9px 12px; font-size:12px; color:#24468f; line-height:1.6; }
  .v3-tip.warn{ background:#fffaf0; border-color:#f6dfb3; color:#7d5a00; }
  /* 对话气泡：v3 的 .msg */
  .v3-msg-user{ align-self:flex-end; background:var(--v3-blue); color:#fff;
                border-radius:12px 12px 4px 12px; padding:8px 11px; font-size:13px;
                max-width:88%; margin:8px 0 6px auto; line-height:1.6; }
  .v3-msg-ai{ background:#fff; border:1px solid var(--v3-line);
              border-radius:12px 12px 12px 4px; padding:8px 11px; font-size:13px;
              max-width:92%; margin:0 0 6px; line-height:1.65; white-space:pre-wrap; }
  .v3-cite{ color:var(--v3-sub); font-size:11px; display:block; margin-top:6px;
            border-top:1px dashed var(--v3-line); padding-top:4px; }

  /* ============================================================
     SaaS 化：原生壳子 + 侧边栏折叠块 + 滑块 + 上传区
     ------------------------------------------------------------
     这一段的取舍：
       · 只改"看起来像工具"的地方（菜单、边框、间距），不动信息结构；
       · 选择器尽量挂在 data-testid 上 —— class 名会随版本变，
         data-testid 是 Streamlit 对外承诺的稳定钩子。
     ============================================================ */

  /* 1) 隐掉开发期痕迹：右上角菜单 / 部署按钮 / 页脚 / 原生页眉 */
  #MainMenu { visibility: hidden; }
  footer { visibility: hidden; }
  header { visibility: hidden; }
  [data-testid="stToolbar"] { display: none !important; }
  [data-testid="stDecoration"] { display: none !important; }
  [data-testid="stStatusWidget"] { display: none !important; }
  /* 侧边栏折叠按钮：按设计要求隐藏。
     代价是侧边栏无法再收起（窄屏时更明显），换来的是"没有原生的那根小箭头"。 */
  [data-testid="stSidebarCollapseButton"] { display: none !important; }
  [data-testid="stSidebarHeader"] { display: none !important; }

  /* 2) 侧边栏：折叠块之间的呼吸感
     原来每块紧贴在一起，五块连成一片，看不出边界。 */
  /* 折叠块 = 卡片：白底、1px 浅灰边、8px 圆角、一层几乎看不见的阴影。
     阴影很淡是故意的 —— 侧边栏里 8 张卡片，阴影一重就变成"一堆浮起来的块"。 */
  [data-testid="stSidebar"] [data-testid="stExpander"] {
      margin: 0 0 8px 0 !important;
      border: 1px solid #E5E7EB !important;
      border-radius: 8px !important;
      background: #FFFFFF !important;
      box-shadow: 0 1px 2px rgba(16,24,40,.04) !important;
      overflow: hidden;
  }
  [data-testid="stSidebar"] [data-testid="stExpander"] summary {
      padding: 9px 12px !important;
      font-size: 13px !important;
      font-weight: 600 !important;
      color: #344054 !important;
  }
  [data-testid="stSidebar"] [data-testid="stExpander"] summary:hover {
      background: #F9FAFB !important;
  }
  [data-testid="stSidebar"] [data-testid="stExpander"] [data-testid="stExpanderDetails"] {
      padding: 4px 12px 12px 12px !important;
  }
  /* 侧边栏整体：控件之间留 8px，别挤成一坨 */
  [data-testid="stSidebar"] [data-testid="stVerticalBlock"] { gap: 0.45rem !important; }
  [data-testid="stSidebar"] hr { margin: 0.7rem 0 !important; }

  /* 数据状态折叠卡：浏览器原生 <details>
     —— 展开是客户端行为，不经过 streamlit rerun，点击即显示。 */
  .sb-fold{
      border:1px solid #E5E7EB; border-radius:8px; background:#FFFFFF;
      box-shadow:0 1px 2px rgba(16,24,40,.04); margin:0 0 8px 0; overflow:hidden;
  }
  .sb-fold > summary{
      list-style:none; cursor:pointer; padding:9px 12px;
      font-size:12.5px; font-weight:600; color:#344054;
      display:flex; align-items:center; gap:7px;
  }
  .sb-fold > summary::-webkit-details-marker{ display:none; }
  .sb-fold > summary::after{
      content:"⌄"; margin-left:auto; color:#98A2B3; font-size:12px; line-height:1;
  }
  .sb-fold[open] > summary::after{ content:"⌃"; }
  .sb-fold > summary:hover{ background:#F9FAFB; }
  .sb-fold-body{ padding:6px 10px 10px; border-top:1px solid #F2F4F7; }
  .sb-fold-sum{ font-size:11.5px; color:#475467; margin:2px 0 6px; line-height:1.5; }
  .sb-fold-tip{ font-size:11px; color:#B54708; margin-top:6px; line-height:1.5; }
  .sb-tbl{ width:100%; border-collapse:collapse; font-size:11.5px; }
  .sb-tbl th{ text-align:left; font-weight:500; color:#667085;
              padding:4px 3px; border-bottom:1px solid #EAECF0; }
  .sb-tbl td{ padding:4px 3px; border-bottom:1px solid #F2F4F7; color:#344054; }
  .sb-tbl tr:last-child td{ border-bottom:none; }
  .sb-tbl td.num{ text-align:right; font-variant-numeric:tabular-nums; color:#475467; }
  .sb-tbl td.st-ok{ color:#067647; white-space:nowrap; }
  .sb-tbl td.st-warn{ color:#B54708; white-space:nowrap; }
  .sb-tbl td.st-bad{ color:#B42318; white-space:nowrap; font-weight:600; }

  /* 3) 滑块
     踩过的坑：网上流传的 `[data-baseweb="slider"]` 选择器在新版 Streamlit
     上**完全匹配不到**（滑块已经从 baseweb 迁到 react-aria，DOM 变成
     role="group" + 内联样式的嵌套 div，class 是 emotion 哈希，不稳定）。
     所以填充色改由 .streamlit/config.toml 的 primaryColor 统一控制，
     这里只补"形状"——圆点加一圈白边和柔光，让它在浅色轨道上不糊。 */
  [data-testid="stSlider"] [role="slider"] {
      box-shadow: 0 0 0 2px #FFFFFF, 0 1px 4px rgba(46,134,222,.45) !important;
  }
  /* 数值气泡也统一成品牌蓝 */
  [data-testid="stSlider"] [data-testid="stThumbValue"],
  [data-testid="stSlider"] [data-testid="stTickBarMin"],
  [data-testid="stSlider"] [data-testid="stTickBarMax"] {
      color: #2E86DE !important; font-size: 11px !important; font-weight: 600;
  }

  /* 4) 上传区：从"虚线框 + 灰按钮"改成现代拖拽区 */
  [data-testid="stFileUploaderDropzone"] {
      border: 1.5px dashed #D0D5DD !important;
      border-radius: 12px !important;
      background: #FAFBFC !important;
      padding: 14px 12px !important;
      transition: border-color .15s ease, background .15s ease;
  }
  [data-testid="stFileUploaderDropzone"]:hover {
      border-color: #2E86DE !important;
      background: #F5F9FF !important;
  }
  [data-testid="stFileUploaderDropzone"] button {
      border-radius: 8px !important;
      border: 1px solid #D0D5DD !important;
      background: #FFFFFF !important;
      font-size: 12px !important;
  }
  [data-testid="stFileUploaderDropzoneInstructions"] > div > span {
      font-size: 12px !important; color: #475467 !important;
  }

  /* 5) 侧边栏底色：浅灰蓝，与主区白底形成分区
     注意是给内层容器上色 —— 只改外层的话，滚动区还是白的，会露出半截。 */
  [data-testid="stSidebar"],
  [data-testid="stSidebar"] > div,
  [data-testid="stSidebarContent"] {
      background: #F8FAFC !important;
  }

  /* 6) 侧边栏按钮：全宽 + 品牌深蓝 + 白字 + 无边框
     只作用于侧边栏。主区的按钮保留主/次区分 ——
     把「取消」也刷成和「确认」一样的蓝，是能点错的那类设计缺陷。 */
  [data-testid="stSidebar"] .stButton > button,
  [data-testid="stSidebar"] [data-testid="stFormSubmitButton"] > button,
  [data-testid="stSidebar"] [data-testid="stBaseButton-secondary"],
  [data-testid="stSidebar"] [data-testid="stBaseButton-primary"] {
      width: 100% !important;
      background: #1D4ED8 !important;
      color: #FFFFFF !important;
      border: none !important;
      border-radius: 8px !important;
      font-weight: 600 !important;
      box-shadow: 0 1px 2px rgba(29,78,216,.25) !important;
  }
  [data-testid="stSidebar"] .stButton > button:hover,
  [data-testid="stSidebar"] [data-testid="stFormSubmitButton"] > button:hover {
      background: #1E40AF !important;
  }
  /* 禁用态：变浅但不消失，让人知道"有这个操作、现在不能点" */
  [data-testid="stSidebar"] .stButton > button:disabled {
      background: #CBD5E1 !important;
      color: #F8FAFC !important;
      box-shadow: none !important;
  }

  /* 6.5) 顶部状态药丸 */
  .hdr-pill {
      display: inline-flex; align-items: center; gap: 6px;
      background: #ECFDF3; border: 1px solid #ABEFC6; color: #067647;
      font-size: 12px; font-weight: 600; border-radius: 999px;
      padding: 3px 10px; margin: 0 0 10px 0;
  }
  .hdr-pill .dot { width: 6px; height: 6px; border-radius: 50%; background: #12B76A; }

  /* 6.6) 设置页：宽屏三 Tab，卡片化 */
  .settings-tabs [data-testid="stTab"] { font-weight: 600; }
  [data-testid="stTabs"] [data-baseweb="tab-list"] { gap: 4px; }

  /* 7) 信息 Callout：左侧 3px 色条 + 白底，用来放"当前门店/日期/角色"这类上下文 */
  .sb-callout {
      background: #FFFFFF;
      border: 1px solid #E5E7EB;
      border-left: 3px solid #2E86DE;
      border-radius: 6px;
      padding: 8px 10px;
      margin: 2px 0 8px 0;
      font-size: 12px;
      line-height: 1.5;
      color: #344054;
      box-shadow: 0 1px 2px rgba(16,24,40,.03);
  }
  .sb-callout b { color: #101828; font-weight: 600; }
  .sb-callout .sb-sub { color: #667085; }
  .sb-callout.warn { border-left-color: #D97706; background: #FFFCF5; }
  .sb-callout.lock { border-left-color: #7C3AED; }

  /* 5) 主区：页签换成 pill 之后，顶部留白略收紧一点 */
  .block-container { padding-top: 1.2rem; }

  /* ============================================================
     异常详情卡片（对齐评审给的那张图）
     ------------------------------------------------------------
     原来的详情是「左归因 / 右处置」两栏，视线要在左右之间来回跳。
     改成单列分节后，阅读顺序就是判断顺序：
       是什么 → 为什么报警 → 和什么比 → 原因 → 怎么办 → 谁来做
     每节一个灰底小标题，各节内容用白框或浅色块，边框只画一次。
     ============================================================ */
  .dt-head{ display:flex; align-items:flex-start; gap:10px; }
  .dt-bar{ width:4px; border-radius:3px; align-self:stretch; min-height:46px;
           flex:0 0 4px; }
  .dt-bar.high{ background:#d64545; }
  .dt-bar.mid{ background:#e08a2e; }
  .dt-bar.low{ background:#9aa4b2; }
  .dt-title{ font-size:16px; font-weight:650; color:var(--v3-ink); line-height:1.35; }
  .dt-id{ font-size:11.5px; font-weight:400; color:#98A2B3; margin-left:6px;
          letter-spacing:.2px; }
  .dt-sub{ font-size:12.5px; color:var(--v3-sub); margin-top:3px; }
  .dt-right{ margin-left:auto; text-align:right; flex:0 0 auto; }
  .dt-delta{ font-size:23px; font-weight:700; line-height:1.15; letter-spacing:-.3px; }
  .dt-delta.high{ color:#C0392B; }
  .dt-delta.mid{ color:#B5711E; }
  .dt-delta.low{ color:#5F5E5A; }
  .dt-sec{ font-size:12.5px; font-weight:600; color:var(--v3-ink);
           margin:16px 0 6px; letter-spacing:.2px; }
  .dt-sec:first-of-type{ margin-top:12px; }
  .dt-box{ background:#fff; border:1px solid var(--v3-line); border-radius:8px;
           padding:10px 12px; font-size:13px; line-height:1.68; color:#374151; }
  details.dt-box{ padding:0; }
  details.dt-box > summary{ cursor:pointer; list-style:none; padding:10px 12px;
                            font-size:13px; line-height:1.6; color:#374151; }
  details.dt-box > summary::-webkit-details-marker{ display:none; }
  details.dt-box > summary::before{ content:"▸"; color:#98A2B3; margin-right:6px;
                                    display:inline-block; width:9px; }
  details.dt-box[open] > summary::before{ content:"▾"; }
  details.dt-box > summary:hover{ color:var(--v3-ink); }
  .dt-box-body{ border-top:1px solid var(--v3-line); padding:8px 12px 10px 27px;
                font-size:12.5px; color:#5B6472; line-height:1.7; }
  .dt-note{ border-radius:8px; padding:10px 12px; font-size:13px; line-height:1.72; }
  .dt-note.blue{ background:#F3F7FF; border:1px solid #DCE7FB; color:#1F3A6E; }
  .dt-note.purple{ background:#F8F5FF; border:1px solid #E6DDFB; color:#3B2A6B; }
  .dt-note .dt-item{ margin-top:5px; display:flex; gap:6px; }
  .dt-note .dt-item i{ font-style:normal; color:#8F7BC8; font-weight:600; flex:0 0 auto; }
  .dt-meta{ display:flex; flex-wrap:wrap; gap:6px 14px; margin-top:8px;
            font-size:11.5px; color:#7A8494; }
  .dt-who{ background:#fff; border:1px solid var(--v3-line); border-radius:8px;
           padding:10px 12px; font-size:13px; color:#374151; display:flex;
           flex-wrap:wrap; gap:6px 16px; align-items:center; }
  .dt-who b{ color:var(--v3-ink); font-weight:600; }

  /* ============================================================
     8) 折叠面板：零动画 + 固定高度内滚
     ------------------------------------------------------------
     ① 动画为什么光改 details 不够：
        expander 展开时的高度过渡挂在 details 的内容容器上，
        箭头图标的旋转又是另一条独立的 transition，
        只写一条 transition:none 仍会看到 200ms 的滑动/旋转。
        这里把面板内所有节点一起归零，点开即到位。
     ② 高度为什么用变量：
        展开后的内容区固定 --exp-h（300px），超出走内部滚动，
        页面不再被内容"随意拉长"。要调高度只改这一个值。
     ============================================================ */
  :root{ --exp-h: 300px; }

  [data-testid="stExpander"],
  [data-testid="stExpander"] *,
  [data-testid="stExpanderDetails"],
  [data-testid="stExpanderDetails"] *,
  [data-testid="stExpander"] summary,
  [data-testid="stExpander"] summary *{
      transition: none !important;
      transition-duration: 0s !important;
      transition-delay: 0s !important;
      animation: none !important;
      animation-duration: 0s !important;
      animation-delay: 0s !important;
  }
  /* 箭头不做旋转动画，展开/收起直接切换 */
  [data-testid="stExpander"] summary svg,
  [data-testid="stExpander"] summary [data-testid="stExpanderToggleIcon"]{
      transition: none !important;
      transform: none !important;
      rotate: none !important;
  }

  /* 只对展开态生效：收起态若也吃 height:300px，内容虽被裁掉，
     容器仍会占位 —— 每个折叠块下面凭空多出 300px 空白。 */
  [data-testid="stExpander"] details[open] > div,
  [data-testid="stExpander"] details[open] [data-testid="stExpanderDetails"]{
      height: var(--exp-h) !important;
      max-height: var(--exp-h) !important;
      overflow-y: auto !important;
      overflow-x: hidden !important;
      overscroll-behavior: contain;
      scrollbar-gutter: stable;
  }
  /* 收起态显式归零，连内边距一起清掉 */
  [data-testid="stExpander"] details:not([open]) > div,
  [data-testid="stExpander"] details:not([open]) [data-testid="stExpanderDetails"]{
      height: 0 !important;
      max-height: 0 !important;
      min-height: 0 !important;
      padding-top: 0 !important;
      padding-bottom: 0 !important;
      margin: 0 !important;
      overflow: hidden !important;
  }
  [data-testid="stExpanderDetails"]::-webkit-scrollbar{ width:6px; }
  [data-testid="stExpanderDetails"]::-webkit-scrollbar-thumb{
      background:#D0D5DD; border-radius:3px;
  }
  [data-testid="stExpanderDetails"]::-webkit-scrollbar-track{ background:transparent; }

  /* ============================================================
     9) 系统配置页：Tab 内容区零留白
     ------------------------------------------------------------
     留白的三个来源，逐个打掉：
       a. [data-testid="stTabContent"] 自带 16px 上内边距 + margin；
       b. Tab 内每层 stVerticalBlock 的 gap 是 1rem（16px），
          一层套一层，视觉上就是"草原"；
       c. 水平分栏默认 gap 16px，两列之间空得能过车。
     ============================================================ */
  [data-testid="stTabContent"],
  [data-testid="stTabPanel"],
  [data-testid="stTabs"] [role="tabpanel"]{
      padding: 0 !important;
      margin: 0 !important;
      border: none !important;
  }
  [data-testid="stTabContent"] > div,
  [data-testid="stTabContent"] > div > div,
  [data-testid="stTabContent"] [data-testid="stVerticalBlock"],
  [data-testid="stTabContent"] [data-testid="stVerticalBlock"] > div{
      gap: 0.35rem !important;
  }
  [data-testid="stTabContent"] [data-testid="stHorizontalBlock"]{
      gap: 0.75rem !important;
      align-items: flex-start !important;
  }
  /* 列间距：即便 gap="small" 也有 16px，两列之间像隔了一条路。
     Streamlit 把 gap 写在内联样式上，只有 !important 能盖掉。 */
  [data-testid="stHorizontalBlock"]{ gap: 0.75rem !important; }
  [data-testid="stTabContent"] [data-testid="stHorizontalBlock"] > div{
      min-width: 0 !important;
  }
  [data-testid="stTabContent"] hr{ margin: 0.45rem 0 !important; }
  /* divider 本体：默认上下各 1em，一条就吃掉 33px；Tab 内统一压到 6px */
  [data-testid="stMarkdown"] hr,
  [data-testid="stDivider"]{
      margin: 0.38rem 0 !important;
      height: 1px !important;
  }
  /* 只为一条分隔线而存在的容器，不该再有额外高度 */
  [data-testid="stElementContainer"]:has(> [data-testid="stMarkdown"] hr){
      min-height: 0 !important;
      height: auto !important;
  }
  [data-testid="stTabContent"] h1,
  [data-testid="stTabContent"] h2,
  [data-testid="stTabContent"] h3{ margin: 0.15rem 0 0.25rem !important; }
  [data-testid="stTabContent"] [data-testid="stExpander"]{ margin-bottom: 0.2rem !important; }
</style>
""", unsafe_allow_html=True)


# ============================================================
# 2. 工具函数
# ============================================================

def read_uploaded_csv(file) -> pd.DataFrame | None:
    """
    读上传的 CSV，自动尝试多种编码。
    Excel 另存的中文 CSV 常常是 GBK，直接 utf-8 读会炸 —— 这里做兼容。
    """
    if file is None:
        return None
    for enc in ("utf-8-sig", "utf-8", "gbk", "gb18030"):
        try:
            file.seek(0)
            return pd.read_csv(file, encoding=enc)
        except (UnicodeDecodeError, LookupError):
            continue
        except Exception:
            return None
    try:
        file.seek(0)
        return pd.read_csv(file, encoding="utf-8", errors="replace")
    except Exception:
        return None


# 排班表常见的列名别名 —— 排班表是人手工维护的，
# 叫「员工编号」还是「验配师编号」全看制表人习惯，不能因为差一个字就拒收。
SCHEDULE_COLUMN_ALIASES = {
    "员工编号": "验配师编号",
    "员工ID": "验配师编号",
    "工号": "验配师编号",
    "员工": "验配师编号",
    "状态": "在岗状态",
    "出勤状态": "在岗状态",
    "司龄": "司龄_月",
    "司龄(月)": "司龄_月",
    "岗位名称": "岗位",
    "职称": "岗位",
}

SCHEDULE_REQUIRED = ["门店编号", "日期", "验配师编号", "在岗状态"]


def _enrich_schedule_from_workbook(sheets: dict[str, pd.DataFrame]) -> pd.DataFrame | None:
    """
    从多 sheet 工作簿里拼出一张可用的排班表。

    真实排班文件经常是拆开的：
        推演_周排班 → 日期 / 员工编号 / 班次           （谁哪天什么班）
        员工       → 员工编号 / 门店编号 / 岗位 / 资质  （这人是哪个店的）
    单看任何一张都缺字段，合起来才完整 —— 这里做一次左连接把门店编号补上。
    """
    shift_sheet = None
    for df in sheets.values():
        cols = {str(c).strip() for c in df.columns}
        if "日期" in cols and ({"员工编号", "验配师编号"} & cols):
            shift_sheet = df.copy()
            break
    if shift_sheet is None:
        return None

    df, missing = normalize_schedule(shift_sheet)

    # 缺门店编号 → 去员工表按员工编号关联
    if "门店编号" in missing:
        for other in sheets.values():
            ocols = {str(c).strip() for c in other.columns}
            if {"门店编号", "员工编号"} <= ocols:
                _staff = other.rename(columns={"员工编号": "验配师编号"})
                _staff = _staff[["验配师编号", "门店编号"]].drop_duplicates("验配师编号")
                df = df.merge(_staff, on="验配师编号", how="left")
                break
        if "门店编号" not in df.columns:
            return df          # 关联不上就交给上层报错，不瞎猜门店

    if "司龄_月" not in df.columns:
        df["司龄_月"] = ""     # 司龄未登记：打分按 0 算，不影响能不能派
    if "在岗状态" not in df.columns:
        df["在岗状态"] = "在岗"
    return df


def read_schedule_file(file) -> pd.DataFrame | None:
    """
    读排班表，同时支持 .xlsx / .xls / .csv。

    为什么要专门一个读取函数：
      ① 排班表是排班负责人每周手工更新的表，实际交付里 xlsx 比 csv 常见；
      ② 真实工作簿往往是多 sheet 的（排班 + 员工 + 班次定义 + 请假…），
         所以逐张探测，必要时跨 sheet 拼装，而不是盲取第一个 sheet。
    """
    if file is None:
        return None
    name = str(getattr(file, "name", "") or "").lower()

    if name.endswith((".xlsx", ".xlsm", ".xls")):
        try:
            file.seek(0)
            book = pd.ExcelFile(file)
            sheets: dict[str, pd.DataFrame] = {}
            for sheet in book.sheet_names:
                try:
                    _d = pd.read_excel(book, sheet_name=sheet, dtype=str)
                    if _d is not None and not _d.empty:
                        sheets[sheet] = _d
                except Exception:
                    continue

            # ① 单表字段齐全的直接用（最常见，也最省事）
            best: pd.DataFrame | None = None
            for df in sheets.values():
                _, _miss = normalize_schedule(df)
                if not _miss:
                    return df
                if best is None:
                    best = df

            # ② 都不齐 → 尝试跨 sheet 拼装（排班表 + 员工表）
            merged = _enrich_schedule_from_workbook(sheets)
            if merged is not None:
                return merged

            if best is not None:
                return best        # 实在不行给一张，让上层报缺哪些字段
        except Exception:
            pass          # xlsx 读失败再退回按 CSV 试一次
    return read_uploaded_csv(file)


def normalize_schedule(df: pd.DataFrame) -> tuple[pd.DataFrame, list[str]]:
    """
    把排班表的列名对齐到系统口径，并返回缺了哪些必需字段。

    只做改名，不删列 —— 多余的列（班次备注、版本号之类）留着，
    以后要做排班版本管理时还用得上。
    """
    out = df.copy()
    out.columns = [str(c).strip() for c in out.columns]
    out = out.rename(columns={k: v for k, v in SCHEDULE_COLUMN_ALIASES.items()
                              if k in out.columns and v not in out.columns})

    # 在岗状态可以由班次推导：排班表基本都有「班次」，「休息」就是不在岗。
    # 少写这一列就拒收太苛刻 —— 制表人只是没列出来，不是数据有问题。
    if "在岗状态" not in out.columns and "班次" in out.columns:
        out["在岗状态"] = out["班次"].map(
            lambda v: "休息" if str(v).strip() in ("休息", "休", "OFF", "off", "") else "在岗"
        )

    missing = [c for c in SCHEDULE_REQUIRED if c not in out.columns]
    return out, missing



# 处置日志的固定列。列一变，旧文件直接归档重开 —— pandas 追加时列不一致会错位，
# 宁可留一个 .bak 也不能写出串列的数据。
LOG_COLUMNS = [
    "时间", "异常编号", "门店编号", "日期", "类型", "动作",
    "处理人", "岗位", "系统建议", "是否采纳建议",
    "状态前", "状态后", "理由", "耗时分钟",
]


def _append_log_csv(record: dict) -> bool:
    """
    （旧路径，保留为导出与兜底）把处置动作追加到 disposition_log.csv。

    编码细节：首次写入用 utf-8-sig（带 BOM，Excel 打开不乱码），
    后续追加用纯 utf-8 —— 否则每次追加都会再插一个 BOM，把 CSV 写坏。
    """
    try:
        row = {c: record.get(c, "") for c in LOG_COLUMNS}
        df = pd.DataFrame([row], columns=LOG_COLUMNS)
        is_new = not os.path.exists(LOG_PATH)

        # 表头不一致（老版本留下的文件）→ 归档，避免列错位
        if not is_new:
            try:
                old_cols = list(pd.read_csv(LOG_PATH, nrows=0, encoding="utf-8-sig").columns)
                if old_cols != LOG_COLUMNS:
                    os.replace(LOG_PATH, LOG_PATH.replace(
                        ".csv", f"_旧版_{datetime.now():%Y%m%d_%H%M%S}.csv"))
                    is_new = True
            except Exception:
                is_new = True

        df.to_csv(
            LOG_PATH,
            mode="w" if is_new else "a",
            header=is_new,
            index=False,
            encoding="utf-8-sig" if is_new else "utf-8",
        )
        return True
    except Exception:
        return False


def append_log(record: dict) -> bool:
    """
    处置留痕统一入口：**先写库，再写 CSV**。

    为什么两个都写而不是只写库：
      - 库是唯一真相（状态机回放、反馈关联、接口都靠它）
      - CSV 是店长自己要拿去 Excel 看的，同时也是库坏掉之后的一份证据
    返回任一写入成功即为 True —— 页面不应该因为某一边失败就报错。
    """
    ok_db = False
    if DB_READY:
        try:
            ok_db = _db.log_disposition(record)
        except Exception:
            ok_db = False
    ok_csv = _append_log_csv(record)
    return bool(ok_db or ok_csv)


def _load_dispositions_from_csv() -> dict[str, dict]:
    """
    从 disposition_log.csv 重建处置状态，供页面启动时载入。

    为什么必须做这一步：
      状态原本只活在 session_state 里，浏览器一刷新就没了。日志虽然写进了 CSV，
      但没人读它 —— 用户看到的就是「我明明指派过，怎么又变回待处理了」。
      日志不只能查，还得能**回放**，否则它只是一份死档案。

    规则：同一个异常按时间顺序回放，取最后一条的「状态后」为准；
    「未完成退回」累计成 retry；指派/完成时间取对应动作的时间戳。
    """
    if not os.path.exists(LOG_PATH):
        return {}
    try:
        df = pd.read_csv(LOG_PATH, encoding="utf-8-sig", dtype=str).fillna("")
    except Exception:
        return {}
    if df.empty or "状态后" not in df.columns:
        return {}

    out: dict[str, dict] = {}
    for _, r in df.iterrows():
        anm = str(r.get("异常编号", "")).strip()
        if not anm:
            continue
        key = f"{r.get('门店编号', '')}|{r.get('日期', '')}|{anm}"
        status = str(r.get("状态后", "")).strip()
        action = str(r.get("动作", "")).strip()
        ts = str(r.get("时间", "")).strip()

        rec = out.setdefault(key, {"history": [], "retry": 0})
        rec["history"].append({"动作": action, "时间": ts,
                               "处理人": r.get("处理人", ""), "状态": status})

        if status:
            rec["status"] = status
        if r.get("处理人"):
            rec["owner"] = r.get("处理人", "")
            rec["owner_role"] = r.get("岗位", "")
        if r.get("系统建议"):
            rec["suggested"] = r.get("系统建议", "")
        if r.get("理由"):
            rec["reason"] = r.get("理由", "")
        rec["ts"] = ts
        if status.startswith("已指派"):
            rec["assigned_at"] = ts
        if status.startswith("已完成"):
            rec["completed_at"] = ts
        if action == "未完成退回":
            rec["retry"] = int(rec.get("retry") or 0) + 1

    # 历史里的空动作行去掉（老版本日志没有动作列）
    for rec in out.values():
        rec["history"] = [h for h in rec["history"] if h["动作"]]
    return out


def load_dispositions_from_log() -> dict[str, dict]:
    """
    回放处置状态。**优先读库**，库不可用才回退 CSV。

    首次升级的坑：库里还是空的，而 CSV 里可能有几十条历史处置。
    这时候如果直接返回空字典，用户看到的就是「我明明指派过，怎么全变回待处理了」。
    所以做一次性搬运：库空 + CSV 有内容 → 导入 → 再读库。
    搬运标记写在 fact_ui_state，同一份 CSV 不会被搬第二次（否则退回次数会翻倍）。
    """
    if DB_READY:
        try:
            data = _db.load_dispositions()
            if data:
                return data
            already = load_ui_state().get("_disposition_csv_migrated_at")
            if os.path.exists(LOG_PATH) and not already:
                if _db.import_disposition_csv(LOG_PATH) > 0:
                    data = _db.load_dispositions()
                    if data:
                        return data
        except Exception:
            pass
    return _load_dispositions_from_csv()


def fmt_value(value, unit: str) -> str:
    """按指标类型格式化展示值（百分比 / 天数 / 件数）。"""
    if pd.isna(value):
        return "—"
    if unit == "pct":
        return f"{value:.1%}"
    if unit == "count":
        return f"{value:.0f} 件"
    return f"{value:.1f} 天"


def fmt_baseline(value, unit: str) -> str:
    if pd.isna(value):
        return "基线不足"
    if unit == "pct":
        return f"{value:.1%}"
    if unit == "count":
        return f"{value:.2f} 件"
    return f"{value:.1f} 天"


def render_metric_card(m: dict) -> None:
    """
    渲染一张指标卡。

    三种状态：
      - available=False          → 置灰 + 红字「数据缺失，置信度降低」（PRD 5.6）
      - 偏离方向不利（到店率跌/周期涨） → 红色
      - 偏离方向有利             → 绿色
    """
    if not m["available"]:
        # 区分「真故障」和「当天本来就没有这类业务」：
        # 表缺失才该标红，某天没有交付订单只是业务波动，标红会让人以为系统坏了。
        _issue = m.get("issue", "")
        _is_fault = _issue == "table_missing"
        _badge_cls = "delta-bad" if _is_fault else "delta-flat"
        _badge = m.get("note") or "—"
        st.markdown(f"""
        <div class="metric-card grey">
          <div class="metric-label">{m['label']}</div>
          <div class="metric-value">—</div>
          <div class="metric-delta {_badge_cls}">{_badge}</div>
          <details class="metric-fold"><summary>口径</summary>
            <div class="metric-sub">{m['hint']}</div>
          </details>
        </div>""", unsafe_allow_html=True)
        return

    value_txt = fmt_value(m["value"], m["unit"])
    base_txt = fmt_baseline(m["baseline"], m["unit"])
    win = m.get("window_days", 7)

    # ---- 判断偏离是好是坏 ----
    if pd.isna(m["delta"]) or abs(m["delta"]) < 1e-9:
        cls = "delta-flat"
        delta_html = f"与 {win} 日基线持平（{base_txt}）"
    else:
        # better="up" 时，delta 为正才是好事；better="down" 相反
        is_good = (m["delta"] > 0) == (m["better"] == "up")
        cls = "delta-good" if is_good else "delta-bad"
        arrow = "↑" if m["delta"] > 0 else "↓"
        unit_txt = {"pct": "pp", "count": " 件"}.get(m["unit"], " 天")
        pct_txt = f"（{m['delta_pct']:+.0f}%）" if pd.notna(m["delta_pct"]) else ""
        _z = m.get("z")
        _z_txt = f"（{_z:+.1f}σ）" if pd.notna(_z) else ""
        delta_html = f"{arrow} {abs(m['delta']):.1f}{unit_txt} {pct_txt}{_z_txt} 　较 {win} 日基线 {base_txt}"

    st.markdown(f"""
    <div class="metric-card">
      <div class="metric-label">{m['label']}</div>
      <div class="metric-value">{value_txt}</div>
      <div class="metric-delta {cls}">{delta_html}</div>
      <details class="metric-fold"><summary>口径与基线</summary>
        <div class="metric-sub">基线：过去 {win} 天的<b>中位数</b>（不含当日，共 {m['baseline_days']} 天有效）；波动尺度取 1.4826×MAD，对单日大促/故障不敏感<br/>口径：{m['hint']}</div>
      </details>
    </div>""", unsafe_allow_html=True)


def status_badge(status: str) -> str:
    """状态 → 彩色徽章 HTML。四态：待处理 / 已指派(待完成) / 已完成 / 已忽略。"""
    if status.startswith("已完成"):
        return f'<span class="badge b-done">{status}</span>'
    if status.startswith("已指派"):
        return f'<span class="badge b-mid">{status}</span>'   # 橙色：派了但还没确认完成
    if status.startswith("已忽略"):
        return f'<span class="badge b-ignore">{status}</span>'
    return f'<span class="badge b-wait">{status}</span>'


# ---------- 模型配置：从侧边栏 widget 状态组装成 LLMConfig ----------

def build_llm_config() -> LLMConfig:
    """
    把「当前选中的账户 + 模型」组装成一个 LLMConfig。
    业务层（agent_logic）只认这个对象，不关心背后是哪个账户。
    """
    objs = [Account.from_dict(d) for d in st.session_state.get("accounts", [])]
    if not objs:
        return LLMConfig(protocol="mock")

    aid = st.session_state.get("active_account_id")
    acc = next((a for a in objs if a.id == aid), objs[0])
    return account_to_config(acc, st.session_state.get("active_model", ""))


# 归因缓存版本号。改了 call_llm / _extract_json / 重试策略后 +1，
# 让旧的（可能是"规则兜底"的）缓存自动失效，不然改了代码刷新还是老结果。
AI_CACHE_VERSION = 3


def config_signature(cfg: LLMConfig) -> str:
    """
    配置指纹：用于让 AI 归因缓存失效。
    换服务商/换模型/换地址后，必须重新推理，不能复用旧结果。
    """
    return f"{cfg.provider}|{cfg.protocol}|{cfg.base_url}|{cfg.model}|{len(cfg.api_key)}|{cfg.json_mode}"


def engine_badge(engine: str) -> str:
    """引擎标识 → 中文徽章。"""
    return "模型推理" if engine == "llm" else "规则兜底"


# ============================================================
# 计算缓存：这是「点什么都要等一下」的根源
# ------------------------------------------------------------
# 实测一次 rerun 1.5s，其中 1.3s 是纯计算：
#   read_sources 0.05s / load_tables 0.04s / compute_metrics 0.46s
#   detect 0.40s / build_daily_metrics 0.46s
# 每一层按「业务数据版本 + 参数」缓存，数据没变就直接拿结果。
#
# 版本号只统计业务表变更（上传/播种/清空），处置、反馈、UI 状态这些
# 高频写操作不会让它变 —— 否则刚点完按钮缓存就失效，等于没缓存。
# ============================================================

def _algo_version() -> str:
    """
    算法版本 = 检测/阈值模块的 mtime。

    为什么需要它：数据缓存只认「业务表有没有变」，
    但改了判定逻辑（比如把固定比例换成 3σ）后，数据没变、缓存却还命中，
    页面会继续显示旧结论 —— 改完代码看不到效果，最容易怀疑自己改错了。
    把源码 mtime 并进 key 就能自动失效，不用记着手动 bump 版本号。
    """
    try:
        base = os.path.dirname(os.path.abspath(__file__))
        stamps = []
        for fn in ("agent_logic.py", "stat_thresholds.py"):
            fp = os.path.join(base, fn)
            if os.path.exists(fp):
                stamps.append(os.path.getmtime(fp))
        return str(int(max(stamps))) if stamps else "0"
    except Exception:
        return "0"


@st.cache_data(show_spinner=False, max_entries=4)
def _load_dataset(version: str, sch_df):
    """
    读库 → 脱敏 → 规范化 → 质量校验。

    version 只作为缓存 key 的一部分，函数体不读它 ——
    它的作用就是"数据变了就换一个 cache slot"。
    """
    src = _db.read_sources_from_db() if _db is not None else {}
    if not any(v is not None and len(v) for v in (src or {}).values()):
        src = load_demo_sources()
    if sch_df is not None and len(sch_df):
        src = dict(src)
        src["staff_roster"] = sch_df

    src, reports = redact_sources(src)
    tbs, q = load_tables(src)
    return tbs, q, reports


@st.cache_data(show_spinner=False, max_entries=16)
def _detect_cached(version: str, sch_df, store: str, day_iso: str,
                   lookback: int, b_start: str, b_end: str, params_json: str):
    """
    四项指标 + 四条规则。

    params_json 而不是 dict：st.cache_data 的 key 必须可哈希，
    dict 不可哈希会直接抛 UnhashableParamError。序列化成字符串后
    既进得了 key，又能在函数内部还原成真正的阈值。
    """
    tbs, q, _ = _load_dataset(version, sch_df)
    d = date.fromisoformat(day_iso)
    rng = (b_start, b_end) if (b_start and b_end) else None
    _params = json.loads(params_json) if params_json else None
    return detect_anomalies(tbs, store, d, lookback=int(lookback),
                            quality=q, baseline_range=rng, params=_params)


# ============================================================
# 3. 侧边栏 · 数据源
# ============================================================
_UI = load_ui_state()          # 本轮用到的持久化界面状态（读一次，后面都用它）

# ============================================================
# ②-. 批量覆盖确认弹窗
# ------------------------------------------------------------
# 为什么必须有二次确认：「同时应用到全部门店」一次改 7 家店 × 7 个参数，
# 会把各店现有的独立配置全部抹平。复选框上写 ⚠️ 不够 ——
# 那是一个"顺手勾一下"的位置，而后果是不可逆的（只能逐店重配）。
# 弹窗里做三件事：列出受影响门店、列出会变的参数、说清楚会被抹掉的独立配置。
# ============================================================
@st.dialog("确认覆盖全部门店", width="large")
def _apply_all_dialog() -> None:
    ctx = st.session_state.get("apply_all_ctx") or {}
    stores = list(ctx.get("stores") or [])
    patch = dict(ctx.get("params") or {})
    actor = str(ctx.get("actor") or "unknown")
    if not stores or not patch:
        st.caption("没有待提交的批量覆盖。")
        return

    _had = [(s_, len(_rcfg.resolve(s_)["overridden"])) for s_ in stores]
    _had = [(s_, n) for s_, n in _had if n > 0]

    st.warning(f"将把 **{len(stores)} 家门店** 的阈值设为同一组值，"
               f"覆盖它们各自现有的配置。这一步不可撤销。")
    st.markdown("**受影响门店**：" + "、".join(stores))

    # 差异：只列"会变"的项，避免把 7 家店 × 7 参数全铺一遍
    _rows = []
    for s_ in stores:
        _cur = _rcfg.load(s_)
        for k, v in patch.items():
            if abs(float(_cur.get(k, v)) - float(v)) > 1e-9:
                _rows.append({
                    "门店": s_,
                    "参数": (_rcfg.spec(k) or ("", k))[1],
                    "现在": round(float(_cur.get(k, 0)), 4),
                    "改为": round(float(v), 4),
                })
    if _rows:
        st.markdown(f"**将变化 {len(_rows)} 项**（只列会变的）")
        st.dataframe(pd.DataFrame(_rows), **STRETCH, hide_index=True)
    else:
        st.info("所有门店的这组参数已经和目标值一致，无需覆盖。")

    if _had:
        st.error("以下门店的独立配置会被覆盖："
                 + "；".join(f"{s_}（{n} 项）" for s_, n in _had)
                 + "。覆盖后它们将与其他门店共用同一组值，"
                   "如需恢复只能逐店手动重配。")

    _c1, _c2 = st.columns(2)
    with _c1:
        if st.button("确认覆盖", type="primary", key="btn_apply_all_ok", **STRETCH):
            _res = _rcfg.apply_to_all(patch, actor=actor, stores=stores)
            st.session_state.pop("apply_all_ctx", None)
            st.session_state["flash_side"] = (
                "success" if _res["ok"] else "warning",
                f"已覆盖 {_res['count']} 家门店"
                + (f"（失败：{'、'.join(_res['failed'])}）" if _res["failed"] else ""))
            st.rerun()
    with _c2:
        if st.button("取消", key="btn_apply_all_no", **STRETCH):
            st.session_state.pop("apply_all_ctx", None)
            st.rerun()


with st.sidebar:
    # ---- 侧边栏按「全局 → 局部、准备 → 执行」排列 ----
    # 身份（我是谁、看哪家店、哪一天）必须在最上面 —— 后面所有模块的数字
    # 都依赖这三个值。但「门店列表」要等数据加载完才有，
    # 所以这里先占一个容器，等数据准备好再往里填（Streamlit 允许后写先显示）。
    _SB_ID = st.container()

def _settings_data() -> None:
    """Tab 1：数据接入与体检。上传 → 落盘 → 入库。"""
    with st.expander("② 数据接入与体检", expanded=True):

        # 库状态：让「数据库到底有没有用」看得见，而不是靠文档解释。
        # 这里显示的是**唯一数据源**的实际情况：几行、覆盖到哪天。
        if DB_READY:
            _ds = _db.data_status()
            _ds_rows = sum((v or {}).get("rows", 0) for v in _ds.values())
            _ds_max = max([(v or {}).get("max", "") for v in _ds.values()] or [""])
            # 明细 dataframe 收进 popover：5 行行数表不值得常驻占一屏，
            # 用户进「数据接入」第一要务是上传，不是看库状态。
            with st.popover(
                f"🗄️ 数据库：{_ds_rows} 行" + (f" · 覆盖至 {_ds_max}" if _ds_max else "（空）"),
                use_container_width=True,
            ):
                st.dataframe(
                    pd.DataFrame([{
                        "表": TABLE_SPECS.get(k, {}).get("label", k),
                        "行数": (v or {}).get("rows", 0),
                        "起": (v or {}).get("min", "") or "—",
                        "止": (v or {}).get("max", "") or "—",
                    } for k, v in _ds.items()]),
                    **STRETCH, hide_index=True,
                )
                st.caption("这是唯一数据源。上传只是往里灌（按主键覆盖，增量），"
                           "检测、重算、周报都读这里 —— 不是读你本地的 CSV。")
                if _ds_rows == 0:
                    st.info("库还是空的：切到「内置样例数据」会自动播种一次。")

            _ck = st.checkbox("确认清空五张业务表（处置/反馈记录不受影响）",
                              key="chk_clear_data")
            if st.button("🧹 清空业务表并重新播种", key="btn_clear_data",
                         disabled=not _ck, **STRETCH):
                _db.clear_data_tables()
                _db.seed_from_directory(os.path.join(BASE_DIR, "data"), only_if_empty=False)
                st.session_state.flash_side = ("success", "业务表已重置并重新播种")
                st.rerun()
            st.caption("换数据集时必须先清空 —— upsert 只覆盖同主键的行，"
                       "上一套门店/日期会残留下来和新数据混在一起。")

        _SRC_OPTS = ["内置样例数据", "上传业务 CSV"]
        # key=source_mode：值进 session_state，页面级逻辑（播种判定）直接读它，
        # 不再依赖"这个控件这一轮渲染过没有"。
        _src_mode = st.radio(
            "数据来源",
            _SRC_OPTS,
            index=(_SRC_OPTS.index(_UI["source_mode"])
                   if _UI.get("source_mode") in _SRC_OPTS else 0),
            key="source_mode",
            help="内置样例已预埋 S09/S07/S03/S06/S01 五类异常，可直接演示。",
        )

        # ---------------- 排班表：独立上传口 ----------------
        # 单独拎出来，是因为排班表由排班负责人每周手工维护，
        # 生命周期和「业务系统导出的 4 张表」完全不同 —— 业务表可以一个月不变，
        # 排班表每周都要换。混在一个上传区里，用户每次都得重新传那 4 张。
        st.divider()
        st.markdown("**📅 排班表**")
        st.caption("决定「建议指派」里谁能接单。不传则用内置排班；传了立即生效。")
        _sch_files = st.file_uploader(
            "上传排班表（可多选，.xlsx / .csv）",
            type=["xlsx", "xls", "csv"],
            accept_multiple_files=True,
            key="upload_schedule",
            help="必需字段：门店编号、日期、验配师编号、在岗状态\n"
                 "可选字段：岗位、资质等级、班次、是否可独立验配（影响指派打分）\n"
                 "可以一次传多份（比如上周 + 本周），系统按每一天去匹配对应那份",
        )

        # 给个模板：比口头说「需要哪几列」有效得多
        _tpl = pd.DataFrame([
            {"门店编号": "S01", "日期": "2026-10-24", "验配师编号": "S01-T01", "岗位": "店长",
             "资质等级": "高级", "是否可独立验配": "否", "班次": "全班", "司龄_月": "26.2", "在岗状态": "在岗"},
            {"门店编号": "S01", "日期": "2026-10-24", "验配师编号": "S01-T02", "岗位": "听力师",
             "资质等级": "中级", "是否可独立验配": "是", "班次": "早班", "司龄_月": "22.1", "在岗状态": "在岗"},
            {"门店编号": "S01", "日期": "2026-10-24", "验配师编号": "S01-T03", "岗位": "验配师",
             "资质等级": "初级", "是否可独立验配": "是", "班次": "休息", "司龄_月": "8.4", "在岗状态": "休息"},
        ])
        st.download_button(
            "⬇️ 下载排班表模板（CSV）",
            _tpl.to_csv(index=False).encode("utf-8-sig"),
            file_name="排班表模板.csv",
            mime="text/csv",
            key="dl_schedule_tpl",
        )

        # 上传后落盘；没上传则回读上次保存的（支持多份：比如上周 + 本周）
        _sch_restored = False
        if _sch_files:
            for _f in _sch_files:
                persist_upload("schedule", _f)
        else:
            _saved_sch = load_saved_uploads("schedule")
            if _saved_sch:
                _sch_files = _saved_sch
                _sch_restored = True

        _sch_df = None
        _sch_sources: list[dict] = []      # 每份文件的覆盖范围，用于回显
        if _sch_files:
            _frames: list[pd.DataFrame] = []
            for _f in _sch_files:
                _raw = read_schedule_file(_f)
                if _raw is None or _raw.empty:
                    st.error(f"「{_f.name}」读不出内容（可能不是表格），已忽略。")
                    continue
                _parsed, _miss = normalize_schedule(_raw)
                if _miss:
                    st.error(f"「{_f.name}」缺少必需字段：{'、'.join(_miss)}，已忽略。")
                    continue
                _parsed["_来源文件"] = str(getattr(_f, "name", ""))
                _frames.append(_parsed)
                _dts = pd.to_datetime(_parsed["日期"], errors="coerce").dropna()
                _sch_sources.append({
                    "文件": str(getattr(_f, "name", "")),
                    "行数": len(_parsed),
                    "起": _dts.min().date() if len(_dts) else None,
                    "止": _dts.max().date() if len(_dts) else None,
                })

            if _frames:
                _sch_df = pd.concat(_frames, ignore_index=True)
                # 同一天同一员工被两份排班表同时覆盖时，保留后上传的那份
                # （约定：新传的是修订版，旧的让位）
                _before = len(_sch_df)
                _sch_df = _sch_df.drop_duplicates(
                    subset=["门店编号", "日期", "验配师编号"], keep="last"
                ).reset_index(drop=True)
                _dup = _before - len(_sch_df)

                _dts_all = pd.to_datetime(_sch_df["日期"], errors="coerce").dropna()
                _span = (f"{cn_date(_dts_all.min())} ~ {cn_date(_dts_all.max())}"
                         if len(_dts_all) else "日期无法解析")
                _on_duty = int((_sch_df["在岗状态"].astype(str) == "在岗").sum())
                _opt = [c for c in ("岗位", "资质等级", "班次") if c in _sch_df.columns]

                st.success(f"已合并 {len(_frames)} 份 · {len(_sch_df)} 行 · {_span}")
                if _sch_restored:
                    st.caption("♻️ 这是上次上传的排班表（已自动恢复），可重新上传覆盖")
                # 每份文件单独列出覆盖区间 —— 这是"两份表各管一段日期"的凭证
                if len(_sch_sources) > 1:
                    st.dataframe(
                        pd.DataFrame([
                            {"文件": s["文件"], "行数": s["行数"],
                             "覆盖": (f"{cn_date(s['起'])} ~ {cn_date(s['止'])}"
                                      if s["起"] and s["止"] else "日期无法解析")}
                            for s in _sch_sources
                        ]),
                        **STRETCH, hide_index=True,
                    )
                st.caption(
                    f"{_sch_df['门店编号'].nunique()} 家门店 · 在岗 {_on_duty} 条记录"
                    + (f" · 已识别 {'、'.join(_opt)}" if _opt else
                       " · ⚠️ 无岗位/班次列，指派只能按资历排")
                    + (f" · 合并时去重 {_dup} 条" if _dup else "")
                )

        # ---------------- 4 张业务表：单上传框，多文件 ----------------
        # 原来 4 张表各自一个 file_uploader（在模块级裸代码块里，不在本函数，
        # 渲染位置和设置页 tab 脱节，等于"丢了"）。改成**一个**多文件框，
        # 用户一次性拖 4 张表进来，系统按文件名关键词自动认领到对应表。
        if _src_mode == "上传业务 CSV":
            st.divider()
            st.markdown("**📊 4 张业务表**")
            st.caption("日报 / 预约 / 交付 / 投诉 一次性拖入，按文件名自动认领。")
            _biz_files = st.file_uploader(
                "上传业务表（可多选，.csv）",
                type=["csv"],
                accept_multiple_files=True,
                key="upload_biz_tables",
                help="文件名含「日报/daily」「预约/appointment」「交付/delivery」"
                     "「投诉/complaint」即可自动匹配；认不出的文件会提示。",
            )

            def _match_table(fname: str) -> str | None:
                fn = str(fname).lower()
                if any(k in fn for k in ("日报", "daily", "report")): return "daily_report"
                if any(k in fn for k in ("预约", "appointment", "appt")): return "appointment"
                if any(k in fn for k in ("交付", "delivery")): return "delivery"
                if any(k in fn for k in ("投诉", "complaint", "complain")): return "complaint"
                return None

            _biz_matched: list[str] = []
            _biz_skipped: list[str] = []
            if _biz_files:
                for _f in _biz_files:
                    _key = _match_table(str(getattr(_f, "name", "")))
                    if _key is None:
                        _biz_skipped.append(str(getattr(_f, "name", "未命名")))
                        continue
                    persist_upload(_key, _f)
                    _df_up = read_uploaded_csv(_f)
                    if _df_up is not None and DB_READY:
                        _n_up = _db.upsert_dataframe(_key, _df_up)
                        _biz_matched.append(
                            f"{TABLE_SPECS[_key]['label']} +{_n_up}" if _n_up
                            else TABLE_SPECS[_key]["label"])
            if _biz_matched:
                st.success("已入库：" + "、".join(_biz_matched))
            if _biz_skipped:
                st.warning("未认领（文件名对不上）：" + "、".join(_biz_skipped)
                           + "。请确认文件名含 日报/预约/交付/投诉 之一。")
            _restored = [TABLE_SPECS[k]["label"] for k in
                         ("daily_report", "appointment", "delivery", "complaint")
                         if load_saved_uploads(k)]
            if _restored:
                st.caption("♻️ 已保存上次上传：" + "、".join(_restored)
                           + "（刷新自动恢复，可重新上传覆盖）")


# 4 张业务表的上传已收进 _settings_data()（单框多文件，按文件名认领），
# 这里不再需要模块级的 sources 赋值 —— _load_dataset 读的是数据库，不是 sources。


# ------------------------------------------------------------
# 库优先：数据源以库为准，上传/内置都只是"录入通道"
# ------------------------------------------------------------
# 为什么要把顺序倒过来：
#   之前上传的 CSV 直接进 pandas，库里的 f_* 表没人读 —— 数据库退化成了日志本。
#   现在只要库里有数据，一律读库；CSV 只负责"往里灌"。
#   这才撑得起「增量补数、多人共享、任意日期重算」这几件事。
# ------------------------------------------------------------
# 页面级状态：不依赖「设置页是否正在渲染」
# ------------------------------------------------------------
# 原先 source_mode / 上传结果 / use_llm 都是从控件变量直接取的。
# 控件搬进设置页后，看板视图下这些控件根本不渲染，变量就成了未定义。
# 所以统一改成「会话语义 + 磁盘兜底」：
#   source_mode 由 radio 写入 session_state（设置页里），这里只读；
#   _sch_df 从 uploads/ 里的文件重建（上传时已落盘）；
#   use_llm 由设置页的开关写入，这里只读。
source_mode = str(st.session_state.get("source_mode")
                  or _UI.get("source_mode") or "内置样例数据")
use_llm = bool(st.session_state.get("llm_use", False))


def _build_schedule_df():
    """把已保存的排班文件重新解析成 DataFrame（不依赖上传控件）。"""
    files = st.session_state.get("upload_schedule") or load_saved_uploads("schedule")
    if not files:
        return None
    frames = []
    for f in files:
        raw = read_schedule_file(f)
        if raw is None or getattr(raw, "empty", True):
            continue
        parsed, _miss = normalize_schedule(raw)
        if parsed is None or getattr(parsed, "empty", True):
            continue
        frames.append(parsed)
    if not frames:
        return None
    df = pd.concat(frames, ignore_index=True)
    return df.drop_duplicates(subset=["门店编号", "日期", "验配师编号"],
                              keep="last").reset_index(drop=True)


_sch_df = _build_schedule_df()

# ---- 库级权限：在读取任何业务数据之前，先把"能打开哪几个库"锁死 ----
# 分库之后，权限不再靠 SQL 里的 WHERE，而是"越权的库文件根本打不开"。
# 角色切换后下一次 rerun 就会按新范围重新设置。
_ALL_STORE_IDS = _db.list_store_ids() if DB_READY else []
_ROLE_NOW = str(st.session_state.get("cur_role")
                or (roles.ROLE_ORDER[0] if roles else "store_manager"))
_SCOPE_DEFAULT = str(_UI.get("store") or (_ALL_STORE_IDS[0] if _ALL_STORE_IDS else ""))
if roles and _ALL_STORE_IDS:
    _ALLOWED_STORES = roles.scope_stores(_ROLE_NOW, _ALL_STORE_IDS, _SCOPE_DEFAULT)
else:
    _ALLOWED_STORES = list(_ALL_STORE_IDS)
if DB_READY:
    _db.set_allowed_stores(_ALLOWED_STORES)

# 数据版本：业务表（f_*）变了才重算。处置/反馈/UI 状态不影响它 ——
# 否则刚点完按钮缓存就失效，等于没缓存。
_data_ver = _db.data_version() if DB_READY else "0"

if DB_READY:
    # 库空就播种，**不看当前模式**：首次打开时 ui_state 可能还停在上次的
    # 「上传」模式，而库里一行都没有，页面会全空、质量横幅全红 ——
    # 用户第一眼看到的就是"坏了"。
    # 只看**业务表**是否为空：table_counts() 里有 fact_ui_state，
    # 应用一启动就写了它，用它判断会永远判定"非空"，从不播种。
    _ds_probe = _db.data_status()
    _db_empty = not any((v or {}).get("rows", 0) > 0 for v in _ds_probe.values())
    if _db_empty or "上传" not in str(source_mode):
        _db.seed_from_directory(os.path.join(BASE_DIR, "data"), only_if_empty=True)
    # 播种会 bump 版本，必须重新读一次，否则这一轮还在旧的缓存槽里
    _data_ver = _db.data_version()

# ---- 读库 → 脱敏 → 规范化 → 质量校验，整段走缓存 ----
# 这段原来是每次 rerun 全跑（读 7000 行 + 日期解析 + 脱敏），
# 现在数据没变就直接取上次结果。
tables, quality, redaction_reports = _load_dataset(_data_ver, _sch_df)

# 数据体检：放在加载之后、身份之前 —— 侧边栏顺序是
# 身份 → 数据（上传 + 体检）→ 模型 → 阈值 → 通知，
# 而体检要等数据加载完才有内容，所以它作为「数据模块的收尾」出现。
_HEALTH = _health.check(tables, quality, _sch_df)

def _settings_health() -> None:
    """Tab 1 下半：数据体检 + 脱敏日志（原侧边栏内容，搬进主区）。"""
    # 数据体检：标题上就带结论，收起时也能看到 🟢/🔴 ——
    # 让它默认展开只在"有问题"时，正常时不占地方。
    _h_ok = bool(_HEALTH["ok"]) and not _HEALTH["degraded"]
    # 右列常驻展示（不再收进 popover）：与左列上传并排，不额外增加页面高度。
    # PM 明确要求"数据质量表格"放右侧 Column 直接可见，藏进气泡等于没展示。
    st.markdown("**🩺 数据质量体检**")
    if _h_ok:
        st.success(_HEALTH["summary"])
    else:
        # 明确到"哪张表缺"，而不是笼统地说"数据不全"
        st.error(_HEALTH["summary"])
    _h_df = pd.DataFrame(_HEALTH["rows"]).drop(columns=["_tag"])
    # 右列只有 ~580px：只保留「表 / 状态 / 行数 / 覆盖区间」四列。
    # 「缺失字段」全为「—」时没有信息量；「说明」是长句，在窄列里必然被裁，
    # 留一列读不全的文字不如让表格整行可读（口径说明在下方 caption 与指标卡里都有）。
    if "缺失字段" in _h_df.columns and (_h_df["缺失字段"].astype(str) == "—").all():
        _h_df = _h_df.drop(columns=["缺失字段"])
    _h_df = _h_df.drop(columns=[c for c in ("说明",) if c in _h_df.columns])
    st.dataframe(_h_df, **STRETCH, hide_index=True, height=232)
    if not _HEALTH["ok"]:
        st.caption("缺表时对应指标会显示「—」，基于它的报警不会触发 —— "
                   "不是系统坏了，是数据没到位。")
    else:
        st.caption("5 张表齐全时，四项指标与四条规则都有依据。"
                   "字段缺失只影响单个指标，不会让整页失效。")

    st.divider()
    # ---- 脱敏审计（原侧边栏内容）----

    # ---------- Step 1 脱敏审计（默认折叠，点开可查每一列做了什么）----------
    _drop_n = sum(len(r.dropped) for r in redaction_reports.values())
    _hash_n = sum(len(r.hashed) for r in redaction_reports.values())
    _mask_n = sum(r.masked_cells for r in redaction_reports.values())
    with st.expander(
        f"🔐 Step 1 脱敏日志 · 删 {_drop_n} 列 / 哈希 {_hash_n} 列 / 打码 {_mask_n} 处",
        expanded=False,
    ):
        if overall_clean(redaction_reports):
            st.caption("默认拒绝策略已生效：金额/医疗列整列剔除、强标识哈希、自由文本打码。")
        else:
            st.error(f"⚠️ 自检发现 {total_residual(redaction_reports)} 处残留敏感信息，请检查数据源！")

        for _key, _rep in redaction_reports.items():
            _label = TABLE_SPECS.get(_key, {}).get("label", _key)
            if _rep.rows == 0 and not _rep.changed:
                continue
            if not _rep.changed:
                # 演示数据本身干净：只给一行结论，不占地方
                st.caption("· " + _rep.summary())
                continue
            st.markdown(f"**{_label}** · {_rep.rows} 行")
            st.dataframe(_rep.to_frame(), **STRETCH, hide_index=True)
            if _rep.residual:
                st.error("残留：" + "；".join(
                    f"{r['column']}（{r['kind']} × {r['count']}）" for r in _rep.residual))
            if _rep.notes:
                st.caption("；".join(_rep.notes))


stores = available_stores(tables)
dates = available_dates(tables)

with st.sidebar:
    _sb_card = st.container()      # 先占位：卡片内容依赖下面选出来的门店

    with st.popover("切换门店 / 角色 / 日期", use_container_width=True):
        # 身份切换收进 Popover：平时只显示一行，需要时点开。
        # role 用会话级 key，不落库 —— 否则 A 切成总部，B 打开链接也是总部。
        role = st.radio(
            "当前角色",
            options=(roles.ROLE_ORDER if roles else ["store_manager"]),
            format_func=(roles.role_label if roles else str),
            index=0, key="cur_role",
            help="店长只见本店；区域经理/审计可切店；总部可改阈值",
        )

        _saved_store = _UI.get("store")
        _default_store = _saved_store if _saved_store in stores else stores[0]
        _scope = (roles.scope_stores(role, stores, _default_store)
                  if roles else list(stores))
        _restricted = bool(roles) and not roles.can_see_all_stores(role)
        if _restricted:
            st.session_state["cur_store"] = _scope[0]
            store = st.selectbox("当前登录门店", _scope, disabled=True,
                                 key="cur_store",
                                 help="店长只能看本店；要跨店请切到区域经理")
        else:
            if st.session_state.get("cur_store") not in _scope:
                st.session_state["cur_store"] = (
                    _default_store if _default_store in _scope else _scope[0])
            store = st.selectbox("当前登录门店", _scope, key="cur_store")

        _saved_day = _UI.get("day")
        _day_dates = [str(x) for x in dates]
        _last_day = (dates[_day_dates.index(_saved_day)]
                     if _saved_day in _day_dates else dates[0])
        if st.session_state.get("cur_day") not in dates:
            st.session_state["cur_day"] = _last_day
        day = st.selectbox("经营日期", dates, key="cur_day",
                           format_func=lambda d: cn_date(d, with_week=True))

        # 阈值按门店取：S01 用 S01 的，没单独配的键落回 DEFAULT。
        if _rcfg is not None:
            _THR = _rcfg.load(store)

        save_ui_state({"source_mode": str(st.session_state.get(
                           "source_mode") or _UI.get("source_mode") or "内置样例数据"),
                       "store": str(store), "day": str(day),
                       "lookback": int(_THR.get("lookback", 7))})

    with _sb_card:
        st.markdown(
            f'<div class="sb-callout"><b>📍 {store}</b>'
            f'<span class="sb-sub"> · {cn_date(day, with_week=True)}</span><br/>'
            f'<span class="sb-sub">{(roles.role_label(role) if roles else role)}'
            f'</span></div>',
            unsafe_allow_html=True,
        )

    # ---- 数据状态指示灯：标题即结论，点开看每张表 ----------------
    # 为什么不用 st.popover：popover 的内容由服务端在点击后才渲染，
    # 必须走一次 websocket 往返 + rerun，再快的机器也有 200~500ms 的"慢慢张开"。
    # 换成浏览器原生 <details>：展开是纯客户端行为，零请求、零延迟，
    # 也不受 Streamlit 重渲染影响 —— 这是折叠面板最成熟的做法。
    _h_ok = bool(_HEALTH["ok"]) and not _HEALTH["degraded"]
    # 三态颜色由 health.rows_html 按 _tag 决定（ok/warn/miss），
    # 不能拿「状态」字段跟「正常」比 —— 那个字段带 emoji，永远比不中。
    _h_rows_html = _health.rows_html(_HEALTH.get("rows") or [])
    st.markdown(
        '<details class="sb-fold">'
        f'<summary>{"🟢 数据已就绪" if _h_ok else "🔴 数据缺失"}</summary>'
        '<div class="sb-fold-body">'
        f'<div class="sb-fold-sum">{_esc(str(_HEALTH["summary"]))}</div>'
        '<table class="sb-tbl">'
        '<thead><tr><th>数据表</th><th>状态</th><th>行数</th></tr></thead>'
        f"<tbody>{_h_rows_html}</tbody>"
        "</table>"
        + ("" if _h_ok else
           '<div class="sb-fold-tip">缺表时对应指标显示「—」，相关报警不会触发。</div>')
        + "</div></details>",
        unsafe_allow_html=True,
    )

    # ---- 设置入口：主区切到「系统配置」页 ------------------------
    _in_settings = st.session_state.get("nav_page") == "settings"
    if st.button(("← 返回看板" if _in_settings else "⚙️ 系统配置与接入"),
                 key="btn_open_settings", **STRETCH):
        st.session_state["nav_page"] = "today" if _in_settings else "settings"
        st.rerun()

    st.caption("合规：不展示客户姓名与金额；投诉仅保留类型；AI 不下医疗/验配结论。")

    # 基线窗口：只展示，不给手工入口（窗口长度由总部在设置页配）
    # 审计里的「谁改的」。角色@门店 已能回答"哪家店的谁改的"，
    # 且不依赖详情区那个更晚定义的 _actor_emp_id。
    _side_actor = f"{role}@{store}" if role and store else "unknown"

    baseline_range: tuple[date, date] | None = None
    lookback = int(_THR.get("lookback", 7))
    _b_end_d = pd.Timestamp(day).date() - timedelta(days=1)
    _b_start_d = pd.Timestamp(day).date() - timedelta(days=lookback)
    st.caption(f"📐 基线 {cn_date(_b_start_d)} ~ {cn_date(_b_end_d)}"
               f"（{lookback} 天，系统滚动）")

def _settings_model() -> None:
    """Tab 2：AI 引擎配置（主区宽屏）。"""
    with st.expander("③ AI 模型引擎", expanded=False):
        st.caption("填入密钥即可使用对应模型；**密钥只留在内存、不写进配置文件**。"
                   "不填密钥也能配好账户，归因会自动走本地规则引擎")

        # ---------- 初始化账户状态（只在首次进入时执行）----------
        if "accounts" not in st.session_state:
            _accs, _active = load_config()
            if not _accs:
                _accs = [make_account_from_preset("deepseek")]
            st.session_state.accounts = [a.to_dict(include_key=True) for a in _accs]
            st.session_state.active_account_id = _active.get("account_id") or _accs[0].id

            # 模型回退只能从**当前账户**里挑，不能顺手拿 accounts[0] 的。
            # 否则切到「还没配模型的账户」时，会把上一个账户的模型名带过来，
            # 用它去请求新网关，服务端只会回一句 model_not_found，看着莫名其妙。
            _cur = next((a for a in _accs
                         if a.id == st.session_state.active_account_id), _accs[0])
            st.session_state.active_model = _active.get("model") or (
                _cur.models[0] if _cur.models else "")

            # 上次界面里选中的账户/模型也一并恢复（llm_config.json 只在点「保存配置」时才写，
            # 不靠这一步的话，刷新后模型选择会退回配置文件里的旧值）
            _ui_acc = str(_UI.get("active_account_id") or "")
            _ui_mdl = str(_UI.get("active_model") or "")
            if _ui_acc and any(a.id == _ui_acc for a in _accs):
                _tgt = next(a for a in _accs if a.id == _ui_acc)
                st.session_state.active_account_id = _ui_acc
                if _ui_mdl and (_ui_mdl in (_tgt.models or []) or not _tgt.models):
                    st.session_state.active_model = _ui_mdl

            st.session_state.llm_probe = {}      # {account_id: ProbeResult}
            st.session_state.llm_use = False

        def _accs() -> list:
            return [Account.from_dict(d) for d in st.session_state.get("accounts", [])]

        def _persist(objs: list) -> None:
            st.session_state.accounts = [a.to_dict(include_key=True) for a in objs]

        objs = _accs()

        def _active_acc():
            aid = st.session_state.get("active_account_id")
            return next((a for a in objs if a.id == aid), objs[0] if objs else None)

        acc = _active_acc()

        # ---------- 当前模型：点开是「搜索 + 按账户分组 + 选中打勾」的列表 ----------
        _active_id = st.session_state.get("active_account_id", "")
        _active_model = st.session_state.get("active_model", "")
        _active_name = next((a.name for a in objs if a.id == _active_id), "")

        st.markdown("**当前模型**")
        with st.popover(_active_model or "点这里选择模型", use_container_width=True,
                        help="点开即可选模型；支持搜索，按账户分组显示，选中项打勾"):
            _q = (st.text_input("搜索模型", key="model_search", placeholder="搜索模型…",
                                label_visibility="collapsed", **LIVE) or "").strip().lower()
            _hit = False
            for _a in objs:
                _ms = [m for m in (_a.models or []) if not _q or _q in m.lower()]
                if not _ms:
                    continue
                _hit = True
                st.caption(_a.name)                     # 灰色分组标题
                for _m in _ms:
                    _sel = (_a.id == _active_id and _m == _active_model)
                    if st.button(("✓ " if _sel else "") + _m,
                                 key=f"pk_{_a.id}__{_m}",
                                 type="tertiary",        # 无边框，像列表项
                                 **STRETCH):
                        st.session_state.active_account_id = _a.id
                        st.session_state.active_model = _m
                        st.rerun()
            if not _hit:
                st.caption("没有匹配的模型" if _q else "还没有模型：在下方直接输入，或在账户里点「拉取模型」")

            st.divider()
            st.text_input("手动输入模型名", key="manual_model", label_visibility="collapsed",
                          placeholder="也可以直接输入模型名…")
            if st.button("➕ 添加并使用", **STRETCH, key="btn_add_model"):
                _nm = (st.session_state.get("manual_model") or "").strip()
                if not _nm:
                    st.caption("请先输入一个模型名")
                elif acc is None:
                    st.caption("请先在下方新增一个账户")
                else:
                    if _nm not in acc.models:
                        acc.models.append(_nm)
                        _persist(objs)
                    st.session_state.active_account_id = acc.id
                    st.session_state.active_model = _nm
                    st.rerun()

        if _active_model:
            st.caption(f"正在使用：**{_active_name} · {_active_model}**")
        elif _active_name:
            st.caption(f"当前账户：{_active_name}（还没选模型）")

        # ---------- 账户列表：每一行都有「编辑」「删除」 ----------
        st.markdown("**账户**")

        def _delete_account(target) -> None:
            """删除账户并修正当前选择（原地改 objs，避免在模块级用 nonlocal）。"""
            objs[:] = [x for x in objs if x.id != target.id]
            _persist(objs)
            if st.session_state.get("active_account_id") == target.id:
                st.session_state.active_account_id = objs[0].id if objs else ""
                st.session_state.active_model = (objs[0].models[0] if objs and objs[0].models else "")
            st.session_state.pop("editing_account", None)
            st.session_state.pop("deleting_account", None)
            st.session_state["flash_side"] = ("success", f"已删除账户「{target.name}」")
            st.rerun()

        @st.dialog("删除账户", width="small", icon="🗑️")
        def _delete_dialog(target) -> None:
            """
            删除确认走弹窗，不再就地展开一段 warning。

            原因：侧边栏本来就窄，账户列表 + 编辑表单常常把它撑得很长，
            就地展开的确认块会被挤到可视区域之外 —— 用户点了「删除」看不到任何反应，
            会以为这个功能根本不存在。弹窗是浮层，一定看得见。
            """
            st.markdown(f"确定删除 **{target.name}**（`{target.id}`）？")
            st.caption(
                f"接口地址、API 密钥、{len(target.models)} 个模型名都会一并移除。"
                "只影响本机配置，不会动到对方的服务端。"
            )
            _d1, _d2 = st.columns(2, gap="small")
            with _d1:
                if st.button("确认删除", type="primary", key=f"dlok_{target.id}", **STRETCH):
                    _delete_account(target)
            with _d2:
                if st.button("取消", key=f"dlno_{target.id}", **STRETCH):
                    st.session_state.pop("deleting_account", None)
                    st.rerun()

        for _a in list(objs):
            # 「拉取模型」按钮在文本框之后才执行，那一刻组件已经实例化，
            # 直接写 st.session_state[f"am_{id}"] 会被 Streamlit 拦住
            # （StreamlitWidgetAlreadyInstantiatedError）。
            # 所以按钮只登记一个「待写入值」，下一轮在这里、任何组件渲染之前落到真正的 key 上。
            _pend = st.session_state.pop(f"am_pend_{_a.id}", None)
            if _pend is not None:
                st.session_state[f"am_{_a.id}"] = _pend
                st.session_state[f"am_tg_{_a.id}"] = True

            _proto_cn = PROTOCOLS.get(_a.protocol, _a.protocol)
            _is_active = (_a.id == _active_id)

            # 侧边栏只有 300px 宽：账户信息占一行，按钮单独一行，避免文字被压成一个字
            _tag = "　<span style='font-size:11px;color:#067647;font-weight:600'>使用中</span>" if _is_active else ""
            st.markdown(
                f"<div style='line-height:1.45'>"
                f"<span style='font-weight:600;color:#101828'>{_a.status_dot()} {_a.name}</span>{_tag}<br/>"
                f"<span style='font-size:12px;color:#667085'>{_proto_cn} · {len(_a.models)} 个模型</span>"
                f"</div>",
                unsafe_allow_html=True,
            )
            c_edit, c_del = st.columns(2, gap="small")
            with c_edit:
                if st.button("✏️ 编辑", key=f"ed_{_a.id}", **STRETCH,
                             help="修改名称、接口协议、接口地址、API 密钥"):
                    cur = st.session_state.get("editing_account")
                    st.session_state["editing_account"] = None if cur == _a.id else _a.id
                    st.session_state.pop("deleting_account", None)
                    st.rerun()
            with c_del:
                if st.button("🗑️ 删除", key=f"dl_{_a.id}", **STRETCH, help="删除这个账户（会二次确认）"):
                    st.session_state["deleting_account"] = _a.id
                    st.session_state.pop("editing_account", None)
                    st.rerun()
            st.markdown("<div style='height:10px'></div>", unsafe_allow_html=True)

            # ---- 删除二次确认：弹窗（就地展开会被挤出可视区域，详见 _delete_dialog 注释）----
            if st.session_state.get("deleting_account") == _a.id:
                _delete_dialog(_a)

            # ---- 编辑表单（内联展开；Streamlit 不支持 expander 套 expander，所以不用折叠面板）----
            if st.session_state.get("editing_account") == _a.id:
                with st.container(border=True):
                    _name = st.text_input("显示名称", value=_a.name, key=f"an_{_a.id}")
                    st.text_input("提供商标识", value=_a.id, key=f"ai_{_a.id}", disabled=True,
                                  help="唯一标识，创建后不可修改")
                    _proto = st.selectbox(
                        "接口协议", options=list(PROTOCOLS),
                        index=list(PROTOCOLS).index(_a.protocol) if _a.protocol in PROTOCOLS else 0,
                        format_func=lambda k: PROTOCOLS[k], key=f"ap_{_a.id}",
                        help=PROTOCOL_HINTS.get(_a.protocol, ""),
                    )
                    _url = st.text_input("接口地址", value=_a.base_url, key=f"au_{_a.id}",
                                         placeholder="例如 https://api.deepseek.com/v1")
                    _key = st.text_input("API 密钥", value=_a.api_key, type="password",
                                         key=f"ak_{_a.id}", placeholder="本地模型可留空",
                                         help="密钥只保存在本次会话的内存里，不会写入 llm_config.json；"
                                              "刷新页面或重启服务后需要重新填写。")

                    # ---- 思考模式与思考强度（DeepSeek V4 等支持）----
                    # 反向查表：把存下来的 API 取值（"" / enabled / low …）还原成中文标签
                    def _label_of(options: dict, value: str, fallback: str) -> str:
                        return next((k for k, v in options.items() if v == (value or "")), fallback)

                    _think_labels = list(THINK_OPTIONS)
                    _effort_labels = list(EFFORT_OPTIONS)
                    _tc1, _tc2 = st.columns(2, gap="small")
                    with _tc1:
                        _think_label = st.selectbox(
                            "思考模式", options=_think_labels,
                            index=_think_labels.index(_label_of(THINK_OPTIONS, _a.thinking_mode, "默认")),
                            key=f"ath_{_a.id}",
                            help="默认＝不传该参数，由服务端决定。DeepSeek V4 默认开启思考",
                        )
                    with _tc2:
                        _effort_label = st.selectbox(
                            "思考强度", options=_effort_labels,
                            index=_effort_labels.index(_label_of(EFFORT_OPTIONS, _a.reasoning_effort, "默认")),
                            key=f"ae_{_a.id}",
                            help="低→low，高→high，最高→max；强度越高越慢越贵",
                        )
                    _a.thinking_mode = THINK_OPTIONS[_think_label]
                    _a.reasoning_effort = EFFORT_OPTIONS[_effort_label]
                    if _a.thinking_mode == "enabled":
                        st.caption("思考模式下 temperature 不生效（传了也不报错，但会被忽略）")

                    # 单次输出上限。很多人把它当成"上下文窗口"往大了填，
                    # 结果被网关 400 拒掉 —— 这里把话说清楚，超限也会自动降档重试。
                    _a.max_tokens = int(st.number_input(
                        "单次输出上限（tokens）",
                        min_value=256, max_value=1024000, step=1024,
                        value=int(_a.max_tokens or 8192),
                        key=f"amt_{_a.id}",
                        help="只决定「这一次最多回多少字」，跟费用无关（按实际用量计费）。\n"
                             "1M 是模型的上下文窗口，不是输出上限；多数网关的输出上限在 8K~64K。\n"
                             "填得比网关上限大也不会报错 —— 会被自动降到 8192 / 4096 重试。",
                    ))

                    # 模型清单默认收起：主路径是「拉取模型」或上面的选择器
                    _tg_key = f"am_tg_{_a.id}"
                    if _tg_key not in st.session_state:
                        st.session_state[_tg_key] = not _a.models
                    _edit_models = st.toggle(f"手动编辑模型清单（当前 {len(_a.models)} 个）", key=_tg_key,
                                             help="一般不用手填：点「拉取模型」即可从接口获取")
                    if _edit_models:
                        _models_txt = st.text_area("模型清单（一行一个）", value="\n".join(_a.models),
                                                   key=f"am_{_a.id}", height=110,
                                                   label_visibility="collapsed")
                        _a.models = [x.strip() for x in _models_txt.splitlines() if x.strip()]

                    # 表单值写回账户
                    _a.name = (_name or _a.id).strip()
                    _a.protocol = _proto
                    _a.base_url = _url.strip()
                    _a.api_key = _key.strip()
                    _persist(objs)

                    if st.button("🔄 拉取模型", **STRETCH, key=f"af_{_a.id}",
                                 help="请求该账户的模型清单接口（Anthropic 走 /v1/models）"):
                        with st.spinner("正在请求模型列表…"):
                            _note = ""
                            try:
                                _got = LLMClient(account_to_config(_a, "")).list_models()
                            except Exception as _e1:
                                # 最常见的坑：OpenAI 兼容网关的模型列表在 /v1/models，
                                # 而用户往往只填到域名（https://xxx）。那样请求会打到首页，
                                # 拿到一段 HTML，报出来的错却说"响应里没有模型列表"，很难联想。
                                # 这里自动补一次 /v1 重试，成功就把地址正式改过去。
                                _b = _a.base_url.strip().rstrip("/")
                                if _b and not _b.endswith("/v1"):
                                    try:
                                        _a.base_url = _b + "/v1"
                                        _got = LLMClient(account_to_config(_a, "")).list_models()
                                        _note = "（接口地址已自动补全为 /v1）"
                                    except Exception:
                                        _a.base_url = _b        # 还是不行就还原，别留下半改的配置
                                        st.session_state["flash_side"] = ("warning", f"拉取失败：{_e1}")
                                        st.rerun()
                                else:
                                    st.session_state["flash_side"] = ("warning", f"拉取失败：{_e1}")
                                    st.rerun()

                            _a.models = sorted(set(_a.models) | set(_got))
                            _persist(objs)
                            # 关键：文本框是带 key 的组件，它的值一旦进过 session_state，
                            # 后续渲染就用缓存值、忽略 value 参数。不同步的话会出现
                            # 「标题显示 21 个、文本框却是空的」，而文本框每次 rerun 又会把
                            # 空内容写回 _a.models —— 拉到的模型下一次刷新就全没了。
                            # 但文本框此刻已实例化，不能直接改它的 key，只能登记待写入值。
                            st.session_state[f"am_pend_{_a.id}"] = "\n".join(_a.models)
                            # 顺手落盘。_persist 只写内存，不点「保存配置」就不会进文件，
                            # 一重启清单又变回 0 —— 拉到的东西等于没留。
                            # Key 仍按上面的勾选项处理（默认不落）。
                            try:
                                save_config(
                                    objs,
                                    {"account_id": st.session_state.get("active_account_id", ""),
                                     "model": st.session_state.get("active_model", "")},
                                    include_key=bool(st.session_state.get("llm_remember_key", False)),
                                )
                            except Exception:
                                pass
                            st.session_state["flash_side"] = (
                                "success", f"已从「{_a.name}」拉到 {len(_got)} 个模型{_note}")
                        st.rerun()

                    if not _a.models:
                        st.caption(
                            "还没有可用模型：点上面的「🔄 拉取模型」自动获取；"
                            "接口不通的话，打开「手动编辑模型清单」直接填模型名（一行一个）"
                        )

                    if st.button("🔌 测试连接", **STRETCH, key=f"at_{_a.id}",
                                 help="用该账户的第一个模型发一条最小请求"):
                        # 只用自己的模型名。没有就直说，绝不借用别的账户的 ——
                        # 拿 A 账户的模型去测 B 账户的网关，服务端只会回 model_not_found，
                        # 用户会以为"模型正在扩容"，实际上是模型名张冠李戴。
                        _probe_model = _a.models[0] if _a.models else ""
                        if not _probe_model:
                            st.warning(
                                f"「{_a.name}」还没有模型名，没法测 —— "
                                f"先点上面的「🔄 拉取模型」，或打开「手动编辑模型清单」填一个"
                            )
                        else:
                            with st.spinner(f"正在用 {_probe_model} 请求…"):
                                st.session_state.llm_probe[_a.id] = LLMClient(
                                    account_to_config(_a, _probe_model)).probe()
                            st.rerun()

                    _pr = st.session_state.llm_probe.get(_a.id)
                    if _pr is not None:
                        if _pr.ok:
                            st.success(f"{_pr.message}｜回显：{_pr.reply or '（空）'}")
                            _line = _pr.model_line()
                            if _pr.total_tokens:
                                _line += f"　·　{_pr.total_tokens} tokens"
                                if _pr.reasoning_tokens:
                                    _line += f"（其中推理 {_pr.reasoning_tokens}）"
                            if _pr.model_returned and _pr.model_returned.strip() != _pr.model_requested.strip():
                                st.warning(f"模型核对：{_line}")
                            else:
                                st.caption(f"模型核对：{_line}")
                        else:
                            st.error(_pr.message)

        _empty_accs = [a.name for a in objs if not a.models]
        if _empty_accs:
            st.caption("以下账户还没有模型：" + "、".join(_empty_accs) + "（点「编辑」后拉取或手动填写）")
        # ---------- 新增账户 ----------
        with st.container(border=True):
            st.markdown("**➕ 新增账户**")
        def _on_preset():
            k = st.session_state.get("new_preset", "(空白)")
            if k == "(空白)":
                return
            spec = PROVIDERS[k]
            st.session_state.new_name = spec.label
            st.session_state.new_pid = slugify_id(k)
            st.session_state.new_proto = spec.kind if spec.kind in PROTOCOLS else "openai"
            st.session_state.new_url = spec.base_url

        st.selectbox(
            "从预设开始", options=["(空白)"] + PROVIDER_ORDER,
            format_func=lambda k: "（空白，全部自己填）" if k == "(空白)" else PROVIDERS[k].label,
            key="new_preset", on_change=_on_preset,
        )
        st.text_input("提供商标识", key="new_pid", placeholder="例如：my-gateway",
                      help="小写字母开头，唯一标识该提供商，创建后不可修改")
        st.text_input("显示名称", key="new_name", placeholder="例如：公司中转站")
        st.selectbox("接口协议", options=list(PROTOCOLS),
                     format_func=lambda k: PROTOCOLS[k], key="new_proto",
                     help="按协议分而不是按厂商分：OpenAI 兼容的厂商都选第一项")
        st.text_input("接口地址", key="new_url", placeholder="例如 https://api.deepseek.com/v1")
        st.text_input("API 密钥", key="new_key", type="password", placeholder="本地模型可留空")

        if st.button("添加账户", type="primary", **STRETCH, key="btn_add_acc"):
            _pid = (st.session_state.get("new_pid") or "").strip() or slugify_id(
                st.session_state.get("new_name", ""))
            if any(a.id == _pid for a in objs):
                st.session_state["flash_side"] = ("warning", f"提供商标识「{_pid}」已存在，换一个")
            else:
                _preset = st.session_state.get("new_preset", "(空白)")
                _new = Account(
                    id=_pid,
                    name=(st.session_state.get("new_name") or _pid).strip(),
                    protocol=st.session_state.get("new_proto", "openai"),
                    base_url=(st.session_state.get("new_url") or "").strip(),
                    api_key=(st.session_state.get("new_key") or "").strip(),
                    models=list(PROVIDERS[_preset].models) if _preset in PROVIDERS else [],
                )
                objs.append(_new)
                _persist(objs)

                # 添加后自动尝试拉一次模型清单 —— 省掉「加了账户却选不到模型」的困惑
                _pulled, _err = 0, ""
                if _new.base_url.strip():
                    try:
                        with st.spinner("正在拉取该账户的模型列表…"):
                            _got = LLMClient(account_to_config(_new, "")).list_models()
                        _new.models = sorted(set(_new.models) | set(_got))
                        _pulled = len(_got)
                    except Exception as _e:
                        _err = str(_e)[:80]

                _persist(objs)
                st.session_state.active_account_id = _new.id
                st.session_state.active_model = _new.models[0] if _new.models else ""
                # 同「拉取模型」：程序改了清单，就得同步文本框的 session 值，
                # 否则下一次 rerun 会把空文本框写回去，模型白拉。
                # 同样走「待写入」通道，避免撞上组件已实例化的限制。
                st.session_state[f"am_pend_{_new.id}"] = "\n".join(_new.models)

                if _pulled:
                    _msg = f"已添加账户 {_new.name}，并拉到 {_pulled} 个模型"
                elif _err:
                    _msg = f"已添加账户 {_new.name}，但自动拉取模型失败（{_err}），请手动录入模型清单"
                else:
                    _msg = f"已添加账户 {_new.name}，请录入模型清单"
                st.session_state["flash_side"] = ("success" if _pulled else "warning", _msg)
            st.rerun()

        # ---------- 当前配置状态 ----------
        _cfg_now = build_llm_config()
        if _cfg_now.is_mock:
            st.info("当前：离线规则引擎（不调用模型）")
        elif _cfg_now.is_usable():
            st.success(f"就绪：{_cfg_now.label()}")
        else:
            st.warning(f"未就绪：{_cfg_now.missing_reason()}\n\n归因将走本地规则引擎兜底（结论一致，可离线演示）")

        # ---------- 保存 / 查看配置 ----------
        st.checkbox("把 Key 一起写入本地文件（明文）", key="llm_remember_key",
                    help="默认不落盘 Key，只在本次会话内存中保留")

        if st.button("💾 保存配置", **STRETCH, key="btn_save_cfg"):
            ok = save_config(_accs(), {"account_id": st.session_state.get("active_account_id", ""),
                                       "model": st.session_state.get("active_model", "")},
                             include_key=bool(st.session_state.get("llm_remember_key")))
            st.session_state["flash_side"] = ("success", "配置已保存到 llm_config.json") if ok else \
                                             ("warning", "配置保存失败（目录不可写）")

        with st.container(border=True):
            st.markdown("**📄 配置文件（落盘内容，Key 已脱敏）**")
        _preview = {
            "version": 2,
            "accounts": [a.to_dict(include_key=False) for a in _accs()],
            "active": {"account_id": st.session_state.get("active_account_id", ""),
                       "model": st.session_state.get("active_model", "")},
        }
        st.code(json.dumps(_preview, ensure_ascii=False, indent=2), language="json")
        st.caption("这里展示的是落盘内容（Key 已脱敏）。勾选上面的选项才会把 Key 写入。")

        # ---------- 归因开关 ----------
        _usable_now = _cfg_now.is_usable()

        # 一键改选按钮是在下面的 checkbox 渲染之后才点的，直接写 llm_use 会被
        # Streamlit 拦住（组件已实例化），所以走「先登记、这一轮开头再落」的方式。
        _pend_use = st.session_state.pop("llm_use_pend", None)
        if _pend_use is not None:
            st.session_state["llm_use"] = bool(_pend_use)
            st.session_state["llm_use_touched"] = True

        if not st.session_state.get("llm_use_touched"):
            st.session_state["llm_use"] = bool(_usable_now)

        def _on_use_change():
            st.session_state["llm_use_touched"] = True

        st.checkbox(
            "启用模型归因",
            key="llm_use",
            disabled=not _usable_now,
            on_change=_on_use_change,
            help="关闭后强制使用本地规则引擎，便于对比两者结论差异",
        )

        # 置灰时必须把「为什么勾不上」写在脸上 —— 只放在 help 悬浮里没人看得到
        if not _usable_now:
            st.caption(f"⚠️ 暂时勾不了：**{_cfg_now.missing_reason()}**（{_cfg_now.label()}）")

            # 别的账户能用就直接给个一键切换，省得去翻上面的选择器
            _alt: tuple | None = None
            for _a in objs:
                for _m in (_a.models or []):
                    if account_to_config(_a, _m).is_usable():
                        _alt = (_a, _m)
                        break
                if _alt:
                    break

            if _alt:
                _a2, _m2 = _alt
                if st.button(f"换成可用模型：{_a2.name} · {_m2}", key="btn_fix_cfg", **STRETCH):
                    st.session_state.active_account_id = _a2.id
                    st.session_state.active_model = _m2
                    st.session_state["llm_use_pend"] = True
                    st.session_state["flash_side"] = (
                        "success", f"已切换到 {_a2.name} · {_m2}，模型归因已开启")
                    st.rerun()
            else:
                st.caption("没有任何账户同时具备「模型名 + API Key」。"
                           "到上面的账户里填 Key、用「🔄 拉取模型」拿到模型名，再选一个。")
        if st.session_state.get("flash_side"):
            _kind, _msg = st.session_state.pop("flash_side")
            (st.success if _kind == "success" else st.warning)(_msg)

        # 记住当前选的账户/模型，刷新后不用重新挑
        save_ui_state({
            "active_account_id": st.session_state.get("active_account_id", ""),
            "active_model": st.session_state.get("active_model", ""),
        })

    # ========================================================
    # ④ 阈值与灵敏度
    # --------------------------------------------------------
    # 为什么放在侧边栏而不是「规则」页：它是**配置**，不是**记录**。
    # 规则页是只读台账（谁改过、现在什么版本），改值的手不在那里。
    # 这也是飞书/Zendesk 那类产品的惯例：设置项集中在侧边栏或独立设置页，
    # 业务页面永远只读。
    # ========================================================

    st.divider()

    # ========================================================
def _settings_rules() -> None:
    """Tab 3：业务规则与阈值。"""
    # ④ 阈值与灵敏度（仅总部可改）
    # --------------------------------------------------------
    # 权限判断只有一个入口：roles.can_edit_thresholds(role)。
    # 店长看到的是**只读快照 + 说明**，不是"控件藏起来但换个入口还能改" ——
    # 前端隐藏不算权限，判断必须在渲染这一层就分开。
    # ========================================================
    _can_edit_thr = bool(roles) and roles.can_edit_thresholds(role)

    if _rcfg is None or not DB_READY:
        st.caption("阈值需要数据库可用（存 dim_param 表），当前数据层未就绪。")
    elif not _can_edit_thr:
        # ---------- 店长 / 区域 / 审计：只看**本店**生效值 ----------
        with st.expander("④ 业务规则与阈值 · 本店生效值（只读）", expanded=False):
            st.caption(f"门店 **{store}** 的阈值由总部统一配置，"
                       f"当前角色（{(roles.role_label(role) if roles else role)}）只能查看。")
            # 侧边栏只有 ~300px，四列（参数/当前/来源/单位）会被裁掉最后一列 ——
            # 表格能横向滚动，但没人会去滚一个看起来"就是三列"的表。
            # 收成三列，来源用「独立/继承」两个词，省下的宽度给数值。
            _ro = pd.DataFrame(_rcfg.describe(store))
            _ro["来源"] = _ro["来源"].map({"独立配置": "独立", "继承全局": "继承"})
            st.dataframe(_ro[["参数", "当前", "来源"]], **STRETCH, hide_index=True)
            _ov = [x["参数"] for x in _rcfg.describe(store) if x["来源"] == "独立配置"]
            st.caption("「独立配置」= 这家店被单独设过；「继承全局」= 跟随总部。"
                       + (f" 本店独立项：{'、'.join(_ov)}。" if _ov else " 本店暂无独立配置。"))
            st.caption("如需调整请联系总部管理员（阈值影响全店报警灵敏度，不开放给门店自改）。")
    else:
        # ---------- 总部：可选作用域（全局 / 某店）----------
        _scopes = [_rcfg.GLOBAL_SCOPE] + _rcfg.list_scopes(include_global=False)
        _cfg_scope = st.selectbox(
            "当前配置应用门店",
            options=_scopes,
            index=0,
            format_func=lambda x: ("全局默认（兜底）" if x == _rcfg.GLOBAL_SCOPE
                                   else f"{x}（单店配置）"),
            key="cfg_scope",
            help="选「全局默认」改的是兜底值：所有没单独配置的门店都继承它。"
                 "选具体门店只改那一家。",
        )
        _cfg = _rcfg.resolve(_cfg_scope)
        _p = _cfg["params"]
        _is_global = (_cfg_scope == _rcfg.GLOBAL_SCOPE)

        # 总部这块默认展开：上面的作用域下拉每换一次门店都会触发 rerun，
        # 而 expander 的展开状态不跨 rerun 保留 —— 收起状态下换门店，
        # 面板会"消失"，看起来像功能坏了。总部进来就是要配阈值，展开更顺手。
        with st.expander(
            "④ 业务规则与阈值 · " + ("全局默认" if _is_global else _cfg_scope) + " 配置",
            expanded=True,
        ):
            if _is_global:
                st.caption("这是**兜底配置**：没有单独配置的门店都继承它。"
                           "改这里会同时影响所有未独立配置的门店。")
            else:
                _n = len(_cfg["overridden"])
                st.caption(f"**{_cfg_scope}** 目前 {_n}/{len(_rcfg.PARAM_KEYS)} 项独立配置，"
                           f"其余继承全局。只改这一个门店，不影响其他店。")

            # 来源一览：让人一眼看出"哪些是这家店自己的，哪些跟着全局"
            _src_txt = "、".join(
                f"{( _rcfg.spec(k) or ('', k))[1]}"
                for k in (_cfg["overridden"] or []))
            if not _is_global:
                st.caption("独立项：" + (_src_txt if _src_txt else "无（全部继承）"))

            with st.form("form_thresholds", clear_on_submit=False):
                _z1 = st.slider("报警线（σ）", 2.0, 6.0, float(_p["z_warn"]), 0.1,
                                help="偏离基线几个标准差才报警。调大→更迟钝；调小→更灵敏")
                _z2 = st.slider("严重线（σ）", 2.5, 8.0,
                                max(float(_p["z_critical"]), _p["z_warn"] + 0.1), 0.1,
                                help="直接判「高」的门槛，必须高于报警线")
                _fl1 = st.slider("到店率地板（× 基线）", 0.30, 0.90,
                                 float(_p["arrival_floor"]), 0.01,
                                 help="无论 σ 多少，跌破基线的这个比例一定报警")
                _fl2 = st.slider("交付周期地板（天）", 1.0, 15.0,
                                 float(_p["cycle_floor"]), 0.5,
                                 help="无论 σ 多少，超出基线的这个天数一定报警")
                _al = st.slider("计数型误报率 α", 0.0001, 0.05,
                                float(_p["count_alpha"]), 0.0001, format="%.4f",
                                help="投诉激增的 Poisson 上尾门槛（Bonferroni 校正前）")
                _md = st.slider("比率最小分母", 5, 100, int(_p["min_denom"]), 1,
                                help="当日有效预约少于此数时不做比率判定")
                _lb = st.slider("基线窗口（天）", 3, 30, int(_p["lookback"]), 1,
                                help="滚动窗口长度。基线值本身不可手填，由系统按此窗口计算")

                # 全局作用域下这个选项没有意义（全局本来就是兜底），禁用而不是隐藏 ——
                # 隐藏会让人以为"没有这个功能"，禁用+说明才让人知道它存在、为什么不能用。
                _apply_all = st.checkbox(
                    "⚠️ 同时应用到全部门店",
                    value=False,
                    disabled=_is_global,
                    help="勾选后，上面这 7 个值会写给所有门店（覆盖各自现有配置）。"
                         "全局默认本身就是兜底，不需要勾选。",
                )

                st.caption("基线 = 窗口内**中位数**，波动尺度 = 1.4826×MAD；"
                           "窗口从经营日往前推，随日期自动滚动。")
                _sub_thr = st.form_submit_button("保存并重算", type="primary",
                                                 **STRETCH)

            if _sub_thr:
                _patch = {"z_warn": _z1, "z_critical": _z2, "arrival_floor": _fl1,
                          "cycle_floor": _fl2, "count_alpha": _al,
                          "min_denom": _md, "lookback": _lb}
                if _apply_all:
                    # 不直接写库：先挂起，交给确认弹窗。
                    # 写库动作放在弹窗的「确认覆盖」里 —— 这是唯一能撤回的地方。
                    st.session_state["apply_all_ctx"] = {
                        "stores": _rcfg.list_scopes(include_global=False),
                        "params": _patch,
                        "actor": _side_actor,
                        "from": _cfg_scope,
                    }
                else:
                    _r = _rcfg.save(_patch, store_id=_cfg_scope,
                                    actor=_side_actor, note="侧边栏表单")
                    if not _r["ok"]:
                        st.session_state["flash_side"] = ("warning", "；".join(_r["issues"]))
                    elif not _r["changed"]:
                        st.session_state["flash_side"] = ("success", "参数没有变化")
                    else:
                        _txt = "，".join(
                            f"{(_rcfg.spec(k) or ('', k))[1]} {_r['before'].get(k)}→{v}"
                            for k, v in _r["changed"].items())
                        _who = "全局默认" if _cfg_scope == _rcfg.GLOBAL_SCOPE else _cfg_scope
                        st.session_state["flash_side"] = (
                            "success", f"{_who} 已保存：{_txt}")
                st.rerun()

            # 单店：清除覆盖回到继承；全局：恢复代码默认
            if _is_global:
                if st.button("恢复代码默认值", key="btn_thr_reset", **STRETCH):
                    _rcfg.save({k: v for k, v in _rcfg.defaults().items()},
                               store_id=_rcfg.GLOBAL_SCOPE,
                               actor=_side_actor, note="恢复默认")
                    st.session_state["flash_side"] = ("success", "全局默认已恢复")
                    st.rerun()
            else:
                if st.button(f"清除 {_cfg_scope} 的独立配置（恢复继承）",
                             key="btn_thr_reset", **STRETCH):
                    _rr = _rcfg.reset_store(_cfg_scope, actor=_side_actor)
                    st.session_state["flash_side"] = (
                        "success",
                        f"已清除 {_rr.get('deleted', 0)} 项独立配置，恢复到继承全局")
                    st.rerun()

            st.caption("每次修改写入 audit_log（谁、哪个门店、从多少到多少）；"
                       "「规则 · 例外」页可查当前生效值。")

            # 挂起状态还在就重画弹窗：即便被误关，下一次 rerun 也会回来 ——
            # 否则会出现"勾了应用全部、以为生效了、其实什么都没发生"。
            if st.session_state.get("apply_all_ctx"):
                _apply_all_dialog()

    # ========================================================
    # ⑤ 通知与集成

def _settings_notify() -> None:
    """Tab 2 底部：通知与集成。"""
    # --------------------------------------------------------
    # 飞书 Webhook 原来只能改 deploy/.env 再重启 —— 对店长等于不可配置。
    # 现在可以在界面填，值存 fact_ui_state；环境变量仍然优先（部署时统一配置
    # 的场景不该被界面覆盖）。
    # ========================================================
    with st.expander("⑤ 通知与集成", expanded=False):

        if notify is None:
            st.caption("通知模块未加载。")
        else:
            _wh_env = (os.environ.get("SENTINEL_FEISHU_WEBHOOK") or "").strip()
            _wh_db = str(_UI.get("feishu_webhook") or "")
            _wh_now = _wh_env or _wh_db
            _sec_env = (os.environ.get("SENTINEL_FEISHU_SECRET") or "").strip()
            _sec_db = str(_UI.get("feishu_secret") or "")

            if _wh_env:
                st.caption("✅ Webhook 来源：部署环境变量（界面不可改，避免被误覆盖）")
                st.code(_wh_env[:14] + "…" + _wh_env[-6:], language="text")
            else:
                _wh_in = st.text_input(
                    "飞书机器人 Webhook", value=_wh_db, type="password",
                    placeholder="https://open.feishu.cn/open-apis/bot/v2/hook/…",
                    help="飞书群 → 设置 → 群机器人 → 添加机器人 → 复制 Webhook 地址。",
                )
                # 加签密钥：开了「签名校验」的群必须填，否则服务端直接拒（sign match fail）
                _sec_in = None
                if _sec_env:
                    st.caption("🔑 加签密钥来源：部署环境变量")
                else:
                    _sec_in = st.text_input(
                        "加签密钥（可选）", value=_sec_db, type="password",
                        placeholder="群机器人开启「签名校验」时才需要",
                        help="飞书群机器人 → 安全设置 → 签名校验。",
                    )
                _c1, _c2 = st.columns(2)
                with _c1:
                    if st.button("保存", key="btn_wh_save", **STRETCH):
                        _wh_v = (_wh_in or "").strip()
                        _patch = {"feishu_webhook": _wh_v}
                        if _sec_in is not None:
                            _patch["feishu_secret"] = (_sec_in or "").strip()
                        save_ui_state(_patch)
                        st.session_state["flash_side"] = (
                            "success" if _wh_v.startswith("https://") else "warning",
                            "已保存" if _wh_v.startswith("https://")
                            else "已保存，但地址不是 https:// 开头，推送会被跳过",
                        )
                        st.rerun()
                with _c2:
                    if st.button("测试连接", key="btn_wh_test", **STRETCH,
                                 disabled=not _wh_now.startswith("https://")):
                        _tr = notify.test()
                        st.session_state["flash_side"] = (
                            "success" if _tr["ok"] else "warning", _tr["msg"])
                        st.rerun()
                st.caption("保存后点「测试连接」会真的发一条消息到群里；"
                           "失败会把服务端原话带回来（不用翻日志）。")

    st.divider()

    st.caption("合规：不展示客户姓名与金额；投诉仅保留类型；AI 不下医疗/验配结论。")


# ============================================================
# 5. 主区域 · 标题
# ============================================================
st.markdown("## 🛰️ 门店经营异常哨兵 Agent")
st.caption(
    f"{(roles.role_label(role) if roles else '店长')}视角 · **{store}** · 经营日 **{cn_date(day)}** · "
    f"动态基线：比率/天数型取过去 **{int(lookback)}** 天的**中位数**（波动尺度 1.4826×MAD）；"
    f"报警线 = 偏离中位数 **{_THR.get('z_warn', 3.0):.1f}σ**，"
    f"投诉件数用 **Poisson 上尾 < {_THR.get('count_alpha', 0.01):.2%}**（Bonferroni 校正前）"
)

# ---- 顶部状态：极简一枚药丸（详情在侧边栏的状态灯里）----
if _HEALTH["ok"] and not _HEALTH["degraded"]:
    st.markdown(
        '<div class="hdr-pill"><span class="dot"></span>数据已就绪 · 5 张核心表</div>',
        unsafe_allow_html=True,
    )

# ---- 全局数据质量横幅（缺数据兜底的可视化）----
bad_tables = [q for q in quality.values() if not q["ok"]]
if bad_tables:
    detail = "；".join(f"**{q['label']}**（{q['note']}）" for q in bad_tables)
    st.error(f"⚠️ 数据缺失，置信度降低 —— {detail}。以下相关指标将置灰，但其余指标与异常判定照常进行。")

# ---- 排班覆盖检查（主区域，贴着处置操作）----
# 这里查的是「最终生效的排班表」，内置样例和上传的都算 ——
# 侧边栏那个只在「上传了文件」时才提示，用内置数据时会漏掉。
_sched = check_schedule_coverage(tables, store, day)
if _sched["级别"] == "warn":
    _span = ""
    if _sched.get("覆盖起") and _sched.get("覆盖止"):
        _span = (f"　当前排班表覆盖 **{cn_date(_sched['覆盖起'])} ~ "
                 f"{cn_date(_sched['覆盖止'])}**")
    st.warning(
        f"📅 {_sched['说明']}。{_span}"
        + ("　请换一份对应日期的排班表，或把经营日期调到已覆盖的范围内。"
           if _sched.get("覆盖起") else "")
    )
elif _sched["级别"] == "error":
    st.info(f"📅 {_sched['说明']}")



# ============================================================
# 5.5 功能页签（置顶）· 懒加载
# ------------------------------------------------------------
# 老师的要求是「不同功能块置顶」：一屏只回答一件事，切页签而不是一路往下滚。
#
# 为什么从 st.tabs 换成 segmented_control：
#   st.tabs 的机制是「所有页签内容都会执行，只是隐藏」——
#   7 个页签里 6 个是表格查询（周报聚合、规则表、人审三表、反馈 40 条、回传记录），
#   每点一下都全跑一遍，还要给前端塞几十个表格元素去 diff。
#   换成有状态的单选控件后，只有当前页的代码路径被执行。
#
# 视觉上没变差：segmented_control 本身就是药丸按钮组，比 tabs 更接近设计稿。
# ============================================================
_NAV_LABELS = {
    "today": "🚨 今日异常",
    "week": "📈 每周复盘",
    "rules": "⚙️ 规则 · 例外",
    "review": "🧑‍⚖️ 人审表",
    "fb": "🗣️ 反馈记录",
    "oa": "📤 OA 回传",
    "health": "🧾 数据与留痕",
    "settings": "⚙️ 系统配置",
}
_page = st.segmented_control(
    "页面导航",
    options=list(_NAV_LABELS.keys()),
    default="today",
    format_func=lambda k: _NAV_LABELS[k],
    key="nav_page",
    label_visibility="collapsed",
)
# 单选控件允许「点掉选中项」返回 None，这时回到今日异常，别让页面空白
if not _page:
    _page = "today"

# ============================================================
# 6. 系统配置页（宽屏 · 三个 Tab）
# ------------------------------------------------------------
# 复杂配置从侧边栏搬到这里：300px 放不下上传框、账户列表和滑块，
# 折叠多少次都是"一堆东西挤在窄条里"。主区宽度足够，才谈得上排版。
# ============================================================
if _page == "settings":
    # 宽屏：设置页要放上传框、账户列表、滑块组，1320px 会挤成两列换行
    st.markdown("<style>.block-container{max-width:1440px !important;}</style>",
                unsafe_allow_html=True)
    st.markdown("## ⚙️ 系统配置与接入")
    st.caption("数据接入、AI 引擎、业务规则集中在这里；侧边栏只保留全局状态与导航。")

    _tab_data, _tab_ai, _tab_rules = st.tabs([
        "① 数据接入与体检", "② AI 引擎配置", "③ 业务规则与阈值",
    ])
    with _tab_data:
        # 左右分栏：左列=上传（操作密度高，给 1.15 份宽），右列=质量体检（只读）。
        # 并排后页面高度取两列中较高者，不再把"先上传、后看质量"串成一条长河；
        # 两列内部各自滚动（折叠面板固定 300px），整页高度就锁住了。
        _c_up, _c_qc = st.columns([1, 1.3], gap="medium")
        with _c_up:
            _settings_data()
        with _c_qc:
            _settings_health()
    with _tab_ai:
        _settings_model()
        _settings_notify()
    with _tab_rules:
        _settings_rules()


if _page == "today":
    # ============================================================
    # 6. 经营看板
    # ============================================================
    # 原来这里有一行「📊 经营看板」小标题。数字卡本身已经说明是什么，
    # 这行标题只是把首屏再往下压 40px，去掉后四张卡和提示条在同一条视线上。

    try:
        # 缓存版：数据版本 + 门店 + 日期 + 窗口 + 基线区间 组成 key。
        # 换门店、换日期会重算（本来就该重算），但点按钮、切页签不会。
        # 阈值也进缓存 key：改了滑块却还命中旧缓存，是这类"参数配置"最经典的 bug。
        anomalies, snapshot = _detect_cached(
            f"{_data_ver}|{_algo_version()}", _sch_df, str(store), str(day), int(lookback),
            str(baseline_range[0]) if baseline_range else "",
            str(baseline_range[1]) if baseline_range else "",
            json.dumps(_THR, sort_keys=True),
        )
    except Exception as exc:  # 极端脏数据的最后一道防线
        st.error(f"指标计算异常（已捕获，不影响页面）：{type(exc).__name__}: {exc}")
        anomalies, snapshot = [], None

    # ============================================================
    # 6.1 今日结论条（BI 分层第一层）
    # ------------------------------------------------------------
    # 老师的原话：「首屏只放今日异常数、按严重程度排序的异常列表；
    #              点开才看触发依据、基线曲线、归因。」
    #
    # 所以这里只回答三个问题，一屏之内、不滚动就能看完：
    #   ① 今天有几件事   ② 还剩几件没处理   ③ 先看哪一件
    # 指标卡和趋势图仍然保留在下面 —— 它们是「看板」，不是「结论」，
    # 但不再抢占首屏的注意力。
    # ============================================================
    if "dispositions" not in st.session_state:
        # 提前初始化：下面的结论条要用处置状态算「还剩几件」，
        # 不能等到处置区才第一次读库，否则首屏数字会慢一拍。
        st.session_state.dispositions = load_dispositions_from_log()
    if "ai_cache" not in st.session_state:
        st.session_state.ai_cache = {}

    _SEV_ORDER = {"高": 0, "中": 1, "低": 2}


    def _disp_key(a: dict) -> str:
        return f"{a['门店编号']}|{a['日期']}|{a['异常编号']}"


    def _status_of(a: dict) -> str:
        """当前状态：以处置记录为准，没有记录就用检出时给的初始状态。"""
        d = st.session_state.dispositions.get(_disp_key(a)) or {}
        return str(d.get("status") or a.get("状态") or "待处理")


    def _is_closed(status: str) -> bool:
        return status.startswith("已完成") or status.startswith("已忽略")


    def _z_span(a: dict) -> str:
        """
        详情里显示「偏离几个标准差」。

        为什么要有它：同一句「偏离 45%」，在日均波动 2% 的指标上是大事，
        在日均波动 40% 的指标上属于日常。百分比只说明幅度，σ 才说明"多反常"。
        """
        try:
            key = _TYPE_TO_METRIC.get(a.get("类型", ""))
            m = next((x for x in (snapshot or {}).get("metrics", []) if x["key"] == key), None)
            if not m or not pd.notna(m.get("z")):
                return ""
            return (f'<span><b>偏离</b> {m["z"]:+.1f}σ'
                    f'（基线 {m["baseline_days"]} 天，σ={m.get("baseline_std", 0):.2f}）</span>')
        except Exception:
            return ""


    def _metric_of(a: dict) -> dict | None:
        """异常 → 对应的指标快照条目。找不到就返回 None（模板要能容忍）。"""
        key = _TYPE_TO_METRIC.get(a.get("类型", ""))
        return next((x for x in (snapshot or {}).get("metrics", [])
                     if x.get("key") == key), None)


    def _detail_head_html(a: dict, m: dict | None,
                          disp: dict | None) -> str:
        """
        详情卡片头：类型 + 编号 + 本期/基线 + 右上角偏离幅度与状态。

        为什么把「本期 / 基线 / 严重度」挤成一行：这三项是判断的前置条件，
        店长看一眼就知道「差多少、有多急」，不用先读 AI 写的那段话。
        """
        sev = str(a.get("严重度") or "低")
        cls = {"高": "high", "中": "mid", "低": "low"}.get(sev, "low")

        # 偏离幅度：优先用百分比，没有就退回绝对值
        delta_txt = "—"
        if m:
            dp, dv = m.get("delta_pct"), m.get("delta")
            if dp is not None and pd.notna(dp):
                delta_txt = f"{dp:+.0f}%"
            elif dv is not None and pd.notna(dv):
                delta_txt = f"{dv:+.1f}"

        parts = []
        if m:
            parts.append(f"本期 <b>{_esc(fmt_value(m.get('value'), m.get('unit', '')))}</b>")
            parts.append(f"基线 <b>{_esc(fmt_baseline(m.get('baseline'), m.get('unit', '')))}</b>")
        parts.append(f"<b>{_esc(sev)}</b>")
        sub = " · ".join(parts)

        st_tag = _display_status(a)
        tag_cls = ("done" if st_tag.startswith("已完成") or st_tag.startswith("已忽略")
                   else ("assigned" if st_tag.startswith("已指派") else "pending"))

        return (
            f'<div class="dt-head">'
            f'<div class="dt-bar {cls}"></div>'
            f'<div>'
            f'<div class="dt-title">{_esc(a.get("类型", "异常"))}'
            f'<span class="dt-id">{_esc(a.get("异常编号", ""))}</span></div>'
            f'<div class="dt-sub">{sub}</div>'
            f'</div>'
            f'<div class="dt-right">'
            f'<div class="dt-delta {cls}">{delta_txt}</div>'
            f'<span class="v3-tag {tag_cls}" style="margin-top:6px;display:inline-block;">'
            f'{_esc(st_tag)}</span>'
            f'</div></div>'
        )


    def _baseline_chart(m: dict):
        """
        基线对比图：本期走势（蓝实线）+ 基线水平（橙虚线）+ 末点标红。

        为什么不用 st.line_chart：它画不出虚线，两条实线同色时读者分不清
        「哪个是判定线、哪个是实际值」—— 而这张图的全部意义就是让店长
        一眼看出"哪一天开始脱轨"。所以用 Altair 显式指定线型。
        """
        hist = (snapshot or {}).get("history")
        key = (m or {}).get("key")
        if hist is None or not key or key not in hist.columns:
            return None
        # 8 个点：设计稿的横轴就是「近 8 期 + 本期」。
        # 再多会把日期标签挤成一排看不清，再少就看不出趋势。
        s = hist[key].dropna().tail(8)
        if len(s) < 2:
            return None

        scale = 100.0 if m.get("unit") == "pct" else 1.0
        base = m.get("baseline")
        rows = []
        for d, v in s.items():
            rows.append({"日期": pd.Timestamp(d).strftime("%m-%d"),
                         "本期": float(v) * scale,
                         "基线": (float(base) * scale if base is not None and pd.notna(base)
                                  else None)})
        df = pd.DataFrame(rows)
        _has_base = not df["基线"].isna().all()

        try:
            import altair as alt
        except Exception:
            return None

        base_line = alt.Chart(df).mark_line(
            strokeDash=[5, 4], strokeWidth=2, color="#F2994A"
        ).encode(
            x=alt.X("日期:N", sort=None, axis=alt.Axis(labelAngle=0, title=None)),
            y=alt.Y("基线:Q", title=None, scale=alt.Scale(zero=False)),
        )
        cur_line = alt.Chart(df).mark_line(
            strokeWidth=2.6, color="#2E86DE", point=alt.OverlayMarkDef(size=42, filled=True)
        ).encode(
            x=alt.X("日期:N", sort=None, axis=alt.Axis(labelAngle=0, title=None)),
            y=alt.Y("本期:Q", title=None, scale=alt.Scale(zero=False)),
        )
        last = alt.Chart(df.tail(1)).mark_point(
            size=110, filled=True, color="#C0392B"
        ).encode(x="日期:N", y="本期:Q")

        _layers = (base_line + cur_line + last) if _has_base else (cur_line + last)
        return _layers.properties(height=190).configure_view(
            stroke=None
        ).configure_axis(
            grid=True, gridColor="#EEF1F5", domain=False, tickColor="#E2E8F1",
            labelColor="#7A8494", labelFontSize=11,
        )


    def _esc(text) -> str:
        """把用户输入/模型输出塞进 HTML 前转义，避免一句「<3」把布局冲垮。"""
        return (str(text or "").replace("&", "&amp;")
                .replace("<", "&lt;").replace(">", "&gt;"))


    def _display_status(a: dict) -> str:
        """
        状态串里的工号按当前角色还原。库里存的是「已指派 · S09-T05」，
        店长看到「已指派 · 陈伟」，审计看到原样的工号 —— 同一份数据，两种呈现。
        """
        s = _status_of(a)
        if not roles:
            return s
        raw = (st.session_state.dispositions.get(_disp_key(a)) or {}).get("owner", "")
        if not raw:
            return s
        try:
            return s.replace(str(raw), roles.display(str(raw), role))
        except Exception:
            return s


    # 异常类型 → 规则编号。反馈表按规则汇总误报率，不按中文名，
    # 因为中文名将来可能改，规则编号是稳定的锚点。
    _TYPE_TO_METRIC = {
        "到店异常": "到店率", "交付超时": "交付周期",
        "投诉滞留": "投诉滞留", "投诉激增": "投诉件数",
    }

    _TYPE_TO_RULE = {
        "到店异常": "R-01",
        "交付超时": "R-02",
        "投诉滞留": "R-03",
        "投诉激增": "R-04",
    }


    def _actor_emp_id() -> str:
        """
        当前操作人的工号。

        优先级：会话里显式设置的 → 排班表里当日的店长 → 门店编号兜底。
        只用工号，不碰姓名 —— 姓名要不要显示由角色层决定，这里不掺和。
        """
        v = st.session_state.get("actor_emp_id")
        if v:
            return str(v)
        try:
            staff = tables.get("staff_roster")
            if staff is not None and not staff.empty and "门店编号" in staff.columns:
                sub = staff[staff["门店编号"].astype(str) == str(store)]
                if "日期" in sub.columns:
                    sub = sub[pd.to_datetime(sub["日期"], errors="coerce").dt.date == day]
                if "岗位" in sub.columns and not sub.empty:
                    mgr = sub[sub["岗位"].astype(str).str.contains("店长")]
                    if not mgr.empty:
                        return str(mgr.iloc[0]["验配师编号"])
        except Exception:
            pass
        return f"{store}-M01"


    def render_ops_strip(anomalies: list, day_text: str) -> None:
        """
        四张数字卡 + 一条提示，对齐 v3 的 .cards / .tip。

        为什么不用 st.metric：st.metric 自带 label/label-help/delta 三层结构，
        间距是给大屏设计的，四张卡要占掉半屏。这里一张卡两行（数字 + 说明），
        90px 高，一屏能同时看到结论和下面的指标卡。
        """
        total = len(anomalies)
        sev_cnt = {"高": 0, "中": 0, "低": 0}
        for a in anomalies:
            s = str(a.get("严重度") or "低")
            sev_cnt[s] = sev_cnt.get(s, 0) + 1
        # 四张卡按严重度分层后，「待处置 / 关注」这类汇总值不再需要 ——
        # 留着未使用的变量只会让下一个人以为哪里还在用。

        if total == 0:
            main_color = "var(--v3-green)"
        elif sev_cnt["高"]:
            main_color = "var(--v3-red)"
        else:
            main_color = "var(--v3-orange)"

        # 四张卡的口径按「处理紧迫度」排，不是按状态排：
        # 今日异常（全部）/ 严重（需立即处理）/ 关注（今天内看）/ 观察（暂不用管）。
        # 原来第四张是「待处置」，但它和第一张高度重叠 —— 6 条里 3 条待处理，
        # 店长看到两个数字却不知道先做哪个。改成按严重度分层后，
        # 四张卡合起来正好等于总数，且直接对应"今天先干哪几件"。
        cards = [
            (total, "今日异常", main_color),
            (sev_cnt["高"], "严重（需立即处理）",
             "var(--v3-red)" if sev_cnt["高"] else "var(--v3-gray)"),
            (sev_cnt["中"], "关注（今天内看）",
             "var(--v3-orange)" if sev_cnt["中"] else "var(--v3-gray)"),
            (sev_cnt["低"], "观察（暂不用管）",
             "var(--v3-blue)" if sev_cnt["低"] else "var(--v3-gray)"),
        ]
        cards_html = "".join(
            f'<div style="background:var(--v3-card);border:1px solid var(--v3-line);'
            f'border-radius:var(--v3-radius);padding:12px 14px;">'
            f'<div style="font-size:25px;font-weight:700;line-height:1.2;color:{color};">{num}</div>'
            f'<div style="color:var(--v3-sub);font-size:12px;margin-top:2px;">{label}</div>'
            f'</div>'
            for num, label, color in cards
        )

        if total == 0:
            tip = "今天三条规则都在阈值内，没有需要处置的异常。"
        else:
            tip = ("首屏只放今日异常数和排序后的异常列表；"
                   "点开单条才显示触发依据、基线曲线和归因 —— 解决信息过载。")

        st.markdown(
            f'<div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(148px,1fr));'
            f'gap:10px;margin:2px 0 10px;">{cards_html}</div>'
            f'<div class="v3-tip">{tip}</div>',
            unsafe_allow_html=True,
        )


    render_ops_strip(anomalies, cn_date(day))

    if snapshot:
        # 首屏只留「有几个异常 + 哪条最急」。四项指标和趋势是细则，
        # 常显会把异常列表挤到第二屏，和页面顶部那句提示自相矛盾。
        #
        # 用 toggle 而不是 expander：expander 里的内容即使折叠也会执行 ——
        # 14 日趋势要 build_daily_metrics（0.46s）+ 画 3 张图，
        # 每点一下就白算一遍。toggle 是「真不渲染」，关着就一点不算。
        if st.toggle("📊 看今日四项指标与 14 日趋势", value=False,
                     key="show_metric_detail"):
            cols = st.columns(len(snapshot["metrics"]))
            for col, m in zip(cols, snapshot["metrics"]):
                with col:
                    render_metric_card(m)

            # ---- 14 日趋势 + 滑动基线（同一份数据源，保证"画的线"和"判定的线"一致）----
            # 自定义区间模式下基线取固定值，所以橙线是水平线；图类型/列名/文案都不变
            _mm = {x["key"]: x for x in snapshot["metrics"]}
            _has_custom = snapshot.get("baseline_range") is not None

            # 标题里直接写出这 14 天是哪 14 天，省得自己数
            _win_start = (pd.Timestamp(day) - pd.Timedelta(days=13)).date()
            _win_end = pd.Timestamp(day).date()

            st.markdown(
                f"**📈 14 日趋势与滑动基线（{cn_date(_win_start)} ~ {cn_date(_win_end)}）**")
            with st.container():
                start = pd.Timestamp(day) - pd.Timedelta(days=13)
                hist = build_daily_metrics(tables, store, start.date(), day)

                # X 轴用 "10-11" 这种字符串，而不是 datetime ——
                # 传 datetime 的话 Streamlit 会按浏览器 locale 自动渲染成
                # "Oct 11 / Mon 14 / Wed 14" 这种英文杂排，既难读又占宽度。
                # 用 MM-DD 还顺带解决了排序：零填充保证字典序 = 时间序。
                _axis = [f"{pd.Timestamp(d).month:02d}-{pd.Timestamp(d).day:02d}" for d in hist.index]

                # 颜色与文案一致：指标线蓝、基线橙（不指定的话 Streamlit 会给两条同色蓝线）
                C_MAIN, C_BASE = "#2E86DE", "#F2994A"

                chart = pd.DataFrame(index=_axis)
                chart["到店率(%)"] = hist["到店率"].to_numpy() * 100
                if _has_custom and pd.notna(_mm["到店率"]["baseline"]):
                    chart[f"{int(lookback)}日基线(%)"] = _mm["到店率"]["baseline"] * 100
                else:
                    chart[f"{int(lookback)}日基线(%)"] = (
                        hist["到店率"].rolling(int(lookback), min_periods=2).mean().shift(1).to_numpy() * 100)
                st.caption("到店率与其滚动基线：蓝线跌破橙线 30% 即触发【到店异常】")
                st.line_chart(chart, height=240, color=[C_MAIN, C_BASE])

                chart2 = pd.DataFrame(index=_axis)
                chart2["交付周期(天)"] = hist["交付周期"].to_numpy()
                if _has_custom and pd.notna(_mm["交付周期"]["baseline"]):
                    chart2[f"{int(lookback)}日基线(天)"] = _mm["交付周期"]["baseline"]
                else:
                    chart2[f"{int(lookback)}日基线(天)"] = (
                        hist["交付周期"].rolling(int(lookback), min_periods=2).mean().shift(1).to_numpy())
                st.caption("交付周期与其滚动基线：蓝线高于橙线 +3 天即触发【交付超时】")
                st.line_chart(chart2, height=240, color=[C_MAIN, C_BASE])

                chart3 = pd.DataFrame(index=_axis)
                chart3["投诉件数"] = hist["投诉件数"].to_numpy()
                # 投诉件数固定 30 天窗口，不跟随自定义区间 → 始终画逐日滚动线
                chart3["30日日均"] = hist["投诉件数"].rolling(30, min_periods=5).mean().shift(1).to_numpy()
                st.caption("投诉件数与其 30 日日均：偏离 ≥ +300% 且绝对增量 ≥ 3 件才触发【投诉激增】")
                st.bar_chart(chart3, height=220, color=[C_MAIN, "#98A2B3"])

    # ============================================================
    # 7. AI 归因（带 session 缓存，避免每次点击按钮都重新调模型）
    # ============================================================
    if "ai_cache" not in st.session_state:
        st.session_state.ai_cache = {}
    if "dispositions" not in st.session_state:
        # 首次进入（含刷新后）：从落盘日志回放状态，而不是一律从「待处理」开始
        st.session_state.dispositions = load_dispositions_from_log()

    # 当前模型配置（侧边栏面板收集而来；use_llm 为假时业务层会强制走规则引擎）
    llm_cfg = build_llm_config()

    # 顶部 flash 提示（因为按钮后会 st.rerun()，提示信息要靠 session 传递）
    if "flash" in st.session_state:
        kind, msg = st.session_state.pop("flash")
        (st.success if kind == "success" else st.warning)(msg)

    # 当前每人「在手未完成任务数」—— 建议排序时做负载均衡用。
    # 只统计已指派但还没确认完成的，完成/忽略的不占人力。
    _load_map: dict[str, int] = {}
    for _v in st.session_state.dispositions.values():
        if str(_v.get("status", "")).startswith("已指派") and _v.get("owner"):
            _load_map[_v["owner"]] = _load_map.get(_v["owner"], 0) + 1


    def _minutes_since(ts: str) -> int | None:
        """从留痕时间算到现在的分钟数；解析失败返回 None。"""
        try:
            return int((datetime.now() - datetime.strptime(ts, "%Y-%m-%d %H:%M:%S")).total_seconds() // 60)
        except Exception:
            return None


    for a in anomalies:
        # 缓存 key 必须带上基线口径：改了日期区间，触发依据和切片都会变，
        # 只按异常编号缓存会让用户看到"区间换了、结论没变"的假象。
        # 还要带推理版本号：解析/重试逻辑改了以后，旧的「规则兜底」结果不能继续复用，
        # 否则用户改完代码刷新，看到的仍是那次失败留下的缓存。
        _bl_key = (f"{baseline_range[0]}~{baseline_range[1]}"
                   if baseline_range is not None else f"rolling{int(lookback)}")
        cache_key = (f"{store}|{a['日期']}|{a['异常编号']}|{_bl_key}|"
                     f"{use_llm}|{config_signature(llm_cfg)}|v{AI_CACHE_VERSION}")
        if cache_key not in st.session_state.ai_cache:
            with st.spinner(f"正在对 {a['异常编号']} 做特征切片与归因…"):
                st.session_state.ai_cache[cache_key] = analyze_anomaly(
                    tables, a, use_llm=use_llm, llm_config=llm_cfg, snapshot=snapshot
                )
        a["AI结果"] = st.session_state.ai_cache[cache_key]


    # ============================================================
    # 8.4 处理反馈弹窗
    # ------------------------------------------------------------
    # 为什么用弹窗而不是就地展开：反馈是"填表 + 提交"的动作，
    # 就地展开会把卡片撑长一倍，且提交后那块空白还留在卡片里。
    # 弹窗关掉就干净了；而且 AI 建议用只读快照显示，店长填的时候
    # 眼睛和手在同一屏，不用上下对照。
    # ============================================================
    @st.dialog("处理反馈", width="large", icon="🗣️")
    def _feedback_dialog() -> None:
        ctx = st.session_state.get("fb_ctx") or {}
        _aid = str(ctx.get("aid") or "")
        if not _aid:
            st.caption("没有待提交的反馈。")
            return

        st.markdown(f"**{_aid}**")
        st.caption("AI 建议（快照，不可改）")
        st.markdown(
            f'<div class="dt-note blue" style="margin-bottom:6px;">'
            f'{_esc(ctx.get("sugg") or "—")}</div>',
            unsafe_allow_html=True,
        )

        _choice = st.radio(
            "店长决定 *",
            options=["采纳", "部分采纳", "不采纳", "误报"],
            index=None, horizontal=True,
            key=f"fb_dlg_choice_{_aid}",
            help="误报 = 这条根本不该报：数据没问题，是规则太敏感",
        )
        _reason = st.text_area(
            "理由（可选）",
            key=f"fb_dlg_reason_{_aid}",
            placeholder="为什么这样决定？这条理由会进入每周复盘，帮系统把阈值和经验调准",
            height=90,
        )

        _e1, _e2 = st.columns(2)
        with _e1:
            st.text_input("工号", value=str(ctx.get("emp") or ""), disabled=True)
        with _e2:
            st.text_input("时间", value=str(ctx.get("ts") or ""), disabled=True)

        _b1, _b2 = st.columns([1, 1])
        with _b1:
            _ok = st.button("提交反馈", type="primary", key=f"fb_dlg_ok_{_aid}",
                            **STRETCH)
        with _b2:
            _cancel = st.button("取消", key=f"fb_dlg_no_{_aid}", **STRETCH)

        if _cancel:
            st.session_state.pop("fb_ctx", None)
            st.rerun()

        if _ok:
            if not _choice:
                st.warning("请先选一个判断再提交。")
            elif _choice in ("不采纳", "误报") and not (_reason or "").strip():
                # 「误报」必须写理由：没写理由的误报帮不到下一次调阈值。
                st.warning("「不采纳」和「误报」需要写一句理由 —— 否则复盘时无从判断。")
            elif not DB_READY:
                st.error(f"数据库不可用，反馈没能保存：{_DB_INFO.get('error') or '未知原因'}")
            else:
                _res = _fb.submit_feedback(
                    anomaly_id=_aid,
                    ai_suggestion=str(ctx.get("sugg") or ""),
                    decision=_choice,
                    reason=(_reason or "").strip(),
                    employee_id=str(ctx.get("emp") or _actor_emp_id()),
                    rule_code=str(ctx.get("rule") or ""),
                )
                st.session_state.pop("fb_ctx", None)
                st.session_state.flash = ("success" if _res["ok"] else "warning",
                                          _res["msg"])
                st.rerun()


    # ============================================================
    # 8.5 单条详情渲染（在列表卡片内展开时调用）
    # ------------------------------------------------------------
    # 原来详情是列表下方一个独立的「人工处置」区，点一条要往下滚很久。
    # 现在抽成函数，由列表卡片在展开时直接调用 —— 卡片本身就是详情容器，
    # 阅读顺序和判断顺序一致：是什么 → 为什么 → 和什么比 → 原因 → 怎么办。
    # ============================================================
    def _render_detail(a: dict) -> None:
        """渲染一条异常的全部详情：五节内容 + 处置动作 + 反馈/追问面板。"""
        ai = a["AI结果"]
        dkey = f"{a['门店编号']}|{a['日期']}|{a['异常编号']}"
        disp = st.session_state.dispositions.get(dkey)

        # ---- 详情卡片：单列分节 ----
        # 原来是「左归因 / 右处置」两栏。改成单列不是为了好看：
        # 两栏会让「读原因」和「决定怎么做」变成两次视线跳转，
        # 而单列的顺序正好是判断的顺序 ——
        #   是什么 → 为什么报警 → 和什么比 → 原因 → 怎么办 → 谁来做
        # 用同一个 container 承接两段的写法见下：left/right 指向同一个容器，
        # 所以「左侧内容」和「处置动作」自然上下排列，不必重排 900 行缩进。
        left = right = st.container()

        with left:
            # 卡头由列表卡片负责渲染（收起时也要看得到），这里不重复画。
            _m = _metric_of(a)

            # ---- ① 触发依据：默认收起一行，展开看规则与口径 ----
            st.markdown('<div class="dt-sec">触发依据</div>', unsafe_allow_html=True)
            _rule_code = _TYPE_TO_RULE.get(a["类型"], "")
            _extra = []
            if _rule_code:
                _extra.append(f"规则 {_rule_code}")
            if _m:
                _extra.append(f"窗口 {_m.get('window_days', '—')} 天")
                if pd.notna(_m.get("z")):
                    _extra.append(f"偏离 {_m['z']:+.1f}σ")
            st.markdown(
                '<details class="dt-box">'
                f'<summary>{_esc(a["触发依据"])}</summary>'
                f'<div class="dt-box-body">{" · ".join(_extra)}'
                f'<br/>{_esc((_m or {}).get("hint", ""))}</div>'
                '</details>',
                unsafe_allow_html=True,
            )

            # ---- ② 基线对比：把"判定用的那条线"画出来 ----
            st.markdown('<div class="dt-sec">基线对比</div>', unsafe_allow_html=True)
            _chart = _baseline_chart(_m) if _m else None
            if _chart is not None:
                with st.container(border=True):
                    # 1.66 起 use_container_width 已弃用，用 width="stretch"
                    st.altair_chart(_chart, width="stretch")
                    st.markdown(
                        '<div class="dt-meta">'
                        '<span style="color:#2E86DE">━ 本期</span>'
                        '<span style="color:#F2994A">┅ 基线 '
                        f'{_esc(fmt_baseline(_m.get("baseline"), _m.get("unit", "")))}</span>'
                        '<span>近 8 期 + 本期</span>'
                        '</div>',
                        unsafe_allow_html=True,
                    )
            else:
                st.markdown(
                    '<div class="dt-box" style="color:#7A8494">'
                    '该指标当日无足够序列可画（数据缺失或只有一天）。</div>',
                    unsafe_allow_html=True,
                )

            # ---- ③ 归因 ----
            conf = ai.get("置信度", 0)
            st.markdown('<div class="dt-sec">归因</div>', unsafe_allow_html=True)
            _cause = _esc(ai.get("归因", "—") or "—").replace("\n", "<br/>")
            st.markdown(
                f'<div class="dt-note blue">{_cause}'
                f'<div class="dt-meta">'
                f'<span>置信度 {conf:.0%}</span>'
                f'<span>{_esc(engine_badge(ai.get("引擎", "")))}</span>'
                f'</div></div>',
                unsafe_allow_html=True,
            )

            # ---- ④ AI 建议：拆成逐条，不要糊成一段 ----
            _adv = ai.get("建议") or []
            if _adv:
                st.markdown('<div class="dt-sec">AI 建议</div>', unsafe_allow_html=True)
                _items = "".join(
                    f'<div class="dt-item"><i>{i}.</i><span>{_esc(x)}</span></div>'
                    for i, x in enumerate(_adv, 1)
                )
                st.markdown(f'<div class="dt-note purple">{_items}</div>',
                            unsafe_allow_html=True)

            if ai.get("备注"):
                st.caption(ai["备注"])

            # ============ 必须让人立刻看见的风险，不藏进折叠 ============
            _feat = (ai.get("特征切片") or {}).get("特征") or {}
            if _feat.get("样本量是否充足") is False:
                st.warning(
                    f"⚠️ 样本量不足：{_feat.get('样本量说明')}"
                    + (f"　·　置信度上限 {_feat.get('置信度上限', 0):.0%}"
                       if _feat.get("置信度上限") else "")
                )
            _link = _feat.get("关联延迟交付") or {}
            if _link and (_link.get("关联覆盖率") is not None) and _link.get("关联覆盖率", 1) < 0.5:
                st.caption(
                    f"ℹ️ 客诉-交付关联覆盖率 {_link.get('关联覆盖率', 0):.0%}："
                    f"{_link.get('说明', '部分滞留单无法反查交付记录')}"
                )
            if ai.get("引擎") == "llm":
                _req = (ai.get("请求模型") or "").strip()
                _ret = (ai.get("实际模型") or "").strip()
                if _req and _ret and _req != _ret:
                    st.warning(
                        f"⚠️ 模型核对不一致：请求 **{_req}**，服务端实际返回 **{_ret}**。"
                        f"你的网关/中转站可能改写了模型名。"
                    )

            # ============ 技术细节：证据、交叉排查、切片、模型回显 ============
            # 这些是"说服审计"用的，不是"帮助店长下判断"用的。
            # 放在折叠里，首屏只留判断需要的五节。
            with st.expander("🔍 技术细节（证据 · 交叉排查 · 特征切片）"):
                if ai.get("引擎") == "llm":
                    _req = (ai.get("请求模型") or "").strip()
                    _ret = (ai.get("实际模型") or "").strip()
                    _meta = []
                    if ai.get("tokens"):
                        _meta.append(f"{ai['tokens']} tokens")
                    if ai.get("耗时ms"):
                        _meta.append(f"{ai['耗时ms']} ms")
                    _tail = "　·　".join(_meta)
                    st.caption(
                        f"实际调用模型：**{_ret or _req or '未知'}**"
                        + (" ✓ 与请求一致" if (_ret and _req and _ret == _req) else "")
                        + (f"　·　{_tail}" if _tail else "")
                    )

                if ai.get("证据"):
                    st.markdown("**判断证据**")
                    for _e in ai["证据"]:
                        st.markdown(f"- {_e}")

                _cv = ((ai.get("特征切片") or {}).get("特征") or {}).get("_交叉验证")
                if _cv:
                    st.markdown("**交叉排查（顺序执行，逐条排除）**")
                    _rows = []
                    for _c in _cv.get("逐条结论", []):
                        _flag = _c.get("同步恶化")
                        _rows.append({
                            "支线": _c.get("支线"),
                            "当日": _c.get("当日"),
                            "基线": _c.get("基线"),
                            "偏离": _c.get("偏离_百分比"),
                            "结论": _c.get("结论"),
                            "同步恶化": "是" if _flag is True else ("否" if _flag is False else "数据缺失"),
                        })
                    st.dataframe(pd.DataFrame(_rows), **STRETCH, hide_index=True,
                                 column_config={
                                     "支线": st.column_config.TextColumn(width="small"),
                                     "当日": st.column_config.NumberColumn(width="small"),
                                     "基线": st.column_config.NumberColumn(width="small"),
                                     "偏离": st.column_config.NumberColumn(width="small", format="%+.1f"),
                                     "结论": st.column_config.TextColumn(width="large"),
                                     "同步恶化": st.column_config.TextColumn(width="small"),
                                 })
                    st.caption(_cv.get("汇总", ""))

                st.markdown(
                    f"<div class='slice-box' style='margin-top:6px'><pre style='margin:0;white-space:pre-wrap'>"
                    + _esc(json.dumps(ai.get("特征切片", {}), ensure_ascii=False, indent=2))
                    + "</pre></div>",
                    unsafe_allow_html=True,
                )
                st.caption(f"切片 {ai.get('切片字节数', 0)} 字节，非原始全表")

        # ---- 右侧：建议 + 处置（三态闭环）----
        with right:
            # ---- ⑤ 处理人：先给结论（现在是谁、什么状态），再给操作 ----
            # 截图里这一节只有一行「李国峰（E1023） 状态：已指派·李国峰」。
            # 照做：读的人先要知道"这事现在挂在谁身上"，才看得懂下面的按钮。
            _owner_raw = str((disp or {}).get("owner") or "")
            _owner_show = (roles.display(_owner_raw, role)
                           if (roles and _owner_raw) else _owner_raw)
            st.markdown('<div class="dt-sec">处理人</div>', unsafe_allow_html=True)
            _who_html = ('<span><b>' + _esc(_owner_show) + '</b>'
                         + (f'（{_esc(_owner_raw)}）'
                            if _owner_raw and _owner_show != _owner_raw else '')
                         + '</span>') if _owner_show else \
                        '<span style="color:#98A2B3">尚未指派</span>'
            st.markdown(
                '<div class="dt-who">' + _who_html
                + f'<span style="color:#7A8494">状态：{_esc(_display_status(a))}</span>'
                + '</div>',
                unsafe_allow_html=True,
            )

            # ============ ① 系统建议：只排序推荐，绝不自动指派 ============
            _sugg = recommend_assignees(
                tables, store, a["日期"], a["类型"], load=_load_map, top_n=5
            )
            st.caption(
                "🤖 **建议处理人** —— 系统只排序推荐，指派动作须由人确认"
            )

            _picked, _picked_role = None, ""
            if _sugg["可用"]:
                st.caption(_sugg["说明"])
                _tips = _sugg.get("提示") or []
                if _tips:
                    # 原来每条提示一个 st.warning，两条叠起来像系统告警，
                    # 但内容只是"当日无在岗店长，已降级指派"这类说明。
                    # 合成一行 caption，让视觉重量和重要性对齐。
                    st.caption("ℹ️ " + "；".join(str(x) for x in _tips))

                _opts = [c["员工编号"] for c in _sugg["候选人"]]
                _by_id = {c["员工编号"]: c for c in _sugg["候选人"]}
                _default = _opts.index(_sugg["首选"]) if _sugg["首选"] in _opts else 0
                _picked = st.selectbox(
                    "派给谁（可改成任何人）", _opts, index=_default,
                    format_func=lambda e: (
                        f"{(roles.display(e, role) if roles else e)}"
                        f" · {_by_id[e]['岗位']}·{_by_id[e]['资质等级']}"
                        f"（{_by_id[e]['班次']}，建议分 {_by_id[e]['得分']}）"
                    ),
                    key=f"pick_{a['异常编号']}",
                )
                _picked_role = _by_id[_picked]["岗位"]

                with st.expander("📋 建议依据（为什么是这个顺序）"):
                    st.dataframe(
                        pd.DataFrame([
                            {
                                "候选人": (roles.display(c["员工编号"], role)
                                        if roles else c["员工编号"]), "岗位": c["岗位"],
                                "资质": c["资质等级"], "班次": c["班次"],
                                "司龄(月)": c["司龄_月"], "在手": c["在手任务"],
                                "建议分": c["得分"],
                                "理由": "；".join(c["匹配理由"]),
                            }
                            for c in _sugg["候选人"]
                        ]),
                        **STRETCH, hide_index=True,
                    )
                    if _sugg["已排除"]:
                        st.caption("已排除：" + "、".join(
                            f"{x['员工编号']}（{x['原因']}）" for x in _sugg["已排除"]))
            else:
                st.info(_sugg["说明"])

            st.divider()

            # ============ ② 按状态渲染动作 ============
            _status = disp["status"] if disp else "待处理"

            def _commit(action: str, new: dict, flash_msg: str,
                        log_extra: dict | None = None) -> None:
                """
                统一的状态落库口：改状态 + 追加轨迹 + 写日志 + 重跑。
                所有动作都走这里，避免某条路径忘了留痕。
                """
                _old = st.session_state.dispositions.get(dkey) or {}
                _before = _old.get("status") or "待处理"
                _rec = dict(_old)
                _rec.update(new)
                _ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                _rec["ts"] = _ts

                _hist = list(_old.get("history") or [])
                _hist.append({
                    "动作": action, "时间": _ts,
                    "处理人": _rec.get("owner", ""),
                    "状态": _rec.get("status", ""),
                })
                _rec["history"] = _hist
                st.session_state.dispositions[dkey] = _rec

                append_log({
                    "时间": _ts, "异常编号": a["异常编号"], "门店编号": a["门店编号"],
                    "日期": str(a["日期"]), "类型": a["类型"], "动作": action,
                    "处理人": _rec.get("owner", ""), "岗位": _rec.get("owner_role", ""),
                    "系统建议": _sugg.get("首选") or "",
                    "是否采纳建议": ("是" if _rec.get("owner") == _sugg.get("首选")
                                     else ("否" if _rec.get("owner") else "—")),
                    "状态前": _before, "状态后": _rec.get("status", ""),
                    "理由": _rec.get("reason", ""),
                    "耗时分钟": log_extra.get("耗时分钟", "") if log_extra else "",
                })
                st.session_state.flash = ("success", flash_msg)
                st.rerun()

            def _undo(note: str) -> None:
                """
                撤销：状态退回「待处理」，**并且同样写一条日志**。

                之前三个撤销按钮只 pop 了内存状态、没落盘，于是有两个后果：
                  ① 处理日志里看不到撤销 —— 用户以为撤销没生效；
                  ② 刷新后按日志回放，状态又变回撤销前的样子，撤销等于被"复活"。
                撤销也是处置动作，必须和指派/完成一样留痕。
                """
                _old = st.session_state.dispositions.get(dkey) or {}
                _before = _old.get("status") or "待处理"
                _ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

                # 不删除记录，而是把状态改回「待处理」并追加一步轨迹。
                # 为什么：刷新时状态是按日志逐行回放出来的，日志里已经有
                # 「撤销处置 → 待处理」这一行，回放后自然还会有一条带轨迹的记录。
                # 如果这里直接 pop 掉，就会出现「刚撤销时轨迹消失、刷新后又冒出来」
                # 的不一致。保留记录，两边就完全对齐了。
                _rec = dict(_old)
                _rec["status"] = "待处理"
                _rec["ts"] = _ts
                _rec.pop("completed_at", None)
                _rec["history"] = list(_old.get("history") or []) + [{
                    "动作": "撤销处置", "时间": _ts,
                    "处理人": _old.get("owner", ""), "状态": "待处理",
                }]
                st.session_state.dispositions[dkey] = _rec

                append_log({
                    "时间": _ts, "异常编号": a["异常编号"], "门店编号": a["门店编号"],
                    "日期": str(a["日期"]), "类型": a["类型"], "动作": "撤销处置",
                    "处理人": _old.get("owner", ""), "岗位": _old.get("owner_role", ""),
                    "系统建议": _sugg.get("首选") or "",
                    "是否采纳建议": "—",
                    "状态前": _before, "状态后": "待处理",
                    "理由": _old.get("reason", ""),
                    "耗时分钟": "",
                })
                st.session_state.flash = ("warning", note)
                st.rerun()

            # ---------- 待处理 ----------
            if _status == "待处理":
                if disp and disp.get("retry"):
                    _prev_owner = (roles.display(str(disp.get("owner") or ""), role)
                                   if roles else (disp.get("owner") or "—"))
                    st.warning(
                        f"⚠️ 该异常已被退回 {disp['retry']} 次"
                        f"（上次处理人：{_prev_owner or '—'}）。"
                        f"建议换个处理人，或升级到店长。"
                    )
                if _picked:
                    # 不用全宽：设计稿里这是胶囊按钮，全宽会把整张卡片压成"表单"。
                    if st.button(f'✅ 确认指派给 {(roles.display(_picked, role) if roles else _picked)}',
                                 type="primary",
                                 key=f"btn_assign_{a['异常编号']}"):
                        _adopted = (_picked == _sugg.get("首选"))
                        _commit(
                            "指派" + ("（采纳建议）" if _adopted else "（人工改派）"),
                            {
                                "status": f"已指派 · {_picked}",
                                "owner": _picked,
                                "owner_role": _picked_role,
                                "suggested": _sugg.get("首选"),
                                "adopted": _adopted,
                                "assigned_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                                "reason": "",
                            },
                            f"{a['异常编号']} 已指派给 {_picked}，等待其处理完成后回来确认。",
                        )
                else:
                    _manual = st.text_input("手工指定处理人", key=f"manual_{a['异常编号']}",
                                            placeholder="排班表不可用时，直接填姓名")
                    if st.button("✅ 确认指派", type="primary", **STRETCH,
                                 key=f"btn_assign_manual_{a['异常编号']}"):
                        if not _manual.strip():
                            st.warning("请填写处理人。")
                        else:
                            _commit(
                                "指派（人工指定）",
                                {"status": f"已指派 · {_manual.strip()}", "owner": _manual.strip(),
                                 "owner_role": "", "suggested": "", "adopted": False,
                                 "assigned_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                                 "reason": ""},
                                f"{a['异常编号']} 已指派给 {_manual.strip()}。",
                            )

                # 「忽略」是次要动作：默认收起，免得它把「指派」挤到屏幕外。
                with st.expander("🙈 不予处置（填理由后忽略）"):
                    reason = st.text_area(
                        "忽略理由（必填）", key=f"reason_{a['异常编号']}",
                        placeholder="例如：当日门店周边道路施工，客流量客观下降，非流程问题。")
                    if st.button("🙈 填理由忽略", **STRETCH,
                                 key=f"btn_ignore_{a['异常编号']}"):
                        if not reason.strip():
                            st.warning("忽略必须填写理由，否则无法留痕。")
                        else:
                            _commit(
                                "忽略",
                                {"status": "已忽略", "owner": "", "owner_role": "",
                                 "reason": reason.strip()},
                                f"{a['异常编号']} 已忽略并留痕（理由：{reason.strip()[:20]}…）。",
                            )

            # ---------- 已指派：等处理人干完，回来确认 ----------
            elif _status.startswith("已指派"):
                _owner_raw = str(disp.get("owner", "") or "")
                _owner = (roles.display(_owner_raw, role) if roles else _owner_raw)
                _status_disp = (_status.replace(_owner_raw, _owner)
                                if _owner_raw else _status)
                _since = _minutes_since(disp.get("assigned_at") or disp.get("ts") or "")
                st.success(
                    f"当前状态：{_status_disp}\n\n"
                    f"处理人：{_owner}"
                    + (f"（{disp.get('owner_role')}）" if disp.get("owner_role") else "")
                    + f"\n\n指派时间：{disp.get('assigned_at') or disp.get('ts')}"
                    + (f"\n\n已等待：{_since} 分钟" if _since is not None else "")
                )
                if _since is not None and _since >= 30:
                    st.warning(f"⏰ 已超过 30 分钟仍未确认完成，建议店长过问一下。")

                st.markdown("**处理完成后，请确认结果：**")
                c_ok, c_no = st.columns(2)
                with c_ok:
                    if st.button("✔️ 已完成", type="primary", **STRETCH,
                                 key=f"btn_done_{a['异常编号']}"):
                        _commit(
                            "完成确认",
                            {"status": "已完成",
                             "completed_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S")},
                            f"{a['异常编号']} 已确认完成（处理人：{_owner}）。",
                            log_extra={"耗时分钟": _since if _since is not None else ""},
                        )
                with c_no:
                    if st.button("✖️ 未完成，退回", **STRETCH,
                                 key=f"btn_reject_{a['异常编号']}"):
                        _commit(
                            "未完成退回",
                            {"status": "待处理", "retry": int(disp.get("retry") or 0) + 1},
                            f"{a['异常编号']} 已退回待处理，可重新指派。",
                            log_extra={"耗时分钟": _since if _since is not None else ""},
                        )
                if disp.get("retry"):
                    st.caption(f"⚠️ 该异常已被退回 {disp['retry']} 次，建议换个处理人或升级到店长。")

                st.markdown("---")
                if st.button("↩️ 撤销本次指派", **STRETCH, key="btn_undo"):
                    _undo(f"{a['异常编号']} 的指派已撤销，已记入处理日志。")

            # ---------- 已完成 ----------
            elif _status == "已完成":
                _took = ""
                _a0, _c0 = disp.get("assigned_at"), disp.get("completed_at")
                if _a0 and _c0:
                    try:
                        _took = int((datetime.strptime(_c0, "%Y-%m-%d %H:%M:%S")
                                     - datetime.strptime(_a0, "%Y-%m-%d %H:%M:%S")
                                     ).total_seconds() // 60)
                    except Exception:
                        _took = ""
                st.success(
                    f"当前状态：已完成 ✅\n\n"
                    f"处理人：{(roles.display(str(disp.get('owner') or ''), role) if roles else disp.get('owner')) or '—'}\n\n"
                    f"指派 {_a0 or '—'} → 完成 {_c0 or '—'}"
                    + (f"（耗时 {_took} 分钟）" if _took != "" else "")
                )
                if st.button("↩️ 撤销处置", **STRETCH, key="btn_undo"):
                    _undo(f"{a['异常编号']} 的处置已撤销，已记入处理日志。")

            # ---------- 已忽略 ----------
            else:
                st.success(
                    f"当前状态：{_status}\n\n"
                    f"理由：{disp.get('reason') or '—'}\n\n"
                    f"留痕时间：{disp.get('ts')}"
                )
                if st.button("↩️ 撤销处置", **STRETCH, key="btn_undo"):
                    _undo(f"{a['异常编号']} 的处置已撤销，状态恢复为待处理，已记入处理日志。")

            # ============ ③ 处置轨迹（本条的完整处理日志）============
            if disp and disp.get("history"):
                with st.expander(f"🧾 处置轨迹（{len(disp['history'])} 步）"):
                    st.dataframe(
                        pd.DataFrame([
                            {"步": i + 1, "时间": h.get("时间", ""),
                             "动作": h.get("动作", ""),
                             "处理人": (roles.display(str(h.get("处理人", "")), role)
                                     if roles else h.get("处理人", ""))}
                            for i, h in enumerate(disp["history"])
                        ]),
                        **STRETCH, hide_index=True,
                    )

        # ---- 底部动作条：三个按钮（对齐设计稿的胶囊按钮行）----
        # 「追问」是就地展开的面板（要读历史对话，展开更顺手）；
        # 「提交处理反馈」走弹窗 —— 它是个"填表"动作，弹窗能让人专心填完，
        # 也不会把卡片撑长；关掉后卡片回到原来的五节，不留尾巴。
        _aid = a["异常编号"]
        _panel_key = f"detail_panel_{_aid}"
        _panel = st.session_state.get(_panel_key, "")
        _act1, _act2, _act3 = st.columns([1, 1.15, 1])
        with _act1:
            if st.button("💬 追问 AI", key=f"tab_ask_{_aid}", **STRETCH,
                         type=("primary" if _panel == "ask" else "secondary")):
                st.session_state[_panel_key] = "" if _panel == "ask" else "ask"
                st.rerun()
        with _act2:
            if st.button("🗣️ 提交处理反馈", key=f"tab_fb_{_aid}", **STRETCH):
                # 每次打开都清空上一次的选择：同一个 key 留着旧值，
                # 店长换一条异常提交时会带着上一单的判断，静默写错数据。
                for _k in (f"fb_dlg_choice_{_aid}", f"fb_dlg_reason_{_aid}"):
                    st.session_state.pop(_k, None)
                st.session_state["fb_ctx"] = {
                    "aid": _aid,
                    "sugg": (f"{ai.get('归因', '')}｜"
                             f"{'；'.join(ai.get('建议', [])[:2])}").strip("｜"),
                    "rule": _TYPE_TO_RULE.get(a["类型"], ""),
                    "emp": _actor_emp_id(),
                    "ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                }
        with _act3:
            if st.button("📤 推送到飞书", key=f"tab_push_{_aid}", **STRETCH):
                if notify is None or not notify.enabled():
                    st.session_state.flash = (
                        "warning", "飞书未启用：在 deploy/.env 配置 SENTINEL_FEISHU_WEBHOOK 后重启")
                else:
                    _owner_label = (roles.display((disp or {}).get("owner", ""), role)
                                    if roles else "")
                    _pr = notify.push(a, f"状态更新为「{_status_of(a)}」",
                                      _owner_label, (disp or {}).get("reason") or "")
                    st.session_state.flash = ("success" if _pr["ok"] else "warning", _pr["msg"])
                st.rerun()

        # 只要标记还在，就在任何一次 rerun 里把弹窗重新画出来 ——
        # 这样"没选决定就点提交"不会把弹窗关掉（校验提示留在弹窗里）。
        if st.session_state.get("fb_ctx"):
            _feedback_dialog()


        if _panel == "ask":
            # ============ ⑤ 追问：只基于这条异常的数据回答 ============
            # 老师要求的「带上下文的追问」：把异常事实、基线口径、规则原文、同期数据
            # 一起给模型，并明确「数据不足要直说」。所以这里不是通用聊天框，
            # 它的作用域被钉死在当前这一条异常上。
            st.markdown("#### 💬 追问这条异常")
            st.caption("回答只使用这条异常的事实、基线口径、触发规则和同店同期数据；"
                       "数据不够时会直说，不会编。")

            if DB_READY and ask is not None:
                _hist = _db.ask_history(_aid, 6)
                if _hist:
                    # 对话气泡：对齐 v3 的 .chat / .msg.user / .msg.ai
                    # 必须外层给 flex column，否则 align-self 不生效，气泡全挤在左边。
                    _bubbles = "".join(
                        f'<div class="v3-msg-user">{_esc(_h["question"])}</div>'
                        f'<div class="v3-msg-ai">{_esc(_h["answer"])}</div>'
                        for _h in _hist
                    )
                    st.markdown(
                        f'<div style="display:flex;flex-direction:column;background:#fafbfd;'
                        f'border:1px solid var(--v3-line);border-radius:10px;padding:12px;'
                        f'margin-bottom:8px;">{_bubbles}</div>',
                        unsafe_allow_html=True,
                    )

                _q = st.text_input(
                    "你的问题", key=f"ask_q_{_aid}",
                    placeholder="例如：为什么这天交付这么慢？该先查哪里？",
                )
                _ac1, _ac2 = st.columns([1, 3])
                with _ac1:
                    _do_ask = st.button("提问", **STRETCH, key=f"ask_btn_{_aid}")
                with _ac2:
                    st.caption(f"当前引擎：{'真实模型' if use_llm else '离线数据直读'} · "
                               f"每次提问都会记入追问日志，可追溯引用了哪些字段")

                if _do_ask:
                    if not (_q or "").strip():
                        st.warning("先写个问题再提问。")
                    else:
                        with st.spinner("正在读这条异常的数据…"):
                            try:
                                _ctx = ask.build_context(
                                    tables, a, snapshot,
                                    baseline_range=baseline_range, lookback=int(lookback),
                                )
                                _ans = ask.ask(_q.strip(), _ctx, a,
                                               llm_config=llm_cfg, use_llm=use_llm)
                                _db.log_ask(_aid, _q.strip(), _ans["answer"], _ans["cited"],
                                            answered=_ans["answered"], guard_hit=_ans["guard"],
                                            model=_ans.get("model", ""),
                                            latency_ms=_ans.get("latency_ms"))
                                st.session_state.flash = (
                                    "success" if _ans["answered"] else "warning",
                                    f"已记录（引擎：{_ans['engine']}）",
                                )
                            except Exception as exc:
                                st.session_state.flash = (
                                    "warning", f"追问失败：{type(exc).__name__}: {exc}")
                        st.rerun()
            else:
                st.caption("追问不可用：数据层未就绪。")

    # ============================================================
    # 8. 异常清单表格
    # ============================================================
    _ttl, _hint = st.columns([3, 1])
    with _ttl:
        st.markdown("### 异常列表（按严重程度）")
    with _hint:
        st.markdown(
            '<div style="text-align:right;color:#98A2B3;font-size:12px;padding-top:16px;">'
            '点任意一条展开详情</div>',
            unsafe_allow_html=True,
        )

    if not anomalies:
        st.success(f"{store} 在 {cn_date(day)} 未触发任何异常规则（三条规则全部在阈值内）。")
        selected_idx = None
    else:
        # ---- 按严重程度排序（高 → 中 → 低）----
        # 排序后列表序号不再等于 anomalies 下标，中间用 _order 做映射，
        # 否则点第二条会处置到第三条 —— 这类错位在演示时极难发现。
        _order = sorted(
            range(len(anomalies)),
            key=lambda i: _SEV_ORDER.get(str(anomalies[i].get("严重度") or "低"), 3),
        )

        rows = []
        for _i in _order:
            a = anomalies[_i]
            ai = a["AI结果"]
            rows.append({
                "异常编号": a["异常编号"],
                "问题": a["类型"],
                "严重度": str(a.get("严重度") or "低"),
                "为什么报警": a["触发依据"],
                "可能原因": f"{ai.get('归因', '')}（{ai.get('置信度', 0):.0%}）",
                "建议动作": "；".join(ai.get("建议", [])[:2]),
                "处理状态": _display_status(a),
            })
        full_df = pd.DataFrame(rows)

        # ---- 选中项：唯一真相是 session_state["last_selected"] ----
        # 卡片和表格两种视图都只改这一个 key，避免"卡片选 A、展开的是 B"。
        # 空字符串 = 全部收起（默认展开第一条，因为店长进来就是要看最急的那条）。
        selected_idx = 0
        if "last_selected" in st.session_state:
            _last = st.session_state.get("last_selected")
            if not _last:
                selected_idx = None
            else:
                selected_idx = next(
                    (i for i, _x in enumerate(anomalies) if _x["异常编号"] == _last), 0)
        if selected_idx is not None:
            st.session_state["last_selected"] = anomalies[selected_idx]["异常编号"]

        _view = st.radio(
            "视图", options=["卡片", "表格"], index=0, horizontal=True,
            key="anomaly_view", label_visibility="collapsed",
            help="卡片：按 v3 的行卡片，一屏看完；表格：可筛选排序的明细，便于批量核对",
        )

        if _view == "卡片":
            # 每条异常就是一个卡片：卡头常显，详情在该卡片内部展开。
            # 这样「点开哪条」和「详情在哪」不会分离 —— 之前详情渲染在列表下方，
            # 点第 4 条要往下滚很久，而且滚回来就分不清刚才看的是哪条。
            for _i in _order:
                _a = anomalies[_i]
                _is_cur = (_i == selected_idx)
                _card_disp = st.session_state.dispositions.get(_disp_key(_a))

                with st.container(border=True):
                    st.markdown(
                        _detail_head_html(_a, _metric_of(_a), _card_disp),
                        unsafe_allow_html=True,
                    )
                    _sp, _bt = st.columns([6.4, 1.6])
                    with _bt:
                        # tertiary：无底色无边框，视觉上就是一行可点的文字，
                        # 不跟卡片里的处置按钮抢注意力。
                        if st.button("收起 ▴" if _is_cur else "展开详情 ▾",
                                     key=f"rowpick_{_a['异常编号']}",
                                     type="tertiary", **STRETCH):
                            st.session_state["last_selected"] = (
                                "" if _is_cur else _a["异常编号"])
                            st.rerun()
                    if _is_cur:
                        _render_detail(_a)
        else:
            st.caption("点击任意一行选中，下方会展开这一条的详情。")
            try:
                event = st.dataframe(
                    full_df,
                    **STRETCH,
                    hide_index=True,
                    on_select="rerun",
                    selection_mode="single-row",
                    key="anomaly_table",
                    column_config={
                        "异常编号": st.column_config.TextColumn(width="medium"),
                        "问题": st.column_config.TextColumn(width="small"),
                        "严重度": st.column_config.TextColumn(width="small"),
                        "为什么报警": st.column_config.TextColumn(width="medium"),
                        "可能原因": st.column_config.TextColumn(width="medium"),
                        "建议动作": st.column_config.TextColumn(width="medium"),
                        "处理状态": st.column_config.TextColumn(width="small"),
                    },
                )
                sel = getattr(event, "selection", None)
                if sel is None and isinstance(event, dict):
                    sel = event.get("selection")
                _sel_rows = (sel.get("rows", []) if isinstance(sel, dict)
                             else getattr(sel, "rows", [])) or []
                if _sel_rows:
                    selected_idx = _order[_sel_rows[0]]
                    st.session_state["last_selected"] = anomalies[selected_idx]["异常编号"]
            except Exception:
                st.dataframe(full_df, **STRETCH, hide_index=True)

            if selected_idx is not None:
                _t = anomalies[selected_idx]
                with st.container(border=True):
                    st.markdown(
                        _detail_head_html(
                            _t, _metric_of(_t),
                            st.session_state.dispositions.get(_disp_key(_t))),
                        unsafe_allow_html=True,
                    )
                    _render_detail(_t)

        # 内置工具栏已隐藏，下载由这个中文按钮提供（始终导出完整字段）
        st.download_button(
            "⬇️ 下载异常清单（CSV）",
            full_df.to_csv(index=False).encode("utf-8-sig"),
            file_name=f"异常清单_{store}_{pd.Timestamp(day):%Y%m%d}.csv",
            mime="text/csv",
            key="dl_anomaly_table",
        )

# ============================================================
# 10. 数据质量 & 留痕明细
# ============================================================
st.divider()

# 页签已在页面顶部定义（见 5.5），这里只做容器归位。

# 处置日志的条数不再从 CSV 数 —— 唯一数据源已是 SQLite（fact_disposition），
# 页面里按门店+区间现查（disposition_ledger_count），CSV 仅作导出备份。

if _page == "health":
    st.markdown(f"**数据质量与处理日志** · 门店 **{store}**")

    # ---------- 1. 体检：5 张核心表 + 排班 ----------
    if not _HEALTH["ok"]:
        st.error(_HEALTH["summary"] + "。缺表时对应指标显示「—」，相关报警不会触发。")
    elif _HEALTH["degraded"]:
        st.warning(_HEALTH["summary"])
    else:
        st.success(_HEALTH["summary"])

    st.dataframe(
        pd.DataFrame(_HEALTH["rows"]).drop(columns=["_tag"]),
        **STRETCH, hide_index=True,
    )

    st.divider()

    # ---------- 2. 本次会话的处置记录 ----------
    # 口径写在 SQL 里（disposition_active）：未闭环 或 近 7 天有动作。
    # 已闭环且超过 7 天的记录留在历史台账里，不占工作台。
    _act = _db.disposition_active(str(store), recent_days=7)
    st.markdown(f"**本次会话的处置记录**（未闭环 或 近 7 天有动作 · {len(_act)} 条）")
    if _act:
        _act_rows = []
        for r in _act:
            _act_rows.append({
                "异常编号": r.get("anomaly_id", ""),
                "日期": cn_date(r.get("biz_date") or ""),
                "最新状态": r.get("status_after") or "",
                "处理人": (roles.display(str(r.get("owner_emp_id") or ""), role)
                          if (roles and r.get("owner_emp_id")) else "—"),
                "岗位": r.get("owner_role") or "—",
                "首次指派": r.get("assigned_at") or "—",
                "完成时间": r.get("completed_at") or "—",
                "退回次数": int(r.get("retry") or 0),
            })
        st.dataframe(pd.DataFrame(_act_rows), **STRETCH, hide_index=True)
    else:
        st.caption(f"{store} 暂无进行中的处置（已完成超过 7 天的记录已归入历史台账）。")

    st.divider()

    # ---------- 3. 处理日志（全部历史，默认近 30 天）----------
    st.markdown("**处理日志（全部历史，按时间正序）**")
    _span = st.radio(
        "时间范围", ["近 7 天", "近 30 天", "近 90 天", "自定义"],
        index=1, horizontal=True, key="log_span",
        help="默认近 30 天。历史记录永久保留，这里只控制看多少条。",
    )
    _today = date.today()
    if _span == "自定义":
        _c1, _c2 = st.columns(2)
        _d_start = _c1.date_input("开始日期", value=_today - timedelta(days=30),
                                  key="log_start")
        _d_end = _c2.date_input("结束日期", value=_today, key="log_end")
    else:
        _days = {"近 7 天": 7, "近 30 天": 30, "近 90 天": 90}[_span]
        _d_start, _d_end = _today - timedelta(days=_days), _today
    if _d_start > _d_end:
        _d_start, _d_end = _d_end, _d_start
        st.caption("开始日期晚于结束日期，已自动对调。")

    _rows = _db.disposition_ledger(str(store), str(_d_start), str(_d_end))
    _total = _db.disposition_ledger_count(str(store), str(_d_start), str(_d_end))

    if not _rows:
        st.caption(f"{cn_date(_d_start)} ~ {cn_date(_d_end)} 没有处置记录。")
    else:
        _df = pd.DataFrame([{
            "时间": r.get("at") or "",
            "异常编号": r.get("anomaly_id") or "",
            "日期": cn_date(r.get("biz_date") or ""),
            "动作": r.get("action") or "",
            "处理人": (roles.display(str(r.get("owner_emp_id") or ""), role)
                      if (roles and r.get("owner_emp_id")) else "—"),
            "状态前": r.get("status_before") or "—",
            "状态后": r.get("status_after") or "—",
            # elapsed_min 为空时显示破折号：直接塞 None 会在表里显示 "None"，
            # 看起来像程序出错，而不是"这一步没有耗时概念"
            "耗时(分)": ("—" if r.get("elapsed_min") is None
                         else int(r.get("elapsed_min"))),
            "理由": r.get("reason") or "—",
        } for r in _rows])
        st.caption(f"共 {_total} 条（展示 {len(_rows)} 条，按时间正序；"
                   f"每次指派 / 完成确认 / 退回 / 忽略 / 撤销都留一行）")
        st.dataframe(_df, **STRETCH, hide_index=True)
        st.download_button(
            "⬇️ 下载该区间处置日志（CSV）",
            _df.to_csv(index=False).encode("utf-8-sig"),
            file_name=f"处理日志_{store}_{_d_start}_{_d_end}.csv",
            mime="text/csv",
            key="dl_disposition_ledger",
        )

        # 归档提示：数据不会丢，只是从热表搬到归档表
        _arc = _db.archive_closed(older_than_days=90, dry_run=True)
        if _arc.get("moved"):
            st.caption(f"另有 {_arc['moved']} 条已闭环且超过 90 天的记录可归档"
                       f"（归档只搬表、不删除，审计仍可查）。")

# ============================================================
# 11. 复盘：把「反馈 → 误报率 → 阈值建议 → 审批」串成一条路
# ------------------------------------------------------------
# 老师的第 3 条要求是「定期汇总误判类型，用来调整阈值或提示词」。
# 只给报表不给动作，等于把报表递给店长就完事 —— 这里每一行建议都带一个提交按钮。
# ============================================================
if DB_READY and review is not None:
    if _page == "week":
        _rep = review.weekly_report(days=7)
        _dp = _rep["处置"]

        _m1, _m2, _m3, _m4 = st.columns(4)
        _m1.metric("近 7 天操作", _dp["触达"], help="指派/完成/退回/忽略/撤销的留痕条数")
        _m2.metric("已闭环", _dp["已完成"] + _dp["已忽略"],
                   delta=f"待处理 {max(0, _dp['已指派'] - _dp['已完成'])}" if _dp["已指派"] else None)
        _m3.metric("平均闭环", "—" if _dp["平均闭环分钟"] is None else f"{_dp['平均闭环分钟']} 分钟")
        _m4.metric("退回率", _dp["退回率"], help="退回次数 ÷ 指派次数，偏高说明派错人")

        st.markdown("**① 各规则误报率**")
        _fsum = _rep["反馈汇总"]
        if _fsum is None or _fsum.empty:
            st.caption("还没有反馈记录。在异常详情里点「这条判断准不准」提交第一条，"
                       "样本够了这里才会给结论。")
        else:
            st.dataframe(_fsum.drop(columns=[c for c in _fsum.columns if c.startswith("_")]),
                         **STRETCH, hide_index=True)

        st.markdown("**② 阈值调整建议**")
        _tips = _rep["阈值建议"]
        if not _tips:
            st.caption("暂无需要调整的规则（要求样本 ≥ 5 且误报率 ≥ 30%，避免被单条反馈带偏）。")
        else:
            for _t in _tips:
                _tc1, _tc2 = st.columns([3, 1])
                with _tc1:
                    st.markdown(f"**{_t['规则']}**（{_t['rule_code']}）· 误报率 {_t['误报率']}"
                                f" · 样本 {_t['样本']}")
                    st.caption(f"建议：{_t['建议']}　依据：{_t['依据']}")
                with _tc2:
                    if st.button("提交审批", key=f"apv_{_t['rule_code']}", **STRETCH):
                        _ap = review.submit_threshold_change(
                            _t["rule_code"], _t["建议"], _actor_emp_id(),
                            f"依据：{_t['依据']}",
                        )
                        st.session_state.flash = ("success" if _ap["ok"] else "warning",
                                                  _ap["msg"])
                        st.rerun()

# ============================================================
# 12. 规则 · 例外（只读，来自 dim_rule / dim_exception）
# ------------------------------------------------------------
# v3 里这一页是静态表格；这里读真表 —— 改阈值走审批后，这页会立刻反映新值。
# ============================================================
if _page == "rules":
    if not DB_READY:
        st.caption("规则表存放在数据库里，当前数据层未就绪，无法展示。")
    else:
        try:
            with _db.tx() as _rc:
                _rules = [dict(r) for r in _rc.execute(
                    "SELECT rule_code, name, expr, threshold, version, active "
                    "FROM dim_rule ORDER BY rule_code").fetchall()]
                _exs = [dict(r) for r in _rc.execute(
                    "SELECT ex_code, name, condition, action, active "
                    "FROM dim_exception ORDER BY ex_code").fetchall()]

            # 阈值是"改了要能看见"的东西。侧边栏改完，这里必须立刻反映，
            # 否则用户会怀疑到底存没存进去（实测这个页面就是最早被问"改了吗"的地方）。
            st.markdown("**各门店生效阈值**（在侧边栏 ④ 修改）")
            # 这里直接查 system_configs 视图 —— 它就是 dim_param 长表透视出来的宽表，
            # 字段名和需求文档一致。想看"某店某参数到底多少"不必再写透视 SQL。
            _cfg_rows: list[dict] = []
            try:
                with _db.tx() as _tc:
                    _cfg_rows = [dict(r) for r in _tc.execute(
                        "SELECT store_id, alert_threshold, severe_threshold, floor_ratio, "
                        "rolling_window_days, cycle_floor_days, count_alpha, min_denom, "
                        "updated_by, updated_at FROM system_configs ORDER BY store_id")]
            except Exception:
                _cfg_rows = []
            if _cfg_rows:
                _df_cfg = pd.DataFrame(_cfg_rows).rename(columns={
                    "store_id": "门店", "alert_threshold": "报警线σ",
                    "severe_threshold": "严重线σ", "floor_ratio": "到店率地板",
                    "rolling_window_days": "基线窗口", "cycle_floor_days": "周期地板",
                    "count_alpha": "计数α", "min_denom": "最小分母",
                    "updated_by": "最后修改人", "updated_at": "时间",
                })
                st.dataframe(_df_cfg, **STRETCH, hide_index=True)
                st.caption("`DEFAULT` 是全局兜底：门店只存**与全局不同**的参数，"
                           "其余字段为空表示继承。这样总部调整全局值时，"
                           "没有单独配置的门店会自动跟着变。")
            else:
                st.caption("参数表不可用（数据层未就绪）。")

            st.markdown("**触发规则**")
            st.dataframe(
                pd.DataFrame([{
                    "编号": r["rule_code"],
                    "规则": r["name"],
                    "触发条件": r["expr"],
                    "阈值": r["threshold"],
                    "版本": r["version"],
                    "状态": "启用" if r["active"] else "停用",
                } for r in _rules]),
                **STRETCH, hide_index=True,
            )

            st.markdown("**例外规则**（命中就不推送，但会记录为什么没报）")
            st.dataframe(
                pd.DataFrame([{
                    "编号": e["ex_code"],
                    "例外": e["name"],
                    "命中条件": e["condition"],
                    "处理动作": e["action"],
                    "状态": "启用" if e["active"] else "停用",
                } for e in _exs]),
                **STRETCH, hide_index=True,
            )
            st.caption("规则是数据行不是代码：调阈值只改这张表，走审批留版本，不需要改代码发版。"
                       "「没报警」也要有记录，这是防止例外被滥用的关键。")
        except Exception as exc:
            st.caption(f"规则表读取失败：{type(exc).__name__}: {exc}")


if not DB_READY:
    for _p in ("week", "review", "fb", "oa"):
        if _page == _p:
            st.caption("数据层未就绪：复盘 / 人审 / 反馈 / 回传需要 SQLite 可用。")


# ============================================================
# 13. 人审表（置顶页签之一）
# ------------------------------------------------------------
# 老师要的闭环是「反馈 → 周报 → 人审 → 生效」。
# 周报页负责算，这一页负责**签字**：经验要不要进提示词、阈值要不要改。
# 分开的理由：看数和拍板是两种动作，塞在一页里容易变成"看完就划走"。
# ============================================================
if _page == "review":
    if not DB_READY:
        st.caption("数据层未就绪：人审需要 SQLite 可用。")
    else:
        st.markdown("**① 待审经验**")
        st.caption("店长提交「误报」并写了理由，就会落在这里。**确认后才会进追问上下文** —— "
                   "个案的特殊性不该直接污染规则。")
        _pend = _fb.pending_experiences()
        if _pend is None or _pend.empty:
            st.info("没有待审条目。")
        else:
            st.dataframe(
                _pend[["经验编号", "内容", "来源", "创建时间"]],
                **STRETCH, hide_index=True,
            )
            _ec1, _ec2, _ec3 = st.columns([2, 1, 1])
            with _ec1:
                _eid = st.selectbox(
                    "选择经验", _pend["经验编号"].tolist(), key="exp_pick",
                    format_func=lambda i: f"#{i} " + str(
                        _pend.loc[_pend["经验编号"] == i, "内容"].iloc[0])[:30],
                )
            with _ec2:
                if st.button("✅ 通过", key="exp_ok", **STRETCH):
                    _fb.approve_experience(int(_eid), True, _actor_emp_id())
                    st.session_state.flash = ("success", f"经验 #{_eid} 已启用，下次追问会参考")
                    st.rerun()
            with _ec3:
                if st.button("🚫 驳回", key="exp_no", **STRETCH):
                    _fb.approve_experience(int(_eid), False, _actor_emp_id())
                    st.session_state.flash = ("warning", f"经验 #{_eid} 已归档")
                    st.rerun()

        st.divider()
        st.markdown("**② 阈值调整建议（来自周报）**")
        _tips = _fb.threshold_suggestions()
        if not _tips:
            st.caption("暂无建议（要求样本 ≥ 5 且误报率 ≥ 30%，避免被单条反馈带偏）。")
        else:
            for _t in _tips:
                _c1, _c2 = st.columns([3, 1])
                with _c1:
                    st.markdown(f"**{_t['规则']}**（{_t['rule_code']}）· "
                                f"误报率 {_t['误报率']} · 样本 {_t['样本']}")
                    st.caption(f"建议：{_t['建议']}　依据：{_t['依据']}")
                with _c2:
                    if st.button("提交审批", key=f"apv_{_t['rule_code']}", **STRETCH):
                        _ap = review.submit_threshold_change(
                            _t["rule_code"], _t["建议"], _actor_emp_id(),
                            f"依据：{_t['依据']}",
                        )
                        st.session_state.flash = ("success" if _ap["ok"] else "warning",
                                                  _ap["msg"])
                        st.rerun()

        st.divider()
        st.markdown("**③ 审批记录**")
        _apv = review.approval_list()
        if _apv is None or _apv.empty:
            st.caption("暂无审批记录。")
        else:
            st.dataframe(_apv, **STRETCH, hide_index=True)


# ============================================================
# 14. 反馈记录
# ============================================================
if _page == "fb":
    if not DB_READY:
        st.caption("数据层未就绪：反馈记录需要 SQLite 可用。")
    else:
        st.caption(f"范围：**{store}**（换门店请用左侧「当前登录门店」） · "
                   "每条都存了 **AI 建议快照** —— 事后审计看到的是当时那条建议，不是现在重算的。")
        # 只查**当前门店**的反馈。之前这里没有 store 参数，店长能看到
        # 其他门店的所有反馈与理由 —— 属于越权，而且是"静默"的：
        # 页面不报错，只是多出几行别人的数据。
        _fbr = _fb.recent_feedback(30, store_id=str(store))
        if _fbr is None or _fbr.empty:
            st.info("还没有反馈。在「今日异常」的详情里点「这条判断准不准」提交第一条。")
        else:
            st.dataframe(_fbr, **STRETCH, hide_index=True)
            _dist = _fbr["店长决定"].value_counts()
            _d1, _d2, _d3 = st.columns(3)
            _d1.metric("反馈总数", len(_fbr))
            _d2.metric("误报", int(_dist.get("误报", 0)))
            _d3.metric("采纳", int(_dist.get("采纳", 0)))


# ============================================================
# 15. OA 回传
# ============================================================
if _page == "oa":
    if notify is None:
        st.caption("回传模块未加载。")
    else:
        _ready = notify.enabled()
        if _ready:
            st.success("飞书群机器人已配置，处置结果可以直接推送到门店群。")
        else:
            st.warning("飞书未配置：在 `deploy/.env` 里设置 `SENTINEL_FEISHU_WEBHOOK` 后重启即可。"
                       "未配置不影响处置本身。")

        st.markdown("**推送预览**")
        _pv_c1, _pv_c2 = st.columns([3, 1])
        with _pv_c1:
            _pv = st.selectbox(
                "选一条异常看消息长什么样",
                options=list(st.session_state.dispositions.keys()) or ["（暂无处置记录）"],
                key="oa_pick",
            )
        with _pv_c2:
            if st.button("生成预览", key="oa_prev", **STRETCH):
                st.session_state["oa_preview"] = True

        if st.session_state.get("oa_preview") and st.session_state.dispositions:
            _pv_disp = st.session_state.dispositions.get(_pv) or {}
            _pv_parts = str(_pv).split("|")
            _pv_a = {
                "异常编号": _pv_parts[2] if len(_pv_parts) > 2 else "—",
                "门店编号": _pv_parts[0] if _pv_parts else "—",
                "日期": _pv_parts[1] if len(_pv_parts) > 1 else "—",
                "类型": "异常", "严重度": "—",
                "触发依据": _pv_disp.get("reason") or "—",
            }
            _preview = notify.push(
                _pv_a, f"状态更新为「{_pv_disp.get('status', '—')}」",
                roles.display(str(_pv_disp.get("owner") or ""), role) if roles else "",
                "", dry_run=True,
            )
            st.code(_preview["msg"], language="text")
            if _ready and st.button("确认推送到飞书群", key="oa_send", **STRETCH):
                _sent = notify.push(
                    _pv_a, f"状态更新为「{_pv_disp.get('status', '—')}」",
                    roles.display(str(_pv_disp.get("owner") or ""), role) if roles else "",
                    _pv_disp.get("reason") or "",
                )
                st.session_state.flash = ("success" if _sent["ok"] else "warning", _sent["msg"])
                st.rerun()

        st.divider()
        st.markdown("**推送记录**")
        if not DB_READY:
            st.caption("数据层未就绪。")
        else:
            _ph = _db.push_history(20, store_id=str(store))
            if not _ph:
                st.caption("还没有推送记录。")
            else:
                st.dataframe(
                    pd.DataFrame([{
                        "时间": r.get("created_at", ""),
                        "异常编号": r.get("anomaly_id", ""),
                        "通道": r.get("channel", ""),
                        "状态": r.get("status", ""),
                        "重试": r.get("retry", 0),
                        "说明": (r.get("msg") or "")[:60],
                    } for r in _ph]),
                    **STRETCH, hide_index=True,
                )
