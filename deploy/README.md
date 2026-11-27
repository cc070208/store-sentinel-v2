# 生产部署手册（Streamlit + FastAPI + SQLite）

四件事：**服务守护 → 反向代理适配 → 隧道穿透 → 推代码即更新**。

所有配置文件都在本目录，服务器上直接拷用。

```
deploy/
├── linux/
│   ├── sentinel-api.service        systemd 单元（FastAPI :8000）
│   ├── sentinel-web.service        systemd 单元（Streamlit :8501）
│   ├── restart.sh                  重启 + 健康检查（Actions 调用）
│   ├── set_llm_key.sh              一键设置/清除 API Key（自动重启服务）
│   ├── logrotate-sentinel          日志切割
│   └── sudoers-sentinel            只允许重启这两个服务的 sudo 规则
├── windows/
│   ├── install-services.ps1        NSSM 注册两个服务
│   ├── restart-services.ps1        重启 + 健康检查
│   └── deploy.ps1                  git 拉取 + 重启（Actions 调用）
├── streamlit/config.toml           生产版 Streamlit 配置
└── cloudflared/config.yml          Named Tunnel 配置模板
```

---

## 0. 首次部署（每台机器只做一次）

### 0.0 一条命令搞定（推荐）

```bash
# 在服务器上以 root 执行
curl -fsSL https://raw.githubusercontent.com/cc070208/store-sentinel-v2/main/deploy/linux/bootstrap-server.sh -o /tmp/bs.sh
sudo bash /tmp/bs.sh
```

脚本会：装系统依赖 → 建 `sentinel` 账号 → 克隆仓库 → 建 venv 装依赖 → 生成 `.env` →
装 Streamlit 生产配置 → 注册并启动两个 systemd 服务 → 健康检查。

> 私有仓库需要先在该账号下配好 Deploy Key，否则克隆这步会失败（脚本会提示）。

跑完后只剩两件事：编辑 `.env`、把种子库 `scp` 到 `data/`。下面是手工步骤，供排查用。

### 0.1 目录与账号

```bash
# Linux
sudo useradd -r -m -s /bin/bash sentinel
sudo mkdir -p /opt/sentinel-v2 && sudo chown sentinel:sentinel /opt/sentinel-v2
sudo -u sentinel git clone https://github.com/cc070208/store-sentinel-v2.git /opt/sentinel-v2
```

> 仓库是私有的，服务器上克隆时用 **Deploy Key**（只读）或带 `repo` 权限的 Token。
> 用 Token 的写法：`git clone https://<用户名>:<TOKEN>@github.com/cc070208/store-sentinel-v2.git`
> —— Token 会落在 `.git/config` 里，克隆完记得 `git remote set-url origin https://github.com/...` 洗掉。

> Windows：目录用 `C:\sentinel-v2`，服务用 NSSM 跑，见模块 1。

### 0.2 依赖与配置

```bash
cd /opt/sentinel-v2
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt

mkdir -p logs data
cp .env.example .env
vi .env
```

生产 `.env`：

```ini
DATABASE_URL=sqlite:///./data/sentinel.db
API_BASE=http://127.0.0.1:8000
ALLOWED_ORIGINS=https://app.你的域名.com,https://api.你的域名.com
DEMO_EMAIL=hq@local
SENTINEL_LLM_KEY=            # 留空则用网页保存的 Key；两边都没有才走规则引擎
SENTINEL_FEISHU_WEBHOOK=
```

### 0.3 初始化数据库（只做一次）

数据库**不进 git**（`.gitignore` 已排除 `data/*.db`），否则每次部署 `git reset --hard` 都会把生产数据回滚掉。

```bash
# 从你本地机器推一份初始库上去
scp data/sentinel.db deploy@服务器:/opt/sentinel-v2/data/
```

之后数据只由页面/接口写入，部署不再碰它。建议再加一条每日备份 cron：

```bash
# crontab -e（用 sentinel 用户）
0 2 * * * sqlite3 /opt/sentinel-v2/data/sentinel.db ".backup '/opt/sentinel-v2/data/backup-$(date +\%F).db'" && find /opt/sentinel-v2/data -name 'backup-*.db' -mtime +14 -delete
```

---

## 模块 1：服务守护与日志

### Linux（systemd）

```bash
sudo cp deploy/linux/sentinel-api.service /etc/systemd/system/
sudo cp deploy/linux/sentinel-web.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now sentinel-api sentinel-web

# 看状态与日志
systemctl status sentinel-api --no-pager
journalctl -u sentinel-api -n 50 --no-pager
tail -f /opt/sentinel-v2/logs/api.log
```

已内置：`Restart=always` + `RestartSec=3`（崩溃 3 秒后拉起）、`WantedBy=multi-user.target`（开机自启）、
`StartLimitBurst=20`（1 小时崩 20 次就停手，避免疯狂重启刷盘）、stdout/stderr 追加到 `logs/api.log`、`logs/web.log`。

日志切割：

```bash
sudo cp deploy/linux/logrotate-sentinel /etc/logrotate.d/sentinel
sudo logrotate -d /etc/logrotate.d/sentinel     # 演练，确认路径无误
```

验证崩溃自动重启（这条一定要做）：

```bash
sudo pkill -9 -f "uvicorn backend.main" ; sleep 5 ; systemctl is-active sentinel-api   # 应输出 active
```

### Windows（NSSM）

```powershell
# 1) 装 NSSM（任选其一）
choco install nssm -y
# 或下载 https://nssm.cc/download ，把 win64\nssm.exe 放进 PATH

# 2) 管理员 PowerShell 执行
Set-ExecutionPolicy -Scope Process Bypass -Force
cd C:\sentinel-v2
.\deploy\windows\install-services.ps1
```

脚本做的事：用项目 `.venv` 的 python 注册 `SentinelAPI` / `SentinelWeb` 两个服务，设
`SERVICE_AUTO_START`、`AppExit Default Restart`（崩溃重启）、`AppRestartDelay 3000`、
`DependOnService SentinelAPI`（先起后端）、日志重定向到 `logs\api.log` / `logs\web.log` 并按 20MB 轮转。

```powershell
Get-Service SentinelAPI, SentinelWeb
nssm restart SentinelAPI
Get-Content .\logs\api.log -Tail 50 -Wait

# 卸载
.\deploy\windows\install-services.ps1 -Uninstall
```

---

## 一·五、API Key 存放：三条路径，只选一条

Key 只有三个可能的落点，**优先级从高到低**，同时存在时高优先级生效：

| 路径 | 存在哪 | 谁能改 | 适合 | 代价 |
|---|---|---|---|---|
| ① 进程环境变量 | systemd unit 的 `Environment=` 或容器 env | root | 容器 / K8s / 临时覆盖 | 写进 unit 或 compose 文件，容易被一起提交到 git |
| ② `.env` + `EnvironmentFile`（**生产推荐**） | `/opt/sentinel-v2/.env`，systemd 注入 | root / `sentinel` 用户 | 单机 ECS、多人共用 | 要 SSH；网页 Key 框变只读 |
| ③ 网页配置 | `data/sentinel.db` 的 `t_llm_config` | 总部角色 | 本地开发、内网演示 | 能登管理页的人都能换 Key |

**只要 `.env` 里有 `SENTINEL_LLM_KEY`，网页的 Key 输入框就会禁用**，显示「由服务器运维设置」，
掩码只给尾 4 位。这是刻意的：否则会出现「网页提示保存成功、实际用的还是旧 Key」这种
最难排查的假象。此时网页仍可改服务商、模型、Base URL 和启用开关。

### 标准做法（ECS，4 步）

```bash
# 1. 登录
ssh ubuntu@<公网IP>

# 2. 写入（交互式，输入不回显、不进 shell 历史；内部会 chmod 600 + 重启服务）
cd /opt/sentinel-v2
sudo bash deploy/linux/set_llm_key.sh
#   自动化场景（CI/批量）：echo 'sk-xxx' | sudo bash deploy/linux/set_llm_key.sh --stdin

# 3. 验证（在服务器本机跑，避开 Nginx 口令）
curl -s -H 'X-User-Email: hq@local' http://127.0.0.1:8000/api/llm/config \
  | python3 -m json.tool | grep -E 'source|locked|key_mask|usable'
#   期望：source=env  locked=true  key_mask=…后4位  usable=true

# 4. 真连通测试（会真的发一次请求，产生几厘钱）
curl -s -X POST -H 'X-User-Email: hq@local' http://127.0.0.1:8000/api/llm/test \
  | python3 -m json.tool
```

脚本做三件事：写入 / 收紧权限（`600`，属主 `sentinel:sentinel`）/ 重启 `sentinel-api`。
不需要手工 `daemon-reload`——那只在改 unit 文件时才需要。

### 轮换与撤销

```bash
# 换 Key：把上一步再跑一遍，新值原地替换旧值（不会留下多行）
sudo bash deploy/linux/set_llm_key.sh

# 撤销锁定，改回「网页配置」
sudo bash deploy/linux/set_llm_key.sh --clear
```

轮换不需要停机：脚本 restart 一次，约 3 秒，期间请求会重连。

### Key 泄露了怎么办

1. **先吊销**：到服务商控制台把旧 Key 删除/禁用（不要先改配置，先断掉可用性）。
2. 用 `set_llm_key.sh` 写入新 Key，跑一次 `/api/llm/test`。
3. 查有没有被提交进 git：`git log --all -p -- .env .env.local | grep -i 'sk-'`；
   有的话不只是删文件，要 `git filter-repo` 重写历史并强制推送。
4. 查用量账单，确认泄露窗口内没有异常调用。
5. 查日志有没有明文落盘：`grep -c 'sk-' logs/api.log`（正常应为 0）。

### 六个容易踩的坑

| 坑 | 后果 | 正确做法 |
|---|---|---|
| `export SENTINEL_LLM_KEY=sk-xxx` 再启动 | 明文进 `~/.bash_history`，`ps e` 也能看到 | 只用脚本写 `.env`，或用 `read -s` |
| 用 Windows 记事本改 `.env` | 带 BOM / CRLF，Key 尾部多一个 `\r` → 401，但掩码看着正常 | 用 `set_llm_key.sh` 或 `vi` |
| `.env` 权限 644 | 同机任何用户可读 | 脚本已 `chmod 600`；手工改完自己补一次 |
| 改完 `.env` 不重启 | 环境变量是进程启动时读的，不重启永远用旧值 | 脚本已自动 restart |
| 在 unit 里写 `Environment=SENTINEL_LLM_KEY=...` | 和 `.env` 同名时**后加载的覆盖先加载的**，排查时两处对不上 | 只留一处：优先 `.env` |
| 把 `.env` 打进 Docker 镜像 / compose | 镜像推到仓库 = Key 公开 | 用 `env_file:` 挂载，或运行时注入 |

**迁移机器时**备份三样：`.env`（服务器 Key）、`data/sentinel.db`（网页 Key 与业务数据）、
`data/chroma/`（复盘向量库）。只拷代码不拷这三样，模型会退回规则引擎、历史经验检索会变空。

> 安全提醒：`.env` 已在 `.gitignore` 里；Key 明文只存在于 `.env` 和 `data/sentinel.db`
> 两个受控位置。接口任何角色都只回传尾 4 位掩码，不回传明文。

---

## 模块 2：Streamlit 适配反向代理

```bash
mkdir -p .streamlit
cp deploy/streamlit/config.toml .streamlit/config.toml
# 改一处：把 serverAddress 改成你的前端域名
vi .streamlit/config.toml
```

关键两行与其代价：

| 配置 | 为什么必须关 | 关掉之后靠什么补 |
|---|---|---|
| `enableCORS = false` | 代理后 Origin 是公网域名、Host 是 localhost，自带的跨域校验会误判，**WebSocket 连上就断**（表现：页面能开，一跳转就转圈） | 服务只监听 `127.0.0.1`，公网只能走隧道；入口加 Cloudflare Access |
| `enableXsrfProtection = false` | 代理不透传 Streamlit 的 XSRF cookie，所有写操作 403 | 同上 |

其他生产项：`fileWatcherType = "none"`（不热重载）、`showErrorDetails = false`（不把 Python 堆栈抛给用户）、
`toolbarMode = "minimal"`（隐藏右上角菜单）、`[browser] serverAddress/serverPort` 指到公网域名与 443。

改完必须重启前端才生效：

```bash
sudo systemctl restart sentinel-web
```

---

## 模块 3：Cloudflare Tunnel

### 3.1 安装

```bash
# Linux (Debian/Ubuntu)
curl -L -o cloudflared.deb https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-amd64.deb
sudo dpkg -i cloudflared.deb
```

```powershell
# Windows
winget install --id Cloudflare.cloudflared
```

### 3.2 登录并创建 Named Tunnel

```bash
cloudflared tunnel login                       # 浏览器里选你的域名并授权
cloudflared tunnel create sentinel-v2          # 生成 <TUNNEL_ID>.json 凭据
cloudflared tunnel list                        # 记下 TUNNEL ID
```

### 3.3 绑定域名（DNS 由 Cloudflare 自动建 CNAME）

```bash
cloudflared tunnel route dns sentinel-v2 app.你的域名.com
cloudflared tunnel route dns sentinel-v2 api.你的域名.com
```

### 3.4 写配置

```bash
# Linux
sudo mkdir -p /etc/cloudflared
sudo cp deploy/cloudflared/config.yml /etc/cloudflared/config.yml
sudo cp ~/.cloudflared/<TUNNEL_ID>.json /etc/cloudflared/
sudo vi /etc/cloudflared/config.yml            # 换 TUNNEL ID、凭据路径、域名、logfile

# Windows
copy deploy\cloudflared\config.yml %USERPROFILE%\.cloudflared\config.yml
notepad %USERPROFILE%\.cloudflared\config.yml
```

`config.yml` 核心（完整版见文件）：

```yaml
tunnel: <TUNNEL_ID>
credentials-file: /etc/cloudflared/<TUNNEL_ID>.json

ingress:
  - hostname: app.你的域名.com
    service: http://127.0.0.1:8501
    originRequest:
      connectTimeout: 30s
  - hostname: api.你的域名.com
    service: http://127.0.0.1:8000
  - service: http_status:404
```

### 3.5 先手动跑通，再装成服务

```bash
cloudflared tunnel run sentinel-v2            # 前台跑，看输出有无 404/502
curl -I https://app.你的域名.com               # 另开一个终端验
```

```bash
# 装成开机自启服务
sudo cloudflared service install
sudo systemctl enable --now cloudflared
sudo systemctl status cloudflared --no-pager

# Windows（管理员）
cloudflared service install
Get-Service cloudflared
```

---

## 三·五、临时隧道演示（trycloudflare，无域名）

适合"明天就要演示、没有服务器和域名"的场景。**本机就是服务器**。

```powershell
# 一次性：装 cloudflared
winget install --id Cloudflare.cloudflared
```

然后双击项目根目录的两个脚本：

| 脚本 | 作用 |
|---|---|
| `start_all.bat` | 起 FastAPI(8000) + Streamlit(8501)，并自动写入 `.streamlit/config.toml` |
| `start_tunnel.bat` | 开前端隧道，把 `https://xxx.trycloudflare.com` 打印出来 |
| `start_tunnel.bat api` | 额外开后端隧道（**不建议**，见下） |

### 拿到链接后要改哪些变量？基本不用改

| 变量 | 要不要改 | 原因 |
|---|---|---|
| `API_BASE` | **不改**，保持 `http://127.0.0.1:8000` | Streamlit 是**服务端**调后端，浏览器不碰 8000 |
| `ALLOWED_ORIGINS` | **不改** | CORS 只对"浏览器直接调 API"生效，本架构没有这种调用 |
| `TRUST_CLOUDFLARE_ACCESS` | **保持 false** | 临时隧道没有 Cloudflare Access，不存在可信身份头 |
| `.streamlit/config.toml` | 不用手改 | `start_all.bat` 会从 `deploy/streamlit/` 复制 |

**为什么不需要开后端隧道**：页面里每次数据请求，都是 Streamlit 进程在本机用
`requests` 调 `127.0.0.1:8000`，浏览器只连 8501。多暴露 8000 等于多一个没鉴权的入口。

### 这种模式的安全边界（必须知道）

- 地址**任何人拿到就能打开页面**，没有登录
- 侧边栏能切身份，因此**能切到总部看全部门店** —— 演示可以，别拿真实数据对外
- 演示结束关掉 `cloudflared` 窗口，链接立即失效

要做到"必须登录才能看"，只有两条路：正式域名 + Cloudflare Access
（`TRUST_CLOUDFLARE_ACCESS=true`），或加一层应用内口令（约 30 行，需要可加）。

---

## 模块 4：GitHub Actions 推代码即更新

### 4.1 生成部署专用 SSH 密钥

```bash
ssh-keygen -t ed25519 -C "gha-deploy" -f ~/.ssh/gha_deploy -N ""
# 公钥放到服务器
ssh-copy-id -i ~/.ssh/gha_deploy.pub deploy@服务器
# 私钥内容粘到 GitHub Secrets（下一步）
cat ~/.ssh/gha_deploy
```

### 4.2 GitHub 仓库配置

`Settings → Secrets and variables → Actions`

| 类型 | 名称 | 值 |
|---|---|---|
| Secret | `DEPLOY_HOST` | 服务器 IP / 域名 |
| Secret | `DEPLOY_USER` | `deploy` |
| Secret | `DEPLOY_SSH_KEY` | 上面那份**私钥**全文 |
| Secret | `DEPLOY_PORT` | 22（非默认端口才要） |
| Secret | `DEPLOY_PATH` | `/opt/sentinel-v2` 或 `C:\sentinel-v2` |
| Secret | `APP_HOSTNAME` | `app.你的域名.com` |
| Variable | `DEPLOY_TARGET` | `linux` 或 `windows` |
| Variable | `DEPLOY_ENABLED` | 先留空；服务器配好后再设成 `true` |

> `DEPLOY_ENABLED` 是总开关。没配好 Secrets 之前保持为空，push 不会触发部署，
> 也就不会每次都留一条红色的失败记录；服务器就绪后改成 `true` 即生效。

### 4.3 让部署账号只能重启这两个服务

```bash
sudo visudo -f /etc/sudoers.d/sentinel-deploy
# 内容见 deploy/linux/sudoers-sentinel，只授权 restart/status 这两条
sudo visudo -c -f /etc/sudoers.d/sentinel-deploy
```

### 4.4 工作流

`.github/workflows/deploy.yml` 已就位，流程：

```
push main → SSH 登录 → git fetch + reset --hard origin/main
         → requirements.txt 变了才 pip install
         → shared/ 或 migrate_business.py 变了才跑迁移（幂等）
         → bash deploy/linux/restart.sh
         → 轮询 /health 与 /_stcore/health，任一超时则整个 Action 失败
```

> **多人指派上线时的额外一步**：`shared/models.py` 新增了 `dim_staff`（工号→姓名）。
> 建表由启动时的 `create_all` 自动完成，但姓名要靠
> `python migrate_staff_names.py` 回填，否则指派列表只会显示 `S01-T05`。
> 该脚本幂等（只补空缺、不覆盖人工改过的姓名），可以随每次部署顺手跑。

Windows 目标把仓库变量 `DEPLOY_TARGET` 设成 `windows`，会改走
`deploy\windows\deploy.ps1`（同样的拉取 + 重启 + 健康检查）。

推一次就能验：

```bash
git add . && git commit -m "chore: deploy config" && git push origin main
# GitHub → Actions 里看 "Deploy to production" 是否绿
```

---

## 五、上线验收清单

| # | 检查 | 命令 / 期望 |
|---|---|---|
| 1 | 服务常驻 | `systemctl is-enabled sentinel-api sentinel-web` → `enabled` |
| 2 | 崩溃自愈 | `pkill -9 -f uvicorn` 后 5 秒 `systemctl is-active` → `active` |
| 3 | 后端起得来 | `curl -s localhost:8000/health` → `{"status":"ok",...}` |
| 4 | 前端起得来 | `curl -s localhost:8501/_stcore/health` → `ok` |
| 5 | 日志在写 | `tail -f logs/api.log`，访问一次页面有记录 |
| 6 | 隧道通 | `curl -I https://app.你的域名.com` → 200 |
| 7 | **WebSocket 不断** | 浏览器打开页面，连点 3 个页签、展开异常详情，观察是否转圈/掉线 |
| 8 | 推代码即更新 | push 一次 → Actions 绿 → 页面里看到新文案 |
| 9 | 重启不丢数据 | 重启后在页面上能看到刚才的处置记录 |
| 10 | 备份可恢复 | `ls data/backup-*.db` 有当日文件 |

---

## 六、必须知道的安全前提

这套部署把 **CORS 与 XSRF 防护关掉了**，取而代之的安全边界必须是：

1. **服务只监听 127.0.0.1**（配置里已设），公网只能经隧道进来；
2. **两个域名都挂 Cloudflare Access**：

```
Zero Trust → Access → Applications → Add
  · app.你的域名.com  → Policy: Allow, Emails = 团队邮箱列表
  · api.你的域名.com  → 同一策略（或只允许固定 IP）
```

3. 后端目前的身份取自请求头 `X-User-Email`，**这是前端可伪造的**。在挂上 Access 之前，
   它只适合内网/演示；挂了 Access 之后建议改成信任
   `Cf-Access-Authenticated-User-Email`（Cloudflare 注入、外部无法伪造），
   这段改动约 20 行，需要时我可以直接做。

一句话：**不挂 Access 就上线，等于把后台公开在公网上。**

---

## 七、回滚

```bash
cd /opt/sentinel-v2
git log --oneline -5
git reset --hard <上一个正常的 SHA>
bash deploy/linux/restart.sh
```

数据库回滚另算：从 `data/backup-*.db` 拷回（先停服务）。

```bash
sudo systemctl stop sentinel-web sentinel-api
cp data/backup-2026-11-26.db data/sentinel.db
rm -f data/sentinel.db-wal data/sentinel.db-shm
sudo systemctl start sentinel-api sentinel-web
```
