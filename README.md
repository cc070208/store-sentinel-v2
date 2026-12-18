# 门店经营异常哨兵 v2

Streamlit 前端 + FastAPI 后端 + SQLite 单库。前端零计算，所有指标与归因由后端返回。

## 一键启动

双击 **`一键启动.bat`**（查依赖 → 起后端 8000 → 起前端 8501 → 开浏览器）。

手动：
```bash
python -m uvicorn backend.main:app --host 127.0.0.1 --port 8000
python -m streamlit run frontend/app.py --server.port 8501
```
访问 <http://127.0.0.1:8501> ｜ 接口文档 <http://127.0.0.1:8000/docs>

## 身份与权限

身份走请求头 `X-User-Email`，前端在侧边栏「当前身份」切换（**演示用**）。
真实部署时这个头由反向代理（oauth2-proxy / Cloudflare Access）注入，界面上不该有这个下拉。

| 账号 | 角色 | 能看的门店 |
|---|---|---|
| `hq@local` | 总部 | 全部 7 家 |
| `region@local` | 区域经理 | 全部 |
| `audit@local` | 审计 | 全部 |
| `s01@local` | S01 店长 | 仅 S01 |
| `s03@local` | S03 店长 | 仅 S03 |

越权访问门店库返回 **403**（不是空数据，否则会被误读成"这家店没问题"）；未登记邮箱 **401**。
人员维护在 `dim_employee` 表；上线时换成 SSO/HR 同步。

## 阈值怎么改

**不允许直接改**，走审批：

1. 「系统配置 → ① 阈值参数」选作用范围（本店覆盖 / 全局默认），改数值，点「提交变更」
2. 到「人审表 → ③ 待审批的阈值变更」点「批准」
3. 批准那一刻才写进 `dim_param` 并清缓存

店长只能提交本店覆盖，不能改全局默认。同一参数同时只允许一张待审单（重复提交返回 409）。

可调 7 个参数：预警线（倍波动）、严重线（倍波动）、到店率下限、交付周期上限、投诉件数预警概率、最少有效单量、对比天数。

> 当前 `S01` 有一条已生效的覆盖：`z_warn = 3.2`（全局仍 3.0），可作为"门店覆盖"的示例。

## 数据上传

「系统配置 → ③ 数据上传」选表 → 传 CSV → 按主键 **upsert**（新增/更新，不删除）。

| 表 | 必需列 |
|---|---|
| 门店日报 | 门店编号, 日期, 到店客户数, 新增预约数, 成交率, 缺货型号数, 平均等待时长_分钟 |
| 预约到店 | 预约编号, 门店编号, 日期, 状态, 确认方式 |
| 交付周期 | 验配编号, 门店编号, 评估日期, 交付日期, 周期_天, 状态, 产品类型 |
| 投诉 | 投诉编号, 门店编号, 日期, 类型, 状态, 处理天数, 关联验配编号, 解决日期 |
| 排班 | 门店编号, 日期, 验配师编号, 岗位, 资质等级, 是否可独立验配, 班次, 司龄_月, 在岗状态 |

约定：成交率填小数（0.45），日期 `YYYY-MM-DD`。缺列直接 422 并列出缺哪几列；
店长上传别店数据 403。每次上传写 `t_upload_log`。

## 接入大模型

「系统配置 → ④ AI 引擎」填服务商 / Base URL / 模型 / API Key → 保存 → 测试连接。
启用后 `anomaly_detail` 的归因先走模型，失败自动退回规则引擎（页面不受影响）。

- 只有**总部**能改配置（其他角色 403），Key 在接口里只回显掩码
- 多人部署**不要**用界面存 Key：设环境变量 `SENTINEL_LLM_KEY`，优先级高于库
- 支持任何 OpenAI 兼容端点（DeepSeek / Qwen / Kimi / Ollama / vLLM）

## 目录

```
sentinel-v2/
├── 一键启动.bat
├── requirements.txt
├── .env / .env.example    后端地址、库路径、CORS 白名单
├── backend/main.py        20+ 接口：看板/异常/周报/规则/人审/参数/上传/LLM
├── shared/
│   ├── database.py        引擎 + WAL/同步级别/外键 + 补列迁移 + 身份播种
│   └── models.py          业务 5 表 + 报警/处置/规则/参数/经验/审批/员工/模型/上传
├── engine/                计算引擎（旧版原样搬来，公式未改）
│   ├── agent_logic.py     指标、四条规则、归因、指派打分
│   ├── stat_thresholds.py 稳健 z / Poisson 上尾
│   ├── llm_provider.py    模型接入（OpenAI 兼容）
│   ├── health.py / privacy.py
├── frontend/
│   ├── app.py             9 个页签
│   ├── api_client.py      唯一 HTTP 入口（缓存 + 容错 + 身份头）
│   ├── ui_theme.py        581 行 CSS（旧版原样）
│   └── ui_components.py   指标卡等组件（旧版原样）
├── data/sentinel.db
└── migrate_business.py    重建数据用
```

## 数据

| 表 | 行数 |
|---|---|
| 门店日报 | 210 |
| 预约到店 | 5178 |
| 交付 | 606 |
| 投诉 | 86 |
| 排班 | 992 |

经营日 **2026-09-25 ~ 2026-10-24**，默认落在最后一天。

## 口径

- 比率型指标：当日值 vs **过去 N 天中位数**（波动尺度 1.4826×MAD，不含当日）
- 预警线 3.0 倍波动、严重线 4.0 倍波动（可按店覆盖）
- 投诉件数走 Poisson 上尾（α=0.01，Bonferroni 校正）

## 已知边界

- **身份可伪造**：头是前端填的，演示环境可任意切；接反向代理后才是真边界
- **Agent 对话未接**：页签在，右栏是真实数据，中栏需要另起 runtime
- **飞书未接**：OA 回传页只做文案预览
- **WAL 附属文件**：备份要连 `-wal` / `-shm` 一起拷，或先 `PRAGMA wal_checkpoint(TRUNCATE)`

## 开发与发布流程

```
改代码 → git commit → git push origin main
                      ├─ CI（.github/workflows/ci.yml）：语法 / 导入 / 接口契约 / 配置解析 / 密钥检查
                      └─ Deploy（deploy.yml）：DEPLOY_ENABLED=true 时才连服务器重启
```

本地这三步固定为：

```bash
git add -A
git commit -m "fix: 说明改了什么"
git push origin main
```

CI 大约 1–2 分钟。它做的事比"能编译"多一点：

- 后端 30 条路由里 **14 个关键接口**必须存在（改名会让前端整页白屏）
- `deploy/streamlit/config.toml` 必须仍然 `enableCORS=false` 且只监听 `127.0.0.1`
- 仓库里不能出现 `.db` / `.env` / `llm_config.json`（否则部署会覆盖生产数据）

任一项不过，Deploy 不会执行。

## 生产部署

上线相关配置都在 `deploy/`，操作手册见 `deploy/README.md`：

| 模块 | 文件 |
|---|---|
| 服务守护（Linux systemd / Windows NSSM） | `deploy/linux/*.service`、`deploy/windows/install-services.ps1` |
| Streamlit 反向代理适配 | `deploy/streamlit/config.toml`（复制到 `.streamlit/`） |
| Cloudflare Tunnel | `deploy/cloudflared/config.yml` |
| 推代码即更新 | `.github/workflows/deploy.yml` + `deploy/*/restart*` |

⚠️ 上线前必读：`deploy/README.md` 第六节——关掉 CORS/XSRF 后，公网入口必须挂
Cloudflare Access，否则等于把后台公开。
