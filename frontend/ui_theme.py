"""旧版样式表，原样搬迁（从 app.py 的 <style> 段自动抽取，未改一字）。

为什么不重写：581 行 CSS 里的间距/字号是反复调出来的，手抄必然偏几像素。
"""
from __future__ import annotations

import streamlit as st

CSS = r"""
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
  /* 新版本把按钮类型挂在 data-testid 上，kind 属性不再总是存在；
     表单提交按钮尤其容易漏，漏了就变成一块和正文同色的白板。
     注意选择器权重：上面 `.stFormSubmitButton>button` 是 0,1,1，
     只写 [data-testid=...]（0,1,0）压不住它，必须带上父级类。 */
  .stButton > button[kind="primary"],
  .stButton > button[data-testid="stBaseButton-primary"],
  .stFormSubmitButton > button[kind="primary"],
  .stFormSubmitButton > button[kind="primaryFormSubmit"],
  .stFormSubmitButton > button[data-testid="stBaseButton-primaryFormSubmit"]{
    background:var(--v3-blue) !important; border-color:var(--v3-blue) !important;
    color:#fff !important; }
  .stFormSubmitButton > button[data-testid="stBaseButton-primaryFormSubmit"]:hover{
    background:#24499f !important; border-color:#24499f !important; }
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

  /* 6) 侧边栏按钮：默认"安静"（白底描边），只有 primary 才是品牌蓝
     以前整栏按钮全刷成深蓝白字，退出登录和刷新数据长得一样重，
     真正该顺手点的「刷新」反而淹没在一排蓝块里。 */
  [data-testid="stSidebar"] .stButton > button,
  [data-testid="stSidebar"] [data-testid="stFormSubmitButton"] > button,
  [data-testid="stSidebar"] [data-testid="stBaseButton-secondary"]{
      width: 100% !important;
      background: #FFFFFF !important;
      color: #374151 !important;
      border: 1px solid var(--v3-line) !important;
      border-radius: 8px !important;
      font-weight: 500 !important;
      box-shadow: none !important;
  }
  [data-testid="stSidebar"] .stButton > button:hover,
  [data-testid="stSidebar"] [data-testid="stFormSubmitButton"] > button:hover{
      background: #F6F8FB !important;
      border-color: #C9D2E0 !important;
  }
  [data-testid="stSidebar"] [data-testid="stBaseButton-primary"],
  [data-testid="stSidebar"] .stButton > button[kind="primary"]{
      background: #2E86DE !important;
      color: #FFFFFF !important;
      border: none !important;
      font-weight: 600 !important;
      box-shadow: 0 1px 2px rgba(46,134,222,.25) !important;
  }
  [data-testid="stSidebar"] [data-testid="stBaseButton-primary"]:hover{
      background: #1F6FC4 !important;
  }
  /* 禁用态：变浅但不消失，让人知道"有这个操作、现在不能点" */
  [data-testid="stSidebar"] .stButton > button:disabled {
      background: #F1F3F6 !important;
      color: #A6AEBB !important;
      border-color: #E4E7EC !important;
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
  /* 「连续第 N 天」：只给连报的问题加，单次异常不显示 —— 每条都挂个"第1天"是噪音 */
  .dt-streak{ font-size:11px; font-weight:600; color:#A35C00; background:#FFF4E5;
              border:1px solid #F6DFB3; border-radius:4px; padding:1px 6px;
              margin-left:8px; vertical-align:1px; white-space:nowrap; }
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

  /* ---- 时效条：状态 + 等待时长，详情页第一块 ---- */
  .dt-stat{ background:#fff; border:1px solid var(--v3-line); border-left:3px solid #C9CED8;
            border-radius:8px; padding:10px 14px 11px; }
  .dt-stat.warn{ border-left-color:#E0A32E; background:#FFFCF4; }
  .dt-stat.over{ border-left-color:#C0392B; background:#FFF7F6; }
  .dt-stat.doing{ border-left-color:#2E86DE; }
  .dt-stat.done{ border-left-color:#1F7A3D; }
  .dt-stat-main{ display:flex; align-items:center; gap:10px; flex-wrap:wrap; }
  .dt-stat-badge{ font-size:12px; font-weight:600; padding:1px 9px; border-radius:10px;
                  border:1px solid transparent; }
  .dt-stat-label{ font-size:12px; color:#7A8494; }
  .dt-stat-wait{ font-size:19px; font-weight:700; letter-spacing:-.2px; color:var(--v3-ink); }
  .dt-stat-wait.over{ color:#C0392B; }
  .dt-stat-chip{ font-size:11px; padding:1px 7px; border-radius:4px; border:1px solid transparent; }
  .dt-stat-chip.over{ background:#FDECEA; border-color:#F5C6C0; color:#B03A2E; }
  .dt-stat-chip.ok{ background:#E7F6EC; border-color:#B7E1C4; color:#1F7A3D; }
  .dt-stat-chip.idle{ background:#FFF4E5; border-color:#F3D9AE; color:#9A6A16; }
  .dt-stat-chip.mute{ background:#F4F5F7; border-color:#DDE1E6; color:#5B6472; }
  .dt-stat-limit{ margin-left:auto; font-size:11.5px; color:#98A2B3; }
  .dt-stat-sub{ margin-top:5px; font-size:12.5px; color:#5B6472; line-height:1.6; }
  .dt-stat-sub b{ color:var(--v3-ink); font-weight:600; }
  .dt-stat-sub em{ font-style:normal; color:#98A2B3; }

  /* ---- v3.5 详情页降密度：结论条 / 三栏数字 / 紧凑表 ---- */
  .dt-sec2{ display:flex; align-items:baseline; gap:8px; margin:18px 0 8px;
            padding-bottom:6px; border-bottom:1px solid var(--v3-line);
            font-size:12.5px; font-weight:600; color:var(--v3-ink);
            letter-spacing:.2px; }
  .dt-sec2 em{ margin-left:auto; font-style:normal; font-weight:400;
               font-size:11px; color:#98A2B3; }
  .dt-verdict{ background:#fff; border:1px solid var(--v3-line);
               border-left:3px solid #C9CED8; border-radius:8px;
               padding:11px 14px 12px; }
  .dt-verdict.high{ border-left-color:#D64545; }
  .dt-verdict.mid { border-left-color:#E08A2E; }
  .dt-verdict.low { border-left-color:#9AA4B2; }
  .dt-v-main{ font-size:14px; line-height:1.55; color:var(--v3-ink); }
  .dt-v-main b{ font-weight:600; }
  /* 大白话是这一块的主角：字大、行松、可读性优先于紧凑 */
  .dt-v-plain{ font-size:14.5px; line-height:1.72; font-weight:600;
               color:var(--v3-ink); letter-spacing:.1px; }
  /* 系统原句退成灰字：留档、可对账，但不跟人话抢注意力 */
  .dt-v-tech{ margin-top:7px; font-size:11.5px; color:#8A93A2; line-height:1.7; }
  .dt-v-label{ font-size:11px; color:#98A2B3; margin-right:7px; letter-spacing:.2px;
               font-weight:400; }
  .dt-v-chips{ display:flex; flex-wrap:wrap; gap:6px; margin-top:9px; }
  .dt-chip{ font-size:11px; color:#5B6472; background:#F7F8FA;
            border:1px solid var(--v3-line); border-radius:999px;
            padding:2px 9px; line-height:1.7; white-space:nowrap; }
  .dt-v-note{ margin-top:9px; font-size:12px; color:#5B6472; line-height:1.68;
              border-top:1px dashed #EAECF0; padding-top:8px; }
  .dt-kvbox{ display:flex; flex-direction:column; gap:11px; padding-top:2px; }
  .dt-kvbox > div{ display:flex; flex-direction:column; line-height:1.3; }
  .dt-kvbox span{ font-size:11px; color:#98A2B3; }
  .dt-kvbox b{ font-size:15px; font-weight:600; color:var(--v3-ink); }
  .dt-kvbox b.big{ font-size:25px; letter-spacing:-.5px; }
  .dt-kvbox b.neg{ color:#C0392B; }
  .dt-kvbox b.pos{ color:#1F7A3D; }
  /* 现象区横排三数：图收起后不再留出右边半张空卡 */
  .dt-kvrow{ display:flex; flex-wrap:wrap; gap:34px; padding:2px 0 4px; }
  .dt-kvrow > div{ display:flex; flex-direction:column; line-height:1.35; }
  .dt-kvrow span{ font-size:11px; color:#98A2B3; }
  .dt-kvrow b{ font-size:16px; font-weight:600; color:var(--v3-ink); }
  .dt-kvrow b.big{ font-size:26px; letter-spacing:-.5px; }
  .dt-kvrow b.neg{ color:#C0392B; }
  .dt-kvrow b.pos{ color:#1F7A3D; }
  .dt-tbl{ width:100%; border-collapse:collapse; font-size:12.5px;
           table-layout:fixed; }
  .dt-tbl th{ text-align:left; font-weight:500; font-size:11px; color:#98A2B3;
              padding:0 8px 6px; border-bottom:1px solid var(--v3-line); }
  .dt-tbl td{ padding:7px 8px; border-bottom:1px solid #F2F4F7;
              color:#374151; vertical-align:middle;
              overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
  .dt-tbl tr:last-child td{ border-bottom:none; }
  .dt-tbl td.num{ font-variant-numeric:tabular-nums; color:#5B6472; }
  .dt-tbl i.lv{ font-style:normal; font-size:10.5px; color:#AEB5C1;
                margin-left:6px; border:1px solid #EDEFF3; border-radius:4px;
                padding:0 4px; }
  .dt-dot{ display:inline-block; width:6px; height:6px; border-radius:50%;
           margin-right:6px; vertical-align:1px; }
  .dt-dot.bad{ background:#D64545; }
  .dt-dot.good{ background:#3FA46A; }
  .dt-dot.flat{ background:#C4CAD4; }
  .dt-tbl .bad{ color:#B03A2E; }
  .dt-tbl .good{ color:#1F7A3D; }
  .dt-tbl .flat{ color:#98A2B3; }
  .dt-cap{ font-size:11px; color:#98A2B3; margin-top:7px; line-height:1.6; }
  .dt-rail-h{ display:flex; align-items:center; gap:8px; font-size:12.5px;
              font-weight:600; color:var(--v3-ink); margin-bottom:9px; }
  .dt-rail-h .v3-tag{ margin-left:auto; }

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
  /* --exp-h 已废弃：展开区恢复自然高度 */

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

  /* 展开态**不再限高**：异常详情里有图表、证据、候选人表格、状态卡、按钮组，
     300px 的窗口只能看到一两行，用户得在小框里滚动 —— 比不折叠还难用。
     这里恢复成自然高度，由页面主滚动条负责滚动。 */
  [data-testid="stExpander"] details[open] > div,
  [data-testid="stExpander"] details[open] [data-testid="stExpanderDetails"]{
      height: auto !important;
      max-height: none !important;
      overflow: visible !important;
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

  /* ============================================================
     9) 设计系统：应用顶栏 / 页面头 / KPI / 空状态
     ------------------------------------------------------------
     之前每个页面各写各的标题、各写各的指标卡，字号间距全靠当时手调，
     翻页时像换了一个产品。这里统一四个组件，页面只负责填内容。
     ============================================================ */
  /* 应用顶栏：品牌 + 全局上下文（门店/经营日/视角），只出现一次 */
  .app-top{ display:flex; align-items:center; gap:14px; flex-wrap:wrap;
            padding:0 0 12px; border-bottom:1px solid var(--v3-line); margin-bottom:14px; }
  .app-brand{ font-size:16px; font-weight:700; color:var(--v3-ink);
              letter-spacing:-.2px; }
  .app-meta{ margin-left:auto; display:flex; gap:8px; flex-wrap:wrap; }
  .app-chip{ font-size:11.5px; color:#5B6472; background:#fff;
             border:1px solid var(--v3-line); border-radius:999px;
             padding:2px 10px; line-height:1.8; white-space:nowrap; }
  .app-chip b{ color:var(--v3-ink); font-weight:600; }

  /* 页面头：标题 + 一句话说明 + 右侧状态 chips */
  .pg-head{ display:flex; align-items:flex-end; gap:16px; flex-wrap:wrap;
            margin:2px 0 14px; }
  .pg-title{ font-size:20px; font-weight:700; color:var(--v3-ink);
             letter-spacing:-.3px; line-height:1.3; }
  .pg-desc{ font-size:12.5px; color:#7A8494; margin-top:3px; line-height:1.6; }
  .pg-chips{ margin-left:auto; display:flex; gap:8px; flex-wrap:wrap; }
  .pg-chip{ font-size:11.5px; padding:2px 10px; border-radius:999px;
            background:#F4F5F7; color:#5B6472; border:1px solid transparent;
            white-space:nowrap; line-height:1.8; }
  .pg-chip.ok{ background:#E7F6EC; color:#1F7A3D; }
  .pg-chip.warn{ background:#FFF4E5; color:#9A6A16; }
  .pg-chip.bad{ background:#FDECEA; color:#B03A2E; }
  .pg-chip.info{ background:#EAF3FD; color:#1F5FA8; }

  /* KPI 行：值在上、标签在下，等宽网格，窄屏自动折行 */
  .pg-kpis{ display:grid; grid-template-columns:repeat(auto-fit,minmax(150px,1fr));
            gap:10px; margin:0 0 12px; }
  .pg-kpi{ background:#fff; border:1px solid var(--v3-line); border-radius:8px;
           padding:11px 14px; }
  .pg-kpi-v{ font-size:24px; font-weight:700; line-height:1.15; color:var(--v3-ink);
             letter-spacing:-.4px; font-variant-numeric:tabular-nums; }
  .pg-kpi-v.bad{ color:#C0392B; }
  .pg-kpi-v.warn{ color:#B5711E; }
  .pg-kpi-v.ok{ color:#1F7A3D; }
  .pg-kpi-v.info{ color:#1F5FA8; }
  .pg-kpi-v.mute{ color:#98A2B3; }
  .pg-kpi-l{ font-size:12px; color:#5B6472; margin-top:2px; }
  .pg-kpi-s{ font-size:11px; color:#98A2B3; margin-top:4px; line-height:1.5; }

  /* 空状态：一句话说清"为什么空 + 下一步做什么"，不用蓝色 info 条 */
  .pg-empty{ background:#FAFBFC; border:1px dashed #DDE1E6; border-radius:8px;
             padding:20px 18px; text-align:center; }
  .pg-empty-t{ font-size:13px; color:#5B6472; font-weight:600; }
  .pg-empty-h{ font-size:12px; color:#98A2B3; margin-top:5px; line-height:1.6; }

  /* 侧边栏导航：左侧竖排，选中项加一道主色条 */
  [data-testid="stSidebar"] [role="radiogroup"]{ gap:2px; }
  [data-testid="stSidebar"] [role="radiogroup"] label{
      padding:5px 8px; border-radius:6px; }
  [data-testid="stSidebar"] [role="radiogroup"] label:hover{ background:#F4F6F9; }
  [data-testid="stSidebar"] [role="radiogroup"] label:has(input:checked){
      background:#EEF4FD; }
  [data-testid="stSidebar"] [role="radiogroup"] label:has(input:checked) p{
      color:#1F5FA8; font-weight:600; }
  /* 导航不该有单选圆点：竖排菜单里那一列空心圈只会让人以为在做选择题。
     圆圈是 label 里第一个内层 div，直接隐藏，保留文字与图标。 */
  [data-testid="stSidebar"] [data-testid="stRadioOption"] > div > div:first-child{
      display:none !important; }
  [data-testid="stSidebar"] [data-testid="stRadioOption"] p{ font-size:13.5px; }
  /* 分段控件选中态：新版 Streamlit 把底色刷成近黑 #1A2433，
     但标签文字仍是灰的 —— 深底灰字几乎看不清。统一成品牌蓝 + 白字。
     排除 role=switch，否则会把开关也涂成蓝块。 */
  button[aria-checked="true"]:not([role="switch"]){
      background:var(--v3-blue) !important; border-color:var(--v3-blue) !important; }
  button[aria-checked="true"]:not([role="switch"]) *{ color:#FFFFFF !important; }

  /* 侧栏分隔线：全局把 hr 压到 0.38rem 是为了 Tab 内紧凑，
     但导航上下需要呼吸，否则第一项会顶着一条线 */
  [data-testid="stSidebar"] [data-testid="stDivider"]{ margin: 10px 0 !important; }

  /* ---------- 每周复盘：周会一页纸 ---------- */
  .wk-hero{ background:#F7F9FC; border:1px solid #E3E8EF; border-left:4px solid #1F5FA8;
            border-radius:10px; padding:14px 18px 12px; }
  .wk-lead{ font-size:14.5px; line-height:1.9; color:#1B2430; }
  .wk-lead b{ font-weight:700; }
  .wk-chips{ display:flex; flex-wrap:wrap; gap:8px; margin-top:10px; }
  .wk-chip{ font-size:11.5px; padding:2px 10px; border-radius:999px;
            background:#EEF4FD; color:#1F5FA8; }
  .wk-chip.bad{ background:#FDECEA; color:#B42318; }
  .wk-chip.good{ background:#E9F5EE; color:#1F7A3D; }
  .wk-chip.mute{ background:#EEF0F3; color:#5B6472; }
  .wk-panel{ border:1px solid #E3E8EF; border-radius:10px; padding:14px 16px 12px; }
  .wk-grid{ display:grid; grid-template-columns: 1.05fr 1fr; gap:26px; }
  .wk-h{ display:flex; justify-content:space-between; align-items:baseline;
         font-size:12.5px; font-weight:600; color:#1B2430; margin-bottom:10px; }
  .wk-h span{ font-weight:400; font-size:11.5px; color:#98A2B3; }
  .wk-days{ display:flex; align-items:flex-end; gap:8px; height:112px; }
  .wk-dcol{ flex:1; display:flex; flex-direction:column; justify-content:flex-end;
            align-items:center; gap:4px; min-width:0; }
  .wk-dval{ font-size:11px; color:#5B6472; font-variant-numeric:tabular-nums; }
  .wk-dbar{ width:100%; max-width:30px; border-radius:4px 4px 0 0;
            background:#E5EAF3; min-height:2px; }
  .wk-dbar.has{ background:#4B7BE5; }
  .wk-dbar.hot{ background:#C0392B; }
  .wk-dlab{ font-size:10.5px; color:#98A2B3; }
  .wk-type{ display:flex; align-items:center; gap:8px; margin-bottom:9px;
            font-size:12.5px; color:#374151; }
  .wk-tname{ width:74px; flex:none; text-align:right; white-space:nowrap;
             overflow:hidden; text-overflow:ellipsis; }
  .wk-ttrack{ flex:1; height:8px; border-radius:4px; background:#F2F4F7; overflow:hidden; }
  .wk-tfill{ display:block; height:100%; border-radius:4px; background:#4B7BE5; }
  .wk-tfill.hot{ background:#C0392B; }
  .wk-tnum{ width:16px; flex:none; color:#5B6472; font-variant-numeric:tabular-nums; }
  .wk-ttag{ flex:none; font-size:10px; padding:0 5px; border-radius:4px;
            background:#FDECEA; color:#B42318; }
  .wk-rowline{ display:flex; align-items:center; gap:8px; }
  .wk-sev{ width:8px; height:8px; border-radius:50%; flex:none; }
  .wk-sev.h{ background:#C0392B; }
  .wk-sev.m{ background:#D99A1F; }
  .wk-sev.l{ background:#7E9CC9; }
  .wk-rtype{ font-size:13px; font-weight:600; color:#1B2430; }
  .wk-rmeta{ font-size:11.5px; color:#98A2B3; margin-left:7px; }
  .wk-rstat{ margin-left:auto; font-size:11.5px; color:#5B6472; padding-left:10px; }
  .wk-empty{ font-size:12px; color:#98A2B3; padding:6px 0; }

  /* ---------- 详情结论卡：归因一句话 + 关键数字同卡（Sentry issue header 做法） ---------- */
  .dt-figs{ display:flex; flex-wrap:wrap; gap:8px 24px; margin-top:10px;
            padding-top:9px; border-top:1px dashed #EAECF0; align-items:baseline; }
  .dt-figs > span{ display:inline-flex; align-items:baseline; gap:6px; }
  .dt-figs em{ font-style:normal; font-size:11px; color:#98A2B3; }
  .dt-figs b{ font-size:15px; font-weight:600; color:var(--v3-ink);
              font-variant-numeric:tabular-nums; }
  .dt-figs b.big{ font-size:21px; letter-spacing:-.3px; }
  .dt-figs b.neg{ color:#C0392B; }
  .dt-figs-note{ margin-top:6px; font-size:11.5px; color:var(--muted-foreground);
                 line-height:1.6; }

  /* ---------- 详情页 Apple 风格：去边框、留白、单一蓝色（参考 apple.com 设计 token） ---------- */
  .dt-stat{ background:transparent !important; border:none !important;
            border-bottom:1px solid #d2d2d7 !important; border-radius:0 !important;
            border-left:none !important; padding:2px 0 14px !important; }
  .dt-stat.warn, .dt-stat.over, .dt-stat.doing, .dt-stat.done{
            background:transparent !important; border:none !important;
            border-bottom:1px solid #d2d2d7 !important; border-left:none !important; }
  .dt-stat-wait{ font-size:20px; font-weight:600; letter-spacing:-.02em; }
  .dt-stat-chip.over{ background:#fff2f0; border:none; color:#d70015; border-radius:999px; }
  .dt-stat-chip.ok{ background:#eef7ee; border:none; color:#248a3d; border-radius:999px; }
  .dt-stat-chip.idle{ background:#f5f5f7; border:none; color:#6e6e73; border-radius:999px; }
  .dt-stat-chip.mute{ background:#f5f5f7; border:none; color:#6e6e73; border-radius:999px; }
  .dt-verdict{ background:transparent !important; border:none !important;
               border-left:none !important; border-radius:0 !important; padding:0 !important; }
  .dt-v-plain{ font-size:25px; line-height:1.34; font-weight:600;
               letter-spacing:-.02em; color:#1d1d1f; }
  .dt-v-label{ display:block; font-size:12px; color:#6e6e73; margin:0 0 9px 0;
               letter-spacing:.02em; font-weight:400; }
  .dt-figs{ display:flex; flex-wrap:wrap; gap:16px 44px; margin-top:22px;
            padding-top:18px; border-top:1px solid #d2d2d7; align-items:flex-start; }
  .dt-figs > span{ display:flex; flex-direction:column; gap:4px; }
  .dt-figs em{ font-style:normal; font-size:12px; color:#6e6e73; }
  .dt-figs b{ font-size:20px; font-weight:600; letter-spacing:-.02em;
              color:#1d1d1f; font-variant-numeric:tabular-nums; }
  .dt-figs b.big{ font-size:34px; line-height:1.05; letter-spacing:-.03em; }
  .dt-figs b.neg{ color:#d70015; }
  .dt-figs-note{ margin-top:12px; font-size:12px; color:#6e6e73; line-height:1.6; }
  .dt-trend{ margin-top:12px; font-size:12px; color:#6e6e73; line-height:1.7; }
  .dt-trend b{ color:#1d1d1f; font-weight:600; margin-right:6px; }
  .dt-lab{ font-size:12px; color:#6e6e73; margin:28px 0 4px; line-height:1.5; }
  .dt-lab em{ font-style:normal; color:#86868b; margin-left:8px; }
  .dt-adv{ margin-top:2px; }
  .dt-adv-i{ display:flex; gap:14px; padding:12px 0; align-items:flex-start; }
  .dt-adv-i + .dt-adv-i{ border-top:1px solid #f0f0f0; }
  .dt-adv-n{ flex:none; width:22px; font-size:12px; color:#86868b; padding-top:3px;
             font-variant-numeric:tabular-nums; }
  .dt-adv-t{ flex:1; font-size:14px; line-height:1.65; color:#1d1d1f; }
  .dt-adv-i.first .dt-adv-t{ font-weight:600; }
  .dt-adv-r{ flex:none; width:106px; text-align:right; font-size:12px; color:#6e6e73;
             padding-top:3px; }
  .dt-rail-h{ font-size:12px; color:#6e6e73; font-weight:500; margin-bottom:4px; }
  .dt-duties{ margin:2px 0 12px; }
  .dt-duty{ font-size:12px; color:#6e6e73; line-height:1.6; margin-bottom:8px; }
  .dt-duty b{ display:block; color:#1d1d1f; font-weight:600; font-size:12px; }
  .dt-sec-apple{ font-size:12px; color:#6e6e73; margin:0 0 2px; }
  /* 处置栏按钮：全圆角胶囊，只有主操作是蓝色（Apple pill） */
  [class*="st-key-dt_prim_"] button{ border-radius:999px !important;
      background:#0066cc !important; border:1px solid #0066cc !important;
      color:#fff !important; min-height:40px; font-weight:500 !important; }
  [class*="st-key-dt_sec_"] button{ border-radius:999px !important;
      background:#e8e8ed !important; border:1px solid #e8e8ed !important;
      color:#1d1d1f !important; min-height:40px; font-weight:500 !important; }
  [class*="st-key-dt_link_"] button{ background:transparent !important;
      border:none !important; color:#0066cc !important; padding-left:0 !important;
      justify-content:flex-start !important; font-weight:400 !important; }

  /* ==================================================================
     全站 Apple 风格统一
     --------------------------------------------------------------
     参考 apple.com 设计 token：白/浅灰双画布、#1d1d1f 墨色、#6e6e73 次级灰、
     唯一交互蓝 #0066cc、hairline #d2d2d7/#e8e8ed；卡片无边框靠留白分组，
     按钮全圆角胶囊，Tabs 用细下划线、展开条只留细分隔线（去除装饰性边框）。
     ================================================================== */
  :root{
    --v3-bg:#f5f5f7; --v3-card:#ffffff; --v3-ink:#1d1d1f; --v3-sub:#6e6e73;
    --v3-line:#e8e8ed; --v3-red:#d70015; --v3-orange:#b25000; --v3-blue:#0066cc;
    --v3-green:#248a3d; --v3-purple:#5e5ce6; --v3-gray:#86868b; --v3-radius:14px;
  }
  .stApp{ background:var(--v3-bg) !important; color:var(--v3-ink) !important; }
  .block-container{ max-width:1120px !important; padding-top:1.5rem !important; }
  h2{ font-weight:600 !important; letter-spacing:-.01em; }
  h3,h4{ font-weight:600 !important; }

  /* 卡片容器：去边框，白底圆角 */
  [data-testid="stVerticalBlockBorderWrapper"]{
    border:none !important; border-radius:16px !important;
    background:#ffffff !important;
  }
  .metric-card{ border:none !important; border-radius:16px !important;
                background:#fff !important; box-shadow:none !important; }
  .metric-value{ font-weight:600 !important; letter-spacing:-.02em; color:#1d1d1f !important; }
  .metric-label{ color:#6e6e73 !important; font-weight:500 !important; }
  .metric-sub{ color:#86868b !important; }

  /* 页头 */
  .pg-head{ margin-bottom:4px !important; }
  .pg-title{ font-size:24px !important; font-weight:600 !important;
             letter-spacing:-.02em; color:#1d1d1f !important; }
  .pg-desc{ color:#6e6e73 !important; font-size:13px !important; line-height:1.65 !important; }
  .pg-chip{ background:#f5f5f7 !important; color:#6e6e73 !important; }
  .pg-chip.ok{ background:#eaf5ec !important; color:#248a3d !important; }
  .pg-chip.warn{ background:#fff4e5 !important; color:#b25000 !important; }
  .pg-chip.bad{ background:#ffefed !important; color:#d70015 !important; }
  .pg-chip.info{ background:#eaf3ff !important; color:#0066cc !important; }

  /* KPI 卡：白底无边框，数字收紧 */
  .pg-kpi{ background:#fff !important; border:none !important;
           border-radius:16px !important; padding:16px 18px !important; }
  .pg-kpi-v{ font-weight:600 !important; letter-spacing:-.02em !important; color:#1d1d1f !important; }
  .pg-kpi-l{ color:#6e6e73 !important; }
  .pg-kpi-s{ color:#86868b !important; }

  /* 空状态 */
  .pg-empty{ background:transparent !important; border:1px dashed #d2d2d7 !important;
             border-radius:14px !important; }
  .pg-empty-t{ color:#1d1d1f !important; font-weight:600 !important; }
  .pg-empty-h{ color:#6e6e73 !important; }

  /* 按钮统一胶囊：次按钮浅灰、主按钮唯一蓝 */
  .stButton>button, .stDownloadButton>button, .stFormSubmitButton>button{
    border-radius:999px !important; border:1px solid #e8e8ed !important;
    background:#e8e8ed !important; color:#1d1d1f !important;
    font-weight:500 !important; min-height:38px; padding:7px 16px !important;
  }
  .stButton>button:hover, .stDownloadButton>button:hover, .stFormSubmitButton>button:hover{
    background:#dcdce1 !important; border-color:#dcdce1 !important; color:#1d1d1f !important;
  }
  .stButton>button[kind="primary"], .stDownloadButton>button[kind="primary"],
  .stFormSubmitButton>button[kind="primary"],
  .stButton>button[data-testid="stBaseButton-primary"],
  .stFormSubmitButton>button[data-testid="stBaseButton-primaryFormSubmit"]{
    background:#0066cc !important; border-color:#0066cc !important; color:#fff !important;
  }
  .stButton>button[kind="primary"]:hover, .stFormSubmitButton>button[kind="primary"]:hover{
    background:#0071e3 !important; border-color:#0071e3 !important;
  }
  .stButton>button[kind="tertiary"], .stButton>button[data-testid="stBaseButton-tertiary"]{
    background:transparent !important; border:none !important; color:#0066cc !important;
  }
  [data-testid="stSidebar"] .stButton > button{
    border-radius:999px !important; background:#f5f5f7 !important;
    border:none !important; color:#1d1d1f !important;
  }
  [data-testid="stSidebar"] .stButton > button:hover{ background:#e8e8ed !important; }
  [data-testid="stSidebar"] [data-testid="stBaseButton-primary"]{
    background:#0066cc !important; color:#fff !important;
  }

  /* 输入类：圆角 12、白底细边 */
  .stTextInput input, .stTextArea textarea, .stNumberInput input, .stDateInput input{
    border-radius:12px !important; background:#fff !important;
  }
  .stTextInput>div>div, .stTextArea>div>div, .stSelectbox>div>div,
  .stMultiSelect>div>div, .stDateInput>div>div{
    border-radius:12px !important; border-color:#d2d2d7 !important; background:#fff !important;
  }

  /* Tabs：Apple 细线标签（无底色、墨色激活、2px 下划线） */
  [data-testid="stTabs"] [data-baseweb="tab-list"]{
    gap:26px !important; background:transparent !important;
    border-bottom:1px solid #d2d2d7 !important; padding:0 0 0 2px !important;
  }
  [data-testid="stTabs"] [data-baseweb="tab"]{
    background:transparent !important; border:none !important;
    padding:4px 0 10px !important; font-size:13.5px !important;
    font-weight:500 !important; color:#6e6e73 !important;
  }
  [data-testid="stTabs"] [data-baseweb="tab"][aria-selected="true"]{
    color:#1d1d1f !important; font-weight:600 !important;
  }
  [data-testid="stTabs"] [data-baseweb="tab-highlight"]{
    background:#1d1d1f !important; height:2px !important;
  }
  [data-testid="stTabs"] [data-baseweb="tab-border"]{ display:none !important; }

  /* 展开条：去掉盒子和粗边，只剩细分隔线 */
  [data-testid="stExpander"] details{
    border:none !important; border-top:1px solid #e8e8ed !important;
    border-radius:0 !important; background:transparent !important;
  }
  [data-testid="stExpander"] summary{
    font-size:12.5px !important; color:#6e6e73 !important; font-weight:500 !important;
  }
  [data-testid="stExpander"] summary:hover{ color:#1d1d1f !important; }

  /* 表格与提示条 */
  [data-testid="stDataFrame"]{ border:none !important; border-radius:12px !important; }
  .v3-tip{ background:#f5f5f7 !important; border:none !important; color:#1d1d1f !important;
           border-radius:12px !important; }
  .v3-tip.warn{ background:#fff7ec !important; color:#7a4a00 !important; }
  .v3-chip{ background:#eaf3ff; border:none; color:#0b3d7a; border-radius:12px; }
  .v3-ai{ background:#f4f2ff; border:none; color:#3b2f8f; border-radius:12px; }

  [data-testid="stSidebar"]{ background:#ffffff !important; border-right:1px solid #e8e8ed !important; }

  /* 每周复盘：白卡 + 单一蓝强调 */
  .wk-hero{ background:#ffffff !important; border:none !important; border-left:none !important;
            border-radius:16px !important; padding:20px 22px 16px !important; }
  .wk-lead{ font-size:16px !important; line-height:1.75 !important; color:#1d1d1f !important;
            font-weight:500; letter-spacing:-.01em; }
  .wk-lead b{ font-weight:600 !important; color:#1d1d1f !important; }
  .wk-chip{ background:#f5f5f7 !important; color:#6e6e73 !important; }
  .wk-chip.bad{ background:#ffefed !important; color:#d70015 !important; }
  .wk-chip.good{ background:#eaf5ec !important; color:#248a3d !important; }
  .wk-panel{ border:none !important; background:#ffffff !important;
             border-radius:16px !important; padding:18px 20px 16px !important; }
  .wk-h{ font-weight:600 !important; color:#1d1d1f !important; }
  .wk-dbar{ background:#e8e8ed !important; }
  .wk-dbar.has{ background:#0066cc !important; }
  .wk-dbar.hot{ background:#d70015 !important; }
  .wk-ttrack{ background:#f0f0f2 !important; }
  .wk-tfill{ background:#0066cc !important; }
  .wk-tfill.hot{ background:#d70015 !important; }
  .wk-rtype{ font-weight:600 !important; color:#1d1d1f !important; }
  .wk-sev.h{ background:#d70015 !important; }
  .wk-sev.m{ background:#b25000 !important; }
  .wk-sev.l{ background:#86868b !important; }


  /* 详情处置栏胶囊（在全站按钮规则之后重申，确保不被覆盖） */
  [class*="st-key-dt_prim_"] button{ background:#0066cc !important; border-color:#0066cc !important;
      color:#fff !important; border-radius:999px !important; }
  [class*="st-key-dt_sec_"] button{ background:#e8e8ed !important; border-color:#e8e8ed !important;
      color:#1d1d1f !important; border-radius:999px !important; }


  /* ---------- 全站收尾：导航/提示/分节标题再统一成 Apple 中性风 ---------- */
  [data-testid="stSidebar"] [role="radiogroup"] label{
      padding:7px 10px !important; border-radius:10px !important;
  }
  [data-testid="stSidebar"] [role="radiogroup"] label:hover{ background:#f5f5f7 !important; }
  [data-testid="stSidebar"] [role="radiogroup"] label:has(input:checked){
      background:#e8e8ed !important;
  }
  [data-testid="stSidebar"] [role="radiogroup"] label:has(input:checked) p{
      color:#1d1d1f !important; font-weight:600 !important;
  }
  [data-testid="stAlert"], [data-testid="stAlert"] > div{
      border:none !important; border-radius:12px !important;
  }
  .dt-sec2{ color:#6e6e73 !important; font-weight:600 !important;
            font-size:12px !important; letter-spacing:.02em; }
  .dt-sec2 em{ color:#86868b !important; }

"""

def inject() -> None:
    st.markdown(f"<style>{CSS}</style>", unsafe_allow_html=True)
