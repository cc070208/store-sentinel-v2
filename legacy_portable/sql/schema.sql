-- ============================================================
-- 门店经营异常哨兵 · SQLite 结构
-- 设计原则：
--   1) 业务明细表沿用上传 CSV 的**原始中文列名**，引擎（agent_logic）零改动可读
--   2) 闭环表（异常/反馈/工单/审批/推送）按方案书口径设计，英文列名 + 中文注释
--   3) 规则、例外、指标全部是**数据行**而不是代码 —— 换门店/换规则只改表
-- ============================================================
PRAGMA foreign_keys = ON;

-- ---------- 维度 ----------
CREATE TABLE IF NOT EXISTS dim_store (
  store_id    TEXT PRIMARY KEY,
  name        TEXT,
  region      TEXT,
  timezone    TEXT DEFAULT 'Asia/Singapore',
  opened_at   TEXT,                     -- 开业日期：新店基线不足的判定依据（EX-05）
  active      INTEGER DEFAULT 1
);

CREATE TABLE IF NOT EXISTS dim_employee (
  emp_id       TEXT PRIMARY KEY,
  name         TEXT,
  store_id     TEXT REFERENCES dim_store(store_id),
  role         TEXT,                    -- 店长/听力师/验配师/客服
  level        TEXT,                    -- 高级/中级/初级
  tenure_month REAL,
  can_verify   INTEGER DEFAULT 0        -- 是否可独立验配
);

CREATE TABLE IF NOT EXISTS dim_metric (
  metric_key   TEXT PRIMARY KEY,        -- 引擎口径键，如 arrival_rate
  label_cn     TEXT NOT NULL,           -- 店长语言，如「到店客户占比」
  unit         TEXT,                    -- pct / day / count
  better       TEXT,                    -- up=越高越好 / down=越低越好
  formula      TEXT,                    -- 口径说明，前端「字段为什么这么算」直接用
  source_table TEXT
);

-- ---------- 业务明细 ----------
-- 注意：5 张 f_* 表**不在公共库**。分库后它们各自住在 data/stores/<门店>.db，
-- 建表语句见 sentinel_db.STORE_SCHEMA。这里刻意不建，
-- 避免公共库出现"空业务表"，让人误以为数据丢了。

-- ---------- 规则与例外（配置化） ----------
CREATE TABLE IF NOT EXISTS dim_rule (
  rule_code     TEXT PRIMARY KEY,       -- R-01...
  name          TEXT NOT NULL,
  metric_key    TEXT REFERENCES dim_metric(metric_key),
  expr          TEXT NOT NULL,          -- 人可读：value < baseline * 0.7
  threshold     REAL,                   -- 阈值参数（0.7 / 3 / 2 / 300）
  extra_json    TEXT,                   -- 附加条件（+3 件、单数≥2…）
  severity_map  TEXT,                   -- 高/中/低 判定口径
  version       TEXT DEFAULT 'v2.2',
  active        INTEGER DEFAULT 1
);

CREATE TABLE IF NOT EXISTS rule_version (
  version       TEXT PRIMARY KEY,       -- v2.2 / v2.3.1
  changed_by    TEXT,
  basis         TEXT,                   -- 依据哪周误判率
  note          TEXT,
  rules_json    TEXT,                   -- 本次变更涉及哪些规则与旧值
  status        TEXT DEFAULT 'pending', -- pending/active/rolled_back
  effective_from TEXT,
  created_at    TEXT
);

CREATE TABLE IF NOT EXISTS dim_exception (
  ex_code    TEXT PRIMARY KEY,          -- EX-01...
  name       TEXT NOT NULL,
  condition  TEXT,                      -- 人可读条件
  action     TEXT,                      -- 命中后做什么（不推送/降级/待补数）
  active     INTEGER DEFAULT 1
);

-- ---------- 异常事实 ----------
CREATE TABLE IF NOT EXISTS fact_anomaly (
  anomaly_id   TEXT PRIMARY KEY,        -- ANM-20261031-S01-01
  store_id     TEXT REFERENCES dim_store(store_id),
  biz_date     TEXT NOT NULL,
  rule_code    TEXT REFERENCES dim_rule(rule_code),
  metric_key   TEXT,
  value        REAL, baseline REAL, delta_pct REAL,
  severity     TEXT,                    -- 高/中/低
  status       TEXT DEFAULT '待处理',   -- 待处理/已指派/已完成/已忽略
  owner_emp_id TEXT,
  cause        TEXT,                    -- AI 归因
  confidence   REAL,
  evidence_json TEXT, suggestion_json TEXT,
  need_data    INTEGER DEFAULT 0,       -- 数据待补
  created_at   TEXT
);
CREATE INDEX IF NOT EXISTS idx_anom_store_date ON fact_anomaly(store_id, biz_date);
CREATE INDEX IF NOT EXISTS idx_anom_rule ON fact_anomaly(rule_code);
CREATE INDEX IF NOT EXISTS idx_anom_status ON fact_anomaly(status);

-- 被例外拦下的记录：没报警也要有记录
CREATE TABLE IF NOT EXISTS fact_anomaly_suppressed (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  store_id   TEXT, biz_date TEXT, metric_key TEXT,
  value      REAL, ex_code TEXT REFERENCES dim_exception(ex_code),
  note       TEXT
);

CREATE TABLE IF NOT EXISTS fact_exception_hit (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  anomaly_id TEXT, ex_code TEXT, note TEXT, hit_at TEXT
);

-- ---------- 反馈与学习 ----------
CREATE TABLE IF NOT EXISTS fact_feedback (
  feedback_id   INTEGER PRIMARY KEY AUTOINCREMENT,
  anomaly_id    TEXT NOT NULL,
  ai_suggestion TEXT NOT NULL,          -- 快照：事后审计看到的是当时那条
  decision      TEXT NOT NULL CHECK (decision IN ('adopt','partial','reject','false_alarm')),
  reason        TEXT,
  decided_at    TEXT DEFAULT CURRENT_TIMESTAMP,
  employee_id   TEXT NOT NULL,
  ai_answer_feedback TEXT               -- 有帮助 / 没说到点上
);
CREATE INDEX IF NOT EXISTS idx_fb_anomaly ON fact_feedback(anomaly_id);
CREATE INDEX IF NOT EXISTS idx_fb_decision ON fact_feedback(decision);

CREATE TABLE IF NOT EXISTS fact_ask_log (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  anomaly_id TEXT, question TEXT, answer TEXT,
  cited_fields TEXT,                   -- 引用到的字段名（防幻觉审计）
  created_at TEXT
);

CREATE TABLE IF NOT EXISTS fact_experience (
  exp_id     INTEGER PRIMARY KEY AUTOINCREMENT,
  text       TEXT NOT NULL,            -- 一句话经验，注入追问上下文第 5 段
  source     TEXT,                     -- 来自哪条反馈
  scope      TEXT DEFAULT 'global',    -- global / store:S01
  status     TEXT DEFAULT 'pending',   -- pending/active
  created_at TEXT
);

-- ---------- 待办与审批 ----------
CREATE TABLE IF NOT EXISTS fact_ticket (
  ticket_id  TEXT PRIMARY KEY,         -- TK-30
  anomaly_id TEXT, fields TEXT, owner TEXT,
  status     TEXT DEFAULT '待补',      -- 待补/已补齐
  created_at TEXT, closed_at TEXT
);

CREATE TABLE IF NOT EXISTS fact_approval (
  approval_id TEXT PRIMARY KEY,
  rules       TEXT, note TEXT, version TEXT,
  status      TEXT DEFAULT '已提交',
  submitted_by TEXT, submitted_at TEXT
);

CREATE TABLE IF NOT EXISTS fact_push_log (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  anomaly_id TEXT, channel TEXT DEFAULT 'feishu',
  payload_json TEXT, status TEXT, retry INTEGER DEFAULT 0,
  msg        TEXT, created_at TEXT
);

CREATE TABLE IF NOT EXISTS audit_log (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  actor TEXT, action TEXT, target TEXT,
  before_json TEXT, after_json TEXT, at TEXT
);

-- ---------- 视图：周报直接用 ----------
CREATE VIEW IF NOT EXISTS v_weekly_false_alarm AS
SELECT a.rule_code,
       COUNT(*)                                                   AS feedback_cnt,
       SUM(CASE WHEN f.decision='false_alarm' THEN 1 ELSE 0 END)  AS miss_cnt,
       ROUND(1.0*SUM(CASE WHEN f.decision='false_alarm' THEN 1 ELSE 0 END)
             / COUNT(*), 3)                                       AS miss_rate
FROM fact_feedback f
LEFT JOIN fact_anomaly a ON a.anomaly_id = f.anomaly_id
GROUP BY a.rule_code;

CREATE VIEW IF NOT EXISTS v_anomaly_open AS
SELECT * FROM fact_anomaly WHERE status IN ('待处理','已指派');
