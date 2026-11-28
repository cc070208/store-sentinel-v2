# 部署与上线手册

面向「内网试点 → 单机生产 → 服务化」三个阶段。每一步都能停，停了也不影响演示。

---

## 一、两种启动方式

### 本地开发（Windows 桌面版）

```bash
python bootstrap.py          # 会自动找带依赖的解释器、避开被占端口
python bootstrap.py --check  # 只体检不启动
```

> 注意：系统默认的 `python` 可能没装 pandas/streamlit。
> 本项目实测可用的解释器是 `~/.workbuddy-ai/binaries/python/envs/default/Scripts/python.exe`，
> `bootstrap.py` 会自动挑它。

### 容器（推荐用于试点与上线）

```bash
cd deploy
cp .env.example .env        # 填 LLM Key、飞书 Webhook
mkdir -p certs
openssl req -x509 -nodes -days 365 -newkey rsa:2048 \
  -keyout certs/privkey.pem -out certs/fullchain.pem \
  -subj "/CN=sentinel.local"
docker compose up -d --build
docker compose ps           # 两个服务都应 healthy
```

访问 `https://<服务器IP>/`。自签证书浏览器会拦一次，点「继续访问」即可；
正式环境换成企业证书，把 `certs/` 里两个文件替换掉，`docker compose restart nginx`。

---

## 二、上线前检查清单

| 检查项 | 通过标准 | 怎么验 |
|---|---|---|
| 健康端点 | 返回 `ok` | `curl -k https://host/_stcore/health` |
| 交互有效 | 点表格能选中、按钮有反应 | 手动点一遍 |
| 数据库落盘 | `fact_disposition` 行数 > 0 | 指派一条异常后查库 |
| 刷新不丢 | 刷新浏览器状态仍在 | F5 两次 |
| 上传上限 | 200MB 的 xlsx 能传 | 传一份大的排班表 |
| 模型连通 | 页面显示「真实模型」徽标，不是「规则兜底」 | 看异常详情的引擎标签 |
| Key 不落盘 | 容器里 `grep -r "sk-" /app` 无结果 | 执行一次 |
| 人名不外泄 | 非店长角色看不到人名 | 切角色验证 |
| 出站白名单 | 只有飞书域名可出 | 防火墙 / 安全组规则 |
| 备份可恢复 | 能从 `.bak` 还原出 24 张表 | 每周演练一次 |

---

## 三、备份与恢复

SQLite 在 WAL 模式下**不能直接 `cp` 数据库文件**（会漏掉 `-wal` 里未合并的数据）。
用官方备份命令，它是一致性快照：

```bash
docker compose exec sentinel python -c "
import sqlite3
src = sqlite3.connect('/app/data/sentinel.db')
dst = sqlite3.connect('/app/data/backup_$(date +%Y%m%d).db')
src.backup(dst); dst.close(); src.close()
print('done')
"
```

建议挂一个每日 cron：

```cron
0 2 * * * cd /opt/sentinel/deploy && docker compose exec -T sentinel python -c "..." && \
  find /opt/sentinel/data -name 'backup_*.db' -mtime +30 -delete
```

恢复：停容器 → 把备份文件改名成 `sentinel.db` 放回 `data/` → 删掉同目录 `-wal`/`-shm`
→ 启动。**先备份现场再恢复**，别原地覆盖。

---

## 四、什么时候该切 Postgres

触发条件（满足任意一条就该切）：

- 同时在线店长 > 30 人，且开始出现 `database is locked`
- 需要多实例（K8s / 双机热备）—— SQLite 是单写，撑不住
- 门店数 > 200，`fact_anomaly` 单表超过千万行

切换成本很低，因为所有 SQL 都收口在 `sentinel_db.py`：

1. `pip install psycopg[binary]`
2. 改 `_connect()` 返回 psycopg 连接，`row_factory` 换成 `dict_row`
3. `sql/schema.sql` 里几处 SQLite 专有写法要换算：
   - `INTEGER PRIMARY KEY AUTOINCREMENT` → `BIGSERIAL PRIMARY KEY`
   - `INSERT OR IGNORE` → `INSERT ... ON CONFLICT DO NOTHING`
   - 中文列名要加双引号：`"门店编号"`
   - 布尔用 `BOOLEAN` 而非 `INTEGER`
4. `PRAGMA` 三行删掉，换成 `statement_timeout`

业务代码（`app.py` / `feedback.py` / `agent_logic.py`）**一行都不用改**。

---

## 五、飞书回传怎么配

1. 打开目标群 → 群设置 → 群机器人 → 添加机器人 → **自定义机器人**
2. 复制 Webhook 地址，填进 `.env` 的 `SENTINEL_FEISHU_WEBHOOK`
3. 安全设置选「签名校验」，密钥填 `SENTINEL_FEISHU_SECRET`
   （比选「自定义关键词」安全：关键词容易被内容绕过）
4. 重启：`docker compose up -d`
5. 在页面点「推送到飞书」，看群消息是否到位；失败会写 `fact_push_log`，`status=failed` 可重试

只做「处理结果推群」一个动作，跑通两周再扩「创建待办」。
创建待办需要企业自建应用 + `im:message` 权限审核，周期 3–5 个工作日，不要一上来就做。

---

## 六、常见故障对照

| 现象 | 原因 | 处理 |
|---|---|---|
| 页面能开，但点什么都没反应 | nginx 没转发 WebSocket | 检查 `proxy_set_header Upgrade/Connection` 两行 |
| 白屏 / 400 Bad Request | XSRF 校验失败 | 确认 `X-Forwarded-Proto` 有传；或临时 `--server.enableXsrfProtection=false` 定位 |
| 上传大文件报错 | 两处限制之一没过 | nginx `client_max_body_size` + Streamlit `maxUploadSize` 都要 ≥ 业务值 |
| 模型归因返回空 | nginx 默认 60s 超时掐断 | `proxy_read_timeout 3600s` |
| `database is locked` | 并发写超 SQLite 承载 | 见第四节，切 Postgres |
| 日期差 8 小时 | 容器 TZ 是 UTC | `TZ=Asia/Singapore` 必须在镜像和 compose 都设 |
| 刷新后状态丢失 | 还没接 `fact_ui_state` | 属第二批改造，见下节 |

---

## 七、第二批接入点（已完成）

以下改造已落地并自检（`test_ui.py` 33 项通过）：

| 位置 | 现状 |
|---|---|
| `append_log()` | 先写库 `fact_disposition`，再写 CSV（CSV 保留为导出与兜底）；任一成功即返回 True |
| `load_dispositions_from_log()` | 优先读库回放；库空且 CSV 有内容时自动搬一次（打标记，不重复搬） |
| `load_ui_state()` / `save_ui_state()` | 库优先；库里没有业务键时把 json 回填一次再返回合并结果 |
| 异常清单 | 默认 4 列（编号/问题/严重度/状态），可切完整视图；按严重度排序 |
| 处置面板 | 新增反馈（四选一 + 理由）、追问（五段上下文）、飞书回传（预览/实发） |
| 侧边栏 | 新增角色选择；店长锁本店，区域经理可切店，审计只看工号 |
| 页面底部 | 新增「每周复盘」：处置效率、误报率、阈值建议、待审经验、审批记录、回传记录 |

库故障时的行为：`DB_READY=False` → 全部回退到 CSV/json 旧路径，页面照常可用，
只在相关入口显示「数据层未就绪」提示。**任何一次库异常都不应该让页面白屏。**

