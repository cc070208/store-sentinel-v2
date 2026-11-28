-- ============================================================
-- schema_v5.sql —— 配置按门店分层（**运行时已由 rule_config.ensure_schema() 自动执行**）
-- ------------------------------------------------------------
-- 这个文件是给人看的"最终形态"，不是必须手工跑的脚本。
-- 应用启动时会自动：
--   1. 检测 dim_param 是否已有 store_id 列；
--   2. 没有就重命名旧表 → 建新表 → 把老数据搬成 DEFAULT → 删旧表；
--   3. 补 DEFAULT 行（缺哪个补哪个，不覆盖已改的值）；
--   4. 建 system_configs 视图。
-- 之所以不用 ALTER TABLE 改主键：SQLite 不支持改主键，只能重建表。
-- ============================================================

-- 物理表：长表，主键 (store_id, param_key)
-- 为什么不是宽表（store_id, alert_threshold, severe_threshold, ...）：
--   加一个参数就要 ALTER TABLE + 迁移 + 改所有读写代码。
--   本项目已经因为"参数能不能配"改过三轮，参数集还会变。
CREATE TABLE IF NOT EXISTS dim_param (
  store_id    TEXT NOT NULL DEFAULT 'DEFAULT',
  param_key   TEXT NOT NULL,
  param_value REAL NOT NULL,
  unit        TEXT,
  updated_at  TEXT,
  updated_by  TEXT,
  PRIMARY KEY (store_id, param_key)
);

-- 'DEFAULT' = 全局兜底。门店只存**与全局不同**的参数（稀疏覆盖），
-- 这样总部调整全局值时，没单独配过的门店会自动跟着变。
-- 举例：S02（社区小店）单量少、比率噪声大，报警线设 4σ；S01 继承全局 3σ。
INSERT OR IGNORE INTO dim_param(store_id, param_key, param_value, unit, updated_by) VALUES
  ('DEFAULT', 'z_warn',        3.0,  'σ',     'system'),
  ('DEFAULT', 'z_critical',    4.0,  'σ',     'system'),
  ('DEFAULT', 'arrival_floor', 0.55, '× 基线', 'system'),
  ('DEFAULT', 'cycle_floor',   5.0,  '天',    'system'),
  ('DEFAULT', 'count_alpha',   0.01, 'α',     'system'),
  ('DEFAULT', 'min_denom',     10.0, '单',    'system'),
  ('DEFAULT', 'lookback',      7.0,  '天',    'system');

-- 宽表视图：给 BI / 导出 / 外部 SQL 用，字段名与需求文档一致。
-- 查询方式：SELECT * FROM system_configs WHERE store_id='S02';
CREATE VIEW IF NOT EXISTS system_configs AS
SELECT store_id                                       AS config_id,
       store_id,
       MAX(CASE WHEN param_key='z_warn'        THEN param_value END) AS alert_threshold,
       MAX(CASE WHEN param_key='z_critical'    THEN param_value END) AS severe_threshold,
       MAX(CASE WHEN param_key='arrival_floor' THEN param_value END) AS floor_ratio,
       MAX(CASE WHEN param_key='lookback'      THEN param_value END) AS rolling_window_days,
       MAX(CASE WHEN param_key='cycle_floor'   THEN param_value END) AS cycle_floor_days,
       MAX(CASE WHEN param_key='count_alpha'   THEN param_value END) AS count_alpha,
       MAX(CASE WHEN param_key='min_denom'     THEN param_value END) AS min_denom,
       MAX(updated_at) AS updated_at,
       MAX(updated_by) AS updated_by
FROM dim_param
GROUP BY store_id;

-- ============================================================
-- 读配置的三层顺序（伪 SQL）
-- ------------------------------------------------------------
-- 生效值 = COALESCE(门店行, DEFAULT 行, 代码默认)
--
-- SELECT param_key,
--        COALESCE(MAX(CASE WHEN store_id='S02' THEN param_value END),
--                 MAX(CASE WHEN store_id='DEFAULT' THEN param_value END)) AS val
-- FROM dim_param GROUP BY param_key;
--
-- 基线本身**不落配置表**：它由系统按 lookback 从经营日往前推，
-- 用该门店自己的历史数据算（中位数 + 1.4826×MAD）。
-- 换句话说：配置能按门店不同，基线天然按门店不同 —— 因为它是算出来的。
-- ============================================================
