"""誉天开放平台 — 异构双集群拓扑健康状态、价目表与 dev_mock 故障演练路由。"""
import httpx  # 向模拟推理节点发送 /admin/fault 故障注入控制请求
from fastapi import APIRouter, Depends, HTTPException, Query  # 路由定义、鉴权依赖、异常抛出与查询参数
from ..models import User  # 当前登录用户模型类型注解
from ..security import get_current_user  # JWT 登录态校验依赖
from ..services.ratelimit import rate_limiter  # 查询当前生效的限流后端（redis 或 memory）
from ..services.router_engine import router_engine  # 全局异构路由引擎单例

router = APIRouter(prefix="/api/v1/clusters", tags=["异构集群监控"])  # 异构算力监控与故障演练子路由


@router.get("/status")
async def get_clusters_status():
    """公开返回 12 卡异构推理池在线健康状态、限流后端与完整模型价目表（含缓存折价）。"""
    snap = router_engine.snapshot_status()  # 导出当前全部池、副本健康度与虚拟模型价目表快照
    snap["ratelimit_backend"] = rate_limiter.backend_name  # 补充当前运行的限流存储后端（memory / redis）
    return snap  # 供未登录首页价目表与控制台集群拓扑面板共用


@router.post("/probe")
async def trigger_probe(_user: User = Depends(get_current_user)):
    """手动立即刷新全部物理节点的健康状态。"""
    await router_engine.probe_all_once()  # 主动并发探测全部副本节点（无需等待后台 5 秒轮询周期）
    return router_engine.snapshot_status()  # 返回探测完成后的最新集群健康快照


@router.post("/mock-fault/{endpoint_id}")
async def toggle_mock_fault(
    endpoint_id: str,  # 目标物理副本 ID（如 l40s-chat-tp2-a、npu-moe-tp2-a）
    down: bool = Query(...),  # 必填查询参数：true 注入宕机故障，false 恢复正常
    _user: User = Depends(get_current_user),  # 需要登录后才可操作演练开关
):
    """仅限 dev_mock 模式：在控制台一键向模拟节点注入宕机或恢复，用于课堂直观演示熔断与跨集群降级。"""
    if router_engine.env_mode != "dev_mock":  # 安全红线：生产真实 12 卡环境严禁调用故障注入接口
        raise HTTPException(status_code=403, detail="故障注入开关仅在 dev_mock 教学模拟模式下开放")

    # 在全部推理池中遍历查找与 endpoint_id 匹配的物理副本运行态对象
    target_ep = None
    for p in router_engine.pools.values():
        for e in p.endpoints:
            if e.id == endpoint_id:
                target_ep = e  # 命中目标节点并跳出内层循环
                break
    if target_ep is None:  # 节点 ID 不存在时返回 404
        raise HTTPException(status_code=404, detail=f"未找到节点 {endpoint_id}")

    # 调用模拟上游节点内置的 /admin/fault 控制接口切换宕机状态（禁用代理防内网访问失败）
    async with httpx.AsyncClient(timeout=httpx.Timeout(3.0), trust_env=False) as client:
        resp = await client.post(f"{target_ep.base_url}/admin/fault", params={"down": str(down).lower()})
        resp.raise_for_status()  # 若控制接口返回非 2xx 则直接抛错

    # 立刻刷新一次健康状态让前端拓扑面板实时变红/变绿
    if down:  # 注入宕机后直接同步本地运行态为熔断摘除，无需等待 2 次探活失败
        target_ep.healthy = False  # 立刻标为不健康
        target_ep.consecutive_failures = 3  # 设为超过熔断阈值（>=2）
        target_ep.last_error = "教学演练：已注入宕机故障"  # 在监控卡片上展示可读演练状态
    else:  # 恢复节点后立刻执行全量探活，验证节点确实恢复 200 后自动标绿回流
        await router_engine.probe_all_once()

    return {"endpoint_id": endpoint_id, "down": down, "healthy": target_ep.healthy}  # 返回最新开关与健康状态
