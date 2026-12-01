"""誉天开放平台 — 全局配置加载模块（支持环境变量覆盖与双模式切换）。"""
import os  # 读取环境变量并拼接跨平台文件系统路径
from dataclasses import dataclass  # 使用数据类定义带默认值的结构化配置对象

# 通过当前文件路径向上退两级定位 backend 根目录，确保从任意目录启动 uvicorn 都能正确寻址
BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# 再向上退一级定位整个工程根目录，供定位前端构建产物 frontend/dist 使用
PROJECT_ROOT = os.path.dirname(BACKEND_DIR)


# 用 @dataclass 自动生成 __init__ 等方法，集中管理平台所有可配置项
@dataclass
class Settings:
    """平台运行时配置项。"""
    # 平台显示名称，用于 FastAPI 文档标题与健康检查接口返回
    app_name: str = "誉天开放平台（Yutian Open Platform）"
    # 异步数据库连接串：优先读取 DATABASE_URL（生产可切 PostgreSQL），默认使用本地 SQLite 文件
    database_url: str = os.environ.get("DATABASE_URL", f"sqlite+aiosqlite:///{os.path.join(BACKEND_DIR, 'yutian_platform.db')}")
    # Redis 连接串（可选）：留空时限流与统计模块自动降级为进程内内存实现
    redis_url: str = os.environ.get("REDIS_URL", "")
    # 算力集群路由配置文件路径：支持 CLUSTERS_CONFIG / CLUSTERS_CONFIG_PATH 双环境变量覆盖，默认加载本地 mock 配置
    clusters_config: str = os.environ.get(
        "CLUSTERS_CONFIG",  # 首选环境变量名
        os.environ.get("CLUSTERS_CONFIG_PATH", os.path.join(BACKEND_DIR, "configs", "clusters.dev_mock.yaml")),  # 兼容别名与默认值
    )
    # JWT 签名密钥：开发环境提供默认值，生产部署必须通过环境变量替换为高熵随机密钥
    jwt_secret: str = os.environ.get("JWT_SECRET", "yutian-open-platform-dev-secret-change-in-prod-2026")
    # JWT 签名算法：采用对称加密 HMAC-SHA256
    jwt_algorithm: str = "HS256"
    # JWT 登录令牌有效时长（小时），环境变量为字符串需显式转为 int
    jwt_expire_hours: int = int(os.environ.get("JWT_EXPIRE_HOURS", "24"))
    # 是否开启个人实名认证自动通过：课堂演示默认开启，设为 false 可演示管理员人工审批流
    kyc_auto_approve: bool = os.environ.get("KYC_AUTO_APPROVE", "true").lower() in ("1", "true", "yes")
    # 后台推理节点健康探活轮询周期（秒），支持小数配置
    health_check_interval_sec: float = float(os.environ.get("HEALTH_CHECK_INTERVAL_SEC", "5.0"))
    # 请求未指定 max_tokens 时，预扣冻结资金所采用的默认最大输出 Token 估算上限
    default_freeze_max_tokens: int = int(os.environ.get("DEFAULT_FREEZE_MAX_TOKENS", "1024"))
    # 前端静态资源打包目录，后端启动后可直接托管前端单页应用
    frontend_dist_dir: str = os.environ.get("FRONTEND_DIST_DIR", os.path.join(PROJECT_ROOT, "frontend", "dist"))

    # 将用户通过环境变量传入的集群配置路径标准化为绝对路径，避免工作目录切换导致找不到文件
    def resolve_clusters_path(self) -> str:
        """将相对配置路径统一解析为绝对路径。"""
        if os.path.isabs(self.clusters_config):  # 已是绝对路径时直接返回
            return self.clusters_config
        return os.path.join(BACKEND_DIR, self.clusters_config)  # 相对路径统一相对 backend 根目录解析

    # 只读属性：根据数据库连接串前缀判断当前底层数据库类型
    @property
    def is_sqlite(self) -> bool:
        """判断当前是否运行在 SQLite 轻量课堂模式。"""
        return self.database_url.startswith("sqlite")  # 以 sqlite 开头即启用 SQLite 专属连接池与锁策略


settings = Settings()  # 实例化全局唯一配置单例，供各模块直接导入使用
