"""誉天开放平台 — 异步数据库引擎、会话工厂与并发写锁管理（自适应 SQLite 与 PostgreSQL）。"""
import asyncio  # 提供进程内异步互斥锁，用于在 SQLite 模式下串行化并发资金写事务
from collections.abc import AsyncGenerator  # 标注异步生成器返回类型，适配 FastAPI yield 依赖注入
from sqlalchemy import event  # 用于监听底层数据库连接建立事件并下发 SQLite PRAGMA 优化指令
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine  # SQLAlchemy 2.0 异步会话与引擎组件
from sqlalchemy.orm import DeclarativeBase  # SQLAlchemy 2.0 声明式 ORM 模型基类
from sqlalchemy.pool import NullPool  # 禁用连接复用池，避免 SQLite 高并发短事务下队列池阻塞或死锁

from .config import settings  # 导入全局配置单例，读取数据库 URL 与模式开关


# 定义全项目所有 ORM 数据表的公共基类，统一收集表元数据到 Base.metadata
class Base(DeclarativeBase):
    """全平台 ORM 声明式基类。"""
    pass  # 无需额外扩展字段，直接继承 SQLAlchemy 默认映射能力


# 根据底层数据库类型动态组装引擎关键字参数（关闭 SQL 打印 echo，启用 2.0 行为 future）
_engine_kwargs: dict = {"echo": False, "future": True}
if settings.is_sqlite:  # 轻量 SQLite 模式分支
    # SQLite 使用 NullPool（每次请求新建短连接、用完即关），防止高并发下连接池耗尽
    _engine_kwargs["poolclass"] = NullPool
    # 底层驱动锁等待超时设为 30 秒，减少并发写入时立刻报 database is locked 的概率
    _engine_kwargs["connect_args"] = {"timeout": 30}
else:  # 生产 PostgreSQL 模式分支
    # 常驻连接池大小设为 20，支撑常规并发请求复用连接
    _engine_kwargs["pool_size"] = 20
    # 突发流量时允许额外临时溢出创建最多 30 条连接
    _engine_kwargs["max_overflow"] = 30
    # 每次借出连接前先发轻量探活，自动剔除因网络抖动或服务端重启失效的死连接
    _engine_kwargs["pool_pre_ping"] = True

# 创建全局异步数据库引擎实例，供会话工厂与建表流程共享
engine = create_async_engine(settings.database_url, **_engine_kwargs)

# 仅在 SQLite 模式下注册建连事件钩子，每建立一条底层连接即开启 WAL 与外键约束
if settings.is_sqlite:
    # 监听异步引擎包装的底层同步引擎的 connect 事件
    @event.listens_for(engine.sync_engine, "connect")
    def _set_sqlite_pragma(dbapi_connection, _connection_record) -> None:
        cursor = dbapi_connection.cursor()  # 获取原生 DBAPI 游标执行 PRAGMA 语句
        cursor.execute("PRAGMA journal_mode=WAL;")  # 开启预写日志（WAL）模式，允许读写并发不互相阻塞
        cursor.execute("PRAGMA synchronous=NORMAL;")  # 配合 WAL 降低磁盘 fsync 频率，兼顾性能与崩溃安全
        cursor.execute("PRAGMA busy_timeout=5000;")  # 遇写锁竞争时在引擎层最多重试等待 5000 毫秒
        cursor.execute("PRAGMA foreign_keys=ON;")  # SQLite 默认关闭外键校验，必须显式开启以保证引用完整性
        cursor.close()  # 执行完毕立即关闭临时游标释放资源

# 创建异步会话工厂：expire_on_commit=False 确保事务提交后仍可直接读取 ORM 对象属性而不会触发异步懒加载报错
AsyncSessionLocal = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

# SQLite 单文件不支持行级 SELECT ... FOR UPDATE 锁，需用进程内 asyncio.Lock 保护资金冻结/结算/充值原子性
sqlite_billing_lock = asyncio.Lock()


# 应用生命周期启动阶段调用，自动根据 ORM 模型补齐数据库表结构
async def init_db() -> None:
    """应用启动时自动创建尚未存在的 7 张核心表。"""
    from . import models  # noqa: F401  # 延迟导入 models 模块，确保 7 张表类定义都已注册到 Base.metadata
    async with engine.begin() as conn:  # 开启建表事务并在退出时自动提交
        await conn.run_sync(Base.metadata.create_all)  # 在异步连接上安全执行同步 DDL（已存在的表会自动跳过）


# FastAPI 依赖注入函数：为每个 HTTP 请求分配独立异步会话，并在请求结束后自动关闭回收
async def get_db() -> AsyncGenerator[AsyncSession, None]:
    """FastAPI 路由级异步数据库会话依赖。"""
    async with AsyncSessionLocal() as session:  # 进入上下文创建本次请求专属会话
        yield session  # 将会话注入给路由函数使用，函数返回或抛异常后自动退出上下文关闭连接
