"""誉天开放平台 — 钱包查询、充值下单、模拟支付幂等回调与资金流水路由。"""
from datetime import datetime, timezone  # 生成 UTC 时间戳前缀用于构造可读充值单号
import secrets  # 生成加密随机后缀避免高并发同秒下单号碰撞
from fastapi import APIRouter, Depends, Query  # 路由器、依赖注入与 URL 查询参数校验器
from sqlalchemy import desc, select  # 降序排序与异步 SELECT 查询构造器
from sqlalchemy.ext.asyncio import AsyncSession  # 异步数据库会话类型注解

from ..database import get_db  # 注入每请求独立的异步数据库会话
from ..models import RechargeOrder, User, Wallet, WalletLedger  # 导入充值订单、用户、钱包与资金账本 ORM 模型
from ..schemas import LedgerItemOut, RechargeCreateReq, RechargeOrderOut, WalletOut  # 导入钱包相关响应与请求 Schema
from ..security import get_current_user, require_kyc_verified  # 登录态依赖与实名认证合规硬门禁依赖
from ..services.billing import pay_recharge_order_idempotent, quantize_cny  # 导入幂等入账服务与人民币 6 位精度舍入工具



router = APIRouter(prefix="/api/v1/wallet", tags=["钱包与充值"])


def _order_out(o: RechargeOrder) -> RechargeOrderOut:
    return RechargeOrderOut(
        order_no=o.order_no,
        amount=float(o.amount),
        pay_channel=o.pay_channel,
        status=o.status,
        created_at=o.created_at,
        paid_at=o.paid_at
    )

@router.get("/info", response_model=WalletOut)
async def get_wallet_info(user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    w = (await db.execute(select(Wallet).where(Wallet.user_id == user.id))).scalar_one_or_none()
    if w is None:
        w = Wallet(user_id = user.id)
        db.add(w)
        await db.commit()
        await db.refresh(w)

    return WalletOut(
        available_balance=float(w.available_balance),
        frozen_balance=float(w.frozen_balance),
        total_recharged=float(w.total_recharged),
        total_spent=float(w.total_spent),
    )

# 创建待支付充值订单
@router.post("/recharge",response_model=RechargeOrderOut)
async def create_recharge_order(
    req:RechargeCreateReq,
    user: User = Depends(require_kyc_verified),
    db:AsyncSession = Depends(get_db),
):
    ts = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
    order_no = f"YT{ts}{secrets.token_hex(4).upper()}"

    order =  RechargeOrder(
        order_no = order_no,
        user_id = user.id,
        amount = quantize_cny(req.amount),
        pay_channel = req.pay_channel,
        status="pending",
    )
    db.add(order)
    await db.commit()
    await db.refresh(order)
    return _order_out(order)


@router.post("/recharge/{order_no}/mock-pay")
async def confirm_mock_pay(order_no: str, user=Depends(require_kyc_verified)):
    order, first_paid = await pay_recharge_order_idempotent(order_no, user.id)
    # 加锁
    return {
        "order": _order_out(order),
        "first_paid": first_paid,
        "message": "充值成功" if first_paid else "已支付，不要重复支付"
    }


@router.get("/orders", response_model=list[RechargeOrderOut])
async def list_oders(
    limit: int = Query(default=30, ge=1, le=200),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    rows = (
        await db.execute(
            select(RechargeOrder).where(RechargeOrder.user_id == user.id).order_by(desc(RechargeOrder.id)).limit(limit)
        )
    ).scalars().all()

    return [_order_out(o) for o in rows]  # 批量转换为响应模型列表

@router.get("/ledger", response_model=list[LedgerItemOut])
async def list_ledger(
    limit: int = Query(default=30, ge=1, le=100),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    rows = (
        await db.execute(
            select(WalletLedger).where(WalletLedger.user_id == user.id).order_by(desc(WalletLedger.id)).limit(limit)
        )
    ).scalars().all()
    return [
        LedgerItemOut(
            id=r.id,  # 流水主键 ID
            ref_id=r.ref_id,
            change_type=r.change_type,
            delta_available=r.delta_available,
            delta_frozen=r.delta_frozen,
            balance_after=r.balance_after,
            remark=r.remark,
            created_at=r.created_at,
        )
        for r in rows
    ]
'''
result = []

for r in rows:
    item = LedgerItemOut(id=r.id,.....)
    result.append(item)
return result
'''