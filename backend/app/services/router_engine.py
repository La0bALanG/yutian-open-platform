"""誉天开放平台 — 异构双集群智能路由引擎（场景分流、信创锁定、Cache-Aware 哈希、主动探活与熔断降级）。"""
import asyncio  # 后台周期健康探测任务与并发探活协程编排
from dataclasses import dataclass, field  # 结构化定义模型、推理池、物理节点与决策结果
import hashlib  # 计算前缀一致性哈希提升 KV 缓存命中率
import time  # 记录节点探活耗时与最近检测时间戳
import httpx  # 异步探活 HTTP 客户端（trust_env=False 绕过代理）
import yaml  # 解析 clusters.*.yaml 集群交付契约

from ..config import settings  # 读取集群配置路径与探活周期等全局参数


@dataclass
class EndpointRuntime:
    """单个物理推理副本（如 GPU 0,1 或 NPU 0,1）的静态配置与实时运行态指标。"""
    id: str  # 物理推理副本唯一标识（如 l40s-chat-tp2-a、npu-moe-tp2-a）
    pool_name: str  # 所属逻辑推理池名称
    cluster: str  # 所属物理硬件集群标识（nvidia-l40s 或 ascend-910b1）
    base_url: str  # 上游推理引擎基础地址（已去除末尾斜杠）
    upstream_model: str  # 上游真实加载的模型名称（转发时替换虚拟模型名）
    engine: str  # 推理引擎类型（vllm / sglang / mindie），决定探活端点
    devices: str  # 绑定的物理卡号说明（如 GPU 0,1 或 NPU 0,1）
    max_inflight: int = 64  # 单副本最大并发在途请求数（有界并发防显存/队列打爆）
    timeout_sec: float = 120.0  # 转发至该副本的单次推理超时时间（秒）
    healthy: bool = True  # 当前健康状态标记（连续失败 >= 2 次自动置 False 熔断）
    inflight: int = 0  # 当前实时在途请求数（转发入口 +1，finally 中 -1）
    consecutive_failures: int = 0  # 连续探活或运行期失败次数计数器
    last_latency_ms: float = 0.0  # 最近一次成功探活的响应耗时（毫秒）
    last_checked_at: float = 0.0  # 最近一次探活完成的 Unix 时间戳
    last_error: str = ""  # 最近一次失败的错误摘要（供监控面板展示）


@dataclass
class PoolSpec:
    """逻辑推理池定义（聚合同一集群下的多个同构副本）。"""
    name: str  # 推理池唯一标识（如 nv-chat-pool、nv-rag-pool、ascend-moe-pool）
    cluster: str  # 所属物理硬件集群
    display_name: str  # 控制台前端展示的中文名称
    routing_strategy: str  # 池内选点策略：prefix_hash（前缀亲和）| least_inflight（最小负载）
    endpoints: list[EndpointRuntime] = field(default_factory=list)  # 该池包含的物理推理副本列表


@dataclass
class VirtualModelSpec:
    """平台对外暴露的虚拟模型规格、定价与主备池映射。"""
    id: str  # 对外 OpenAI 兼容模型 ID（如 yutian-chat、yutian-reasoner）
    display_name: str  # 控制台展示名称
    description: str  # 模型能力与适用场景描述
    scene: str  # 场景标签（general_chat / rag_long / deep_reasoning / fast_flash）
    cluster_affinity: str  # 默认算力亲和集群标识
    domestic_compliant: bool  # 是否满足纯国产信创合规要求（运行在华为昇腾集群）
    price_input_per_m: float  # 未命中缓存的输入单价（元 / 百万 Token）
    price_cache_hit_per_m: float  # 命中前缀缓存的输入折价单价（元 / 百万 Token）
    price_output_per_m: float  # 输出生成单价（元 / 百万 Token）
    max_context_tokens: int  # 支持的最大上下文长度
    supports_reasoning: bool  # 是否输出深度思考链（reasoning_content）
    primary_pool: str  # 首选主推理池名称
    fallback_pool: str | None = None  # 主池全挂或满载时的备援降级池名称（可选）


@dataclass
class RouteDecision:
    """路由决策结果（附带命中集群、池、是否触发降级与策略说明）。"""
    virtual_model: VirtualModelSpec  # 最终生效的虚拟模型规格（含计费单价）
    pool: PoolSpec  # 最终命中的逻辑推理池
    endpoint: EndpointRuntime  # 最终选中的物理推理副本
    is_fallback: bool  # 是否触发了主池故障跨池降级
    effective_policy: str  # 规范化后的生效路由策略（default / domestic-only / auto-scene）
    route_reason: str  # 中文路由命中原因说明（便于审计与教学演示）


class HeterogeneousRouter:
    """管理 NVIDIA L40S 与华为昇腾 910B1 双集群拓扑、健康探针与 5 级智能路由决策。"""

    def __init__(self) -> None:
        self.env_mode: str = "dev_mock"  # 当前运行环境模式（dev_mock 零卡模拟或 prod_12gpu 真实双集群）
        self.models: dict[str, VirtualModelSpec] = {}  # 虚拟模型 ID -> 模型规格映射表
        self.pools: dict[str, PoolSpec] = {}  # 推理池名称 -> 推理池运行态对象映射表
        self._probe_task: asyncio.Task | None = None  # 后台周期健康探活协程任务句柄
        self._stop_event = asyncio.Event()  # 控制探活协程优雅退出的异步事件

    def load_config(self, path: str | None = None) -> None:
        """从 YAML 交付契约加载全部虚拟模型、推理池与物理副本定义。"""
        cfg_path = path or settings.resolve_clusters_path()  # 优先使用入参路径，否则读取全局配置解析后的绝对路径
        with open(cfg_path, "r", encoding="utf-8") as f:  # 以 UTF-8 编码打开 YAML 拓扑契约文件
            raw = yaml.safe_load(f)  # 安全解析 YAML 为字典结构

        self.env_mode = raw.get("env_mode", "dev_mock")  # 读取环境模式标记（控制故障注入等教学能力开关）
        self.models.clear()  # 清空旧模型表以支持配置重新加载
        self.pools.clear()  # 清空旧推理池表

        # 解析对外暴露的虚拟模型清单、定价与主备池映射
        for m_id, m in (raw.get("models") or {}).items():
            self.models[m_id] = VirtualModelSpec(
                id=m_id,  # 虚拟模型对外 ID
                display_name=m["display_name"],  # 展示名称
                description=m.get("description", ""),  # 能力简介
                scene=m.get("scene", "general_chat"),  # 所属业务场景
                cluster_affinity=m.get("cluster_affinity", "nvidia-l40s"),  # 默认集群亲和
                domestic_compliant=bool(m.get("domestic_compliant", False)),  # 信创合规标志
                price_input_per_m=float(m.get("price_input_per_m", 1.0)),  # 输入原价
                price_cache_hit_per_m=float(m.get("price_cache_hit_per_m", 0.25)),  # 前缀缓存命中折价
                price_output_per_m=float(m.get("price_output_per_m", 3.0)),  # 输出单价
                max_context_tokens=int(m.get("max_context_tokens", 32768)),  # 上下文窗口上限
                supports_reasoning=bool(m.get("supports_reasoning", False)),  # 是否支持深度思考输出
                primary_pool=m["primary_pool"],  # 绑定的主推理池
                fallback_pool=m.get("fallback_pool"),  # 可选备援推理池
            )

        # 解析全部物理推理池及其下属副本节点
        for p_name, p in (raw.get("pools") or {}).items():
            eps = [
                EndpointRuntime(
                    id=ep["id"],  # 物理副本 ID
                    pool_name=p_name,  # 反向关联所属池名
                    cluster=p["cluster"],  # 继承池所属物理集群
                    base_url=ep["base_url"].rstrip("/"),  # 规范化去除末尾斜杠，防止拼接 URL 出现双斜杠
                    upstream_model=ep["upstream_model"],  # 上游真实模型名
                    engine=ep.get("engine", "vllm"),  # 底层推理框架名
                    devices=ep.get("devices", ""),  # 占用卡号描述
                    max_inflight=int(ep.get("max_inflight", 64)),  # 单副本最大并发限额
                    timeout_sec=float(ep.get("timeout_sec", 120.0)),  # 单次推理超时秒数
                )
                for ep in (p.get("endpoints") or [])
            ]
            self.pools[p_name] = PoolSpec(
                name=p_name,  # 池唯一键名
                cluster=p["cluster"],  # 物理集群名
                display_name=p.get("display_name", p_name),  # 中文展示名
                routing_strategy=p.get("routing_strategy", "prefix_hash"),  # 池内调度算法
                endpoints=eps,  # 挂载全部物理副本运行态对象
            )

    async def start_health_probes(self) -> None:
        """启动后台周期探活协程（先立刻探一次，随后按配置周期轮询）。"""
        self._stop_event.clear()  # 重置停机事件，允许后台循环运行
        await self.probe_all_once()  # 启动阶段同步完成首轮全量探活，避免首个请求命中死节点
        self._probe_task = asyncio.create_task(self._probe_loop())  # 在事件循环中拉起常驻探活协程

    async def stop_health_probes(self) -> None:
        """应用关闭时优雅停止探活协程。"""
        self._stop_event.set()  # 发出停机信号，立即唤醒正在睡眠等待的探活循环
        if self._probe_task is not None:  # 若后台探活任务仍在运行则取消并等待其清理
            self._probe_task.cancel()  # 请求取消协程
            try:
                await self._probe_task  # 等待任务彻底结束
            except asyncio.CancelledError:  # 捕获预期的取消异常，防止影响应用正常退出
                pass
            self._probe_task = None  # 清空任务引用

    async def _probe_loop(self) -> None:
        """后台循环探测全部节点健康度。"""
        while not self._stop_event.is_set():  # 未收到停机信号前持续轮询
            try:
                # 用带超时的事件等待替代 sleep，既按周期定时触发又能在停机时毫秒级响应退出
                await asyncio.wait_for(self._stop_event.wait(), timeout=settings.health_check_interval_sec)
            except asyncio.TimeoutError:  # 等待超时代表到达下一个探活周期，执行全量探测
                await self.probe_all_once()

    async def probe_all_once(self) -> None:
        """并发探测全部推理副本的 /health 或 /v1/models，实时更新健康标记与探活延迟。"""
        endpoints = [ep for pool in self.pools.values() for ep in pool.endpoints]  # 展平收集所有推理池下的物理节点
        if not endpoints:  # 未配置任何节点时直接跳过
            return
        # 复用单个短建连、宽读超时的异步客户端（connect=2.0s 保障断网/宕机秒级识别，read=6.0s 避免满载跨云隧道或 SGLang /health 误超时）
        async with httpx.AsyncClient(timeout=httpx.Timeout(6.0, connect=2.0), trust_env=False) as client:
            await asyncio.gather(*(self._probe_one(client, ep) for ep in endpoints))  # 并发探测所有副本，总耗时取决于最慢单节点

    async def _probe_one(self, client: httpx.AsyncClient, ep: EndpointRuntime) -> None:
        """对单个节点执行探活：MindIE 探 /v1/models，vLLM/SGLang 探 /health。"""
        probe_path = "/v1/models" if ep.engine == "mindie" else "/health"  # 华为 MindIE 标准暴露 /v1/models，vLLM/SGLang 暴露 /health
        t0 = time.perf_counter()  # 记录单调高精度起始时间用于计算探活 RTT
        try:
            resp = await client.get(f"{ep.base_url}{probe_path}")  # 发送轻量化 HTTP GET 探针
            if resp.status_code == 200:  # 返回 200 说明上游推理进程存活就绪
                ep.healthy = True  # 恢复或维持健康状态（实现故障节点自愈自动回流）
                ep.consecutive_failures = 0  # 清零连续失败计数
                ep.last_latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)  # 记录本次探活毫秒延迟
                ep.last_error = ""  # 清空历史错误信息
            else:  # 返回 503/500 等非 200 状态视为探活失败
                self._mark_probe_failure(ep, f"HTTP {resp.status_code}")
        except httpx.ReadTimeout:  # 高并发重载下仅发生读超时且仍有活跃在途请求时，豁免误熔断（防止探活自杀）
            if ep.inflight > 0 and ep.healthy:
                ep.last_error = "busy_probe_read_timeout(exempt)"
            else:
                self._mark_probe_failure(ep, "ReadTimeout")
        except Exception as exc:  # 建连超时、拒绝连接等真实断链异常立即计入失败，保障故障秒级摘除
            self._mark_probe_failure(ep, str(exc)[:120])
        ep.last_checked_at = time.time()  # 无论成败均刷新最近检测时间戳

    def _mark_probe_failure(self, ep: EndpointRuntime, err: str) -> None:
        """记录探活失败：连续失败 >= 2 次立即摘除熔断。"""
        ep.consecutive_failures += 1  # 累加连续失败次数（容忍偶发 1 次网络抖动）
        ep.last_error = err  # 保存失败原因便于大盘展示
        if ep.consecutive_failures >= 2:  # 达到连续失败阈值，触发主动熔断将其摘出路由池
            ep.healthy = False

    def mark_runtime_failure(self, ep: EndpointRuntime, err: str) -> None:
        """请求转发发生网络断开或 5xx 时立即触发被动熔断，缩短故障感知窗口。"""
        ep.consecutive_failures += 1  # 在常规探活周期之外叠加真实业务流量感知的失败计数
        ep.last_error = err[:120]  # 截断异常文本保留核心摘要
        if ep.consecutive_failures >= 2:  # 连续 2 次业务转发异常即立刻摘除，无需干等下一轮探活
            ep.healthy = False

    def _pick_endpoint_in_pool(self, pool: PoolSpec, prefix_key: str) -> EndpointRuntime | None:
        """在指定推理池内选出最佳健康副本（支持前缀一致性哈希 + 有界并发防打爆）。"""
        # 仅保留“健康”且“当前在途并发未超上限”的候选副本，实现过载保护
        candidates = [ep for ep in pool.endpoints if ep.healthy and ep.inflight < ep.max_inflight]
        if not candidates:  # 池内已无可用副本，返回 None 交由上层触发跨池降级
            return None
        if len(candidates) == 1:  # 仅剩唯一可用副本时直接返回，省去哈希计算
            return candidates[0]

        if pool.routing_strategy == "prefix_hash" and prefix_key:
            # 按系统前缀哈希固定映射到同一推理副本，最大化复用 Prefix Cache / RadixAttention
            h = int(hashlib.md5(prefix_key.encode("utf-8")).hexdigest()[:8], 16)  # 取前缀 MD5 前 32 位作为稳定哈希值
            preferred = pool.endpoints[h % len(pool.endpoints)]  # 取模定位亲和物理副本
            if preferred.healthy and preferred.inflight < preferred.max_inflight:  # 亲和副本健康且未满载则直接命中
                return preferred

        # 兜底或 least_inflight 策略：挑当前排队最轻（负载率最低）的副本
        return min(candidates, key=lambda ep: ep.inflight / max(1, ep.max_inflight))

    def select_route(
        self,
        model_id: str,
        policy: str = "default",
        est_input_tokens: int = 0,
        prefix_key: str = "",
    ) -> RouteDecision:
        """执行 5 级异构路由决策：信创锁定 → 场景升级 → 主池选点 → 前缀亲和 → 跨池降级。"""
        policy_norm = (policy or "default").strip().lower()  # 清洗并标准化路由策略头
        spec = self.models.get(model_id)  # 按虚拟模型 ID 查配置表
        if spec is None:  # 未知模型名抛出 ValueError，由 API 层转换为 HTTP 400
            raise ValueError(f"不支持的模型：{model_id}（可用模型：{', '.join(self.models.keys())}）")

        target_pool_name = spec.primary_pool  # 默认目标为虚拟模型绑定的主推理池
        reason = f"虚拟模型 {model_id} 命中主池 {target_pool_name}"  # 默认路由原因说明

        # 规则 1：显式信创合规策略（domestic-only）强制锁定昇腾 910B1 集群，绝不溢出到 N 卡
        if policy_norm == "domestic-only":
            ascend_pool = self.pools.get("ascend-moe-pool")  # 定位华为昇腾国产化推理池
            if ascend_pool is None:  # 未配置昇腾池时直接拒绝
                raise RuntimeError("系统未配置昇腾国产化推理池")
            ep = self._pick_endpoint_in_pool(ascend_pool, prefix_key)  # 在昇腾池内按前缀亲和选健康节点
            if ep is None:  # 昇腾全挂时严守合规红线，直接报错 503 而不降级至 NVIDIA 集群
                raise RuntimeError("昇腾国产化合规池当前无可用健康节点（domestic-only 策略禁止溢出至 N 卡）")
            return RouteDecision(
                virtual_model=self.models.get("yutian-reasoner", spec),  # 使用昇腾推理模型规格与定价计费
                pool=ascend_pool,  # 锁定昇腾推理池
                endpoint=ep,  # 选中的昇腾物理副本
                is_fallback=False,  # 属于合规策略硬路由，非故障降级
                effective_policy="domestic-only",  # 回显生效的信创锁定策略
                route_reason="信创合规策略强制锁定华为昇腾 910B1 集群",  # 审计说明
            )

        # 规则 2：auto-scene 模式下，若通用模型收到 >16K 超长输入，自动升级至 SGLang 长文本 RAG 专享池
        if policy_norm == "auto-scene" and model_id == "yutian-chat" and est_input_tokens >= 16384:
            if "nv-rag-pool" in self.pools:  # 确认已部署长文本专享池后自动改写目标池
                target_pool_name = "nv-rag-pool"  # 将长上下文请求分流至 SGLang RadixAttention 池，避免拖垮通用短对话池
                reason = f"auto-scene 检测到超长输入（约 {est_input_tokens} tok >= 16K），自动分流至 SGLang 长文 RAG 池"

        # 规则 3 & 4：从目标主池按前缀一致性哈希或最小并发选出健康副本
        primary_pool = self.pools.get(target_pool_name)  # 获取目标主池对象
        if primary_pool is not None:
            ep = self._pick_endpoint_in_pool(primary_pool, prefix_key)  # 执行池内前缀亲和/负载选点
            if ep is not None:  # 主池选点成功，直接返回正常路由决策
                return RouteDecision(
                    virtual_model=spec,  # 原虚拟模型定价规格
                    pool=primary_pool,  # 命中的主推理池
                    endpoint=ep,  # 命中的物理副本
                    is_fallback=False,  # 未发生故障降级
                    effective_policy=policy_norm,  # 记录生效策略
                    route_reason=reason,  # 记录命中说明
                )

        # 规则 5：主池全故障或满载时，尝试降级至备援池（fallback_pool）
        if spec.fallback_pool and spec.fallback_pool in self.pools:
            fb_pool = self.pools[spec.fallback_pool]  # 定位预配置的备援降级池
            fb_ep = self._pick_endpoint_in_pool(fb_pool, prefix_key)  # 在备援池内挑选可用健康副本
            if fb_ep is not None:  # 备援池可用，自动完成容灾切流
                return RouteDecision(
                    virtual_model=spec,  # 仍维持原虚拟模型计费口径，对调用方无感
                    pool=fb_pool,  # 实际承接流量的备援池
                    endpoint=fb_ep,  # 实际承接流量的备援副本
                    is_fallback=True,  # 显式标记为降级流量（写入 X-Yutian-Fallback 响应头与日志）
                    effective_policy=policy_norm,  # 记录原请求策略
                    route_reason=f"主池 {target_pool_name} 不可用或过载，已自动熔断降级至 {spec.fallback_pool}",  # 降级审计原因
                )

        # 主池与备援池均无可用副本，抛出 RuntimeError 由网关层转换为 HTTP 503
        raise RuntimeError(f"模型 {model_id} 对应的主池与备援池均无可用健康节点，请稍后重试")

    def snapshot_status(self) -> dict:
        """导出全部异构集群、推理池、节点健康度与模型价目表供控制台前端渲染。"""
        pools_out = []  # 汇总所有推理池的拓扑与实时健康快照
        for p in self.pools.values():
            healthy_cnt = sum(1 for e in p.endpoints if e.healthy)  # 统计该池当前在线健康副本数
            pools_out.append(
                {
                    "name": p.name,  # 推理池 ID
                    "display_name": p.display_name,  # 推理池展示名
                    "cluster": p.cluster,  # 硬件集群类型
                    "routing_strategy": p.routing_strategy,  # 池内调度策略
                    "healthy_count": healthy_cnt,  # 健康副本数
                    "total_count": len(p.endpoints),  # 总副本数
                    "endpoints": [  # 展开池内每个物理副本的实时遥测指标
                        {
                            "id": e.id,  # 副本 ID
                            "base_url": e.base_url,  # 内部访问地址
                            "upstream_model": e.upstream_model,  # 上游加载模型名
                            "engine": e.engine,  # 推理引擎名
                            "devices": e.devices,  # 物理卡号
                            "healthy": e.healthy,  # 健康状态布尔值
                            "inflight": e.inflight,  # 实时并发数
                            "max_inflight": e.max_inflight,  # 最大并发上限
                            "last_latency_ms": e.last_latency_ms,  # 最近探活延迟（ms）
                            "last_error": e.last_error,  # 最近错误摘要
                        }
                        for e in p.endpoints
                    ],
                }
            )
        # 导出虚拟模型列表及完整计费价目表（含缓存命中折价）
        models_out = [
            {
                "id": m.id,  # 虚拟模型 ID
                "display_name": m.display_name,  # 中文展示名
                "description": m.description,  # 模型描述
                "scene": m.scene,  # 业务场景标签
                "cluster_affinity": m.cluster_affinity,  # 默认算力集群
                "domestic_compliant": m.domestic_compliant,  # 信创合规标识
                "price_input_per_m": m.price_input_per_m,  # 输入原价
                "price_cache_hit_per_m": m.price_cache_hit_per_m,  # 前缀缓存命中折价
                "price_output_per_m": m.price_output_per_m,  # 输出单价
                "max_context_tokens": m.max_context_tokens,  # 上下文长度上限
                "supports_reasoning": m.supports_reasoning,  # 是否支持深度思考流
                "primary_pool": m.primary_pool,  # 主推理池
                "fallback_pool": m.fallback_pool,  # 备援池
            }
            for m in self.models.values()
        ]
        return {"env_mode": self.env_mode, "pools": pools_out, "models": models_out}  # 返回前端拓扑页所需完整快照


router_engine = HeterogeneousRouter()  # 全局异构路由单例
