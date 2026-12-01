"""誉天开放平台 — 密码哈希、JWT 鉴权、API Key 哈希与实名认证门禁依赖。"""
from datetime import datetime, timedelta, timezone  # 计算 JWT 签发时间（iat）与过期时间（exp）
import hashlib  # 计算 API Key 的 SHA-256 不可逆摘要，避免数据库明文落盘
import secrets  # 使用操作系统密码学安全随机源（CSPRNG）生成高熵 API Key
import bcrypt  # 原生 bcrypt 慢哈希算法（自带随机盐，稳定兼容 Python 3.11~3.14）
import jwt  # PyJWT 库，用于签发与验证 JWT 登录令牌
from fastapi import Depends, HTTPException, status  # FastAPI 依赖注入声明、HTTP 异常与标准状态码常量
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer  # 自动从 Authorization: Bearer <token> 提取凭证
from sqlalchemy import select  # 构造异步 SELECT 查询语句
from sqlalchemy.ext.asyncio import AsyncSession  # 异步数据库会话类型注解

from .config import settings  # 导入 JWT 密钥、算法与有效期配置
from .database import get_db  # 导入数据库会话依赖
from .models import User  # 导入用户 ORM 模型

# 定义 Bearer 鉴权提取器；auto_error=False 表示缺少请求头时不抛默认英文 403，交由下方返回自定义中文 401
bearer_scheme = HTTPBearer(auto_error=False)


# 密码加密函数：每次调用都会生成独立随机盐，相同明文密码也会得到不同密文
def hash_password(plain: str) -> str:
    """使用 bcrypt 生成随机盐并哈希用户明文密码。"""
    # 将密码转为 UTF-8 字节后用 10 轮成本因子加盐哈希，再解码为 ASCII 字符串存库
    return bcrypt.hashpw(plain.encode("utf-8"), bcrypt.gensalt(rounds=10)).decode("utf-8")


# 密码核验函数：由 bcrypt 内部完成恒定时间比对，防御时序侧信道攻击
def verify_password(plain: str, hashed: str) -> bool:
    """恒定时间校验明文密码与数据库 bcrypt 哈希是否匹配。"""
    try:
        # 从 hashed 中自动提取盐值并重新计算比对，返回布尔结果
        return bcrypt.checkpw(plain.encode("utf-8"), hashed.encode("utf-8"))
    except Exception:  # 若数据库中密文格式异常损坏，兜底视为校验失败而非触发 500 崩溃
        return False


# 登录/注册成功后生成无状态 JWT 令牌，供前端控制台后续管理面接口鉴权
def create_access_token(user_id: int, email: str, role: str) -> str:
    """签发带过期时间的 JWT Access Token。"""
    now = datetime.now(timezone.utc)  # 取当前 UTC 时间作为签发基准
    # 组装标准 JWT 载荷（Claims）
    payload = {
        "sub": str(user_id),  # Subject：主体用户 ID（JWT 规范要求为字符串）
        "email": email,  # 冗余携带邮箱便于调试与日志追踪
        "role": role,  # 携带角色标识（实际权限判定仍以查库最新角色为准）
        "iat": int(now.timestamp()),  # Issued At：令牌签发时间戳（秒）
        "exp": int((now + timedelta(hours=settings.jwt_expire_hours)).timestamp()),  # Expiration：令牌过期时间戳（秒）
    }
    # 使用平台密钥与 HS256 算法对载荷签名并返回紧凑型 JWT 字符串
    return jwt.encode(payload, settings.jwt_secret, algorithm=settings.jwt_algorithm)


# 验证 JWT 签名有效性与时效性，解码出内部载荷字典
def decode_access_token(token: str) -> dict:
    """校验并解码 JWT Token，过期或篡改时抛出 401。"""
    try:
        # 显式限定 algorithms 列表，防止算法降级攻击（如 alg=none）
        return jwt.decode(token, settings.jwt_secret, algorithms=[settings.jwt_algorithm])
    except jwt.ExpiredSignatureError as exc:  # 令牌超过 exp 过期时间
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="登录状态已过期，请重新登录") from exc
    except jwt.InvalidTokenError as exc:  # 签名不匹配、格式损坏或被篡改
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="无效的访问令牌") from exc


# 生成平台自定义前缀的高熵 API Key，并同步产出脱敏前缀与落库哈希
def generate_api_key() -> tuple[str, str, str]:
    """生成高熵 sk-yt- API Key，返回 (明文Key, 脱敏展示前缀, SHA-256哈希)。"""
    raw = "sk-yt-" + secrets.token_hex(24)  # 生成 24 字节（48 位十六进制，192 bit 熵）随机密钥，极难暴力碰撞
    prefix = f"{raw[:12]}...{raw[-4:]}"  # 截取前 12 位与后 4 位拼装脱敏串，供前端控制台列表安全展示
    key_hash = hash_api_key(raw)  # 计算明文 Key 的 SHA-256 哈希用于落库与后续鉴权比对
    return raw, prefix, key_hash  # 返回三元组：明文仅展示一次，前缀和哈希持久化入库


# 计算 API Key 哈希：因随机 Key 熵值已足够高，使用快速 SHA-256 即可兼顾防拖库与高并发网关低延迟鉴权
def hash_api_key(plain_key: str) -> str:
    """对明文 API Key 执行 SHA-256 哈希，数据库仅存此值。"""
    return hashlib.sha256(plain_key.strip().encode("utf-8")).hexdigest()  # 去首尾空白后编码为 UTF-8 并输出 64 位十六进制摘要


# FastAPI 鉴权依赖：挂载在需要登录态的控制台路由上，自动解析令牌并返回当前 User 对象
async def get_current_user(
    creds: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),  # 提取 Authorization 头中的 Bearer Token
    db: AsyncSession = Depends(get_db),  # 注入本次请求的异步数据库会话
) -> User:
    """控制台管理面统一认证依赖：解析 Bearer JWT 并加载当前活跃用户。"""
    if creds is None or not creds.credentials:  # 未携带 Authorization 头或凭证为空，直接返回 401
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="请先登录誉天开放平台")
    payload = decode_access_token(creds.credentials)  # 验签并解码 JWT 载荷（无效/过期会在内部抛 401）
    user_id = int(payload["sub"])  # 从载荷主体字段还原整型用户 ID
    result = await db.execute(select(User).where(User.id == user_id))  # 按主键实时回查数据库，确保获取最新实名与启停状态
    user = result.scalar_one_or_none()  # 提取唯一用户对象，不存在时为 None
    if user is None or not user.is_active:  # 账号已被删除或被管理员禁用时拒绝访问
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="账号不存在或已禁用")
    return user  # 鉴权通过，返回 ORM User 实例供路由函数使用


# FastAPI 组合依赖：在登录认证之上叠加“已通过个人实名认证”合规硬门禁
async def require_kyc_verified(user: User = Depends(get_current_user)) -> User:
    """合规硬门禁依赖：未完成个人实名认证时拦截充值与 API Key 申请。"""
    if user.kyc_status != "verified":  # 只要未达到 verified 状态（含未认证/审核中/已驳回），一律拦截
        # 返回 403 且采用结构化 detail，便于前端识别 code="KYC_REQUIRED" 后直接弹窗引导去实名页
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,  # HTTP 403 无权限状态码
            detail={
                "code": "KYC_REQUIRED",  # 机器可读业务错误码
                "message": "根据平台合规要求，请先完成个人身份实名认证后再进行充值或创建 API Key。",  # 面向用户的中文提示
                "kyc_status": user.kyc_status,  # 回传当前真实审核状态，供前端展示对应文案
            },
        )
    return user  # 实名状态正常，放行并返回用户对象


# FastAPI 管理员权限依赖：在登录认证之上叠加角色检查，保护后台审核等敏感接口
async def require_admin(user: User = Depends(get_current_user)) -> User:
    """管理员权限校验依赖（用于人工审核实名或管理节点）。"""
    if user.role != "admin":  # 非 admin 角色一律拒绝，防止普通开发者越权调用管理接口
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="需要管理员权限")
    return user  # 管理员校验通过，放行并返回用户对象
