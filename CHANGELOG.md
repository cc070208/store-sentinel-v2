# 变更记录

记录每个阶段做了什么、为什么这么改。给接手的人看，也给自己复盘。

## 2026-11-27 · 测试数据集与服务器 Key 运维

**可复现的测试数据集**（`testset/`）

- `gen_testset.py`：21 天 × 7 店 × 5 张表，种子固定，同一条命令两次生成完全一致
- 7 个剧本各占一家店：触达失效 / 供应链缺货 / 售后响应失效 / 到店体验差 /
  新人手法不熟练 / 缺货→延迟→客诉因果链 / 健康对照
- `--check` 用 engine 直接预演，不碰数据库就能看到会触发哪几条、归因是什么
- `import_testset.py`：走 API（与店长上传同一条链路）或 `--direct` 直连；
  导入后自动调 `/api/anomalies` 逐店核对规则编号
- `--close-stale`：把测试期之前的未结投诉结转，否则 10 月挂着的单到 12 月
  会以 50 天滞留多报一条 R-03，把剧本盖住
- `bad/`：缺列、空文件、越权门店、脏数值、非法日期五个样例，用于演示上传校验

**服务器 Key 存放**（`deploy/README.md` 一·五）

- 三条路径的优先级与适用场景（进程环境变量 > `.env` > 网页数据库）
- 标准四步：写入 → 验证 `source=env / locked=true` → 真连通测试 → 轮换
- 泄露应急五步、六个易踩的坑（shell 历史、CRLF、644、未重启、unit 重复定义、镜像打包）

## 2026-11-26 · 部署与协作基建

**生产部署四件套**（`deploy/`）

- systemd 双单元：`Restart=always` 崩溃自愈、`WantedBy` 开机自启、日志追加到 `logs/*.log`
- NSSM 安装脚本：Windows 下注册两个服务，`DependOnService` 保证先起后端
- Streamlit 生产配置：关 CORS / XSRF（反向代理必需），只监听 127.0.0.1
- cloudflared Named Tunnel 模板：`app→8501`、`api→8000`、末尾 404 兜底

**推代码即更新**

- `.github/workflows/deploy.yml`：push main → SSH → `git reset --hard` → 依赖变了才装 → 重启 → 健康检查
- 总开关 `DEPLOY_ENABLED`：未配置服务器前不触发，避免每次 push 都留失败记录

**CI 护栏**（`.github/workflows/ci.yml`）

- 语法编译、导入冒烟、**14 个关键接口**契约检查
- 校验 Streamlit 配置仍满足反向代理要求
- 校验仓库不含 `.db` / `.env` / `llm_config.json`

**入仓时的三个坑**

- `.gitignore` 原本为空 → 数据库进仓库会让 `git reset --hard` 每次回滚生产数据
- `.gitattributes` 钉死换行 → 否则 Windows 提交的 `restart.sh` 到 Linux 报 `bad interpreter`
- 推送通道双保险：`origin` 走 deploy key（SSH），`https` 作为备用远端

---

## 2026-11-26 · 并发与一致性

- **并发测试**：20 并发写全部 200（最长 471ms），SQLite 未锁死
- **修 ①**：完成/忽略时处理人取页面快照，改派后会写错人 → 改为服务端最新值
- **修 ②**：加乐观锁 `expected_status`。关键点是不能"先查后写"（两个会话会同时通过），
  必须用 `UPDATE ... WHERE status=expected` 原子条件更新，`rowcount=0` 判冲突
- **实测**：同一瞬间一个点完成、一个点撤销 → 一胜一 409，落败方看到黄色提示并自动刷新

## 2026-11-26 · 详情面板还原

- 解除展开区 300px 限高（改回 `max-height:none`，走页面主滚动条）
- 补回 7 个区块：触发依据 / 基线折线图 / 归因 / AI 建议 / 技术细节 / 候选人表格 / 状态卡 / 操作组 / 底部功能栏
- **修**：折线图永远空白 —— `metric_key` 返回中文而映射表只有英文键，静默 return
- **修**：X 轴乱序 —— `sort=None` 让 Vega 按字典序排，改成显式日期顺序

## 2026-11-26 · 前后端分离

- 后端 15 个接口接管全部计算，公式一行未改（复用 `engine/agent_logic.py`）
- 前端只保留 `requests`，删除 pandas / sqlite3 / agent_logic 引用
- CSS 与指标卡组件从旧文件**原样抽取**，保证版式一致

## 更早

- 单文件 Streamlit 版本（9 个页签、四项指标、四条规则、分库、角色权限、飞书推送）
- Agent 内核（工具层 + 执行循环 + CLI）、工作台三栏
- 反馈 → 经验 → 阈值建议的学习闭环
