"""誉天开放平台 — OpenAI 兼容异构推理网关（核心 Data Plane）。
完整链路：API Key 哈希鉴权 -> KYC 核验 -> 滑动窗口 RPM/TPM 限流 -> 余额预冻结 -> 5 级异构智能路由
        -> SSE 流式/非流式转发（支持 reasoning_content 与客户端断连主动取消上游） -> 缓存命中折价原子结算。
"""
import asyncio  # 异步任务编排、取消异常捕获与 asyncio.shield 保护结算落库
import json  # 解析与重新封装 OpenAI SSE JSON 数据帧
import time  # 高精度单调计时（核算 TTFT 与端到端总耗时）
import uuid  # 生成全局唯一请求追踪 ID（request_id）
from decimal import Decimal  # 接收精确十进制预冻结金额与结算费用
import httpx  # 异步 HTTP 客户端，支持非流式与 SSE 流式透传上游推理引擎
from fastapi import APIRouter, Header, HTTPException, Request, status  # 路由定义、请求头提取与标准 HTTP 状态码
from fastapi.responses import JSONResponse, StreamingResponse  # 非流式 JSON 响应与流式 text/event-stream 响应
from sqlalchemy import select  # 构造短会话异步鉴权查询

from ..config import settings  # 全局配置（读取默认预冻结 max_tokens 等参数）
from ..database import AsyncSessionLocal  # 独立短生命周期异步数据库会话工厂
from ..models import ApiKey, User  # API Key 与用户实名状态模型
from ..security import hash_api_key  # 单向哈希明文 API Key 以比对数据库存储摘要
from ..services.billing import freeze_for_request, refund_frozen, settle_request  # 预冻结、实结退差与异常全退三段式计费函数
from ..services.ratelimit import rate_limiter  # 全局滑动窗口 RPM/TPM 限流器单例
from ..services.router_engine import RouteDecision, router_engine  # 异构 5 级智能路由引擎与决策结构

router = APIRouter(prefix="/v1", tags=["OpenAI 兼容推理网关"])  # 严格对齐 OpenAI 标准 /v1 路径前缀

# 全局复用上游异步 HTTP 连接池（Keep-Alive 复用 TCP 与跨云 SSH 隧道通道，避免高并发短连接握手风暴）
_UPSTREAM_CLIENT: httpx.AsyncClient | None = None


def _get_upstream_client() -> httpx.AsyncClient:
    """惰性获取全局复用的上游异步 HTTP 客户端（禁用系统代理，支持高并发连接复用）。"""
    global _UPSTREAM_CLIENT
    if _UPSTREAM_CLIENT is None or _UPSTREAM_CLIENT.is_closed:
        _UPSTREAM_CLIENT = httpx.AsyncClient(
            limits=httpx.Limits(max_connections=400, max_keepalive_connections=128),
            trust_env=False,
        )
    return _UPSTREAM_CLIENT


def _estimate_prompt_tokens(messages: list[dict]) -> tuple[int, str]:
    """估算输入 Token 数并提取系统/首段前缀作为 Cache-Aware 一致性哈希键。"""
    text_parts = []  # 收集所有消息的纯文本片段以汇总总字符长度
    prefix_key = ""  # 缓存亲和哈希键（取首条系统/用户消息前缀，使相同长上下文稳落同一副本）
    for idx, m in enumerate(messages):  # 遍历对话消息列表
        c = m.get("content", "")  # 提取单条消息内容
        if isinstance(c, list):
            # 兼容 OpenAI 多模态 content 数组结构（仅抽取其中的 text 段落用于 Token 估算）
            c = " ".join(str(item.get("text", "")) for item in c if isinstance(item, dict))
        c_str = str(c)  # 统一转为字符串
        text_parts.append(c_str)  # 纳入总文本统计
        if idx == 0:  # 首条消息通常是固定 System Prompt 或长 RAG 文档，截取前 512 字符作哈希键
            prefix_key = c_str[:512]
    joined = "\n".join(text_parts)  # 拼接全部消息文本
    return max(8, int(len(joined) * 0.65)), prefix_key  # 按中英混合 0.65 经验系数估算 Token（下限 8）


async def _authenticate_api_key(authorization: str | None) -> tuple[User, ApiKey]:
    """使用独立短会话校验 Bearer sk-yt-... API Key 哈希与实名状态，读完立即归还数据库连接池。"""
    if not authorization or not authorization.lower().startswith("bearer "):  # 严格校验标准 Bearer Token 请求头格式
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="缺少 Authorization: Bearer sk-yt-... 请求头")
    raw_key = authorization.split(" ", 1)[1].strip()  # 剥离 Bearer 前缀拿到明文 API Key
    key_hash = hash_api_key(raw_key)  # 计算哈希摘要，与库中密文哈希比对（数据库不存明文密钥）

    # 使用独立短会话完成只读校验，退出 async with 即刻归还连接，避免在长耗时推理流期间耗尽连接池
    async with AsyncSessionLocal() as db:
        key_obj = (await db.execute(select(ApiKey).where(ApiKey.key_hash == key_hash))).scalar_one_or_none()  # 按哈希定位密钥行
        if key_obj is None:  # 密钥不存在则拦截返回 401
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="无效的 API Key")
        if key_obj.status != "active":  # 已禁用或吊销的密钥拦截返回 403
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=f"该 API Key 当前状态为 {key_obj.status}，无法调用")

        user = (await db.execute(select(User).where(User.id == key_obj.user_id))).scalar_one_or_none()  # 查询归属开发者账号
        if user is None or not user.is_active:  # 账号不存在或已封禁时拒绝服务
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="所属账号已禁用")
        if user.kyc_status != "verified":  # 严守实名合规门禁：未通过 KYC 禁止调用推理接口
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="所属账号未通过实名认证，禁止调用推理 API")
        return user, key_obj  # 鉴权与实名核验通过，返回用户和密钥只读实体


@router.get("/models")
async def list_openai_models():
    """标准 OpenAI /v1/models 接口，返回誉天开放平台对外发布的全部虚拟模型。"""
    now = int(time.time())  # 生成符合 OpenAI 协议的秒级时间戳
    return {
        "object": "list",  # OpenAI 列表对象固定标识
        "data": [  # 遍历异构路由引擎加载的虚拟模型目录并封装为标准结构
            {
                "id": m.id,  # 虚拟模型 ID（供 SDK 的 model 参数直接传入）
                "object": "model",  # OpenAI 模型对象类型
                "created": now,  # 创建时间戳
                "owned_by": f"yutian-{m.cluster_affinity}",  # 标明所属算力亲和底座
                "yutian_meta": {  # 平台扩展元数据（不影响原生 OpenAI SDK 反序列化）
                    "display_name": m.display_name,  # 模型中文名称
                    "scene": m.scene,  # 适用业务场景
                    "cluster_affinity": m.cluster_affinity,  # 默认硬件集群
                    "domestic_compliant": m.domestic_compliant,  # 是否纯国产信创合规
                    "price_input_per_m": m.price_input_per_m,  # 输入原价（元/百万 Token）
                    "price_cache_hit_per_m": m.price_cache_hit_per_m,  # 前缀缓存命中折价
                    "price_output_per_m": m.price_output_per_m,  # 输出单价
                    "supports_reasoning": m.supports_reasoning,  # 是否输出 reasoning_content 思考链
                },
            }
            for m in router_engine.models.values()
        ],
    }


@router.post("/chat/completions")
async def chat_completions_proxy(
    request: Request,
    authorization: str | None = Header(default=None),
    x_yutian_policy: str | None = Header(default=None, alias="X-Yutian-Policy"),
):
    """OpenAI 兼容 /v1/chat/completions 异构路由与流式计费代理核心入口（全程不长期占用数据库连接）。"""
    # 1. 短会话 API Key 鉴权与实名核验
    user, key_obj = await _authenticate_api_key(authorization)  # 验证密钥合法性、账号状态及 KYC 实名状态
    body = await request.json()  # 解析客户端发送的 OpenAI 兼容 JSON 请求体
    model_id = str(body.get("model") or "").strip()  # 提取请求的虚拟模型名
    messages = body.get("messages") or []  # 提取多轮对话消息列表
    stream = bool(body.get("stream", False))  # 判断客户端是否请求 SSE 流式吐字
    policy = x_yutian_policy or str(body.pop("yutian_policy", "default"))  # 优先读请求头路由策略，并弹出自定义 body 字段防上游报错
    max_tokens = int(body.get("max_tokens") or settings.default_freeze_max_tokens)  # 未传 max_tokens 时使用默认预冻结上限

    if not model_id or not isinstance(messages, list) or not messages:  # 基础参数完整性校验
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="请求体必须包含 model 与非空 messages 列表")

    est_in, prefix_key = _estimate_prompt_tokens(messages)  # 估算输入 Token 数并提取前缀亲和哈希键
    request_id = f"ytreq-{uuid.uuid4().hex[:16]}"  # 生成全局唯一请求 ID，串联资金流水、调用日志与响应头

    # 2. 异构 5 级路由决策（先选定路由与定价，避免无效模型扣款）
    try:
        decision: RouteDecision = router_engine.select_route(
            model_id=model_id,  # 虚拟模型 ID
            policy=policy,  # 路由策略（default / domestic-only / auto-scene）
            est_input_tokens=est_in,  # 预估输入长度（用于 auto-scene 超 16K 升级分流）
            prefix_key=prefix_key,  # 前缀哈希键（用于 Cache-Aware 副本亲和）
        )
    except ValueError as exc:  # 客户端传入未知模型名，返回 400
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except RuntimeError as exc:  # 无健康物理副本或信创池全挂，返回 503
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc

    # 3. 滑动窗口 RPM / TPM 限流检查
    rl = await rate_limiter.check_and_consume(
        key_id=key_obj.id,  # 按单 API Key 独立计数限流
        rpm_limit=key_obj.rpm_limit,  # 每分钟最大请求数阈值
        tpm_limit=key_obj.tpm_limit,  # 每分钟最大 Token 数阈值
        est_tokens=est_in + min(max_tokens, 512),  # 预估本次 Token 消耗（输出上限截断至 512 防单次大配额误触发限流）
    )
    if not rl.allowed:  # 触发限流则立刻返回标准 429 并附带 Retry-After 退避秒数
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=rl.reason,
            headers={"Retry-After": str(rl.retry_after_sec)},
        )

    # 4. 资金预冻结（原子校验余额与单 Key 消费上限，彻底杜绝并发抢扣负余额）
    m_spec = decision.virtual_model  # 取出本次命中的虚拟模型定价规格
    frozen_amt: Decimal = await freeze_for_request(
        user_id=user.id,  # 扣款用户 ID
        api_key_id=key_obj.id,  # 用于校验并追踪单 Key 预算上限
        request_id=request_id,  # 关联预冻结流水单号
        est_prompt_tokens=est_in,  # 预估输入 Token 数
        max_completion_tokens=max_tokens,  # 最大可能生成 Token 数
        price_in=m_spec.price_input_per_m,  # 输入原价单价
        price_out=m_spec.price_output_per_m,  # 输出单价
    )

    # 构造发往物理上游的 OpenAI 请求负载（将虚拟模型名替换为上游真实模型名）
    ep = decision.endpoint  # 取出最终命中的物理推理副本
    upstream_payload = dict(body)  # 浅拷贝原请求体以透传 temperature/top_p/tools 等参数
    upstream_payload["model"] = ep.upstream_model  # 替换为上游真实加载的模型权重名
    if stream:
        # 强制要求上游在流式尾帧返回精确 usage（含 prompt_tokens_details.cached_tokens）
        upstream_payload["stream_options"] = {"include_usage": True}

    # 构造透传给调用方与 Playground 的透明路由可观测响应头
    obs_headers = {
        "X-Yutian-Request-Id": request_id,  # 全局追踪单号
        "X-Yutian-Cluster": ep.cluster,  # 命中的物理集群（nvidia-l40s / ascend-910b1）
        "X-Yutian-Pool": decision.pool.name,  # 命中的逻辑推理池名
        "X-Yutian-Endpoint": ep.id,  # 命中的物理推理副本 ID
        "X-Yutian-Engine": ep.engine,  # 底层推理引擎（vllm / sglang / mindie）
        "X-Yutian-Fallback": "true" if decision.is_fallback else "false",  # 是否触发了跨池降级
        "X-Yutian-Policy": decision.effective_policy,  # 实际生效的路由策略
    }

    # ---------- 非流式转发与精确结算 ----------
    if not stream:
        ep.inflight += 1  # 实时并发计数 +1，配合路由引擎实现有界并发调度
        t0 = time.perf_counter()  # 记录转发起始高精度时间戳
        try:
            # 复用全局异步连接池（Keep-Alive 降低本机回环与跨云 SSH 隧道建连开销）
            client = _get_upstream_client()
            resp = await client.post(
                f"{ep.base_url}/v1/chat/completions",
                json=upstream_payload,
                timeout=httpx.Timeout(ep.timeout_sec, connect=10.0),
            )  # 转发非流式推理请求
            if resp.status_code >= 500:  # 上游服务端 5xx 故障，触发被动熔断并向上返回 502
                router_engine.mark_runtime_failure(ep, f"HTTP {resp.status_code}")
                raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=f"上游推理节点 {ep.id} 返回 {resp.status_code}")
            if resp.status_code != 200:  # 上游 4xx 等业务错误原样透传状态码与截断详情
                raise HTTPException(status_code=resp.status_code, detail=resp.text[:300])

            data = resp.json()  # 解析上游返回的完整 OpenAI JSON 响应体
            total_ms = int((time.perf_counter() - t0) * 1000)  # 计算端到端总耗时（毫秒）
            usage = data.get("usage") or {}  # 提取精确 Token 用量统计字典
            p_tok = int(usage.get("prompt_tokens") or est_in)  # 实际输入 Token（上游缺失时回落预估值）
            c_tok = int((usage.get("prompt_tokens_details") or {}).get("cached_tokens") or 0)  # 提取前缀缓存命中 Token 数
            o_tok = int(usage.get("completion_tokens") or 16)  # 实际输出 Token 数（兜底 16）

            # 推理成功后按真实用量与缓存命中折价原子结算并退回多冻差额
            charged, saved = await settle_request(
                user_id=user.id,
                api_key_id=key_obj.id,
                request_id=request_id,
                frozen_amt=frozen_amt,
                virtual_model=m_spec.id,
                cluster_name=ep.cluster,
                endpoint_id=ep.id,
                scene_policy=decision.effective_policy,
                is_fallback=decision.is_fallback,
                prompt_tokens=p_tok,
                cached_tokens=c_tok,
                completion_tokens=o_tok,
                price_in=m_spec.price_input_per_m,
                price_hit=m_spec.price_cache_hit_per_m,
                price_out=m_spec.price_output_per_m,
                ttft_ms=total_ms,  # 非流式请求首字即全量返回，TTFT 记为总耗时
                total_ms=total_ms,
                status_code=200,
            )
            data["model"] = m_spec.id  # 保持对外模型标识一致（屏蔽底层物理模型名差异）
            obs_headers["X-Yutian-Cost-CNY"] = f"{float(charged):.6f}"  # 响应头回显本次实扣金额（元）
            obs_headers["X-Yutian-Saved-CNY"] = f"{float(saved):.6f}"  # 响应头回显本次前缀缓存省钱额（元）
            obs_headers["X-Yutian-Cached-Tokens"] = str(c_tok)  # 响应头回显本次命中缓存的 Token 数
            return JSONResponse(content=data, headers=obs_headers)  # 返回标准响应与可观测头
        except HTTPException as exc:  # 上游返回 4xx/5xx 抛出 HTTPException 时，全额解冻退回预冻结资金
            await refund_frozen(
                user_id=user.id,
                api_key_id=key_obj.id,
                request_id=request_id,
                frozen_amt=frozen_amt,
                virtual_model=m_spec.id,
                cluster_name=ep.cluster,
                endpoint_id=ep.id,
                scene_policy=decision.effective_policy,
                status_code=exc.status_code,
                error_message=str(exc.detail),
            )
            raise  # 继续向客户端抛出原 HTTP 异常
        except Exception as exc:  # 捕获建连超时、断网等通信异常：触发被动熔断并全额退冻
            router_engine.mark_runtime_failure(ep, str(exc))
            await refund_frozen(
                user_id=user.id,
                api_key_id=key_obj.id,
                request_id=request_id,
                frozen_amt=frozen_amt,
                virtual_model=m_spec.id,
                cluster_name=ep.cluster,
                endpoint_id=ep.id,
                scene_policy=decision.effective_policy,
                status_code=502,
                error_message=str(exc),
            )
            raise HTTPException(status_code=502, detail=f"上游推理节点通信异常：{exc}") from exc
        finally:
            ep.inflight = max(0, ep.inflight - 1)  # 无论成功失败确保在途并发计数归还且不小于 0

    # ---------- 流式 SSE 转发、断连取消上游与 try/finally 绝对兜底结算 ----------
    async def sse_stream_wrapper():
        ep.inflight += 1  # 流式连接建立即占用一个在途并发槽位
        t0 = time.perf_counter()  # 记录流式请求起始时刻
        t_first: float | None = None  # 首个有效内容帧到达时刻（用于精确核算 TTFT）
        prompt_tokens = est_in  # 初始化输入 Token 为预估值（收到尾帧 usage 后覆写为精确值）
        cached_tokens = 0  # 初始化缓存命中 Token 数
        completion_tokens = 0  # 初始化精确输出 Token 数
        emitted_chars = 0  # 记录已推给客户端的字符总数（客户端中途断连无尾帧时用于折算计费）
        succeeded = False  # 是否完整收到上游 [DONE] 结束帧
        billing_settled = False  # 标记本笔流式结算是否已执行，避免 [DONE] 前置结算与 finally 兜底重复扣款
        err_msg: str | None = None  # 记录中断或异常原因
        final_status = 200  # 最终落库状态码

        async def _finalize_billing() -> None:
            # 独立结算协程：通过 create_task + shield 免疫客户端断连引发的 CancelledError，杜绝僵尸冻结余额
            total_ms = int((time.perf_counter() - t0) * 1000)  # 计算总流式持续时长（ms）
            ttft_ms = int(((t_first or time.perf_counter()) - t0) * 1000)  # 计算首字到达耗时 TTFT（ms）
            if final_status != 200 and emitted_chars == 0:  # 上游异常且未吐出任何内容 -> 全额解冻退回
                await refund_frozen(
                    user_id=user.id,
                    api_key_id=key_obj.id,
                    request_id=request_id,
                    frozen_amt=frozen_amt,
                    virtual_model=m_spec.id,
                    cluster_name=ep.cluster,
                    endpoint_id=ep.id,
                    scene_policy=decision.effective_policy,
                    status_code=final_status,
                    error_message=err_msg or "upstream_error",
                )
            else:  # 正常结束或中途断连但已有部分输出 -> 按实际消费原子结算并退回多冻差额
                out_toks = completion_tokens  # 优先采用上游尾帧返回的精确输出 Token 数
                if out_toks <= 0 and emitted_chars > 0:  # 客户端中途断连未等到尾帧时，按已吐字符数折算输出 Token
                    out_toks = max(1, int(emitted_chars * 0.65))
                await settle_request(
                    user_id=user.id,
                    api_key_id=key_obj.id,
                    request_id=request_id,
                    frozen_amt=frozen_amt,
                    virtual_model=m_spec.id,
                    cluster_name=ep.cluster,
                    endpoint_id=ep.id,
                    scene_policy=decision.effective_policy,
                    is_fallback=decision.is_fallback,
                    prompt_tokens=prompt_tokens,
                    cached_tokens=cached_tokens,
                    completion_tokens=out_toks,
                    price_in=m_spec.price_input_per_m,
                    price_hit=m_spec.price_cache_hit_per_m,
                    price_out=m_spec.price_output_per_m,
                    ttft_ms=ttft_ms,
                    total_ms=total_ms,
                    status_code=200 if succeeded or emitted_chars > 0 else final_status,  # 已输出内容按 200 记录有效消费
                    error_message=err_msg,
                )

        try:
            # 复用全局 Keep-Alive 异步连接池并发起流式 POST 透传，避免每请求重复打开 SSH 转发通道
            client = _get_upstream_client()
            async with client.stream(
                "POST",
                f"{ep.base_url}/v1/chat/completions",
                json=upstream_payload,
                timeout=httpx.Timeout(ep.timeout_sec, connect=10.0),
            ) as resp:
                    if resp.status_code != 200:  # 上游首响应即返回非 200 错误，读取错误正文并封装成 SSE 错误事件
                        body_err = (await resp.aread()).decode("utf-8", errors="ignore")[:300]  # 截断错误响应体
                        if resp.status_code >= 500:  # 上游 5xx 同步触发被动熔断
                            router_engine.mark_runtime_failure(ep, f"HTTP {resp.status_code}")
                        final_status = resp.status_code  # 记录失败状态码供 finally 判定全额退冻
                        err_msg = body_err  # 记录错误详情
                        yield f"data: {json.dumps({'error': {'message': body_err, 'status': resp.status_code}}, ensure_ascii=False)}\n\n"
                        yield "data: [DONE]\n\n"  # 输出结束哨兵帧通知前端停止等待
                        return  # 退出生成器进入 finally 退冻

                    async for line in resp.aiter_lines():  # 按行异步迭代上游 SSE 文本流
                        # 主动检测客户端是否已经断开连接，断连后立刻退出关闭上游释放 GPU/NPU 算力
                        if await request.is_disconnected():
                            err_msg = "client_disconnected"  # 标记客户端主动中断
                            break  # 跳出循环自动关闭上游流，进入 finally 按已吐字量结算
                        if not line:  # 跳过 SSE 事件间的分隔空行
                            continue
                        if line.startswith("data:"):  # 仅处理标准 SSE data 数据帧
                            payload_str = line[5:].strip()  # 去掉 "data:" 前缀并裁剪空白
                            if payload_str == "[DONE]":  # 收到流式结束哨兵：先完成原子结算落库再发送 [DONE]，保障读后即见强一致
                                succeeded = True
                                billing_settled = True
                                await asyncio.shield(asyncio.create_task(_finalize_billing()))  # 确保客户端收到 [DONE] 瞬间余额已核销归零
                                yield "data: [DONE]\n\n"  # 原样向客户端推送结束帧
                                break
                            try:
                                obj = json.loads(payload_str)  # 解析单帧 JSON 对象
                                obj["model"] = m_spec.id  # 将底层真实模型名统一替换为对外虚拟模型 ID
                                usage = obj.get("usage")  # 检查尾帧是否携带精确 usage 统计
                                if usage:
                                    prompt_tokens = int(usage.get("prompt_tokens") or prompt_tokens)  # 更新精确输入 Token
                                    completion_tokens = int(usage.get("completion_tokens") or completion_tokens)  # 更新精确输出 Token
                                    details = usage.get("prompt_tokens_details") or {}  # 提取 OpenAI 缓存命中详情子对象
                                    if details.get("cached_tokens") is not None:  # 更新前缀缓存命中数用于折价计费
                                        cached_tokens = int(details["cached_tokens"])
                                choices = obj.get("choices") or []  # 提取候选增量片段
                                if choices:
                                    delta = choices[0].get("delta") or {}  # 取出增量内容字典
                                    # 兼容标准正文 content 与昇腾深度思考模型输出的 reasoning_content
                                    piece = delta.get("content") or delta.get("reasoning_content") or ""
                                    if piece:
                                        emitted_chars += len(piece)  # 累计已输出字符长度
                                        if t_first is None:  # 首次收到有效吐字，锁定 TTFT 首字到达时间
                                            t_first = time.perf_counter()
                                yield f"data: {json.dumps(obj, ensure_ascii=False)}\n\n"  # 重新封装标准 SSE 帧推送给下游
                            except Exception:  # 非 JSON 注释帧或特殊扩展行原样透传避免吞帧
                                yield f"{line}\n\n"
        except asyncio.CancelledError:  # 客户端强断开引发 ASGI 协程取消时，记录取消态并重抛（仍保证执行 finally）
            err_msg = "client_cancelled"
            raise
        except Exception as exc:  # 上游流式传输中途断连或超时：触发被动熔断并向前端推送错误帧
            router_engine.mark_runtime_failure(ep, str(exc))
            final_status = 502
            err_msg = str(exc)
            yield f"data: {json.dumps({'error': {'message': f'上游流式中断: {exc}'}}, ensure_ascii=False)}\n\n"
            yield "data: [DONE]\n\n"
        finally:
            ep.inflight = max(0, ep.inflight - 1)  # 无论流正常结束、异常还是断连，均归还在途并发计数
            if not billing_settled:  # 仅在异常中断或客户端提前断连未走 [DONE] 前置结算时，由 shield 兜底完成核销
                billing_settled = True
                billing_task = asyncio.create_task(_finalize_billing())  # 脱离当前流协程创建独立结算后台任务
                try:
                    await asyncio.shield(billing_task)  # 用 shield 隔离外层取消信号，确保断连场景下仍稳稳落库
                except asyncio.CancelledError:
                    # 若流生成器正处于取消态，独立 billing_task 仍在后台稳稳完成结算落库
                    pass

    return StreamingResponse(sse_stream_wrapper(), media_type="text/event-stream", headers=obs_headers)  # 返回标准 SSE 流与观测响应头


@router.post("/embeddings")
async def embeddings_proxy(
    request: Request,
    authorization: str | None = Header(default=None),
):
    """OpenAI 兼容 /v1/embeddings RAG 检索向量化代理与精确计费接口。"""
    user, key_obj = await _authenticate_api_key(authorization)  # 短会话鉴权与实名核验
    body = await request.json()  # 解析向量化请求体
    model_id = str(body.get("model") or "yutian-embed")  # 默认路由至平台内置向量模型
    raw_in = body.get("input", "")  # 提取输入（支持单条字符串或字符串数组）
    texts = [raw_in] if isinstance(raw_in, str) else list(raw_in)  # 统一转为文本列表便于统计长度
    est_in = max(8, int(sum(len(str(t)) for t in texts) * 0.65))  # 估算全部输入切片的总 Token 数
    request_id = f"ytemb-{uuid.uuid4().hex[:14]}"  # 生成向量请求追踪 ID

    try:
        decision = router_engine.select_route(model_id=model_id, policy="default", est_input_tokens=est_in)  # 路由至 Embedding 专用池
    except Exception as exc:  # 向量池不可用时返回 503
        raise HTTPException(status_code=503, detail=str(exc)) from exc

    m_spec = decision.virtual_model  # 取出模型定价规格
    ep = decision.endpoint  # 取出命中的物理向量副本
    # Embedding 仅按输入计费（输出配额与输出单价均为 0），先执行原子预冻结
    frozen_amt = await freeze_for_request(
        user.id, key_obj.id, request_id, est_in, 0, m_spec.price_input_per_m, 0.0
    )
    t0 = time.perf_counter()  # 记录请求起始时间
    try:
        payload = dict(body)  # 复制请求负载
        payload["model"] = ep.upstream_model  # 替换为上游物理模型名
        async with httpx.AsyncClient(timeout=httpx.Timeout(ep.timeout_sec), trust_env=False) as client:
            resp = await client.post(f"{ep.base_url}/v1/embeddings", json=payload)  # 转发至上游向量服务
            resp.raise_for_status()  # 非 2xx 立即抛出异常进入全额退冻分支
            data = resp.json()  # 解析向量数组与 usage
        p_tok = int((data.get("usage") or {}).get("prompt_tokens") or est_in)  # 提取精确输入 Token 数
        ms = int((time.perf_counter() - t0) * 1000)  # 计算总延迟（ms）
        # 按实际输入 Token 原子结算并写调用明细
        await settle_request(
            user_id=user.id, api_key_id=key_obj.id, request_id=request_id, frozen_amt=frozen_amt,
            virtual_model=m_spec.id, cluster_name=ep.cluster, endpoint_id=ep.id, scene_policy="rag_embed",
            is_fallback=False, prompt_tokens=p_tok, cached_tokens=0, completion_tokens=0,
            price_in=m_spec.price_input_per_m, price_hit=m_spec.price_cache_hit_per_m, price_out=0.0,
            ttft_ms=ms, total_ms=ms, status_code=200,
        )
        data["model"] = m_spec.id  # 保持响应中的模型名与虚拟模型一致
        return JSONResponse(content=data, headers={"X-Yutian-Cluster": ep.cluster, "X-Yutian-Endpoint": ep.id})  # 返回向量结果与节点头
    except Exception as exc:  # 上游失败时全额解冻退回用户余额并记失败日志
        await refund_frozen(
            user_id=user.id, api_key_id=key_obj.id, request_id=request_id, frozen_amt=frozen_amt,
            virtual_model=m_spec.id, cluster_name=ep.cluster, endpoint_id=ep.id, scene_policy="rag_embed",
            status_code=502, error_message=str(exc),
        )
        raise HTTPException(status_code=502, detail=f"Embedding 上游异常：{exc}") from exc


@router.post("/rerank")
async def rerank_proxy(
    request: Request,
    authorization: str | None = Header(default=None),
):
    """RAG 文档精排 /v1/rerank 代理与精确计费接口。"""
    user, key_obj = await _authenticate_api_key(authorization)  # 短会话鉴权与实名核验
    body = await request.json()  # 解析重排请求体（包含 query 与待排序 documents 列表）
    model_id = str(body.get("model") or "yutian-rerank")  # 默认路由至重排虚拟模型
    docs = list(body.get("documents") or [])  # 提取候选文档列表
    # 估算 query 与全部候选文档的总输入 Token 数
    est_in = max(8, int((len(str(body.get("query", ""))) + sum(len(str(d)) for d in docs)) * 0.65))
    request_id = f"ytrrk-{uuid.uuid4().hex[:14]}"  # 生成重排请求追踪 ID

    try:
        decision = router_engine.select_route(model_id=model_id, policy="default", est_input_tokens=est_in)  # 路由至 Rerank 专用池
    except Exception as exc:  # 重排池不可用返回 503
        raise HTTPException(status_code=503, detail=str(exc)) from exc

    m_spec = decision.virtual_model  # 获取虚拟模型定价
    ep = decision.endpoint  # 获取命中的物理重排副本
    # Rerank 同样纯按输入 Token 计费，先执行余额预冻结
    frozen_amt = await freeze_for_request(
        user.id, key_obj.id, request_id, est_in, 0, m_spec.price_input_per_m, 0.0
    )
    t0 = time.perf_counter()  # 记录请求起始时间
    try:
        payload = dict(body)  # 复制原始请求参数
        payload["model"] = ep.upstream_model  # 替换为上游物理重排模型名
        async with httpx.AsyncClient(timeout=httpx.Timeout(ep.timeout_sec), trust_env=False) as client:
            resp = await client.post(f"{ep.base_url}/v1/rerank", json=payload)  # 转发至上游 Reranker 服务
            resp.raise_for_status()  # 非 2xx 抛出异常以触发全额退冻
            data = resp.json()  # 解析相关性打分排序结果
        p_tok = int((data.get("usage") or {}).get("prompt_tokens") or est_in)  # 提取精确输入 Token 用量
        ms = int((time.perf_counter() - t0) * 1000)  # 计算端到端重排耗时（ms）
        # 按实际用量原子结算并记录调用明细
        await settle_request(
            user_id=user.id, api_key_id=key_obj.id, request_id=request_id, frozen_amt=frozen_amt,
            virtual_model=m_spec.id, cluster_name=ep.cluster, endpoint_id=ep.id, scene_policy="rag_rerank",
            is_fallback=False, prompt_tokens=p_tok, cached_tokens=0, completion_tokens=0,
            price_in=m_spec.price_input_per_m, price_hit=m_spec.price_cache_hit_per_m, price_out=0.0,
            ttft_ms=ms, total_ms=ms, status_code=200,
        )
        data["model"] = m_spec.id  # 保持对外模型标识统一
        return JSONResponse(content=data, headers={"X-Yutian-Cluster": ep.cluster, "X-Yutian-Endpoint": ep.id})  # 返回精排结果与节点头
    except Exception as exc:  # 上游通信或状态异常时全额解冻退款
        await refund_frozen(
            user_id=user.id, api_key_id=key_obj.id, request_id=request_id, frozen_amt=frozen_amt,
            virtual_model=m_spec.id, cluster_name=ep.cluster, endpoint_id=ep.id, scene_policy="rag_rerank",
            status_code=502, error_message=str(exc),
        )
        raise HTTPException(status_code=502, detail=f"Rerank 上游异常：{exc}") from exc
