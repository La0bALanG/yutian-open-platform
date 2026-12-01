"""誉天开放平台 — 账户注册、登录与当前用户信息路由。"""
from fastapi import APIRouter, Depends, HTTPException, status  # 路由器、依赖注入、异常抛出与 HTTP 状态码
from sqlalchemy import select  # 构造异步 SELECT 查询语句
from sqlalchemy.ext.asyncio import AsyncSession  # 异步数据库会话类型注解

from ..database import get_db  # 注入每请求独立的数据库会话
from ..models import User, Wallet  # 导入用户与资金钱包 ORM 模型
from ..schemas import AuthResp, LoginReq, RegisterReq, UserOut  # 导入认证相关请求/响应数据契约
from ..security import create_access_token, get_current_user, hash_password, verify_password  # 导入密码哈希、JWT 签发与鉴权依赖

# 创建账户认证子路由器，统一挂载在 /api/v1/auth 路径前缀下并归类到 Swagger“账户认证”分组
router = APIRouter(prefix="/api/v1/auth", tags=["账户认证"])


# 内部辅助函数：将 ORM User 模型对象安全转换为对外展示的 UserOut（屏蔽 password_hash）
def _to_user_out(user: User) -> UserOut:
    return UserOut(
        id=user.id,  # 用户主键 ID
        email=user.email,  # 标准化邮箱
        username=user.username,  # 用户昵称
        role=user.role,  # 账户角色
        kyc_status=user.kyc_status,  # 当前实名状态
        created_at=user.created_at,  # 注册时间
    )


# POST /api/v1/auth/register：新用户注册接口，成功时返回 HTTP 201 Created 与登录令牌
@router.post("/register", response_model=AuthResp, status_code=status.HTTP_201_CREATED)
async def register(req: RegisterReq, db: AsyncSession = Depends(get_db)):
    """注册新开发者账户，自动初始化零余额资金钱包（初始为未实名状态）。"""
    email_norm = req.email.strip().lower()  # 邮箱统一去空白并转小写，避免大小写不同造成重复注册
    # 查询该邮箱是否已被占用
    exists = (await db.execute(select(User).where(User.email == email_norm))).scalar_one_or_none()
    if exists is not None:  # 邮箱已存在时返回 409 Conflict 冲突提示
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="该邮箱已注册，请直接登录")

    # 构造新用户 ORM 实例（密码经 bcrypt 加盐哈希，默认普通开发者且未实名）
    user = User(
        email=email_norm,  # 标准化后的唯一邮箱
        username=req.username.strip(),  # 去除首尾空白的昵称
        password_hash=hash_password(req.password),  # 生成 bcrypt 密文，明文密码用后即弃
        role="user",  # 注册默认授予普通用户角色
        kyc_status="unverified",  # 初始为未实名状态，后续需完成 KYC 才可充值和领 Key
    )
    db.add(user)  # 将新用户加入当前事务暂存区
    await db.flush()  # 在同一事务内预执行 INSERT，立即获取数据库分配的自增 user.id 供钱包外键使用
    db.add(Wallet(user_id=user.id))  # 原子同步创建对应零余额资金钱包，保证“一户一钱包”不变量
    await db.commit()  # 一次性提交用户与钱包两条记录，任一失败自动回滚
    await db.refresh(user)  # 刷新对象以回填数据库生成的默认值（如 created_at）

    token = create_access_token(user.id, user.email, user.role)  # 注册完成即签发 JWT，实现“注册后自动登录”体验
    return AuthResp(access_token=token, user=_to_user_out(user))  # 返回访问令牌与脱敏用户信息


# POST /api/v1/auth/login：开发者邮箱密码登录接口
@router.post("/login", response_model=AuthResp)
async def login(req: LoginReq, db: AsyncSession = Depends(get_db)):
    """邮箱密码登录，校验 bcrypt 哈希并签发 JWT。"""
    email_norm = req.email.strip().lower()  # 对输入邮箱执行与注册一致的小写标准化
    # 按邮箱检索对应用户记录
    user = (await db.execute(select(User).where(User.email == email_norm))).scalar_one_or_none()
    # 用户不存在或密码不匹配时统一返回模糊提示，避免暴露“该邮箱是否已注册”给攻击者做账号枚举
    if user is None or not verify_password(req.password, user.password_hash):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="邮箱或密码错误")
    if not user.is_active:  # 密码虽正确但账号已被管理员禁用，返回 403 禁止登录
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="该账号已被禁用")

    token = create_access_token(user.id, user.email, user.role)  # 认证通过，签发新 JWT 访问令牌
    return AuthResp(access_token=token, user=_to_user_out(user))  # 返回令牌与当前用户资料


# GET /api/v1/auth/me：获取当前登录用户资料（前端页面刷新时调用以恢复登录态和最新 KYC 状态）
@router.get("/me", response_model=UserOut)
async def get_me(user: User = Depends(get_current_user)):
    """返回当前登录用户的基本资料与实名状态。"""
    return _to_user_out(user)  # 直接转换并返回经 get_current_user 加载的当前用户对象
