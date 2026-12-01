"""誉天开放平台 — API Key 创建（一次性明文）、额度配额修改、启停与永久吊销路由。"""
from decimal import Decimal  # 精确比较钱包余额与累计充值额是否大于 0
from fastapi import APIRouter, Depends, HTTPException, status  # 路由器、依赖注入、异常抛出与 HTTP 状态码
from sqlalchemy import desc, select  # 降序排列与异步 SELECT 查询构造器
from sqlalchemy.ext.asyncio import AsyncSession  # 异步数据库会话类型注解

from ..database import get_db  # 注入异步数据库会话
from ..models import ApiKey, User, Wallet  # 导入 API Key、用户与钱包 ORM 模型
from ..schemas import ApiKeyCreateReq, ApiKeyCreateResp, ApiKeyOut, ApiKeyUpdateReq  # 导入密钥管理请求与响应 Schema
from ..security import generate_api_key, get_current_user, require_kyc_verified  # 导入密钥生成器、登录态依赖与实名硬门禁
from ..services.billing import quantize_cny  # 将单 Key 预算上限规范化为 6 位小数精度

# 创建 API Key 管理子路由器，挂载在 /api/v1/keys 路径前缀下
router = APIRouter(prefix="/api/v1/keys", tags=["API Key 管理"])


# 内部辅助函数：将 ORM ApiKey 对象转换为对外展示结构（只暴露脱敏前缀，绝不返回 key_hash）
def _key_out(k: ApiKey) -> ApiKeyOut:
    return ApiKeyOut(
        id=k.id,  # 密钥主键 ID
        name=k.name,  # 密钥备注名称
        key_prefix=k.key_prefix,  # 脱敏前缀（如 sk-yt-8a2b...9f1e）
        status=k.status,  # 当前启停/吊销状态
        budget_limit_cny=float(k.budget_limit_cny) if k.budget_limit_cny is not None else None,  # 单 Key 消费上限（未设限则保持 None）
        spent_cny=float(k.spent_cny),  # 已累计消费金额（元）
        rpm_limit=k.rpm_limit,  # 每分钟请求次数上限
        tpm_limit=k.tpm_limit,  # 每分钟 Token 吞吐上限
        last_used_at=k.last_used_at,  # 最近调用时间
        created_at=k.created_at,  # 创建时间
    )


# GET /api/v1/keys：列出当前开发者名下的所有 API Key（含已禁用与已吊销的历史密钥，方便对账）
@router.get("", response_model=list[ApiKeyOut])
async def list_keys(user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """列出当前用户全部 API Key（仅显示脱敏前缀，绝不返回历史明文）。"""
    # 按用户 ID 严格隔离查询，并按创建时间倒序（ID 倒序）返回
    rows = (
        await db.execute(select(ApiKey).where(ApiKey.user_id == user.id).order_by(desc(ApiKey.id)))
    ).scalars().all()
    return [_key_out(k) for k in rows]  # 逐条转换为脱敏响应对象列表


# POST /api/v1/keys：新建高熵 sk-yt- API Key，成功返回 HTTP 201 并一次性展示明文密钥
@router.post("", response_model=ApiKeyCreateResp, status_code=status.HTTP_201_CREATED)
async def create_key(
    req: ApiKeyCreateReq,  # 经校验的密钥名称、预算与限流配额
    user: User = Depends(require_kyc_verified),  # 合规门禁：必须完成实名认证
    db: AsyncSession = Depends(get_db),  # 异步数据库会话
):
    """申请新的 sk-yt- API Key：校验余额 > 0（符合“充值后申请 Key”业务闭环），仅本次返回明文。"""
    # 查询当前用户钱包，校验是否已满足“先充值激活”业务前提
    wallet = (await db.execute(select(Wallet).where(Wallet.user_id == user.id))).scalar_one_or_none()
    # 若无钱包，或可用余额与历史累计充值均不大于 0（从未充值过），返回 402 Payment Required 引导充值
    if wallet is None or (Decimal(str(wallet.available_balance)) <= 0 and Decimal(str(wallet.total_recharged)) <= 0):
        raise HTTPException(
            status_code=status.HTTP_402_PAYMENT_REQUIRED,  # HTTP 402 需先付费/充值状态码
            detail={
                "code": "RECHARGE_REQUIRED",  # 结构化错误码，供前端弹窗引导跳转钱包充值页
                "message": "申请 API Key 前请先完成账户余额充值（任意金额即可激活调用权限）。",  # 中文引导文案
            },
        )

    # 生成 192 bit 高熵明文密钥及其对应的脱敏前缀与 SHA-256 哈希
    plain, prefix, key_hash = generate_api_key()
    # 构造落库对象：数据库只保存脱敏前缀与不可逆哈希，不保存明文 plain
    key_obj = ApiKey(
        user_id=user.id,  # 归属当前开发者
        name=req.name.strip(),  # 去除首尾空白的密钥名称
        key_prefix=prefix,  # 脱敏展示前缀
        key_hash=key_hash,  # 用于数据面推理鉴权的 SHA-256 哈希
        status="active",  # 新建密钥默认立即生效
        budget_limit_cny=quantize_cny(req.budget_limit_cny) if req.budget_limit_cny is not None else None,  # 可选预算上限，规范量化到 6 位小数
        rpm_limit=req.rpm_limit,  # 每分钟请求限流阈值
        tpm_limit=req.tpm_limit,  # 每分钟 Token 限流阈值
    )
    db.add(key_obj)  # 加入待插入会话
    await db.commit()  # 持久化写入数据库
    await db.refresh(key_obj)  # 刷新回填自增 ID 与创建时间

    base = _key_out(key_obj)  # 先构造标准脱敏响应体
    # 拆包基础字段并附加一次性 plain_key 明文返回（此响应后后端不再持有明文）
    return ApiKeyCreateResp(**base.model_dump(), plain_key=plain)


# PATCH /api/v1/keys/{key_id}：局部更新指定 API Key 的名称、启停状态或预算/限流配额
@router.patch("/{key_id}", response_model=ApiKeyOut)
async def update_key(
    key_id: int,  # 路径参数：待修改的密钥主键 ID
    req: ApiKeyUpdateReq,  # 局部更新请求体（未传字段保持原值不变）
    user: User = Depends(get_current_user),  # 当前登录用户
    db: AsyncSession = Depends(get_db),  # 异步数据库会话
):
    """修改 API Key 名称、启用/禁用状态、消费额度上限或限流配额。"""
    # 同时按 key_id 与 user_id 查询，防止横向越权修改他人的 API Key
    key_obj = (await db.execute(select(ApiKey).where(ApiKey.id == key_id, ApiKey.user_id == user.id))).scalar_one_or_none()
    if key_obj is None:  # 不存在或不属于当前用户时统一返回 404，避免暴露他人 ID 存在性
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="API Key 不存在")
    if key_obj.status == "revoked":  # 已永久吊销的密钥为终态，严禁重新启用或篡改配置
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="已永久吊销的 Key 不可修改")

    if req.name is not None:  # 传入新名称时去除首尾空白并更新
        key_obj.name = req.name.strip()
    if req.status is not None:  # 传入状态时在 active / disabled 之间切换
        key_obj.status = req.status
    if req.budget_limit_cny is not None:  # 传入新预算上限时量化为 6 位精度后更新
        key_obj.budget_limit_cny = quantize_cny(req.budget_limit_cny)
    if req.rpm_limit is not None:  # 传入新 RPM 限流值时更新
        key_obj.rpm_limit = req.rpm_limit
    if req.tpm_limit is not None:  # 传入新 TPM 限流值时更新
        key_obj.tpm_limit = req.tpm_limit

    await db.commit()  # 提交所有修改字段
    await db.refresh(key_obj)  # 刷新对象状态
    return _key_out(key_obj)  # 返回更新后的脱敏密钥信息


# DELETE /api/v1/keys/{key_id}：软删除方式永久吊销 API Key（保留历史 UsageLog 外键引用完整性）
@router.delete("/{key_id}")
async def revoke_key(key_id: int, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """永久吊销 API Key（保留历史账单外键关联，状态改为 revoked 立即拒绝后续推理调用）。"""
    # 同时校验 key_id 与 user_id 归属，杜绝越权吊销他人密钥
    key_obj = (await db.execute(select(ApiKey).where(ApiKey.id == key_id, ApiKey.user_id == user.id))).scalar_one_or_none()
    if key_obj is None:  # 未找到或无权操作时返回 404
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="API Key 不存在")
    key_obj.status = "revoked"  # 将状态永久置为 revoked（逻辑吊销而非物理 DELETE，避免破坏历史调用账单外键）
    await db.commit()  # 立即提交落库，网关后续鉴权读取到 revoked 将直接拒绝请求
    return {"id": key_id, "status": "revoked", "message": "API Key 已永久吊销"}  # 返回吊销确认结果
