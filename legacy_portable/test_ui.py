"""
界面自检（Streamlit AppTest）：把「点得动、点了有反应、反应写进库」跑一遍

用法：
    python test_ui.py

它不启动浏览器，而是用 Streamlit 官方的 AppTest 真的执行 app.py，
所以能抓到「页面能开但按钮没反应」这类只在前端暴露的问题。
"""

from __future__ import annotations

import os
import sys
import tempfile

_TMP = tempfile.mkdtemp(prefix="sentinel_ui_")
os.environ["SENTINEL_DB"] = os.path.join(_TMP, "ui.db")
os.environ.pop("SENTINEL_FEISHU_WEBHOOK", None)

from streamlit.testing.v1 import AppTest   # noqa: E402

import sentinel_db as db                   # noqa: E402

PASS, FAIL = [], []
TIMEOUT = 240


def check(name: str, cond: bool, detail: str = "") -> None:
    (PASS if cond else FAIL).append(name)
    print(f"[{'PASS' if cond else 'FAIL'}] {name}" + (f"  — {detail}" if detail and not cond else ""))


def _by_label(items, label):
    return [x for x in items if getattr(x, "label", "") == label]


def _by_contains(items, text):
    """按钮 label 带 emoji（「🗣️ 提交处理反馈」），精确匹配会漏，这里按包含匹配。"""
    return [x for x in items if text in getattr(x, "label", "")]


def main() -> int:
    print(f"临时库：{db.DB_PATH}\n" + "-" * 62)

    at = AppTest.from_file("app.py", default_timeout=TIMEOUT)
    at.run()

    # ---------- 1. 基础渲染 ----------
    check("页面无异常", len(at.exception) == 0,
          str([str(e.value)[:160] for e in at.exception]))
    check("无 error 块", len(at.error) == 0, str([str(x.value)[:100] for x in at.error]))
    check("出现今日结论条", any("异常" in str(m.value) for m in at.markdown))

    # ---------- 2. 指标卡与口径（改为"打开开关才渲染"）----------
    # 指标与趋势默认不渲染 —— 它们是细则，且 14 日趋势要重算 30 天 + 画 3 张图。
    _mt = [x for x in at.toggle if "四项指标" in x.label]
    check("有指标明细开关", bool(_mt))
    if _mt and not _mt[0].value:
        _mt[0].set_value(True)
        at.run()
    md_all = " ".join(str(m.value) for m in at.markdown)
    check("指标卡口径还在", "口径：" in md_all and "基线：" in md_all)
    check("趋势标题仍在", "14 日趋势" in md_all)

    # ---------- 2.5 置顶导航（lazy 分页，只有当前页会被执行）----------
    nav = at.segmented_control[0] if at.segmented_control else None
    opts = list(nav.options) if nav else []
    check("顶部有 8 个功能页签（含系统配置）", len(opts) == 8, str(opts))
    # options 是 format_func 之后的展示文本；value 才是内部 key
    for label in ("今日异常", "每周复盘", "规则 · 例外", "人审表",
                  "反馈记录", "OA 回传", "数据与留痕"):
        check(f"导航含{label}", label in opts, str(opts))
    check("默认停在今日异常", nav and nav.value == "today",
          nav.value if nav else "无导航")
    check("指标卡小字已折叠", "metric-fold" in md_all)
    # 关回去，后面的断言都基于默认态（首屏只有数字卡 + 列表）
    _mt2 = [x for x in at.toggle if "四项指标" in x.label]
    if _mt2 and _mt2[0].value:
        _mt2[0].set_value(False)
        at.run()
    md_all = " ".join(str(m.value) for m in at.markdown)

    # ---------- 3. BI 分层（卡片视图）----------
    md_all = " ".join(str(m.value) for m in at.markdown)
    check("出现 v3 数字卡",
          "今日异常" in md_all and "需立即处理" in md_all and "今天内看" in md_all)
    check("出现 v3 提示条", "v3-tip" in md_all)

    view_radio = _by_label(at.radio, "视图")
    check("默认卡片视图", bool(view_radio) and view_radio[0].value == "卡片",
          view_radio[0].value if view_radio else "无视图开关")

    n_rows = md_all.count("v3-row-title")
    check("行卡片已渲染", n_rows >= 1, f"{n_rows} 张")
    check("卡片有严重度色条", "v3-sev" in md_all)
    check("卡片有状态标签", "v3-tag" in md_all)

    # 点第一张卡片的「查看」，应无异常且出现「已选中」
    _view_btns = _by_label(at.button, "查看")
    if _view_btns:
        _view_btns[0].click()
        at.run()
        check("点卡片不报错", len(at.exception) == 0,
              str([str(e.value)[:150] for e in at.exception]))
        check("卡片可切换选中", len(_by_label(at.button, "已选中")) >= 1)

    # 切表格视图：仍保留完整 7 列且按严重度排序
    if view_radio:
        _by_label(at.radio, "视图")[0].set_value("表格")
        at.run()
        tbl = [d for d in at.dataframe
               if hasattr(d.value, "columns") and "严重度" in list(d.value.columns)]
        check("表格视图存在", len(tbl) == 1, f"{len(tbl)} 个候选")
        if tbl:
            cols = list(tbl[0].value.columns)
            check("表格 7 列", len(cols) == 7, str(cols))
            sev = tbl[0].value["严重度"].tolist()
            rank = {"高": 0, "中": 1, "低": 2}
            check("按严重度排序", sev == sorted(sev, key=lambda x: rank.get(x, 3)), str(sev))
        _by_label(at.radio, "视图")[0].set_value("卡片")
        at.run()

    # ---------- 4. 角色 ----------
    role_radio = _by_label(at.radio, "当前角色")
    check("有角色切换", bool(role_radio))
    store_sb = _by_label(at.selectbox, "当前登录门店")
    check("店长门店锁定", store_sb and store_sb[0].disabled is True,
          str(store_sb[0].disabled) if store_sb else "无控件")

    if role_radio:
        role_radio[0].set_value("regional")
        at.run()
        store_sb2 = _by_label(at.selectbox, "当前登录门店")
        # 断言「不再被锁」而不是「选项 > 1」：
        # 当前上传的是单店数据，可选项本来就只有一家，
        # 拿门店数当断言会在单店数据集上假失败。
        # 多店场景下 scope_stores 的行为由 test_extended.py 单独覆盖。
        check("区域经理不再锁店", store_sb2 and store_sb2[0].disabled is False,
              f"disabled={store_sb2[0].disabled if store_sb2 else '?'}")
        check("角色切换后页面无异常", len(at.exception) == 0,
              str([str(e.value)[:120] for e in at.exception]))
        _by_label(at.radio, "当前角色")[0].set_value("auditor")
        at.run()
        check("审计角色页面无异常", len(at.exception) == 0)
        _by_label(at.radio, "当前角色")[0].set_value("store_manager")
        at.run()
        store_sb3 = _by_label(at.selectbox, "当前登录门店")
        check("切回店长重新锁店", store_sb3 and store_sb3[0].disabled is True)

    # ---------- 5. 反馈（弹窗）----------
    # 设计稿把反馈做成弹窗：点「提交处理反馈」浮层填写，提交即关闭。
    # AppTest 能渲染 dialog，所以这里走真实交互而不是直接调函数。
    fb_btn = _by_contains(at.button, "提交处理反馈")
    check("有反馈入口", bool(fb_btn))
    if fb_btn:
        fb_btn[0].click()
        at.run()
        check("弹窗已打开", bool(at.session_state.get("fb_ctx")))
        _dlg_text = " ".join(str(x.value) for x in at.caption) + " ".join(
            str(m.value) for m in at.markdown)
        check("弹窗里 AI 建议只读快照", "AI 建议（快照，不可改）" in _dlg_text)
        dlg_pick = _by_label(at.radio, "店长决定 *")
        check("弹窗有四个选择", dlg_pick and len(dlg_pick[0].options) == 4,
              str(dlg_pick[0].options) if dlg_pick else "无")
        if dlg_pick:
            # 先试不填理由提交：应被拦下，弹窗不关
            dlg_pick[0].set_value("误报")
            at.run()
            _by_label(at.button, "提交反馈")[0].click()
            at.run()
            check("误报未写理由被拦下", bool(at.session_state.get("fb_ctx")),
                  "弹窗被意外关闭")

            reason_box = [t for t in at.text_area if t.label == "理由（可选）"]
            check("弹窗有理由输入框", bool(reason_box))
            reason_box[0].set_value("当天商场停电，客流本来就少")
            at.run()
            _by_label(at.button, "提交反馈")[0].click()
            at.run()
            check("提交后弹窗关闭", not at.session_state.get("fb_ctx"))
            check("提交后无异常", len(at.exception) == 0,
                  str([str(e.value)[:150] for e in at.exception]))
            check("反馈已入库", db.table_counts().get("fact_feedback", 0) >= 1,
                  str(db.table_counts().get("fact_feedback", 0)))
            check("自动生成待审经验", db.table_counts().get("fact_experience", 0) >= 1)

    # ---------- 6. 追问 ----------
    # 追问是「点按钮后就地展开」的面板，默认不占位。
    _ask_tab = _by_contains(at.button, "追问 AI")
    if _ask_tab:
        _ask_tab[0].click()
        at.run()
    qbox = [t for t in at.text_input if t.label == "你的问题"]
    check("点「追问 AI」后出现输入框", bool(qbox))
    if qbox:
        qbox[0].set_value("为什么这条异常会被触发")
        at.run()
        ask_btn = _by_label(at.button, "提问")
        if ask_btn:
            ask_btn[0].click()
            at.run()
        check("追问后无异常", len(at.exception) == 0,
              str([str(e.value)[:200] for e in at.exception]))
        n_ask = db.table_counts().get("fact_ask_log", 0)
        check("追问写入日志", n_ask >= 1, str(n_ask))
        # 卡片按严重度排序，第一张不一定是 S01-01，所以取最近一条而不是硬编码编号
        with db.tx() as _c:
            _row = _c.execute(
                "SELECT answer FROM fact_ask_log ORDER BY id DESC LIMIT 1").fetchone()
        check("回答有内容", bool(_row) and len(_row["answer"]) > 15,
              (_row["answer"][:50] if _row else "无"))

    # 护栏：预测类问题
    qbox = [t for t in at.text_input if t.label == "你的问题"]
    qbox[0].set_value("下周会不会好转")
    at.run()
    ask_btn = _by_label(at.button, "提问")
    if ask_btn:
        ask_btn[0].click()
        at.run()
    check("护栏拒答不报错", len(at.exception) == 0)
    check("拒答也留痕", db.table_counts().get("fact_ask_log", 0) >= 2,
          str(db.table_counts().get("fact_ask_log")))

    # ---------- 7. 回传入口 ----------
    # 动作条上的「推送到飞书」是直接动作（点了就发），所以这里只断言入口在、
    # 不点它 —— 真发请求会打外网，测试不该依赖飞书可达。
    os.environ["SENTINEL_FEISHU_WEBHOOK"] = "https://open.feishu.cn/open-apis/bot/v2/hook/test"
    at.run()
    check("配置后出现回传入口", bool(_by_contains(at.button, "推送到飞书")))
    os.environ.pop("SENTINEL_FEISHU_WEBHOOK", None)

    # ---------- 8. 复盘区 ----------
    md_all = " ".join(str(m.value) for m in at.markdown)
    # 复盘已从 expander 改成 v3 的 pill 页签，用内容判断而不是容器类型
    # 复盘页现在是懒加载：必须先切过去才会执行
    at.segmented_control[0].set_value("week")
    at.run()
    md_week = " ".join(str(m.value) for m in at.markdown)
    check("切到复盘页有内容", "各规则误报率" in md_week and "阈值调整建议" in md_week)
    metrics = [m for m in at.metric if m.label in ("近 7 天操作", "已闭环", "平均闭环", "退回率")]
    check("复盘指标 4 张", len(metrics) == 4, f"{len(metrics)} 张")
    # 切回今日异常，后面的刷新稳定性断言基于这一页
    at.segmented_control[0].set_value("today")
    at.run()

    # ---------- 8.5 极简侧边栏 + 系统配置页 ----------
    # 新架构：侧边栏只放「身份卡片 / 数据状态灯 / 设置按钮 / 合规声明」，
    # 上传、模型、阈值全部搬进主区「系统配置」页的三个 Tab。
    _side_md = " ".join(str(m.value) for m in at.sidebar.markdown)
    check("侧边栏有身份卡片（📍门店）", "sb-callout" in _side_md and "📍" in _side_md,
          _side_md[:60])
    check("侧边栏只剩一个按钮（设置入口）", len(at.sidebar.button) == 1,
          str([x.label for x in at.sidebar.button]))
    check("侧边栏不再有折叠块（配置已搬走）", len(at.sidebar.expander) == 0,
          str([e.label for e in at.sidebar.expander]))
    check("侧边栏没有滑块", len(at.sidebar.slider) == 0)

    # 点「系统配置与接入」→ 主区切到设置页
    at.sidebar.button[0].click()
    at.run()
    check("点击后进入系统配置页", at.session_state.get("nav_page") == "settings",
          str(at.session_state.get("nav_page")))
    _tabs = [t.label for t in at.tabs]
    check("设置页有三个 Tab", len(_tabs) == 3, str(_tabs))
    check("Tab 名称符合要求",
          all(k in "".join(_tabs) for k in ("数据接入", "AI 引擎", "业务规则")), str(_tabs))

    # 店家（默认）视角：数据 Tab 有排班表 + 业务表两个上传框（业务表为单框多文件）
    _ups = at.get("file_uploader") if hasattr(at, "get") else []
    check("数据 Tab 至少有排班上传框", len(_ups) >= 1, str(len(_ups)))
    # 切到「上传业务 CSV」后应出现业务表上传框（单框多文件，不是 5 个独立框）
    _src = [x for x in at.radio if x.label == "数据来源"]
    if _src:
        _src[0].set_value("上传业务 CSV")
        at.run()
        _ups2 = at.get("file_uploader") if hasattr(at, "get") else []
        _labels2 = [u.label for u in _ups2]
        check("上传模式有排班表 + 业务表两个上传框", len(_ups2) >= 2, str(_labels2))
        check("业务表上传框是多文件模式",
              any("业务表" in l for l in _labels2), str(_labels2))

    # 阈值 Tab：店长只读（没有滑块）
    check("店长在设置页看不到阈值滑块",
          not [x for x in at.slider if "报警线" in x.label],
          str([x.label for x in at.slider]))

    # 切总部：阈值 Tab 出现表单
    _role = [x for x in at.radio if x.label == "当前角色"]
    check("身份切换在侧边栏 Popover 里", bool(_role))
    if _role:
        _role[0].set_value("hq")
        at.run()
    _sl = [x for x in at.slider if "报警线" in x.label]
    _sb = [b for b in at.button if b.label == "保存并重算"]
    check("总部在设置页有报警线滑块", bool(_sl))
    check("总部有「保存并重算」", bool(_sb))
    _sc = [x for x in at.selectbox if x.label == "当前配置应用门店"]
    check("总部有作用域下拉", bool(_sc), str([x.label for x in at.selectbox]))

    if _sl and _sb:
        import rule_config as rc
        _sl[0].set_value(4.2)
        _sb[0].click()
        at.run()
        check("阈值写进数据库", abs(rc.load()["z_warn"] - 4.2) < 1e-9,
              str(rc.load()["z_warn"]))
        check("保存后无异常", len(at.exception) == 0,
              str([str(e.value)[:120] for e in at.exception]))
        rc.save({"z_warn": 3.0}, store_id=rc.GLOBAL_SCOPE, actor="test_ui")

    # 回到店长 + 看板
    _role = [x for x in at.radio if x.label == "当前角色"]
    if _role:
        _role[0].set_value("store_manager")
        at.run()
    at.sidebar.button[0].click()          # 此时按钮是「← 返回看板」
    at.run()
    check("可以返回看板", at.session_state.get("nav_page") == "today",
          str(at.session_state.get("nav_page")))
    check("门店/日期存在会话态（多人不互相串）",
          "cur_store" in at.session_state and "cur_day" in at.session_state)

    # ---------- 8.6 数据质量与处理日志页 ----------
    at.segmented_control[0].set_value("health")
    at.run()
    _h_md = " ".join(str(m.value) for m in at.markdown)
    check("有数据质量与处理日志页", "数据质量与处理日志" in _h_md)
    check("有本次会话处置记录", "本次会话的处置记录" in _h_md, _h_md[:80])
    check("有处理日志（全部历史）", "处理日志（全部历史" in _h_md)
    _span = [x for x in at.radio if x.label == "时间范围"]
    check("有日志时间范围筛选", bool(_span))
    if _span:
        check("默认近 30 天", _span[0].value == "近 30 天", _span[0].value)
    check("健康页无异常", len(at.exception) == 0,
          str([str(e.value)[:120] for e in at.exception]))
    at.segmented_control[0].set_value("today")
    at.run()

    # ---------- 9. 刷新稳定性 ----------
    # 展开项由 session_state["last_selected"] 决定，刷新后必须还是同一条。
    _sel1 = at.session_state.get("last_selected")
    at.run()
    _sel2 = at.session_state.get("last_selected")
    check("刷新后展开项不跳", _sel1 == _sel2, f"{_sel1} vs {_sel2}")
    check("刷新后 UI 状态已落库", "store" in db.load_ui_state())

    print("-" * 62)
    print(f"通过 {len(PASS)} 项，失败 {len(FAIL)} 项")
    if FAIL:
        print("失败项：" + "、".join(FAIL))
    return 0 if not FAIL else 1


if __name__ == "__main__":
    sys.exit(main())
