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

# 创建钱包与充值子路由器，挂载在 /api/v1/wallet 前缀下
router = APIRouter(prefix="/api/v1/wallet", tags=["钱包与充值"])


# 内部辅助函数：将 ORM RechargeOrder 转换为前端响应结构，并将 Decimal 金额转为 float
def _order_out(o: RechargeOrder) -> RechargeOrderOut:
    return RechargeOrderOut(
        order_no=o.order_no,  # 业务唯一订单号
        amount=float(o.amount),  # 订单金额（元）
        pay_channel=o.pay_channel,  # 支付渠道标识
        status=o.status,  # 订单当前状态
        created_at=o.created_at,  # 下单时间
        paid_at=o.paid_at,  # 支付成功时间（未支付为 None）
    )


# GET /api/v1/wallet/info：查询当前登录用户的资金钱包余额概览
@router.get("/info", response_model=WalletOut)
async def get_wallet_info(user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """获取当前用户可用余额、冻结余额、累计充值与累计消费。"""
    # 按主键 user_id 查询当前用户的资金钱包
    w = (await db.execute(select(Wallet).where(Wallet.user_id == user.id))).scalar_one_or_none()
    if w is None:  # 兜底自愈逻辑：若历史导入账号缺失钱包行，则现场自动补建零余额钱包
        w = Wallet(user_id=user.id)  # 初始化默认全 0 钱包对象
        db.add(w)  # 加入会话
        await db.commit()  # 提交落库
        await db.refresh(w)  # 刷新读取数据库默认值
    # 将 6 位精度 Decimal 字段统一转为 float 封装返回
    return WalletOut(
        available_balance=float(w.available_balance),  # 当前可用余额
        frozen_balance=float(w.frozen_balance),  # 流式推理预冻结金额
        total_recharged=float(w.total_recharged),  # 历史累计充值额
        total_spent=float(w.total_spent),  # 历史累计消费额
    )


# POST /api/v1/wallet/recharge：创建待支付充值订单（未实名会被 require_kyc_verified 拦截返回 403）
@router.post("/recharge", response_model=RechargeOrderOut)
async def create_recharge_order(
    req: RechargeCreateReq,  # 经 Pydantic 校验后的充值金额与渠道参数
    user: User = Depends(require_kyc_verified),  # 合规门禁：必须先完成个人实名认证
    db: AsyncSession = Depends(get_db),  # 异步数据库会话
):
    """创建模拟充值订单（需通过实名认证门禁），返回唯一幂等订单号。"""
    ts = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")  # 生成 14 位 UTC 时间戳（精确到秒）便于按单号肉眼追溯时间
    order_no = f"YT{ts}{secrets.token_hex(4).upper()}"  # 拼接“YT + 时间戳 + 8 位大写随机十六进制”，全局唯一且难以猜测
    # 构造初始状态为 pending（待支付）的充值订单记录
    order = RechargeOrder(
        order_no=order_no,  # 业务唯一单号
        user_id=user.id,  # 下单用户 ID
        amount=quantize_cny(req.amount),  # 规范量化到 6 位小数精度（0.000001 元）
        pay_channel=req.pay_channel,  # 模拟渠道（alipay_sim / wechat_sim）
        status="pending",  # 初始待支付状态，等待支付回调推进到 paid
    )
    db.add(order)  # 写入待提交会话
    await db.commit()  # 持久化订单到数据库
    await db.refresh(order)  # 刷新回填自增 ID 与创建时间
    return _order_out(order)  # 返回新创建的待支付订单信息


# POST /api/v1/wallet/recharge/{order_no}/mock-pay：模拟第三方支付网关回调确认接口
@router.post("/recharge/{order_no}/mock-pay")
async def confirm_mock_pay(order_no: str, user: User = Depends(require_kyc_verified)):
    """模拟第三方支付成功回调（严格幂等：对同一订单重复并发回调仅入账一次）。"""
    # 调用账单服务层的原子加锁幂等入账函数：内部校验订单归属与状态机，并同步记钱包与账本流水
    order, first_paid = await pay_recharge_order_idempotent(order_no, user.id)
    return {
        "order": _order_out(order),  # 最新已支付订单详情
        "first_paid": first_paid,  # True 表示本次为首次真正入账，False 表示重复回调被幂等拦截
        "message": "充值成功并已入账" if first_paid else "订单已支付（幂等拦截，未重复入账）",  # 根据是否首次入账返回对应中文提示
    }


# GET /api/v1/wallet/orders：查询当前用户的历史充值订单列表（倒序）
@router.get("/orders", response_model=list[RechargeOrderOut])
async def list_orders(
    limit: int = Query(default=30, ge=1, le=200),  # 返回条数上限（默认 30，限制在 1~200 防全表拖库）
    user: User = Depends(get_current_user),  # 当前登录用户（数据隔离条件）
    db: AsyncSession = Depends(get_db),  # 异步数据库会话
):
    """查询当前用户的历史充值订单列表。"""
    # 严格按 user_id 隔离过滤，按 ID 倒序截取最新 limit 条记录
    rows = (
        await db.execute(
            select(RechargeOrder).where(RechargeOrder.user_id == user.id).order_by(desc(RechargeOrder.id)).limit(limit)
        )
    ).scalars().all()
    return [_order_out(o) for o in rows]  # 批量转换为响应模型列表


# GET /api/v1/wallet/ledger：查询当前用户的复式资金变动流水账本（支持对账审计）
@router.get("/ledger", response_model=list[LedgerItemOut])
async def list_ledger(
    limit: int = Query(default=50, ge=1, le=200),  # 查询条数上限（默认 50，最大 200）
    user: User = Depends(get_current_user),  # 当前登录用户
    db: AsyncSession = Depends(get_db),  # 异步数据库会话
):
    """查询不可篡改复式资金变动明细账本。"""
    # 仅查询当前用户的流水并按最新记账顺序倒排
    rows = (
        await db.execute(
            select(WalletLedger).where(WalletLedger.user_id == user.id).order_by(desc(WalletLedger.id)).limit(limit)
        )
    ).scalars().all()
    # 逐条转换为 LedgerItemOut，将高精度 Decimal 转为 float 方便前端展示
    return [
        LedgerItemOut(
            id=r.id,  # 流水主键 ID
            ref_id=r.ref_id,  # 关联业务单号（充值单号或推理请求 ID）
            change_type=r.change_type,  # 变动类型（recharge/freeze/settle/refund）
            delta_available=float(r.delta_available),  # 可用余额变动值
            delta_frozen=float(r.delta_frozen),  # 冻结余额变动值
            balance_after=float(r.balance_after),  # 变动后的可用余额快照
            remark=r.remark,  # 流水中文说明
            created_at=r.created_at,  # 记账时间
        )
        for r in rows  # 遍历查询结果集构造响应列表
    ]
