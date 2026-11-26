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
    owner: Mapped[str | None] = mapped_column("owner", String(48))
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
    """待审经验（fact_experience）。审核通过才注入追问上下文，防脏知识污染。"""

    __tablename__ = "fact_experience"

    exp_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    text: Mapped[str] = mapped_column(String(255), nullable=False)
    source: Mapped[str | None] = mapped_column(String(128))
    scope: Mapped[str | None] = mapped_column(String(32), default="global")
    status: Mapped[str | None] = mapped_column(String(16), default="pending")
    created_at: Mapped[str | None] = mapped_column(String(19))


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
