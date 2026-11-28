-- ============================================================
-- schema_v4.sql —— 建议新增的结构（**尚未自动执行**）
-- ------------------------------------------------------------
-- 这个文件不是 init_db 的一部分。原因：它包含 ALTER TABLE，
-- 在已有库上跑需要先备份；而原型阶段每次启动都自动建表，
-- 自动跑 DDL 迁移是很危险的默认行为。
--
-- 应用方式（手工，一次）：
--     sqlite3 data/sentinel.db < sql/schema_v4.sql
-- 或先 dry-run：
--     sqlite3 data/sentinel.db ".schema fact_feedback"
--
-- 里面三件事，按优先级排：
--   1. fact_* 补 store_id 真列（把"必须记得 JOIN"变成"表里就有"）
--   2. fact_metric_daily 指标日快照（让"当时的基线是多少"可追溯）
--   3. 常用查询索引
-- ============================================================

-- ------------------------------------------------------------
-- 1. 门店外键：把隔离责任从"每条 SQL 都要记得 JOIN"降到"表结构自带"
-- ------------------------------------------------------------
-- 现状（v3.x）：fact_feedback / fact_push_log / fact_ask_log 只存 anomaly_id，
-- 要按门店过滤必须 JOIN fact_anomaly。这能work，但有一个隐患 ——
-- 新增一个查询的人只要忘了 JOIN，就是一次静默越权（页面不报错，只是多几行）。
--
-- 补列之后：
--   · 查询可以直接 WHERE store_id=?
--   · 索引 idx_fb_store 让"查某店最近 30 条反馈"从全表扫变成范围扫
--   · 写入时由代码带上（见下方注释），历史数据用 backfill 补齐
ALTER TABLE fact_feedback ADD COLUMN store_id TEXT;
ALTER TABLE fact_push_log ADD COLUMN store_id TEXT;
ALTER TABLE fact_ask_log  ADD COLUMN store_id TEXT;

-- 历史数据回填：anomaly_id → fact_anomaly.store_id
UPDATE fact_feedback SET store_id = (
  SELECT a.store_id FROM fact_anomaly a WHERE a.anomaly_id = fact_feedback.anomaly_id
) WHERE store_id IS NULL;

UPDATE fact_push_log SET store_id = (
  SELECT a.store_id FROM fact_anomaly a WHERE a.anomaly_id = fact_push_log.anomaly_id
) WHERE store_id IS NULL;

UPDATE fact_ask_log SET store_id = (
  SELECT a.store_id FROM fact_anomaly a WHERE a.anomaly_id = fact_ask_log.anomaly_id
) WHERE store_id IS NULL;

CREATE INDEX IF NOT EXISTS idx_fb_store   ON fact_feedback(store_id, decided_at);
CREATE INDEX IF NOT EXISTS idx_push_store ON fact_push_log(store_id, created_at);
CREATE INDEX IF NOT EXISTS idx_ask_store  ON fact_ask_log(store_id, created_at);

-- 写入侧需要同步（否则新数据 store_id 一直是 NULL）：
--   feedback.submit_feedback()  INSERT ... store_id=?
--   sentinel_db.log_push()        INSERT ... store_id=?
-- 这是本次只加列、不改写入代码的原因：两边必须同时改，
-- 只改一半会造成"新数据查不到、老数据查得到"的更隐蔽的错。

-- ------------------------------------------------------------
-- 2. 指标日快照：回答"当时用的基线是多少"
-- ------------------------------------------------------------
-- 现在的基线是**每次请求即时算出来的**（滚动窗口 + 中位数 + MAD），不落库。
-- 好处是永远与最新数据一致；坏处是三个月后有人问
-- "10 月 24 日为什么报了这一条"，你只能拿今天的数据重算一遍 ——
-- 而重算用的是**今天的**窗口，基线早就不是当时那个数了。
--
-- 所以快照要存的是"判定当时看到的一切"：值、基线、σ、z、窗口起止。
-- 它不是缓存（缓存可以随便删），是审计凭证（不能被覆盖）。
CREATE TABLE IF NOT EXISTS fact_metric_daily (
  store_id      TEXT NOT NULL,
  biz_date      TEXT NOT NULL,             -- YYYY-MM-DD
  metric_key    TEXT NOT NULL,             -- 到店率 / 交付周期 / 投诉滞留 / 投诉件数
  value         REAL,                      -- 当日值
  baseline      REAL,                      -- 基线中心（比率/天数型=中位数；计数型=均值 λ）
  baseline_std  REAL,                      -- 波动尺度（1.4826×MAD 或二项/泊松理论值）
  z             REAL,                      -- 偏离多少个 σ
  denom         INTEGER,                   -- 比率型的分母（有效预约数）
  baseline_days INTEGER,                   -- 基线实际用了几天
  baseline_from TEXT,                      -- 窗口起点（含）
  baseline_to   TEXT,                      -- 窗口终点（不含当日）
  rule_version  TEXT,                      -- 判定时的算法版本（见 rule_version 表）
  created_at    TEXT DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY (store_id, biz_date, metric_key)
);
CREATE INDEX IF NOT EXISTS idx_metric_date ON fact_metric_daily(biz_date);

-- ------------------------------------------------------------
-- 3. 阈值参数的默认行（rule_config.py 会用 INSERT 兜底，这里只是让新库一次到位）
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS dim_param (
  param_key   TEXT PRIMARY KEY,
  param_value REAL NOT NULL,
  unit        TEXT,
  updated_at  TEXT,
  updated_by  TEXT
);
INSERT OR IGNORE INTO dim_param(param_key, param_value, unit) VALUES
  ('z_warn',        3.0,    'σ'),
  ('z_critical',    4.0,    'σ'),
  ('arrival_floor', 0.55,   '× 基线'),
  ('cycle_floor',   5.0,    '天'),
  ('count_alpha',   0.01,   'α'),
  ('min_denom',     10.0,   '单');

-- ------------------------------------------------------------
-- 4. 保留策略（问题 2 的执行侧，见 retention.py）
-- ------------------------------------------------------------
-- 事实层 f_* / 档案层 fact_anomaly·disposition·feedback：永久
-- 日志层：fact_ask_log 90 天 / fact_push_log 180 天 / audit_log 730 天
-- 这些数字写在 retention.POLICY 里，不写进 SQL —— 策略要能改，
-- 而 DDL 一旦执行就很难回滚。
