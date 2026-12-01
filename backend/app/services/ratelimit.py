"""誉天开放平台 — 双后端滑动窗口限流器（支持零依赖异步内存与生产级 Redis）。"""
import asyncio  # 进程内异步互斥保护
from collections import defaultdict, deque  # 高效滑动时间窗队列（O(1) 头部淘汰）
import time  # 单调/Unix 时间戳
from dataclasses import dataclass  # 定义结构化限流判定结果对象

from ..config import settings  # 读取全局 REDIS_URL 配置决定限流后端


@dataclass
class RateLimitResult:
    """单次限流检查结果。"""
    allowed: bool  # True 表示放行，False 表示触发限流拒绝（返回 HTTP 429）
    retry_after_sec: int = 0  # 被限流时建议客户端等待后重试的秒数（写入 Retry-After 响应头）
    reason: str = ""  # 中文限流原因说明（区分 RPM 与 TPM 超限）


class DualRateLimiter:
    """同时管控单 API Key 的 RPM（每分钟请求数）与 TPM（每分钟 Token 消耗）的滑动窗口限流器。"""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()  # 内存模式下的异步互斥锁，保证“清理-校验-入队”原子性
        # 内存模式存储：key_id -> deque[ts]（RPM）与 deque[(ts, tokens)]（TPM）
        self._rpm_windows: dict[int, deque[float]] = defaultdict(deque)  # 每个 API Key 近 60 秒的请求时间戳队列
        self._tpm_windows: dict[int, deque[tuple[float, int]]] = defaultdict(deque)  # 每个 API Key 近 60 秒的 (时间戳, 预估Token数) 队列
        self._redis = None  # 生产模式异步 Redis 客户端句柄（未启用或降级时为 None）
        self._backend_name = "memory"  # 当前生效的限流后端标识，供健康检查接口暴露

    async def init(self) -> None:
        """若配置了 REDIS_URL 则连接 Redis，否则平滑降级至零依赖内存滑动窗口。"""
        if not settings.redis_url:  # 未配置 Redis 地址时直接使用课堂零依赖内存模式
            self._backend_name = "memory"
            return
        try:
            import redis.asyncio as aioredis  # 延迟导入避免无 Redis 环境启动报错

            client = aioredis.from_url(settings.redis_url, encoding="utf-8", decode_responses=True)  # 按连接串创建异步 Redis 客户端
            await client.ping()  # 探活校验网络与认证可用性
            self._redis = client  # 探活成功后切换为 Redis 分布式限流
            self._backend_name = "redis"
        except Exception:  # Redis 不可达或依赖缺失时优雅降级为内存模式，不阻断网关启动
            self._redis = None
            self._backend_name = "memory"

    async def close(self) -> None:
        """优雅关闭 Redis 连接池。"""
        if self._redis is not None:  # 仅在已建立 Redis 连接时执行关闭清理
            await self._redis.aclose()  # 异步释放底层 TCP 连接池
            self._redis = None  # 清空句柄防止关停后误用

    @property
    def backend_name(self) -> str:
        """返回当前生效的限流后端（redis 或 memory）。"""
        return self._backend_name

    async def check_and_consume(self, key_id: int, rpm_limit: int, tpm_limit: int, est_tokens: int) -> RateLimitResult:
        """原子检查并记账一次请求（RPM + 预估 TPM），超限时返回精确的 Retry-After 秒数。"""
        now = time.time()  # 获取当前 Unix 秒级时间戳作为窗口右边界
        window_start = now - 60.0  # 计算 60 秒滑动时间窗的左边界

        if self._redis is not None:  # 生产多副本模式下走 Redis 跨进程共享滑动窗口
            return await self._check_redis(key_id, rpm_limit, tpm_limit, est_tokens, now, window_start)

        async with self._lock:  # 内存模式加锁保护，避免多协程并发击穿限流阈值
            # 1. 清理 60 秒窗口外的过期请求记录
            req_q = self._rpm_windows[key_id]  # 取出该 Key 的 RPM 时间戳队列
            while req_q and req_q[0] < window_start:  # 队列按时间升序排列，循环弹出队首过期元素
                req_q.popleft()
            if len(req_q) >= rpm_limit:  # 当前 60 秒内请求次数已达上限
                # 计算队首最早那条请求滑出 60 秒窗口还需多少秒，作为精准 Retry-After 提示
                retry = max(1, int(60.0 - (now - req_q[0])) + 1)
                return RateLimitResult(False, retry, f"触发单 Key RPM 限流上限（{rpm_limit} req/min）")

            # 2. 清理 60 秒窗口外的过期 Token 记录
            tok_q = self._tpm_windows[key_id]  # 取出该 Key 的 TPM 记录队列
            while tok_q and tok_q[0][0] < window_start:  # 弹出窗口左边界之前的过期 Token 记录
                tok_q.popleft()
            cur_tokens = sum(t for _, t in tok_q)  # 统计最近 60 秒已累计消耗的 Token 总量
            # cur_tokens > 0 条件确保窗口空闲时，单次大请求仍能放行而不会被永久饿死
            if cur_tokens + est_tokens > tpm_limit and cur_tokens > 0:
                retry = max(1, int(60.0 - (now - tok_q[0][0])) + 1)  # 计算最早一条消耗记录过期还需的秒数
                return RateLimitResult(False, retry, f"触发单 Key TPM 限流上限（{tpm_limit} tok/min）")

            # 3. 放行并写入当前滑动窗口
            req_q.append(now)  # 记入本次请求时间戳（RPM +1）
            tok_q.append((now, max(1, est_tokens)))  # 记入本次预估 Token 权重（下限为 1）
            return RateLimitResult(True)  # 两项检查均通过，放行请求

    async def _check_redis(
        self, key_id: int, rpm_limit: int, tpm_limit: int, est_tokens: int, now: float, window_start: float
    ) -> RateLimitResult:
        """生产级 Redis SortedSet 滑动窗口限流实现。"""
        rpm_key = f"yt:rl:rpm:{key_id}"  # 该 Key 对应的 RPM 有序集合键名
        tpm_key = f"yt:rl:tpm:{key_id}"  # 该 Key 对应的 TPM 有序集合键名
        member = f"{now:.6f}-{est_tokens}"  # 将微秒级时间戳与 Token 数拼接为唯一成员，既防 ZSET 去重覆盖又便于回算 TPM

        # 第一段 Pipeline：一次性批量清理窗口外历史数据并查询当前用量，降低网络往返延迟
        pipe = self._redis.pipeline()
        pipe.zremrangebyscore(rpm_key, "-inf", window_start)  # 移除 RPM 集合中 60 秒前的成员
        pipe.zcard(rpm_key)  # 读取当前窗口内有效请求数
        pipe.zremrangebyscore(tpm_key, "-inf", window_start)  # 移除 TPM 集合中 60 秒前的成员
        pipe.zrange(tpm_key, 0, -1)  # 拉取当前窗口内全部 TPM 成员以累加 Token 数
        _, rpm_cnt, _, tpm_members = await pipe.execute()  # 执行流水线并解包统计结果

        if int(rpm_cnt) >= rpm_limit:  # 触发每分钟请求数上限
            return RateLimitResult(False, 5, f"触发单 Key RPM 限流上限（{rpm_limit} req/min）")

        cur_tpm = 0  # 累加当前 60 秒窗口内已消耗 Token 总和
        for m in tpm_members:  # 遍历窗口内所有成员字符串
            try:
                cur_tpm += int(m.rsplit("-", 1)[1])  # 从末尾提取该请求对应的 Token 数
            except Exception:  # 忽略格式异常的脏数据，避免阻塞正常限流判断
                pass
        if cur_tpm + est_tokens > tpm_limit and cur_tpm > 0:  # 校验每分钟 Token 消耗上限（允许空闲窗口放行首条大请求）
            return RateLimitResult(False, 5, f"触发单 Key TPM 限流上限（{tpm_limit} tok/min）")

        # 第二段 Pipeline：将本次请求以当前时间戳为 score 写入两个 ZSET，并续期 70 秒自动清理闲置 Key
        pipe2 = self._redis.pipeline()
        pipe2.zadd(rpm_key, {member: now})  # 记录本次 RPM 占用
        pipe2.expire(rpm_key, 70)  # 设置略大于 60 秒窗口的 TTL，避免僵尸键常驻内存
        pipe2.zadd(tpm_key, {member: now})  # 记录本次 TPM 占用
        pipe2.expire(tpm_key, 70)  # 同步续期 TPM 集合过期时间
        await pipe2.execute()  # 提交记账流水线
        return RateLimitResult(True)  # 放行本次请求


rate_limiter = DualRateLimiter()  # 全局限流器单例
