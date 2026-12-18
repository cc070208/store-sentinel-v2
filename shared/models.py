"""业务表的 SQLAlchemy 映射。

属性名用英文（可读、可补全），列名保持与旧库一致的中文（迁移零转换）。
读取 DataFrame 时仍用原始列名，直接喂给 agent_logic 的纯函数，
避免"重写一遍指标公式"这种最容易出偏差的做法。
"""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import DateTime, Float, Integer, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from shared.database import Base


class DailyReport(Base):
    __tablename__ = "f_daily_report"

    store_id: Mapped[str] = mapped_column("门店编号", String(16), primary_key=True)
    day: Mapped[str] = mapped_column("日期", String(10), primary_key=True)
    arrived: Mapped[int | None] = mapped_column("到店客户数", Integer)
    booked: Mapped[int | None] = mapped_column("新增预约数", Integer)
    deal_rate: Mapped[float | None] = mapped_column("成交率", Float)
    oos_models: Mapped[int | None] = mapped_column("缺货型号数", Integer)
    wait_minutes: Mapped[float | None] = mapped_column("平均等待时长_分钟", Float)


class Appointment(Base):
    __tablename__ = "f_appointment"

    appt_id: Mapped[str] = mapped_column("预约编号", String(32), primary_key=True)
    store_id: Mapped[str | None] = mapped_column("门店编号", String(16), index=True)
    day: Mapped[str | None] = mapped_column("日期", String(10), index=True)
    status: Mapped[str | None] = mapped_column("状态", String(24))
    confirm_by: Mapped[str | None] = mapped_column("确认方式", String(24))


class Delivery(Base):
    __tablename__ = "f_delivery"

    order_id: Mapped[str] = mapped_column("验配编号", String(32), primary_key=True)
    store_id: Mapped[str | None] = mapped_column("门店编号", String(16), index=True)
    assess_day: Mapped[str | None] = mapped_column("评估日期", String(10), index=True)
    deliver_day: Mapped[str | None] = mapped_column("交付日期", String(10))
    cycle_days: Mapped[int | None] = mapped_column("周期_天", Integer)
    status: Mapped[str | None] = mapped_column("状态", String(24))
    product: Mapped[str | None] = mapped_column("产品类型", String(32))


class Complaint(Base):
    __tablename__ = "f_complaint"

    complaint_id: Mapped[str] = mapped_column("投诉编号", String(32), primary_key=True)
    store_id: Mapped[str | None] = mapped_column("门店编号", String(16), index=True)
    day: Mapped[str | None] = mapped_column("日期", String(10), index=True)
    kind: Mapped[str | None] = mapped_column("类型", String(32))
    status: Mapped[str | None] = mapped_column("状态", String(24))
    handle_days: Mapped[int | None] = mapped_column("处理天数", Integer)
    order_id: Mapped[str | None] = mapped_column("关联验配编号", String(32))
    resolve_day: Mapped[str | None] = mapped_column("解决日期", String(10))


class Roster(Base):
    __tablename__ = "f_roster"

    store_id: Mapped[str] = mapped_column("门店编号", String(16), primary_key=True)
    day: Mapped[str] = mapped_column("日期", String(10), primary_key=True)
    staff_id: Mapped[str] = mapped_column("验配师编号", String(24), primary_key=True)
    post: Mapped[str | None] = mapped_column("岗位", String(24))
    level: Mapped[str | None] = mapped_column("资质等级", String(24))
    can_solo: Mapped[str | None] = mapped_column("是否可独立验配", String(8))
    shift: Mapped[str | None] = mapped_column("班次", String(16))
    tenure_months: Mapped[float | None] = mapped_column("司龄_月", Float)
    on_duty: Mapped[str | None] = mapped_column("在岗状态", String(16))


class DimStaff(Base):
    """门店人员档案（dim_staff）：工号 → 姓名。

    排班表里只有 `S01-T05` 这种工号，没有姓名。指派给人看的时候
    "S01-T05 · 客服" 没人认得是谁，店长没法确认自己派对了人。
    姓名单独放维度表，而不是往排班表加列：排班按天×人存 30 天，
    姓名塞进去会重复几千行，改名还得改历史。
    """

    __tablename__ = "dim_staff"

    staff_id: Mapped[str] = mapped_column("staff_id", String(24), primary_key=True)
    store_id: Mapped[str] = mapped_column("store_id", String(16), index=True)
    name: Mapped[str] = mapped_column("name", String(32), nullable=False)
    post: Mapped[str | None] = mapped_column("post", String(24))
    active: Mapped[int | None] = mapped_column("active", Integer, default=1)


class AnomalyLog(Base):
    """检出的报警留档：规则准确率、误报率的分母靠它。"""
    __tablename__ = "t_anomaly_log"
    __table_args__ = (UniqueConstraint("store_id", "biz_date", "anomaly_id", name="uq_anomaly"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    anomaly_id: Mapped[str] = mapped_column("anomaly_id", String(48))
    store_id: Mapped[str] = mapped_column("store_id", String(16), index=True)
    biz_date: Mapped[str] = mapped_column("biz_date", String(10), index=True)
    rule_code: Mapped[str | None] = mapped_column("rule_code", String(8))
    metric_key: Mapped[str | None] = mapped_column("metric_key", String(24))
    severity: Mapped[str | None] = mapped_column("severity", String(4))
    title: Mapped[str | None] = mapped_column("title", String(64))
    status: Mapped[str] = mapped_column("status", String(16), default="待处理")
    detected_at: Mapped[datetime] = mapped_column("detected_at", DateTime, default=datetime.now)


class Disposition(Base):
    """处置留痕：谁、什么时候、把哪条异常从什么状态改成了什么状态。"""

    __tablename__ = "t_disposition"

    id: Mapped[int] = mapped_column(primary_key=True)
    anomaly_id: Mapped[str] = mapped_column("anomaly_id", String(48), index=True)
    store_id: Mapped[str] = mapped_column("store_id", String(16), index=True)
    biz_date: Mapped[str] = mapped_column("biz_date", String(10), index=True)
    action: Mapped[str] = mapped_column("action", String(24))
    # owner 永远是**主责**工号：超时催办、完成确认、经验归档、绩效口径都认它。
    # 多人协同时主责不会被"稀释"成一群人，责任必须能落到一个人头上。
    owner: Mapped[str | None] = mapped_column("owner", String(48))
    # owner_team 存 JSON 数组（如 ["S01-T05","S01-T02"]），第一位=owner，其余为协同。
    # 空/单元素表示没有协同人；老数据该列为 NULL，按单人处理。
    owner_team: Mapped[str | None] = mapped_column("owner_team", String(255))
    # 指派时给每个人写定的动作（JSON: {"S01-T05": "今天把未到店名单逐单回拨…"}）。
    # 飞书指派卡片按它逐人展示；为空时退回按岗位自动匹配建议动作。
    person_actions: Mapped[str | None] = mapped_column("person_actions", String(1024))
    owner_role: Mapped[str | None] = mapped_column("owner_role", String(24))
    reason: Mapped[str | None] = mapped_column("reason", String(255))
    status_before: Mapped[str | None] = mapped_column("status_before", String(16))
    status_after: Mapped[str | None] = mapped_column("status_after", String(16))
    at: Mapped[datetime] = mapped_column("at", DateTime, default=datetime.now)


class Rule(Base):
    """触发规则（dim_rule）。只读展示，改阈值走审批后由后台写。"""

    __tablename__ = "dim_rule"

    rule_code: Mapped[str] = mapped_column(String(8), primary_key=True)
    name: Mapped[str] = mapped_column(String(32), nullable=False)
    metric_key: Mapped[str | None] = mapped_column(String(24))
    expr: Mapped[str | None] = mapped_column(String(64))
    threshold: Mapped[float | None] = mapped_column(Float)
    extra_json: Mapped[str | None] = mapped_column(String(255))
    severity_map: Mapped[str | None] = mapped_column(String(128))
    version: Mapped[int | None] = mapped_column(Integer, default=1)
    active: Mapped[int | None] = mapped_column(Integer, default=1)


class ExceptionRule(Base):
    """例外规则（dim_exception）：命中即抑制报警，例如大促日。"""

    __tablename__ = "dim_exception"

    ex_code: Mapped[str] = mapped_column(String(8), primary_key=True)
    name: Mapped[str] = mapped_column(String(32), nullable=False)
    condition: Mapped[str | None] = mapped_column(String(128))
    action: Mapped[str | None] = mapped_column(String(32))
    active: Mapped[int | None] = mapped_column(Integer, default=1)


class StoreParam(Base):
    """门店参数长表（dim_param）。DEFAULT 行是全局兜底，门店行只存差异。"""

    __tablename__ = "dim_param"

    store_id: Mapped[str] = mapped_column(String(16), primary_key=True, default="DEFAULT")
    param_key: Mapped[str] = mapped_column(String(32), primary_key=True)
    param_value: Mapped[float | None] = mapped_column(Float)
    unit: Mapped[str | None] = mapped_column(String(16))
    updated_at: Mapped[str | None] = mapped_column(String(19))
    updated_by: Mapped[str | None] = mapped_column(String(32))


class Store(Base):
    __tablename__ = "dim_store"

    store_id: Mapped[str] = mapped_column(String(16), primary_key=True)
    name: Mapped[str | None] = mapped_column(String(32))
    region: Mapped[str | None] = mapped_column(String(24))
    timezone: Mapped[str | None] = mapped_column(String(32))
    opened_at: Mapped[str | None] = mapped_column(String(10))
    active: Mapped[int | None] = mapped_column(Integer, default=1)


class Experience(Base):
    """待审经验（fact_experience）。店长忽略并写理由 → pending 候选 → 总部审核 → active 入检索库。"""

    __tablename__ = "fact_experience"

    exp_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    text: Mapped[str] = mapped_column(String(255), nullable=False)
    source: Mapped[str | None] = mapped_column(String(128))
    scope: Mapped[str | None] = mapped_column(String(32), default="global")
    status: Mapped[str | None] = mapped_column(String(16), default="pending")
    created_at: Mapped[str | None] = mapped_column(String(19))
    # 2026-12-18：原来的经验只被读，没人写、也没人消费；补全来源与审核留痕
    anomaly_id: Mapped[str | None] = mapped_column(String(64))
    store_id: Mapped[str | None] = mapped_column(String(16))
    reviewed_by: Mapped[str | None] = mapped_column(String(64))
    reviewed_at: Mapped[str | None] = mapped_column(String(19))
    review_note: Mapped[str | None] = mapped_column(String(300))
    vector_id: Mapped[str | None] = mapped_column(String(64))
    updated_at: Mapped[str | None] = mapped_column(String(19))


class Approval(Base):
    """阈值变更审批（fact_approval）。人审点「提交审批」写这里。"""

    __tablename__ = "fact_approval"

    approval_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    rules: Mapped[str | None] = mapped_column(String(255))
    note: Mapped[str | None] = mapped_column(String(255))
    version: Mapped[int | None] = mapped_column(Integer, default=1)
    status: Mapped[str | None] = mapped_column(String(16), default="pending")
    submitted_by: Mapped[str | None] = mapped_column(String(32))
    submitted_at: Mapped[str | None] = mapped_column(String(19))
    # 变更内容：审批通过时按这三个字段真正写回 dim_param（早期版本只记文字，
    # 导致"审批通过了阈值却没变"——断链就断在这里）
    param_key: Mapped[str | None] = mapped_column(String(32))
    new_value: Mapped[float | None] = mapped_column(Float)
    store_id: Mapped[str | None] = mapped_column(String(16), default="DEFAULT")
    applied_at: Mapped[str | None] = mapped_column(String(19))


class ThresholdApply(Base):
    """阈值调整申请（fact_threshold_apply）。

    店长只能提业务理由和调整方向，**不填数值**；真正改哪个参数、改成多少，
    由总经理审批时现场决定并写回 dim_param。这样"判定标准变了"始终有一个
    明确的责任人和一份可追溯的原始诉求。
    """
    __tablename__ = "fact_threshold_apply"

    apply_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    store_id: Mapped[str] = mapped_column(String(16), nullable=False)
    applicant: Mapped[str] = mapped_column(String(64), nullable=False)
    reason: Mapped[str] = mapped_column(String(500), nullable=False)
    direction: Mapped[str | None] = mapped_column(String(32))
    status: Mapped[str | None] = mapped_column(String(16), default="待审批")
    created_at: Mapped[str | None] = mapped_column(String(19))
    decided_by: Mapped[str | None] = mapped_column(String(64))
    decided_at: Mapped[str | None] = mapped_column(String(19))
    approval_note: Mapped[str | None] = mapped_column(String(500))
    # 审批时由总经理填写，申请阶段一律为空
    param_key: Mapped[str | None] = mapped_column(String(32))
    new_value: Mapped[float | None] = mapped_column(Float)


class Employee(Base):
    """身份与角色（dim_employee）。

    上线时这张表由 HR/SSO 同步；现在先手工维护，用于把"界面上选角色"
    换成"按登录身份决定能看哪几家店"。
    """

    __tablename__ = "dim_employee"

    email: Mapped[str] = mapped_column(String(64), primary_key=True)
    name: Mapped[str | None] = mapped_column(String(32))
    role: Mapped[str] = mapped_column(String(24), nullable=False, default="store_manager")
    store_id: Mapped[str | None] = mapped_column(String(16))
    active: Mapped[int | None] = mapped_column(Integer, default=1)
    # 密码哈希（pbkdf2_sha256$轮数$salt$hash）。为 None 表示该账号还不能登录，
    # 需要管理员初始化 —— 不设"空密码即通过"的兜底，那等于没有认证。
    password_hash: Mapped[str | None] = mapped_column(String(255))


class FeishuMessage(Base):
    """处置通知与飞书消息的对应关系（t_feishu_message）。

    为什么需要一张表：撤销指派时要撤回**刚才那条**指派卡，
    而 webhook 本身不返回 message_id、应用 API 才返回。
    落库之后，即使服务重启、换人操作，也能找到该撤哪条。

    一条异常可能有多条通知（指派、改派、撤销），所以用自增 id 逐条记，
    撤回时取最后一条未撤回的。
    """

    __tablename__ = "t_feishu_message"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    anomaly_id: Mapped[str] = mapped_column(String(48), index=True)
    message_id: Mapped[str | None] = mapped_column(String(128))
    chat_id: Mapped[str | None] = mapped_column(String(64))
    # webhook 通道没有 chat_id，只能记群名（配置里的别名）。
    # 撤销时必须知道原消息发到了哪个群，否则覆盖声明会发到错的群。
    channel_ref: Mapped[str | None] = mapped_column(String(64))
    channel: Mapped[str | None] = mapped_column(String(16))   # webhook / app
    kind: Mapped[str | None] = mapped_column(String(16))      # assign / unassign
    recalled: Mapped[int | None] = mapped_column(Integer, default=0)
    at: Mapped[str | None] = mapped_column(String(19))


class LlmConfigRow(Base):
    """模型接入配置（t_llm_config）。只存一条：id=1。"""

    __tablename__ = "t_llm_config"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    provider: Mapped[str | None] = mapped_column(String(32), default="deepseek")
    base_url: Mapped[str | None] = mapped_column(String(128))
    model: Mapped[str | None] = mapped_column(String(64))
    api_key: Mapped[str | None] = mapped_column(String(128))
    enabled: Mapped[int | None] = mapped_column(Integer, default=0)
    updated_at: Mapped[str | None] = mapped_column(String(19))


class LlmStoreKey(Base):
    """按门店覆盖 API Key（t_llm_store_key）。

    默认全部门店共用 t_llm_config / 环境变量里的默认 Key；
    某门店单独配了 Key 就优先用它，provider / base_url / model 仍沿用全局。
    """

    __tablename__ = "t_llm_store_key"

    store_id: Mapped[str] = mapped_column(String(16), primary_key=True)
    api_key: Mapped[str] = mapped_column(String(256))
    updated_by: Mapped[str | None] = mapped_column(String(64))
    updated_at: Mapped[str | None] = mapped_column(String(19))


class JobFlag(Base):
    """定时推送开关（t_job_flag）：门店 × 任务，各管各的。

    为什么按门店分：放权给店长后，S01 关掉晨报不能连带停掉 S02 ——
    串群是这个项目出过的事故，开关也必须遵守同一条边界。
    为什么落在数据库而不是环境变量：开关要能在页面上点，
    环境变量改完还得重启服务，店长不可能去服务器上改 .env。
    环境变量仍然有效（且优先级更高）—— 那是给部署用的"总闸"，
    比如本地开发用 SENTINEL_JOBS=false 直接关掉整个调度器。

    默认关闭：表里没有行就是关。新门店/新任务上线后不会突然开始推送。
    """

    __tablename__ = "t_job_flag"

    key: Mapped[str] = mapped_column(String(16), primary_key=True)
    store_id: Mapped[str] = mapped_column(String(8), primary_key=True, default="")
    enabled: Mapped[int] = mapped_column(Integer, default=0)
    updated_at: Mapped[str | None] = mapped_column(String(19))
    updated_by: Mapped[str | None] = mapped_column(String(64))


class UploadLog(Base):
    """上传留痕：谁传了哪张表、多少行、跳过多少。"""

    __tablename__ = "t_upload_log"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    table_name: Mapped[str] = mapped_column(String(24))
    store_id: Mapped[str | None] = mapped_column(String(16))
    rows_in: Mapped[int | None] = mapped_column(Integer)
    rows_out: Mapped[int | None] = mapped_column(Integer)
    skipped: Mapped[int | None] = mapped_column(Integer)
    operator: Mapped[str | None] = mapped_column(String(64))
    at: Mapped[str | None] = mapped_column(String(19))


class AccessLog(Base):
    """访问审计（t_access_log）。

    解决一个具体问题：出事时答不出"谁在什么时候看了哪家店"。
    只记 API 请求，不记静态资源；写入失败绝不影响业务请求。
    """

    __tablename__ = "t_access_log"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    at: Mapped[str] = mapped_column(String(19), nullable=False)
    email: Mapped[str | None] = mapped_column(String(64))
    # cf-access = Cloudflare 注入的可信身份；header = 本地降级；demo = 兜底账号
    source: Mapped[str | None] = mapped_column(String(16))
    role: Mapped[str | None] = mapped_column(String(24))
    store_id: Mapped[str | None] = mapped_column(String(16))
    path: Mapped[str | None] = mapped_column(String(96))
    method: Mapped[str | None] = mapped_column(String(8))
    status: Mapped[int | None] = mapped_column(Integer)
    ip: Mapped[str | None] = mapped_column(String(64))


class PostMortem(Base):
    """结构化复盘（post_mortem）。

    为什么不叫 t_post_mortem：这张表是给 Agent 当"经验库"用的知识原料，
    不是流水账；命名按业务语义走。

    一条异常只留一份复盘（anomaly_id 主键）。重复提交视为"修改复盘"，
    而不是追加一条 —— 否则向量库里会出现同一件事的多个版本，检索时互相打架。
    """

    __tablename__ = "post_mortem"

    anomaly_id: Mapped[str] = mapped_column(String(48), primary_key=True)
    store_id: Mapped[str] = mapped_column(String(16), index=True)
    biz_date: Mapped[str] = mapped_column(String(10), index=True)
    # ①现象 ②根因 ③措施 —— 这三栏是拼检索文本的唯一来源
    phenomenon: Mapped[str] = mapped_column(String(500), nullable=False)
    root_cause: Mapped[str] = mapped_column(String(500), nullable=False)
    fix_action: Mapped[str] = mapped_column(String(500), nullable=False)
    # 处理耗时由后端按"首次指派 -> 提交复盘"计算，不接受手填：
    # 手填的分钟数在复盘里没有任何可信度，还会让人为了凑整而编数字。
    duration_minutes: Mapped[int | None] = mapped_column(Integer)
    # 异常特征快照：检索时需要按指标/严重度过滤，避免回表重算
    metric_key: Mapped[str | None] = mapped_column(String(24))
    severity: Mapped[str | None] = mapped_column(String(4))
    rule_code: Mapped[str | None] = mapped_column(String(8))
    title: Mapped[str | None] = mapped_column(String(64))
    filled_by: Mapped[str | None] = mapped_column(String(64))
    filled_role: Mapped[str | None] = mapped_column(String(24))
    created_at: Mapped[str] = mapped_column(String(19), nullable=False)
    updated_at: Mapped[str | None] = mapped_column(String(19))
    # 模块三用：写入向量库后的 id，便于回溯/更新/删除
    vector_id: Mapped[str | None] = mapped_column(String(64))
    # 总部复核：店长写完复盘不等于这件事真的结束了。
    # 总部看证据决定「通过关单」还是「驳回重做」——这是闭环的最后一环，
    # 和已取消的「员工上报→店长验收」双角色流转不是一回事。
    review_status: Mapped[str] = mapped_column(String(12), default="已归档", index=True)
    reviewed_by: Mapped[str | None] = mapped_column(String(64))
    reviewed_at: Mapped[str | None] = mapped_column(String(19))
    review_note: Mapped[str | None] = mapped_column(String(300))


class FeishuEvent(Base):
    """飞书回调幂等表（t_feishu_event）。

    飞书在超时或网络抖动时会重推同一事件。不做幂等，一次点击会写两条
    「已指派 → 已指派」的处置记录，审计轨迹立刻失去可信度。
    """

    __tablename__ = "t_feishu_event"

    event_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    action_code: Mapped[str | None] = mapped_column(String(16))
    anomaly_id: Mapped[str | None] = mapped_column(String(48))
    store_id: Mapped[str | None] = mapped_column(String(16))
    operator: Mapped[str | None] = mapped_column(String(64))
    result: Mapped[str | None] = mapped_column(String(255))
    at: Mapped[str | None] = mapped_column(String(19))
