-- ============================================================
-- 门店经营异常哨兵 · 工作台扩展表
-- 与 schema.sql 一起执行；schema.sql 负责 21 张业务/闭环表，
-- 这里补 Streamlit 工作台从「CSV + json 文件」搬到库里的那部分。
-- 全部 IF NOT EXISTS，可反复执行。
-- ============================================================

-- ---------- 处置留痕：替代 disposition_log.csv ----------
-- 为什么单独一张表而不是塞 audit_log：
--   处置要能**回放**出状态机（待处理→已指派→已完成/退回），
--   字段是强结构的（状态前/状态后/岗位/耗时），不是自由审计文本。
CREATE TABLE IF NOT EXISTS fact_disposition (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  anomaly_id    TEXT NOT NULL,
  store_id      TEXT,
  biz_date      TEXT,
  rule_name     TEXT,                    -- 到店异常 / 交付超时 / 投诉滞留 / 投诉激增
  action        TEXT NOT NULL,           -- 指派 / 确认完成 / 未完成退回 / 忽略误判 / 撤销
  status_before TEXT,
  status_after  TEXT,
  owner_emp_id  TEXT,                    -- 被指派人的工号（库里只存工号，人名由角色层决定要不要还原）
  owner_role    TEXT,
  ai_suggested  TEXT,                    -- 当时的系统建议快照（事后审计看的是当时那条）
  adopted       TEXT,                    -- 是 / 部分 / 否
  reason        TEXT,
  elapsed_min   INTEGER,                 -- 从指派到闭环的分钟数
  actor_emp_id  TEXT,                    -- 操作者（店长本人工号）
  at            TEXT NOT NULL            -- 'YYYY-MM-DD HH:MM:SS'
);
CREATE INDEX IF NOT EXISTS idx_disp_anomaly ON fact_disposition(anomaly_id);
CREATE INDEX IF NOT EXISTS idx_disp_store   ON fact_disposition(store_id, biz_date);

-- ---------- 界面状态：替代 ui_state.json ----------
-- 只放「刷新后要恢复」的轻量选择：当前经营日、基线区间、选中项、上次上传清单。
-- 不存业务结果，业务结果在 fact_* 里。
CREATE TABLE IF NOT EXISTS fact_ui_state (
  key        TEXT PRIMARY KEY,
  value      TEXT NOT NULL,              -- JSON 字符串
  updated_at TEXT
);

-- ---------- 追问会话索引 ----------
-- fact_ask_log 已存在（schema.sql），这里只加一张「异常 → 追问」的检索索引表，
-- 用于首屏显示「这条已经被追问过 3 次，答案在下面」，避免重复问。
CREATE TABLE IF NOT EXISTS fact_ask_index (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  anomaly_id TEXT NOT NULL,
  question   TEXT NOT NULL,
  answered   INTEGER DEFAULT 1,          -- 0=模型拒答/数据不足
  guard_hit  TEXT,                       -- 命中的护栏：数据不足 / 越界提问
  model      TEXT,
  latency_ms INTEGER,
  created_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_ask_idx_anomaly ON fact_ask_index(anomaly_id);

-- ============================================================
-- 种子数据：指标口径、规则、例外
-- 追问窗口的「第 2、3 段上下文」直接从这里取，
-- 保证模型看到的规则说明和前端展示的是同一份，不会各写一套。
-- ============================================================
INSERT OR IGNORE INTO dim_metric (metric_key, label_cn, unit, better, formula, source_table) VALUES
  ('arrival_rate',     '到店客户占比', 'pct',   'up',   '当日到店客户数 ÷ 当日应到（预约+到店口径）', 'f_daily_report'),
  ('delivery_cycle',   '交付周期',     'day',   'down', '交付日期 − 评估日期，按当日交付单求均值',   'f_delivery'),
  ('complaint_aging',  '投诉停留时长', 'day',   'down', '未结投诉距受理日已过天数，按单求均值',       'f_complaint'),
  ('complaint_count',  '当日投诉件数', 'count', 'down', '当日新增投诉工单数',                         'f_complaint');

INSERT OR IGNORE INTO dim_rule (rule_code, name, metric_key, expr, threshold, extra_json, severity_map, version, active) VALUES
  ('R-01', '到店异常', 'arrival_rate',    '稳健 z ≤ -3σ（地板：跌破基线 55%）',   -3.0, '{"op":"robust_z","direction":"down","z":-3.0,"floor_ratio":0.55}', '|z|≥4 高；≥3 中（连续两日升为高）', 'v3.0', 1),
  ('R-02', '交付超时', 'delivery_cycle',  '稳健 z ≥ +3σ（地板：超出基线 5 天）',    3.0, '{"op":"robust_z","direction":"up","z":3.0,"floor_extra_days":5}',  '|z|≥4 高；≥3 中（连续两日升为高）', 'v3.0', 1),
  ('R-03', '投诉滞留', 'complaint_aging', '未结投诉超 2 天且单数 ≥ 2',      2.0,  '{"op":"gt","days":2,"min_cnt":2}',              '单数≥4 高；3 中；2 低',              'v2.2', 1),
  ('R-04', '投诉激增', 'complaint_count', 'Poisson 上尾 P(X≥k) < 0.25%（4 指标 Bonferroni 校正）', 0.0025, '{"op":"poisson_sf","alpha":0.0025,"min_count":2}', 'P<0.025% 高；其余 中', 'v3.0', 1);

INSERT OR IGNORE INTO dim_exception (ex_code, name, condition, action, active) VALUES
  ('EX-01', '开业不足 30 天',   '门店 opened_at 距当日 < 30 天',        '基线不足，不推送，转「观察中」', 1),
  ('EX-02', '节假日口径',       '当日命中法定假日/长周末',              '阈值放宽 20%，仍记录不推送',     1),
  ('EX-03', '数据缺失',         '当日某张业务表无记录或行数骤降 >50%',  '转补数工单，不参与归因',         1),
  ('EX-04', '缺货导致交付延后', '当日缺货型号数 > 0 且交付单集中同类',  '降级为「已知原因」，仍提醒',     1),
  ('EX-05', '一次性大批量',     '单日交付单为基线 3 倍以上',            '不判异常，记录为「项目单」',     1);
