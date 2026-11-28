# 门店经营异常哨兵 Agent · 运行说明

> 给拿到压缩包的人看。按「最快上手」3 步就能看到界面。
> 包内 `README.md` 是开发文档（架构、指标口径、测试），运行不必读。

---

## 一、最快上手（Windows）

1. **完整解压**整个 `store_sentinel_agent` 文件夹到一个普通目录
   （建议 `D:\store_sentinel_agent`，**不要只挑几个文件复制**）。
2. **双击 `RUN.bat`**（或 `启动.bat`）。
3. 首次运行会自动检查环境、装依赖、启动服务；浏览器打开 `http://localhost:8501`。

**关闭那个黑色命令行窗口 = 停止服务。**

---

## 二、运行前提

| 项目 | 要求 |
| --- | --- |
| 操作系统 | Windows 10/11（也有 macOS / Linux 脚本 `run.sh`） |
| Python | **3.10 ~ 3.13**（3.9 不行：代码用了 `str \| None` 类型标注） |
| 网络 | **仅首次需要**，装 5 个 Python 包（约 40–80 MB） |
| 权限 | 普通用户即可，不需要管理员 |

没装 Python：`RUN.bat` 会提示，`启动.bat` 可引导下载 Python 3.12；
也可自行安装（<https://www.python.org/downloads/>，勾选 **Add python.exe to PATH**），装完重新双击。

首次运行会自动：校验代码完整性 → 装依赖（清华镜像失败自动切官方源）→ 校验 5 张数据表
→ 写入 Streamlit 跳过引导的配置 → 启动。

> 依赖：`streamlit>=1.45`、`pandas>=2.0`、`numpy>=1.24`、`altair>=5.0`、`openpyxl>=3.1`。
> 不需要任何大模型 SDK。

---

## 三、包里有什么

```
store_sentinel_agent/
├── RUN.bat / 启动.bat        Windows 一键启动
├── run.sh                   macOS / Linux 一键启动
├── HOW_TO_RUN.md            本文件
├── bootstrap.py             环境自检 + 装依赖 + 启动
├── requirements.txt         5 个运行依赖
├── app.py                   Streamlit 主界面
├── agent_logic.py           指标计算与异常判定
├── sentinel_db.py           数据层（分库路由 / 权限 / 事务）
├── migrate_to_stores.py     单库 → 分库迁移工具（本包已迁移完，一般不用跑）
├── health.py / rule_config.py / ...   业务模块
├── .streamlit/config.toml   主题、上传大小、关闭 magic
├── data/
│   ├── sentinel.db          公共库：门店清单、参数、审批、审计、界面状态
│   ├── stores/              门店库：一家店一个文件
│   │   ├── S01.db           该店 5 张业务表（日报/预约/交付/投诉/排班）
│   │   └── ... S02/S03/S05/S06/S07/S09.db
│   └── *.csv                首次播种用的样例数据
├── uploads/                 上传落盘目录
├── sql/                     建表语句（库损坏时自动重建）
├── llm_config.json          模型账号（api_key 默认为空）
├── test_*.py                回归测试
└── README.md                开发文档
```

**数据自包含**：7 个门店库已带好演示数据（日报 210 / 预约 5178 / 交付 606 / 投诉 86 / 排班 992 行），
公共库带处置记录与规则配置，解压即用。全部为模拟数据，**不含真实客户信息与任何密钥**。

---

## 四、分库与权限（本版本的重点）

### 数据按门店物理分库
- 每家店一个 `data/stores/<门店>.db`，只装该店的 5 张业务表；
- 上传 CSV 时按「门店编号」**自动拆分**到对应库，一份文件含多家店也没问题；
- 公共库 `data/sentinel.db` 只放门店清单、参数、审批、审计、界面状态。

### 查看权限
| 角色 | 可访问 |
| --- | --- |
| 店长（默认） | 仅本店库 |
| 区域经理 / 审计 / 总部 | 全部门店库 |

侧边栏「切换门店 / 角色 / 日期」切换角色。**默认是店长，所以只看到一家店**，
这不是数据丢失；切成区域经理即可看全部。越权的库在数据层直接拒绝打开。

### 从零开始 / 重置数据
- 清空某店业务数据：系统设置 → ① 数据接入与体检 → 「清空业务表并重新播种」（按当前门店）；
- 彻底重置：关闭服务，删除 `data/stores/` 整个目录，重启后按 `data/*.csv` 重新播种；
- 删除 `data/sentinel.db` 会连同处置记录、参数、界面状态一起重置。

---

## 五、飞书推送（可选）

系统设置 → ② AI 引擎配置 → ⑤ 通知与集成：

1. 飞书群 → 设置 → 群机器人 → 添加「自定义机器人」，复制 Webhook；
2. 粘贴到「飞书机器人 Webhook」，若该机器人开了**签名校验**，把密钥填到「加签密钥」；
3. 点「保存」，再点「**测试连接**」——会真的往群里发一条消息，成功/失败原因直接显示。

未配置也能正常使用：点「推送到飞书」只写一条 `skipped` 记录，不丢单、不报错。
部署环境可用 `SENTINEL_FEISHU_WEBHOOK` / `SENTINEL_FEISHU_SECRET` 环境变量统一配置（优先级高于界面）。

---

## 六、其他启动方式

```bat
python bootstrap.py --check                     :: 只体检
python -m pip install -r requirements.txt      :: 手动装依赖
python -m streamlit run app.py --server.port 8501
python bootstrap.py --port 8600                :: 8501 被占用
```

macOS / Linux：`bash run.sh`。Docker 部署见 `deploy/README.md`。

---

## 七、常见问题

| 现象 | 处理 |
| --- | --- |
| 双击后窗口一闪而过 | 地址栏输入 `cmd` 回车，手动跑 `RUN.bat` 看报错 |
| `ModuleNotFoundError` | `python -m pip install -r requirements.txt` |
| 装依赖超时 | 换源 `-i https://pypi.tuna.tsinghua.edu.cn/simple` |
| 端口 8501 被占用 | 启动器自动顺延；或 `python bootstrap.py --port 8600` |
| 页面空白 / 转圈 | 命令行看是否有 `stException`；跑 `python bootstrap.py --check` |
| 只看到一家门店 | 正常：当前角色是店长。切「区域经理」看全部 |
| 上传后别的店数据没变 | 正常：分库隔离，只写该店库；跨店请用区域/总部视角 |
| 上传 .xlsx 报错 | `python -m pip install openpyxl` |
| 提示「代码文件不完整」 | 重新完整解压，不要只挑文件 |
| 杀毒软件拦截 | 纯 Python 源码、无可执行文件，加白名单即可 |

**自检（可选）**：
- `python test_ui.py` → 期望 `通过 77 项，失败 0 项`
- `python test_split_db.py` → 期望 `通过 23 项，失败 0 项`（分库与权限）
- `python test_data_layer.py` / `test_isolation.py` / `test_lifecycle.py` / `test_store_config.py`

---

## 八、免责说明

内部演示/评审用的本地工具，默认只监听 `127.0.0.1`，不对外暴露经营数据。
多人访问或上云前，请按 `deploy/README.md` 配置反向代理与访问控制。
