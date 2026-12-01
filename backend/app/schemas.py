"""誉天开放平台 — Pydantic 请求与响应数据契约。"""
from datetime import datetime  # 用于序列化返回给前端的 ISO 8601 时间戳字段
from decimal import Decimal  # 请求入参中的金额用 Decimal 接收，防止前端 JSON 浮点解析失真
from pydantic import BaseModel, EmailStr, Field  # BaseModel 定义校验模型，EmailStr 校验邮箱格式，Field 声明长度/数值范围约束


# ---------- 认证与账户 ----------
# 用户注册接口请求体模型
class RegisterReq(BaseModel):
    email: EmailStr  # 注册邮箱（Pydantic 自动按 RFC 规范校验邮箱格式）
    username: str = Field(min_length=2, max_length=32)  # 用户名/昵称，限制 2~32 个字符
    password: str = Field(min_length=6, max_length=64)  # 登录明文密码，限制 6~64 个字符


# 用户登录接口请求体模型
class LoginReq(BaseModel):
    email: EmailStr  # 登录账号邮箱
    password: str = Field(min_length=1, max_length=64)  # 登录密码，非空且不超过 64 字符


# 脱敏后的用户信息响应模型（明确排除 password_hash，防敏感字段泄露）
class UserOut(BaseModel):
    id: int  # 用户主键 ID
    email: str  # 标准化后的登录邮箱
    username: str  # 用户昵称
    role: str  # 用户角色（user / admin）
    kyc_status: str  # 当前实名认证状态（unverified / pending / verified / rejected）
    created_at: datetime  # 注册时间（UTC）


# 注册与登录成功后的统一认证响应模型
class AuthResp(BaseModel):
    access_token: str  # 后端签发的 JWT 访问令牌，前端需放入 Authorization 请求头
    token_type: str = "bearer"  # 遵循 OAuth2 规范，固定声明令牌类型为 bearer
    user: UserOut  # 嵌套返回当前登录用户的基本资料


# ---------- 实名认证 KYC ----------
# 个人实名认证提交请求体模型（先由 Pydantic 做基础长度拦截，再由业务校验器做国标校验）
class KycSubmitReq(BaseModel):
    real_name: str = Field(min_length=2, max_length=20)  # 真实姓名，2~20 位中文字符
    id_card: str = Field(min_length=18, max_length=18)  # 18 位中国大陆公民身份号码
    phone: str = Field(min_length=11, max_length=11)  # 11 位中国大陆手机号


# 管理员人工审核实名记录的请求体模型
class KycReviewReq(BaseModel):
    approve: bool  # True 表示审核通过，False 表示驳回申请
    reject_reason: str | None = None  # 驳回时填写的说明原因，审核通过时可省略


# 实名认证记录响应模型（仅返回脱敏后的证件号与手机号）
class KycRecordOut(BaseModel):
    id: int  # 实名记录 ID
    user_id: int  # 所属用户 ID
    real_name: str  # 真实姓名
    id_card_masked: str  # 脱敏身份证号（前 4 后 4 明文，中间 10 位星号）
    phone_masked: str  # 脱敏手机号（前 3 后 4 明文，中间 4 位星号）
    status: str  # 审核状态（pending / verified / rejected）
    reject_reason: str | None = None  # 驳回原因（未驳回时为 None）
    submitted_at: datetime  # 最近提交时间
    verified_at: datetime | None = None  # 审核通过时间（未通过时为 None）


# ---------- 钱包与充值 ----------
# 钱包概览信息响应模型（转为 float 便于前端 JSON 数值格式化与图表渲染）
class WalletOut(BaseModel):
    available_balance: float  # 当前可用余额（元）
    frozen_balance: float  # 流式推理预冻结余额（元）
    total_recharged: float  # 历史累计充值金额（元）
    total_spent: float  # 历史累计消费金额（元）


# 创建充值订单的请求体模型
class RechargeCreateReq(BaseModel):
    amount: Decimal = Field(gt=Decimal("0"), le=Decimal("100000"))  # 充值金额（元），必须大于 0 且单笔不超过 10 万元
    pay_channel: str = Field(default="alipay_sim", pattern="^(alipay_sim|wechat_sim)$")  # 支付渠道，仅允许支付宝或微信模拟通道


# 充值订单详情响应模型
class RechargeOrderOut(BaseModel):
    order_no: str  # 全局唯一充值订单号
    amount: float  # 订单金额（元）
    pay_channel: str  # 支付渠道标识
    status: str  # 订单状态（pending / paid / closed）
    created_at: datetime  # 下单时间
    paid_at: datetime | None = None  # 支付入账时间（未支付时为 None）


# 单条资金变动流水响应模型
class LedgerItemOut(BaseModel):
    id: int  # 流水记录主键 ID
    ref_id: str  # 关联业务单号（充值单号或推理请求 ID）
    change_type: str  # 资金变动类型（recharge / freeze / settle / refund）
    delta_available: float  # 可用余额变动值（正增负减）
    delta_frozen: float  # 冻结余额变动值（正冻负解）
    balance_after: float  # 该笔变动后的可用余额快照
    remark: str  # 流水中文备注
    created_at: datetime  # 记账时间


# ---------- API Keys ----------
# 申请新建 API Key 的请求体模型
class ApiKeyCreateReq(BaseModel):
    name: str = Field(min_length=1, max_length=64)  # 密钥备注名称，1~64 字符
    budget_limit_cny: Decimal | None = Field(default=None, gt=Decimal("0"))  # 可选单 Key 消费预算上限（元），设置时必须大于 0
    rpm_limit: int = Field(default=60, ge=1, le=6000)  # 每分钟请求次数限额（1~6000，默认 60）
    tpm_limit: int = Field(default=100000, ge=1000, le=10000000)  # 每分钟 Token 吞吐限额（1 千~1 千万，默认 10 万）


# 修改既有 API Key 配置的请求体模型（全字段可选，按 PATCH 语义仅更新传入项）
class ApiKeyUpdateReq(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=64)  # 新名称（传入则修改）
    status: str | None = Field(default=None, pattern="^(active|disabled)$")  # 新状态，仅允许启用与禁用互切（永久吊销走 DELETE）
    budget_limit_cny: Decimal | None = Field(default=None, gt=Decimal("0"))  # 新预算上限（传入则更新）
    rpm_limit: int | None = Field(default=None, ge=1, le=6000)  # 新 RPM 限额（传入则更新）
    tpm_limit: int | None = Field(default=None, ge=1000, le=10000000)  # 新 TPM 限额（传入则更新）


# API Key 列表与详情响应模型（不包含明文密钥，仅展示脱敏前缀）
class ApiKeyOut(BaseModel):
    id: int  # 密钥主键 ID
    name: str  # 密钥备注名称
    key_prefix: str  # 脱敏前缀（如 sk-yt-8a2b...9f1e）
    status: str  # 当前状态（active / disabled / revoked）
    budget_limit_cny: float | None = None  # 单 Key 消费预算上限（未设限时为 None）
    spent_cny: float  # 已累计消费金额（元）
    rpm_limit: int  # 当前每分钟请求上限
    tpm_limit: int  # 当前每分钟 Token 上限
    last_used_at: datetime | None = None  # 最近调用时间（尚未使用则为 None）
    created_at: datetime  # 创建时间


# 新建 API Key 时的专属响应模型，继承 ApiKeyOut 并额外附带一次性明文密钥
class ApiKeyCreateResp(ApiKeyOut):
    plain_key: str  # 仅在创建成功时返回一次完整明文，前端需提示用户立即复制保存，后续永不再展示
