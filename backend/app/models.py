"""誉天开放平台 — 7 张核心业务与资金账本 ORM 数据模型。"""
from datetime import datetime, timezone  # 获取标准 UTC 时间戳，避免跨时区账单时间错乱
from decimal import Decimal  # 采用十进制高精度定点数表示金额，杜绝二进制 float 浮点精度误差
from sqlalchemy import Boolean, DateTime, ForeignKey, Index, Integer, Numeric, String, Text  # 导入列类型、外键与复合索引构造器
from sqlalchemy.orm import Mapped, mapped_column, relationship  # SQLAlchemy 2.0 强类型列注解与表间关系映射

from .database import Base  # 导入声明式 ORM 基类


# 统一时间工厂函数：生成不带时区对象的 UTC 时间，避免 SQLite 与 PostgreSQL 对 aware datetime 行为不一致
def utcnow() -> datetime:
    """返回无时区偏移的 UTC 当前时间（兼容 SQLite 与 PostgreSQL）。"""
    return datetime.now(timezone.utc).replace(tzinfo=None)  # 先取 UTC 当前时刻，再剥离 tzinfo 转为 naive datetime


class User(Base):
    """表 1：平台账户表（存储认证信息、角色与冗余实名状态）。"""
    __tablename__ = "users"  # 物理表名

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)  # 用户自增主键 ID
    email: Mapped[str] = mapped_column(String(128), unique=True, index=True, nullable=False)  # 登录邮箱（全局唯一且建索引，加速登录查询）
    username: Mapped[str] = mapped_column(String(64), nullable=False)  # 开发者昵称/展示名
    password_hash: Mapped[str] = mapped_column(String(256), nullable=False)  # bcrypt 加盐哈希后的密码密文（绝不存明文）
    role: Mapped[str] = mapped_column(String(16), default="user", nullable=False)  # 账户角色：user（普通开发者）| admin（平台管理员）
    kyc_status: Mapped[str] = mapped_column(String(16), default="unverified", nullable=False)  # 冗余实名状态（避免每次鉴权连表）：unverified|pending|verified|rejected
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)  # 账户启停开关，False 表示被封禁禁止登录与调用
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)  # 注册时间（UTC）

    # 与资金钱包建立一对一 ORM 双向关联（uselist=False 表示单个用户仅对应一个钱包）
    wallet: Mapped["Wallet"] = relationship(back_populates="user", uselist=False)


class KycRecord(Base):
    """表 2：个人实名认证记录表（脱敏存储 + 身份证 SHA-256 哈希防重复绑定）。"""
    __tablename__ = "kyc_records"  # 物理表名

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)  # 实名审核记录主键 ID
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True, nullable=False)  # 关联提交认证的用户 ID
    real_name: Mapped[str] = mapped_column(String(64), nullable=False)  # 认证真实姓名
    id_card_masked: Mapped[str] = mapped_column(String(32), nullable=False)  # 脱敏身份证号（如 4201**********1234），仅用于前端展示
    id_card_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True, nullable=False)  # 身份证号 SHA-256 不可逆哈希，全局唯一防止一证多绑
    phone_masked: Mapped[str] = mapped_column(String(32), nullable=False)  # 脱敏手机号（如 138****8888），避免落库明文隐私
    status: Mapped[str] = mapped_column(String(16), default="pending", nullable=False)  # 审核状态：pending（待审）| verified（通过）| rejected（驳回）
    reject_reason: Mapped[str | None] = mapped_column(String(256), nullable=True)  # 人工驳回原因，未驳回时为空
    submitted_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)  # 最近一次提交实名资料的时间（UTC）
    verified_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)  # 审核通过时间（UTC），未通过前为空


class Wallet(Base):
    """表 3：资金钱包表（可用余额与流式请求预冻结余额分离，精度 0.000001 元）。"""
    __tablename__ = "wallets"  # 物理表名

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)  # 共享主键兼外键，严格保证一户一钱包
    available_balance: Mapped[Decimal] = mapped_column(Numeric(14, 6), default=Decimal("0.000000"), nullable=False)  # 当前可用余额（元，保留 6 位小数适配厘/毫级 Token 计费）
    frozen_balance: Mapped[Decimal] = mapped_column(Numeric(14, 6), default=Decimal("0.000000"), nullable=False)  # 进行中推理请求的预冻结金额（元），结算后多退少补
    total_recharged: Mapped[Decimal] = mapped_column(Numeric(14, 6), default=Decimal("0.000000"), nullable=False)  # 历史累计成功充值总额（元）
    total_spent: Mapped[Decimal] = mapped_column(Numeric(14, 6), default=Decimal("0.000000"), nullable=False)  # 历史累计推理消耗总额（元）
    version: Mapped[int] = mapped_column(Integer, default=0, nullable=False)  # 乐观锁版本号，每次资金变动递增用于并发审计追踪
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow, nullable=False)  # 钱包最后一次资金变动时间（自动刷新）

    # 反向关联到所属用户对象
    user: Mapped["User"] = relationship(back_populates="wallet")


class RechargeOrder(Base):
    """表 4：余额充值订单表（order_no 唯一索引 + 状态机原子更新保证支付回调幂等）。"""
    __tablename__ = "recharge_orders"  # 物理表名

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)  # 充值订单自增主键
    order_no: Mapped[str] = mapped_column(String(48), unique=True, index=True, nullable=False)  # 业务唯一充值单号（如 YT2026...），用于支付回调幂等定位
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True, nullable=False)  # 下单所属用户 ID
    amount: Mapped[Decimal] = mapped_column(Numeric(14, 6), nullable=False)  # 订单充值金额（元，6 位小数精度）
    pay_channel: Mapped[str] = mapped_column(String(32), default="alipay_sim", nullable=False)  # 模拟支付渠道：alipay_sim（支付宝）| wechat_sim（微信）
    status: Mapped[str] = mapped_column(String(16), default="pending", nullable=False)  # 订单状态机：pending（待支付）| paid（已入账）| closed（已关闭）
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)  # 订单创建时间（UTC）
    paid_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)  # 支付回调成功入账时间（未支付时为空）


class ApiKey(Base):
    """表 5：API Key 管理表（仅存 SHA-256 哈希与脱敏前缀，支持单 Key 独立限额与 RPM/TPM 配额）。"""
    __tablename__ = "api_keys"  # 物理表名

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)  # API Key 主键 ID
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True, nullable=False)  # 归属开发者用户 ID
    name: Mapped[str] = mapped_column(String(64), nullable=False)  # 用户自定义的密钥备注名（如“生产客服应用”）
    key_prefix: Mapped[str] = mapped_column(String(32), nullable=False)  # 脱敏展示前缀（如 sk-yt-8a2b...9f1e），列表页仅显示此项
    key_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True, nullable=False)  # 完整明文 Key 的 SHA-256 哈希，用于数据面高速鉴权且防拖库泄露
    status: Mapped[str] = mapped_column(String(16), default="active", nullable=False)  # 密钥状态：active（启用）| disabled（临时禁用）| revoked（永久吊销）
    budget_limit_cny: Mapped[Decimal | None] = mapped_column(Numeric(14, 6), nullable=True)  # 单 Key 消费硬上限（元），None 表示不单独设限仅受账户总余额约束
    spent_cny: Mapped[Decimal] = mapped_column(Numeric(14, 6), default=Decimal("0.000000"), nullable=False)  # 该 Key 历史累计消耗金额（元）
    rpm_limit: Mapped[int] = mapped_column(Integer, default=60, nullable=False)  # 每分钟最大请求数限流阈值（Requests Per Minute）
    tpm_limit: Mapped[int] = mapped_column(Integer, default=100000, nullable=False)  # 每分钟最大吞吐 Token 数限流阈值（Tokens Per Minute）
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)  # 最近一次成功发起推理调用的时间，从未调用则为空
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)  # 密钥创建时间（UTC）


class UsageLog(Base):
    """表 6：推理调用明细与对账表（完整记录命中集群、是否降级、缓存命中折价与耗时）。"""
    __tablename__ = "usage_logs"  # 物理表名
    # 建立 (user_id, created_at) 联合索引，大幅加速控制台按时间范围查询用户账单与用量图表
    __table_args__ = (Index("ix_usage_user_created", "user_id", "created_at"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)  # 调用记录自增主键
    request_id: Mapped[str] = mapped_column(String(48), unique=True, index=True, nullable=False)  # 全链路唯一请求追踪 ID（与资金流水 ref_id 对应）
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True, nullable=False)  # 发起调用的用户 ID
    api_key_id: Mapped[int] = mapped_column(ForeignKey("api_keys.id"), index=True, nullable=False)  # 本次调用使用的 API Key ID
    virtual_model: Mapped[str] = mapped_column(String(64), index=True, nullable=False)  # 用户请求的平台虚拟模型名（如 qwen3-8b）
    cluster_name: Mapped[str] = mapped_column(String(32), index=True, nullable=False)  # 实际命中的异构算力集群名（nvidia-l40s | ascend-910b1）
    endpoint_id: Mapped[str] = mapped_column(String(64), nullable=False)  # 实际承接本次推理的具体后端节点 ID
    scene_policy: Mapped[str] = mapped_column(String(32), default="default", nullable=False)  # 本次请求使用的场景路由策略（如 default/low_latency/cost_first）
    is_fallback: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)  # 标记是否触发了跨集群故障降级兜底
    prompt_tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False)  # 输入提示词总 Token 数（含缓存命中部分）
    cached_tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False)  # 命中 Prefix Cache（前缀缓存）享受折价的输入 Token 数
    completion_tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False)  # 模型生成的输出 Token 数
    cost_cny: Mapped[Decimal] = mapped_column(Numeric(14, 6), default=Decimal("0.000000"), nullable=False)  # 本次调用实扣费用（元）
    saved_cny: Mapped[Decimal] = mapped_column(Numeric(14, 6), default=Decimal("0.000000"), nullable=False)  # 因前缀缓存命中为用户节省的费用（元）
    ttft_ms: Mapped[int] = mapped_column(Integer, default=0, nullable=False)  # 首字延迟 Time To First Token（毫秒）
    total_ms: Mapped[int] = mapped_column(Integer, default=0, nullable=False)  # 整次请求端到端总耗时（毫秒）
    status_code: Mapped[int] = mapped_column(Integer, default=200, nullable=False)  # 本次推理 HTTP 结果状态码（200 为成功）
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)  # 调用失败时的错误详情，成功请求为空
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)  # 调用记录写入时间（UTC）


class WalletLedger(Base):
    """表 7：不可篡改资金变动流水账本（支持任意时刻审计核对余额）。"""
    __tablename__ = "wallet_ledger"  # 物理表名
    # 建立 (user_id, created_at) 联合索引，加速按用户倒序翻页查阅资金流水
    __table_args__ = (Index("ix_ledger_user_created", "user_id", "created_at"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)  # 账本流水自增主键
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True, nullable=False)  # 资金变动所属用户 ID
    ref_id: Mapped[str] = mapped_column(String(64), index=True, nullable=False)  # 关联业务单号：充值订单号 order_no 或推理 request_id
    change_type: Mapped[str] = mapped_column(String(24), nullable=False)  # 变动类型：recharge（充值）| freeze（预冻）| settle（结算扣费）| refund（失败全退）
    delta_available: Mapped[Decimal] = mapped_column(Numeric(14, 6), nullable=False)  # 本笔操作导致的可用余额变化量（正数为增、负数为减）
    delta_frozen: Mapped[Decimal] = mapped_column(Numeric(14, 6), nullable=False)  # 本笔操作导致的冻结余额变化量（预冻为正、解冻为负）
    balance_after: Mapped[Decimal] = mapped_column(Numeric(14, 6), nullable=False)  # 变动完成后的可用余额快照，便于逐笔核账
    remark: Mapped[str] = mapped_column(String(256), default="", nullable=False)  # 人类可读的资金变动摘要说明
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)  # 流水记账时间（UTC）
