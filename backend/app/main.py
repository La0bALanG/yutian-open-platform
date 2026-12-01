"""誉天开放平台 — FastAPI 主应用入口（集成生命周期探活、默认种子账户与预置前端静态托管）。"""
from contextlib import asynccontextmanager  # 管理 FastAPI lifespan 启动初始化与优雅停机清理
from decimal import Decimal  # 构造种子账户精确十进制初始余额
import os  # 拼接与检查前端构建产物（frontend/dist）目录与静态文件路径
from fastapi import FastAPI  # ASGI 主应用框架核心类
from fastapi.middleware.cors import CORSMiddleware  # 跨域资源共享中间件（暴露自定义可观测响应头）
from fastapi.responses import FileResponse, JSONResponse  # 返回前端静态文件与 JSON 响应
from fastapi.staticfiles import StaticFiles  # 挂载前端打包后的 /assets 静态资源目录
from sqlalchemy import select  # 幂等查询默认种子账号是否已存在

from .config import settings  # 全局运行时配置单例
from .database import AsyncSessionLocal, init_db  # 异步数据库会话工厂与自动建表函数
from .models import KycRecord, User, Wallet, WalletLedger, utcnow  # 用户、实名、钱包与流水模型
from .routers import apikeys, auth, clusters, kyc, openai_proxy, usage, wallet  # 导入管理面与数据面 7 组业务路由
from .security import hash_password  # 生成种子账号的加盐哈希密码
from .services.kyc_verifier import hash_id_card, mask_id_card, mask_phone  # 身份证哈希、脱敏与手机号脱敏工具
from .services.ratelimit import rate_limiter  # 全局双后端滑动窗口限流器单例
from .services.router_engine import router_engine  # 全局异构双集群路由引擎单例


async def _seed_default_accounts() -> None:
    """首次冷启动时幂等创建 1 个管理员与 1 个已完成实名和初始充值的演示账号，方便开箱体验。"""
    async with AsyncSessionLocal() as db:  # 开启初始化短会话
        # 1. 幂等检查并初始化平台管理员账号（admin@yutian.ai）
        admin = (await db.execute(select(User).where(User.email == "admin@yutian.ai"))).scalar_one_or_none()
        if admin is None:
            admin = User(
                email="admin@yutian.ai",  # 默认管理员登录邮箱
                username="誉天平台管理员",  # 管理员显示昵称
                password_hash=hash_password("Admin123456"),  # 加盐哈希存储密码
                role="admin",  # 管理员角色标识
                kyc_status="verified",  # 预置已实名状态
            )
            db.add(admin)  # 添加用户记录
            await db.flush()  # 刷新以获取自增 admin.id 供钱包外键关联
            db.add(Wallet(user_id=admin.id, available_balance=Decimal("1000.000000"), total_recharged=Decimal("1000.000000")))  # 预置 1000 元演示额度

        # 2. 幂等检查并初始化开箱即用的演示开发者账号（demo@yutian.ai）
        demo = (await db.execute(select(User).where(User.email == "demo@yutian.ai"))).scalar_one_or_none()
        if demo is None:
            demo = User(
                email="demo@yutian.ai",  # 默认演示账号邮箱
                username="誉天演示开发者",  # 开发者显示昵称
                password_hash=hash_password("Demo123456"),  # 加盐哈希存储密码
                role="user",  # 普通开发者角色
                kyc_status="verified",  # 预置通过实名，学员登录即可直接体验建 Key 与 Playground
            )
            db.add(demo)  # 添加用户记录
            await db.flush()  # 获取自增 demo.id
            # 写入配套脱敏与哈希后的实名认证档案（遵循最小化明文留存合规原则）
            db.add(
                KycRecord(
                    user_id=demo.id,  # 关联演示用户 ID
                    real_name="张誉天",  # 演示实名姓名
                    id_card_masked=mask_id_card("42010219950615001X"),  # 脱敏身份证号供前端展示
                    id_card_hash=hash_id_card("42010219950615001X"),  # 身份证单向哈希用于防重复注册校验
                    phone_masked=mask_phone("13800138000"),  # 脱敏手机号
                    status="verified",  # 认证状态：已通过
                    verified_at=utcnow(),  # 记录认证通过时间
                )
            )
            # 初始化 50 元演示体验钱包（与下方初始流水总额严格守恒）
            db.add(
                Wallet(
                    user_id=demo.id,
                    available_balance=Decimal("50.000000"),
                    total_recharged=Decimal("50.000000"),
                )
            )
            # 补记一笔初始赠送充值流水，保证账本对账闭环
            db.add(
                WalletLedger(
                    user_id=demo.id,
                    ref_id="YT_SEED_DEMO_001",  # 种子赠送业务单号
                    change_type="recharge",  # 流水类型：充值入账
                    delta_available=Decimal("50.000000"),  # 可用余额增加 50 元
                    delta_frozen=Decimal("0.000000"),  # 冻结余额无变化
                    balance_after=Decimal("50.000000"),  # 变动后余额快照
                    remark="平台体验初始赠送余额",  # 备注说明
                )
            )
        await db.commit()  # 原子提交全部种子数据


@asynccontextmanager
async def lifespan(_app: FastAPI):
    """管理平台启动初始化（建表、加载异构路由表、初始化限流器与后台探活）与优雅关停。"""
    await init_db()  # 1. 自动创建缺失的数据库表结构（SQLite/PG 通用）
    await _seed_default_accounts()  # 2. 幂等写入管理员与演示开发者种子账号
    router_engine.load_config()  # 3. 加载 YAML 异构集群拓扑契约与虚拟模型价目表
    await rate_limiter.init()  # 4. 初始化 Redis 限流器（未配置或不可达时自动降级内存模式）
    await router_engine.start_health_probes()  # 5. 执行首轮探活并拉起后台周期健康探测协程
    try:
        yield  # 应用进入正常对外提供服务阶段
    finally:  # 进程收到 SIGTERM/SIGINT 退出信号时依次优雅释放后台资源
        await router_engine.stop_health_probes()  # 停止后台周期探活任务
        await rate_limiter.close()  # 关闭 Redis 异步连接池


# 实例化 FastAPI 主应用对象并绑定生命周期管理器
app = FastAPI(
    title=settings.app_name,  # Swagger/OpenAPI 文档标题
    version="1.0.0",  # 平台 API 版本号
    description="企业级大模型 API 开放平台（异构 NVIDIA L40S + 华为昇腾 910B1 双集群调度与商业计费网关）",
    lifespan=lifespan,  # 挂载启动与关停生命周期钩子
)

# 放开本地前后端开发联调 CORS（生产由 Nginx 同域反代时亦可按需收紧）
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],  # 允许任意前端源跨域调用（便于本地 Vite 与远程访问调试）
    allow_credentials=True,  # 允许携带认证凭据
    allow_methods=["*"],  # 允许全部 HTTP 方法
    allow_headers=["*"],  # 允许携带 Authorization、X-Yutian-Policy 等自定义请求头
    expose_headers=[  # 显式向浏览器 JS 暴露平台观测响应头，使前端 Playground 可实时展示命中集群与计费结果
        "X-Yutian-Request-Id",  # 请求唯一追踪 ID
        "X-Yutian-Cluster",  # 命中的物理异构集群
        "X-Yutian-Pool",  # 命中的逻辑推理池
        "X-Yutian-Endpoint",  # 命中的物理推理副本
        "X-Yutian-Engine",  # 底层推理引擎名
        "X-Yutian-Fallback",  # 是否触发了熔断降级
        "X-Yutian-Policy",  # 生效的路由策略
        "X-Yutian-Cost-CNY",  # 本次实扣费用（元）
        "X-Yutian-Saved-CNY",  # 本次缓存折价省钱额（元）
        "X-Yutian-Cached-Tokens",  # 本次命中的缓存 Token 数
    ],
)

# 挂载管理面（Control Plane）与 OpenAI 推理网关（Data Plane）全部路由
app.include_router(auth.router)  # 注册与 JWT 登录认证路由
app.include_router(kyc.router)  # 实名认证（GB 11643 身份证校验与脱敏）路由
app.include_router(wallet.router)  # 钱包余额查询、模拟充值下单与幂等回调路由
app.include_router(apikeys.router)  # API Key 签发、限流/预算配额管理与吊销路由
app.include_router(usage.router)  # 用量大盘 KPI、明细查询与 CSV 对账导出路由
app.include_router(clusters.router)  # 异构双集群健康监控、主动探活与故障演练路由
app.include_router(openai_proxy.router)  # 核心 OpenAI 兼容推理网关（/v1/chat/completions 等）


@app.get("/api/v1/health")
async def platform_health():
    """平台自身健康探针，返回数据库模式、限流后端与在线推理节点计数。"""
    all_eps = [e for p in router_engine.pools.values() for e in p.endpoints]  # 收集全部推理池下的物理节点列表
    return {
        "status": "ok",  # 网关主进程健康存活标识
        "app": settings.app_name,  # 平台名称
        "env_mode": router_engine.env_mode,  # 当前集群运行模式（dev_mock / prod_12gpu）
        "db_mode": "sqlite" if settings.is_sqlite else "postgresql",  # 当前数据库后端类型
        "ratelimit_backend": rate_limiter.backend_name,  # 当前限流器后端（memory / redis）
        "healthy_endpoints": sum(1 for e in all_eps if e.healthy),  # 当前健康推理副本总数
        "total_endpoints": len(all_eps),  # 配置的推理副本总数
    }


# 静态托管预置前端（选项 A：frontend/dist/），学员无需安装 Node.js 即可直接打开完整 Web 控制台
_dist_dir = settings.frontend_dist_dir  # 预构建前端静态产物根目录
_assets_dir = os.path.join(_dist_dir, "assets")  # Vite 打包输出的 JS/CSS 静态资源子目录
if os.path.isdir(_assets_dir):  # 仅当产物已存在时挂载 /assets，避免纯后端启动报错
    app.mount("/assets", StaticFiles(directory=_assets_dir), name="frontend-assets")


@app.get("/{full_path:path}", include_in_schema=False)
async def spa_fallback(full_path: str):
    """SPA 前端路由回退：保护 /api 与 /v1 接口返回 404，其余路径返回前端 index.html。"""
    if full_path.startswith("api/") or full_path.startswith("v1/"):  # 避免写错的 API 路径被静默吞掉并返回 HTML 页面
        return JSONResponse(status_code=404, content={"detail": "Not Found"})
    index_html = os.path.join(_dist_dir, "index.html")  # 定位单页应用入口文件
    if os.path.isfile(index_html):
        # 若请求的是 dist 根目录下静态文件（如 favicon.svg），优先直接返回
        candidate = os.path.join(_dist_dir, full_path)  # 拼接候选静态文件路径
        if full_path and os.path.isfile(candidate):  # 精确命中静态文件时直接下发
            return FileResponse(candidate)
        return FileResponse(index_html)  # 其余前端 History 路由统一回退到 index.html 由前端路由器接管
    return JSONResponse(  # 前端尚未构建时返回友好中文指引信息
        status_code=200,
        content={"message": "誉天开放平台后端运行中（请先执行 cd frontend && npm run build 构建预置前端静态产物）"},
    )
