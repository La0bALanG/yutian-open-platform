"""誉天开放平台 — 用量监控大盘统计、异构集群流量占比与 CSV 账单导出路由。"""
from collections import defaultdict  # 按日期、模型、异构集群多维分组聚合的默认字典
import csv  # 生成标准 RFC 4180 格式 CSV 财务对账表
from datetime import timedelta  # 计算近 N 天统计窗口的起始时间
import io  # 内存字符串缓冲区，避免导出 CSV 时落盘产生临时文件
from fastapi import APIRouter, Depends, Query  # 路由定义、依赖注入与查询参数校验
from fastapi.responses import StreamingResponse  # 流式输出 CSV 附件下载响应
from sqlalchemy import desc, select  # 构造倒序与条件过滤查询语句
from sqlalchemy.ext.asyncio import AsyncSession  # 异步数据库会话类型注解

from ..database import get_db  # FastAPI 异步数据库会话依赖
from ..models import ApiKey, UsageLog, User, utcnow  # 密钥、用量日志、用户模型与统一 UTC 时钟
from ..security import get_current_user  # JWT 登录态鉴权依赖

# 给开发者和管理员使用的接口
router = APIRouter(prefix="/api/v1/usage", tags=["用量与账单"])  # 管理面用量与对账子路由


@router.get("/summary")
async def get_usage_summary(
    days: int = Query(default=7, ge=1, le=90),  # 统计天数范围限制在 1~90 天，防止全表扫描过载
    user: User = Depends(get_current_user),  # 仅允许查询当前登录用户自己的消费数据
    db: AsyncSession = Depends(get_db),  # 注入异步数据库会话
):
    """聚合近 N 天的核心 KPI、每日消费与 Token 趋势、按模型/异构集群分布以及缓存省钱总额。"""
    since = utcnow() - timedelta(days=days)  # 计算统计时间窗左边界（UTC）
    # 查询当前用户在时间窗内的全部调用明细并按时间升序排列
    rows = (
        await db.execute(
            select(UsageLog).where(UsageLog.user_id == user.id, UsageLog.created_at >= since).order_by(UsageLog.created_at)
        )
    ).scalars().all()

    total_reqs = len(rows)  # 总请求次数（含失败请求）
    ok_reqs = sum(1 for r in rows if r.status_code == 200)  # 成功响应次数（状态码 200）
    # total
    tot_in = sum(r.prompt_tokens for r in rows)  # 累计输入 Token 总量
    tot_hit = sum(r.cached_tokens for r in rows)  # 累计命中前缀缓存的输入 Token 总量
    tot_out = sum(r.completion_tokens for r in rows)  # 累计生成输出 Token 总量
    tot_cost = sum(float(r.cost_cny) for r in rows)  # 累计实扣总金额（元）
    tot_saved = sum(float(r.saved_cny) for r in rows)  # 累计前缀缓存折价省钱总额（元）
    ttfts = [r.ttft_ms for r in rows if r.status_code == 200 and r.ttft_ms > 0]  # 筛选有效成功请求的首字延迟样本
    avg_ttft = round(sum(ttfts) / len(ttfts), 1) if ttfts else 0.0  # 计算平均首字延迟（毫秒，无样本时返回 0.0）
    cache_hit_ratio = round((tot_hit / tot_in) * 100.0, 1) if tot_in > 0 else 0.0  # 计算前缀缓存整体命中率百分比

    # 初始化按“天 / 虚拟模型 / 物理异构集群”三个维度的聚合桶
    by_day: dict[str, dict] = defaultdict(lambda: {"date": "", "requests": 0, "prompt_tokens": 0, "cached_tokens": 0, "completion_tokens": 0, "cost_cny": 0.0, "saved_cny": 0.0})
    by_model: dict[str, dict] = defaultdict(lambda: {"model": "", "requests": 0, "tokens": 0, "cost_cny": 0.0, "saved_cny": 0.0})
    by_cluster: dict[str, dict] = defaultdict(lambda: {"cluster": "", "requests": 0, "tokens": 0, "cost_cny": 0.0})

    for r in rows:  # 单次遍历完成三维度聚合，时间复杂度 O(N)
        d = r.created_at.strftime("%Y-%m-%d")  # 抽取 UTC 日期字符串作为日序列键
        bd = by_day[d]  # 获取或自动初始化当日聚合桶
        bd["date"] = d  # 写入日期标签
        bd["requests"] += 1  # 当日请求数 +1
        bd["prompt_tokens"] += r.prompt_tokens  # 累加当日输入 Token
        bd["cached_tokens"] += r.cached_tokens  # 累加当日缓存命中 Token
        bd["completion_tokens"] += r.completion_tokens  # 累加当日输出 Token
        bd["cost_cny"] = round(bd["cost_cny"] + float(r.cost_cny), 6)  # 累加当日消费并保留 6 位防浮点尾差
        bd["saved_cny"] = round(bd["saved_cny"] + float(r.saved_cny), 6)  # 累加当日缓存省钱额

        bm = by_model[r.virtual_model]  # 获取该虚拟模型聚合桶
        bm["model"] = r.virtual_model  # 写入虚拟模型名
        bm["requests"] += 1  # 该模型调用次数 +1
        bm["tokens"] += r.prompt_tokens + r.completion_tokens  # 累加该模型总吞吐 Token（输入 + 输出）
        bm["cost_cny"] = round(bm["cost_cny"] + float(r.cost_cny), 6)  # 累加该模型实扣费用
        bm["saved_cny"] = round(bm["saved_cny"] + float(r.saved_cny), 6)  # 累加该模型缓存节省额

        # 用于分析英伟达和晟腾各自消化了多少需求
        bc = by_cluster[r.cluster_name]  # 获取该物理异构集群（nvidia-l40s / ascend-910b1）聚合桶
        bc["cluster"] = r.cluster_name  # 写入集群标识
        bc["requests"] += 1  # 累加该集群承载的请求数（展示异构算力分担比例）
        bc["tokens"] += r.prompt_tokens + r.completion_tokens  # 累加该集群吞吐 Token 总量
        bc["cost_cny"] = round(bc["cost_cny"] + float(r.cost_cny), 6)  # 累加该集群产生的消费额

    return {
        "days": days,  # 回显统计周期天数
        "kpi": {  # 顶部核心 KPI 指标卡数据
            "total_requests": total_reqs,  # 总调用量
            "success_requests": ok_reqs,  # 成功调用量
            "prompt_tokens": tot_in,  # 总输入 Token
            "cached_tokens": tot_hit,  # 总缓存命中 Token
            "completion_tokens": tot_out,  # 总输出 Token
            "total_tokens": tot_in + tot_out,  # 合计总 Token
            "cache_hit_ratio_pct": cache_hit_ratio,  # 缓存命中率（%）
            "total_cost_cny": round(tot_cost, 6),  # 实扣总额（元）
            "total_saved_cny": round(tot_saved, 6),  # 缓存省钱总额（元）
            "avg_ttft_ms": avg_ttft,  # 平均首字延迟（ms）
        },
        "daily_series": [by_day[k] for k in sorted(by_day.keys())],  # 按日期升序输出每日趋势折线图数据
        "by_model": sorted(by_model.values(), key=lambda x: x["cost_cny"], reverse=True),  # 按消费金额降序排列模型占比
        "by_cluster": sorted(by_cluster.values(), key=lambda x: x["requests"], reverse=True),  # 按请求量降序排列异构集群占比
    }

# 对于我用户来，我是不是只想看我用了多少钱？而不是我的某个key用了多少钱
@router.get("/logs")
async def list_usage_logs(
    limit: int = Query(default=50, ge=1, le=200),  # 单页返回条数上限 200，防止单次拉取过大
    model: str | None = Query(default=None),  # 可选筛选条件：按虚拟模型过滤
    cluster: str | None = Query(default=None),  # 可选筛选条件：按物理集群过滤
    user: User = Depends(get_current_user),  # 当前登录用户
    db: AsyncSession = Depends(get_db),  # 异步数据库会话
):
    """分页查询逐笔 API 调用与计费明细（支持按模型与物理集群筛选）。"""
    stmt = select(UsageLog).where(UsageLog.user_id == user.id)  # 基础条件：严格按用户 ID 做多租户隔离
    if model:  # 若前端传入模型筛选器则追加等值过滤
        stmt = stmt.where(UsageLog.virtual_model == model)
    if cluster:  # 若前端传入集群筛选器则追加等值过滤
        stmt = stmt.where(UsageLog.cluster_name == cluster)
    rows = (await db.execute(stmt.order_by(desc(UsageLog.id)).limit(limit))).scalars().all()  # 按自增主键倒序取最新 N 笔明细

    r_lastused = rows[limit].created_at
    # 一次性查出该用户所有 API Key 名称映射表（id -> name），避免在循环中产生 N+1 数据库查询
    key_map = {
        k.id: k.name
        for k in (await db.execute(select(ApiKey).where(ApiKey.user_id == user.id, ApiKey.last_used_at >= r_lastused))).scalars().all()
    }
    # 现在我们想让这个请求带上“当时使用的是哪个key这一列数据”
    # 我们之前还针对数据库会话做过释放优化
    # 直接：每查出来一条请求，我就用use_id去Apikey这个表查一次key
    # 优化：提前拿出所有APIkey，这样子即便请求有很多条，我也只需要查一次数据库，建立一次数据会话
    # 进一步优化 : ApiKey.last_used_at >= r_lastused
    # 空间换时间后 让所用空间再尽可能少，所用时间也尽可能少
    # model cost key
    return [
        {
            "id": r.id,  # 日志自增 ID
            "request_id": r.request_id,  # 全局追踪请求号（与钱包流水 ref_id 对应）
            "api_key_name": key_map.get(r.api_key_id, f"Key#{r.api_key_id}"),  # 关联展示人类可读的密钥备注名
            "virtual_model": r.virtual_model,  # 请求的虚拟模型名
            "cluster_name": r.cluster_name,  # 实际承接的物理异构集群
            "endpoint_id": r.endpoint_id,  # 实际命中的物理推理副本
            "scene_policy": r.scene_policy,  # 生效路由策略
            "is_fallback": r.is_fallback,  # 是否发生主池故障跨池降级
            "prompt_tokens": r.prompt_tokens,  # 输入 Token 数
            "cached_tokens": r.cached_tokens,  # 前缀缓存命中 Token 数
            "completion_tokens": r.completion_tokens,  # 输出 Token 数
            "cost_cny": float(r.cost_cny),  # 实扣费用（元）
            "saved_cny": float(r.saved_cny),  # 缓存折价节省金额（元）
            "ttft_ms": r.ttft_ms,  # 首字延迟（ms）
            "total_ms": r.total_ms,  # 端到端总耗时（ms）
            "status_code": r.status_code,  # HTTP 响应状态码
            "error_message": r.error_message,  # 异常信息（成功时为 None）
            "created_at": r.created_at.isoformat(),  # ISO-8601 格式时间戳
        }
        for r in rows
    ]


@router.get("/export.csv")
async def export_usage_csv(user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """导出标准 UTF-8-BOM CSV 对账账单，Excel 直接打开不乱码。"""
    # 拉取当前用户最近最多 2000 条消费明细用于财务对账导出
    rows = (
        await db.execute(select(UsageLog).where(UsageLog.user_id == user.id).order_by(desc(UsageLog.id)).limit(2000))
    ).scalars().all()
    buf = io.StringIO()  # 创建内存文本流
    buf.write("\ufeff")  # 写入 UTF-8 BOM 兼容中文 Excel（避免双击打开中文列头乱码）
    writer = csv.writer(buf)  # 初始化标准 CSV 写入器
    # 写入中文财务对账表头
    writer.writerow(
        ["时间(UTC)", "请求ID", "模型", "物理集群", "推理节点", "路由策略", "是否降级", "输入Token", "缓存命中Token", "输出Token", "实扣(元)", "缓存省钱(元)", "TTFT(ms)", "总耗时(ms)", "状态码"]
    )
    for r in rows:  # 逐笔格式化并写入对账明细行
        writer.writerow([
            r.created_at.strftime("%Y-%m-%d %H:%M:%S"),  # 格式化 UTC 调用时间
            r.request_id,  # 请求追踪单号
            r.virtual_model,  # 虚拟模型名
            r.cluster_name,  # 物理异构集群
            r.endpoint_id,  # 物理副本 ID
            r.scene_policy,  # 路由策略
            "是" if r.is_fallback else "否",  # 降级标记转为中文
            r.prompt_tokens,  # 输入 Token
            r.cached_tokens,  # 缓存命中 Token
            r.completion_tokens,  # 输出 Token
            f"{float(r.cost_cny):.6f}",  # 实扣费用固定 6 位小数对齐账本精度
            f"{float(r.saved_cny):.6f}",  # 缓存节省额固定 6 位小数
            r.ttft_ms,  # 首字延迟
            r.total_ms,  # 总耗时
            r.status_code,  # 状态码
        ])
    buf.seek(0)  # 将内存缓冲游标复位至起始位置
    return StreamingResponse(
        iter([buf.getvalue()]),  # 包装为可迭代对象供流式响应发送
        media_type="text/csv; charset=utf-8",  # 声明标准 CSV MIME 类型及编码
        headers={"Content-Disposition": "attachment; filename=yutian_usage_bill.csv"},  # 触发浏览器保存为默认账单文件名
    )
