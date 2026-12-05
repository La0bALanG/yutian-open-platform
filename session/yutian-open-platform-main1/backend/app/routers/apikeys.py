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

router = APIRouter(prefix="/api/v1/keys", tags=["apikey"])

def _key_out(key: ApiKey) -> ApiKey:
    return ApiKeyOut(
        id=key.id,
        name=key.name,
        key_prefix=key.key_prefix,
        status=key.status,
        budget_limit_cny=key.budget_limit_cny,
        spent_cny=key.spent_cny,
        rpm_limit=key.rpm_limit,
        tpm_limit=key.tpm_limit,
        last_used_at=key.last_used_at,
        created_at=key.created_at,
    )

# GET /api/v1/keys：列出当前开发者名下的所有 API Key（含已禁用与已吊销的历史密钥，方便对账）
@router.get("", response_model=list[ApiKeyOut])
async def list_keys(
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    rows = (
        await db.execute(
            select(ApiKey).where(ApiKey.user_id == user.id).order_by(desc(ApiKey.id))
        )
    ).scalars().all()
    return [_key_out(key) for key in rows]  # 批量转换为响应模型列表

# POST /api/v1/keys：新建高熵 sk-yt- API Key，成功返回 HTTP 201 并一次性展示明文密钥
@router.post("", response_model=ApiKeyCreateResp, status_code=status.HTTP_201_CREATED)
async def create_key(
    req:ApiKeyCreateReq,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):

    '''
    select wallet where wallet.user_id == user.id
    '''
    # 校验余额>0 要符合充值后申请key的业务闭环，近第一次返回明文
    wallet = (db.execute(select(Wallet).where(Wallet.user_id == user.id))).scalar_one_or_none

# 钱包余额会扣成负数
# 预扣费 中转站

    if wallet is None or wallet.available_balance <= 0 and wallet.total_recharged <= 0:
        raise HTTPException(
            status_code=status.HTTP_402_PAYMENT_REQUIRED,
            detail={
                "code" = "PAYMENT_REQUIRED",
                "message" = "申请一个key之前请先完成账户的充值",
            },
        )

    raw,prefix,key_hash = generate_api_key()

    key_obj = ApiKey(
        user_id = user.id,
        name=req.name.strip(),
        key_prefix=prefix,
        key_hash=key_hash,
        status="active",
        budget_limit_cny = req.budget_limit_cny,
        rpm_limit=req.rpm_limit,
        tpm_limit=req.tpm_limit
    )
    db.add(key_obj)
    # 要先把key入库，再给用户
    await db.commit()
    await db.refresh(key_obj)

    return ApiKeyCreateResp(plain_key=raw)

# PATCH /api/v1/keys/{key_id}：局部更新指定 API Key 的名称、状态和RPM TPM
@router.patch("/{key_id}", response_model=ApiKeyOut)
async def update_key(
    key_id:int,
    req:ApiKeyUpdateReq,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):    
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

    await db.commit()
    await db.refresh(key_obj)
    return _key_out(key_obj)

# DELETE /api/v1/keys/{key_id}：软删除方式永久吊销 API Key（保留历史 UsageLog 外键引用完整性）
@router.delete("/{key_id}")
async def revoke_key(
    key_id:int,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    key_obj = (await db.execute(select(ApiKey).where(ApiKey.id == key_id, ApiKey.user_id == user.id))).scalar_one_or_none()
    if key_obj is None:  # 不存在或不属于当前用户时统一返回 404，避免暴露他人 ID 存在性
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="API Key 不存在")
    key_obj.status = "revoked"
    await db.commit()
    # await db.refresh(key_obj)
    return {"id": key_id, "status": "revoked", "message": "API Key 已永久吊销"}  # 返回吊销确认结果