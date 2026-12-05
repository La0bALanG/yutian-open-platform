
from dataclasses import dataclass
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