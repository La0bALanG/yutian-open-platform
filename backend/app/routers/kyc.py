"""誉天开放平台 — 个人身份实名认证（KYC）提交、查询与管理员审核路由。"""
from fastapi import APIRouter, Depends, HTTPException, status  # 路由器、依赖注入、异常与 HTTP 状态码
from sqlalchemy import desc, select  # 降序排序修饰符与异步 SELECT 构造器
from sqlalchemy.ext.asyncio import AsyncSession  # 异步数据库会话类型注解

from ..config import settings  # 读取 kyc_auto_approve 自动审核开关配置
from ..database import get_db  # 异步数据库会话依赖
from ..models import KycRecord, User, utcnow  # 导入实名记录表、用户表与 UTC 时间工厂
from ..schemas import KycRecordOut, KycReviewReq, KycSubmitReq  # 导入实名认证请求与响应 Schema
from ..security import get_current_user, require_admin  # 导入登录态依赖与管理员权限门禁
from ..services.kyc_verifier import (  # 导入实名核验器与敏感信息脱敏/哈希函数
    hash_id_card,  # 身份证号 SHA-256 哈希（防一证多绑）
    mask_id_card,  # 身份证号前 4 后 4 脱敏
    mask_phone,  # 手机号前 3 后 4 脱敏
    validate_cn_id_card,  # GB 11643-1999 身份证三层校验
    validate_phone,  # 中国大陆 11 位手机号校验
    validate_real_name,  # 真实中文姓名格式校验
)

# 创建实名认证子路由器，统一挂载在 /api/v1/kyc 前缀下
router = APIRouter(prefix="/api/v1/kyc", tags=["实名认证"])


# 内部辅助函数：将 ORM KycRecord 对象映射为对外响应模型（不含 id_card_hash 等内部字段）
def _to_out(rec: KycRecord) -> KycRecordOut:
    return KycRecordOut(
        id=rec.id,  # 实名记录 ID
        user_id=rec.user_id,  # 所属用户 ID
        real_name=rec.real_name,  # 真实姓名
        id_card_masked=rec.id_card_masked,  # 脱敏身份证号
        phone_masked=rec.phone_masked,  # 脱敏手机号
        status=rec.status,  # 当前审核状态
        reject_reason=rec.reject_reason,  # 驳回原因（若有）
        submitted_at=rec.submitted_at,  # 最近提交时间
        verified_at=rec.verified_at,  # 审核通过时间（若有）
    )


# GET /api/v1/kyc/status：前端查询当前用户的实名状态、平台是否开启自动审批及最新提交记录
@router.get("/status")
async def get_kyc_status(user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """查询当前用户的实名认证状态及最新脱敏提交记录。"""
    # 按记录 ID 倒序仅取最新一条，获取用户最近一次提交的实名资料
    rec = (
        await db.execute(select(KycRecord).where(KycRecord.user_id == user.id).order_by(desc(KycRecord.id)).limit(1))
    ).scalar_one_or_none()
    return {
        "kyc_status": user.kyc_status,  # 用户表上的当前实名状态
        "auto_approve_enabled": settings.kyc_auto_approve,  # 告知前端当前是否开启自动秒过模式
        "record": _to_out(rec) if rec else None,  # 有记录则返回脱敏详情，从未提交则返回 None
    }


# POST /api/v1/kyc/submit：提交或重新提交个人实名资料
@router.post("/submit", response_model=KycRecordOut)
async def submit_kyc(req: KycSubmitReq, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """提交个人身份实名信息：强制校验 GB 11643 身份证校验位、手机号格式与身份证防重复绑定。"""
    if user.kyc_status == "verified":  # 已完成实名的账户禁止重复提交覆盖
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="您已完成实名认证，无需重复提交")
    if not validate_real_name(req.real_name):  # 校验真实姓名是否为合法中文字符
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="请输入 2~20 位合法中文姓名")
    ok_id, reason = validate_cn_id_card(req.id_card)  # 执行国标 18 位身份证格式、出生日期与校验位核验
    if not ok_id:  # 任一校验失败则返回具体原因（422 语义参数错误）
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=reason)
    if not validate_phone(req.phone):  # 校验 11 位中国大陆手机号格式
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="请输入合法的 11 位中国大陆手机号")

    id_hash = hash_id_card(req.id_card)  # 计算标准化身份证号的 SHA-256 哈希，用于全局防重与落库
    # 防止同一个身份证号被多个平台账号重复实名绑定（检查其他 user_id 下是否存在相同哈希）
    dup = (
        await db.execute(select(KycRecord).where(KycRecord.id_card_hash == id_hash, KycRecord.user_id != user.id))
    ).scalar_one_or_none()
    if dup is not None:  # 已被他人绑定时抛 409 Conflict
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="该身份证号已绑定其他账号")

    # 查询当前用户自己是否曾用同一身份证提交过（例如被人工驳回后修改信息重新提交），避免触发 id_card_hash 唯一键冲突
    old_self = (await db.execute(select(KycRecord).where(KycRecord.id_card_hash == id_hash, KycRecord.user_id == user.id))).scalar_one_or_none()
    new_status = "verified" if settings.kyc_auto_approve else "pending"  # 根据环境开关决定立刻通过还是进入待审队列
    now = utcnow()  # 统一时间戳，保证 submitted_at 与 verified_at 一致
    if old_self is not None:  # 本人历史记录存在时，原地更新该记录字段
        old_self.real_name = req.real_name.strip()  # 更新真实姓名
        old_self.id_card_masked = mask_id_card(req.id_card)  # 刷新脱敏身份证展示串
        old_self.phone_masked = mask_phone(req.phone)  # 刷新脱敏手机号展示串
        old_self.status = new_status  # 重置为最新状态（verified 或 pending）
        old_self.reject_reason = None  # 清空历史驳回原因
        old_self.submitted_at = now  # 刷新最新提交时间
        old_self.verified_at = now if new_status == "verified" else None  # 自动通过则写入通过时间，否则置空
        rec = old_self  # 统一变量名供后续刷新与返回
    else:  # 首次提交，新建实名记录（只存脱敏值与哈希，绝不落库明文身份证与明文手机号）
        rec = KycRecord(
            user_id=user.id,  # 关联当前登录用户
            real_name=req.real_name.strip(),  # 去除首尾空白的姓名
            id_card_masked=mask_id_card(req.id_card),  # 脱敏身份证号
            id_card_hash=id_hash,  # 唯一防重哈希
            phone_masked=mask_phone(req.phone),  # 脱敏手机号
            status=new_status,  # 审核状态
            submitted_at=now,  # 提交时间
            verified_at=now if new_status == "verified" else None,  # 自动审核通过时记录通过时间
        )
        db.add(rec)  # 加入待插入事务队列

    user.kyc_status = new_status  # 同步更新用户表冗余状态字段，保持两表严格一致
    await db.commit()  # 原子提交实名记录与用户状态变更
    await db.refresh(rec)  # 刷新获取新插入记录的主键 ID 等数据库字段
    return _to_out(rec)  # 返回脱敏后的最新实名记录


# GET /api/v1/kyc/admin/list：管理员列表查询接口，受 require_admin 权限依赖保护
@router.get("/admin/list", response_model=list[KycRecordOut])
async def admin_list_kyc(_admin: User = Depends(require_admin), db: AsyncSession = Depends(get_db)):
    """管理员查看全部实名提交记录（用于关闭自动审核后的人工审批演示）。"""
    # 按主键倒序查询最近 100 条实名提交记录
    rows = (await db.execute(select(KycRecord).order_by(desc(KycRecord.id)).limit(100))).scalars().all()
    return [_to_out(r) for r in rows]  # 批量转换为脱敏响应列表返回


# POST /api/v1/kyc/admin/{record_id}/review：管理员人工通过或驳回指定实名申请
@router.post("/admin/{record_id}/review", response_model=KycRecordOut)
async def admin_review_kyc(
    record_id: int, req: KycReviewReq, _admin: User = Depends(require_admin), db: AsyncSession = Depends(get_db)
):
    """管理员通过或驳回实名认证申请。"""
    # 按主键查询目标实名记录
    rec = (await db.execute(select(KycRecord).where(KycRecord.id == record_id))).scalar_one_or_none()
    if rec is None:  # 记录不存在时返回 404
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="实名记录不存在")
    # 同步查出该记录对应的用户主表行，准备级联更新其冗余 kyc_status 字段
    target_user = (await db.execute(select(User).where(User.id == rec.user_id))).scalar_one_or_none()
    if req.approve:  # 管理员审核通过分支
        rec.status = "verified"  # 将记录状态置为已认证
        rec.reject_reason = None  # 清空可能残留的历史驳回说明
        rec.verified_at = utcnow()  # 写入审核通过 UTC 时间戳
        if target_user:  # 若对应用户存在，同步放开用户的实名门禁状态
            target_user.kyc_status = "verified"
    else:  # 管理员驳回申请分支
        rec.status = "rejected"  # 将记录状态置为已驳回
        rec.reject_reason = req.reject_reason or "资料核验未通过，请核对后重新提交"  # 优先使用管理员填写理由，未填则给默认提示
        if target_user:  # 同步将用户状态标记为已驳回，前端据此展示驳回原因并允许重新提交
            target_user.kyc_status = "rejected"
    await db.commit()  # 在同一事务中提交审核记录与用户表状态更新
    await db.refresh(rec)  # 刷新记录以返回最新持久化结果
    return _to_out(rec)  # 返回更新后的脱敏实名记录
