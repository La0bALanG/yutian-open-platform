"""誉天开放平台 — 零卡本地联调专用模拟异构双集群服务（单进程同时起 8 个端口模拟 8×L40S + 4×910B1）。
核心仿真能力：
  1. 完整支持 OpenAI SSE 流式响应与非流式响应、/v1/models、/v1/embeddings、/v1/rerank、/health；
  2. 昇腾 910B1 节点（:9201/:9202）自动输出 reasoning_content 深度思考流 + 正文；
  3. 内置真实前缀缓存模拟（按前 128 字符哈希记忆历史前缀，二次命中返回 80% cached_tokens 并显著缩短 TTFT）；
  4. 提供 /admin/fault?down=true|false 故障注入开关，用于演练主池宕机自动摘除与跨集群降级。
保存路径：section_2_finall_project/backend/mock_upstream.py
运行命令：python mock_upstream.py
"""
import asyncio  # 并发运行 8 个模拟端口的 uvicorn 服务
import hashlib  # 计算前缀缓存哈希与确定性模拟向量
import json  # 序列化 SSE 数据帧
import math  # 生成确定性归一化 Embedding 向量（计算 L2 范数）
import time  # 记录 OpenAI 协议秒级时间戳
import uuid  # 生成模拟推理完成 ID（chatcmpl-...）
from fastapi import FastAPI, HTTPException, Query, Request  # 构建每个模拟推理节点的独立 ASGI 应用
from fastapi.responses import JSONResponse, StreamingResponse  # 非流式 JSON 响应与 SSE 流式响应
import uvicorn  # 编程式拉起多端口异步 HTTP 服务


# 定义 8 个模拟节点规格（精确对齐 configs/clusters.dev_mock.yaml）
# 字段说明：port 监听端口 | id 副本标识 | cluster 所属物理集群 | engine 推理框架 | model 上游模型名
#          reasoning 是否输出思考链 | ttft_cold 冷启动首字延迟(s) | ttft_hit 缓存命中首字延迟(s) | tpot 逐块输出间隔(s)
MOCK_NODES = [
    {"port": 9101, "id": "l40s-chat-tp2-a", "cluster": "nvidia-l40s", "engine": "vllm", "model": "qwen3.8-27b-fp8", "reasoning": False, "ttft_cold": 0.06, "ttft_hit": 0.015, "tpot": 0.012},  # L40S 通用对话副本 A
    {"port": 9102, "id": "l40s-chat-tp2-b", "cluster": "nvidia-l40s", "engine": "vllm", "model": "qwen3.8-27b-fp8", "reasoning": False, "ttft_cold": 0.06, "ttft_hit": 0.015, "tpot": 0.012},  # L40S 通用对话副本 B
    {"port": 9103, "id": "l40s-rag-tp2", "cluster": "nvidia-l40s", "engine": "sglang", "model": "qwen3.8-27b-fp8", "reasoning": False, "ttft_cold": 0.09, "ttft_hit": 0.012, "tpot": 0.014},  # L40S SGLang 长文本 RAG 专享池
    {"port": 9104, "id": "l40s-embed-1p", "cluster": "nvidia-l40s", "engine": "vllm", "model": "yutian-embed", "reasoning": False, "ttft_cold": 0.01, "ttft_hit": 0.01, "tpot": 0.0},  # L40S 向量化 Embedding 副本
    {"port": 9105, "id": "l40s-rerank-1p", "cluster": "nvidia-l40s", "engine": "vllm", "model": "yutian-rerank", "reasoning": False, "ttft_cold": 0.01, "ttft_hit": 0.01, "tpot": 0.0},  # L40S 文档精排 Reranker 副本
    {"port": 9106, "id": "l40s-flash-1p", "cluster": "nvidia-l40s", "engine": "vllm", "model": "qwen3-8b-fp8", "reasoning": False, "ttft_cold": 0.03, "ttft_hit": 0.01, "tpot": 0.008},  # L40S 轻量高并发/降级备援副本
    {"port": 9201, "id": "npu-moe-tp2-a", "cluster": "ascend-910b1", "engine": "mindie", "model": "qwen3-30b-a3b", "reasoning": True, "ttft_cold": 0.07, "ttft_hit": 0.018, "tpot": 0.013},  # 昇腾 910B1 深度思考 MoE 副本 A
    {"port": 9202, "id": "npu-moe-tp2-b", "cluster": "ascend-910b1", "engine": "mindie", "model": "qwen3-30b-a3b", "reasoning": True, "ttft_cold": 0.07, "ttft_hit": 0.018, "tpot": 0.013},  # 昇腾 910B1 深度思考 MoE 副本 B
]


def estimate_tokens(text: str) -> int:
    """按中英混合经验口径粗略估算 Token 数（约每 1.5~2 字符对应 1 Token）。"""
    return max(4, int(len(text) * 0.65))  # 设定最小下限 4 避免空串返回 0


def create_node_app(spec: dict) -> FastAPI:
    """为单个模拟推理副本构建标准 OpenAI 兼容 FastAPI 应用。"""
    app = FastAPI(title=f"MockNode-{spec['id']}")  # 每个端口对应独立 FastAPI 实例，互不干扰状态
    # 节点内存运行态：down 控制是否模拟宕机，prefix_cache 记录历史已见前缀哈希模拟 KV Cache 池
    state = {"down": False, "prefix_cache": set()}

    @app.get("/health")
    async def health():
        if state["down"]:  # 故障注入激活时返回 503，触发网关主动健康探针熔断
            raise HTTPException(status_code=503, detail="injected fault: node down")
        return {"status": "ok", "node": spec["id"], "cluster": spec["cluster"], "engine": spec["engine"]}

    @app.get("/v1/models")
    async def list_models():
        if state["down"]:  # 昇腾 MindIE 探活路径为 /v1/models，宕机时同样返回 503
            raise HTTPException(status_code=503, detail="injected fault: node down")
        return {
            "object": "list",
            "data": [{"id": spec["model"], "object": "model", "owned_by": spec["cluster"]}],
        }

    @app.post("/admin/fault")
    async def set_fault(down: bool = Query(...)):
        """故障注入控制开关：允许测试脚本或前端一键模拟该节点宕机与恢复。"""
        state["down"] = down  # 切换当前模拟副本的宕机标志位
        return {"node": spec["id"], "down": state["down"]}

    @app.post("/v1/embeddings")
    async def embeddings(request: Request):
        if state["down"]:  # 节点宕机时拒绝向量化请求
            raise HTTPException(status_code=503, detail="node down")
        body = await request.json()  # 解析请求体
        raw_input = body.get("input", "")  # 提取输入（支持单条文本或文本列表）
        texts = [raw_input] if isinstance(raw_input, str) else list(raw_input)  # 统一标准化为列表
        data = []  # 存放所有文本对应的模拟向量对象
        tot_tok = 0  # 累计总输入 Token 数
        for idx, t in enumerate(texts):
            tot_tok += estimate_tokens(str(t))  # 累加本条切片 Token
            digest = hashlib.sha256(str(t).encode("utf-8")).digest()  # 用 SHA-256 保证相同文本始终得到完全一致的向量
            # 生成 16 维确定性单位向量用于联调验证（字节值线性映射到 [-1, 1] 区间）
            vec = [((digest[i % len(digest)] / 127.5) - 1.0) for i in range(16)]
            norm = math.sqrt(sum(v * v for v in vec)) or 1.0  # 计算 L2 欧氏范数（防除零兜底 1.0）
            data.append({"object": "embedding", "index": idx, "embedding": [round(v / norm, 6) for v in vec]})  # 归一化为单位向量
        return {
            "object": "list",
            "model": spec["model"],
            "data": data,
            "usage": {"prompt_tokens": tot_tok, "total_tokens": tot_tok},
        }

    @app.post("/v1/rerank")
    async def rerank(request: Request):
        if state["down"]:  # 节点宕机时拒绝精排请求
            raise HTTPException(status_code=503, detail="node down")
        body = await request.json()  # 解析请求体
        query = str(body.get("query", ""))  # 提取检索查询词
        docs = list(body.get("documents") or [])  # 提取待排序候选文档列表
        q_chars = set(query)  # 拆分查询词字符集合用于轻量级相似度仿真
        scored = []  # 存放各文档相关性得分结果
        tot_tok = estimate_tokens(query)  # 计入查询词本身 Token
        for idx, doc in enumerate(docs):
            d_str = str(doc)
            tot_tok += estimate_tokens(d_str)  # 累加候选文档 Token
            overlap = len(q_chars & set(d_str)) / max(1, len(q_chars))  # 计算查询词字符在文档中的覆盖率
            # 将覆盖率映射到 [0.15, 0.95] 仿真相关性分值区间
            scored.append({"index": idx, "relevance_score": round(0.15 + 0.8 * overlap, 4), "document": {"text": d_str}})
        scored.sort(key=lambda x: x["relevance_score"], reverse=True)  # 按相关性得分降序排列
        return {
            "model": spec["model"],
            "results": scored,
            "usage": {"prompt_tokens": tot_tok, "total_tokens": tot_tok},
        }

    @app.post("/v1/chat/completions")
    async def chat_completions(request: Request):
        if state["down"]:  # 宕机状态下立刻返回 503，触发网关退冻与被动熔断
            raise HTTPException(status_code=503, detail=f"injected fault on {spec['id']}")
        body = await request.json()  # 解析对话请求体
        messages = body.get("messages") or []  # 提取多轮消息数组
        stream = bool(body.get("stream", False))  # 是否采用 SSE 流式返回
        max_tokens = int(body.get("max_tokens") or 256)  # 最大模拟输出长度上限

        full_prompt = "\n".join(str(m.get("content", "")) for m in messages)  # 拼接全部输入文本
        prompt_tokens = estimate_tokens(full_prompt)  # 估算输入总 Token 数

        # 模拟前缀缓存命中：以首条长前缀（>=40 字符）哈希作为缓存键，二次及以上命中 80% 输入 Token
        sys_or_first = str(messages[0].get("content", "")) if messages else ""  # 提取首条系统/用户消息
        cache_hit = False  # 本次请求是否命中模拟前缀缓存
        cached_tokens = 0  # 本次上报给网关的缓存命中 Token 数
        if len(sys_or_first) >= 40:  # 仅对达到一定长度的前缀启用缓存模拟
            pk = hashlib.sha256(sys_or_first[:1024].encode("utf-8")).hexdigest()  # 取前 1024 字符的 SHA-256 作为缓存键
            if pk in state["prefix_cache"]:  # 已在该节点出现过同前缀：判定命中 KV 缓存
                cache_hit = True
                cached_tokens = int(prompt_tokens * 0.80)  # 模拟 80% 输入 Token 享受缓存复用折价
            else:  # 首次冷启动：将该前缀写入节点内存缓存池供后续请求命中
                state["prefix_cache"].add(pk)

        user_last = str(messages[-1].get("content", ""))[:80] if messages else ""  # 截取用户最后一轮提问摘要用于回显
        # 构造昇腾深度思考模型专属的 reasoning_content 思考链文本
        reasoning_text = (
            f"【思考分析】检测到请求命中 {spec['cluster']} 集群节点 {spec['id']}（引擎 {spec['engine']} / 模型 {spec['model']}）。"
            f"输入约 {prompt_tokens} Token，前缀缓存{'命中' if cache_hit else '冷启动'}（cached={cached_tokens}）。正在组织结构化回答..."
        )
        # 构造附带命中集群、节点与前缀缓存状态的教学演示正文
        answer_text = (
            f"[{spec['cluster']} · {spec['id']} · {spec['engine']}] 已收到您的问题：「{user_last}」。\n\n"
            f"1. **当前算力节点**：`{spec['id']}`（底座 `{spec['cluster']}`，上游模型 `{spec['model']}`）。\n"
            f"2. **前缀缓存状态**：{'命中复用（享受缓存折价计费）' if cache_hit else '首次冷启动（已写入 KV 前缀池，同前缀再次提问将自动命中折价）'}。\n"
            f"3. **响应说明**：当前处于阶段 0 零卡本地联调模式（`dev_mock`），切换至 `clusters.prod_12gpu.yaml` 后零改代码直连 8×L40S + 4×昇腾 910B1 真实集群。"
        )

        # 按 max_tokens 截断模拟输出长度（保留至少 12 字符保证语义完整）
        out_chars = max(12, min(len(answer_text), max_tokens * 2))
        answer_text = answer_text[:out_chars]
        # 汇总输出 Token（开启深度思考的节点需将思考链与正文一并计入输出 Token）
        comp_tokens = estimate_tokens((reasoning_text if spec["reasoning"] else "") + answer_text)
        # 构造严格符合 OpenAI 协议的 usage 对象（含网关折价计费依赖的 cached_tokens）
        usage_obj = {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": comp_tokens,
            "total_tokens": prompt_tokens + comp_tokens,
            "prompt_tokens_details": {"cached_tokens": cached_tokens},
        }
        cid = f"chatcmpl-{uuid.uuid4().hex[:16]}"  # 生成单次对话完成 ID
        created = int(time.time())  # 当前秒级时间戳

        # ---------- 非流式模拟响应 ----------
        if not stream:
            await asyncio.sleep(spec["ttft_hit"] if cache_hit else spec["ttft_cold"])  # 模拟冷启动与缓存命中差异化首字延迟
            msg: dict = {"role": "assistant", "content": answer_text}  # 组装标准助手消息体
            if spec["reasoning"]:  # 昇腾深度思考节点附加 reasoning_content 字段
                msg["reasoning_content"] = reasoning_text
            return JSONResponse(
                {
                    "id": cid,
                    "object": "chat.completion",
                    "created": created,
                    "model": spec["model"],
                    "choices": [{"index": 0, "message": msg, "finish_reason": "stop"}],
                    "usage": usage_obj,
                }
            )

        # ---------- 流式 SSE 模拟响应 ----------
        async def sse_gen():
            await asyncio.sleep(spec["ttft_hit"] if cache_hit else spec["ttft_cold"])  # 模拟 Prefill 首字等待耗时
            # 若为昇腾深度思考模型，先逐段输出 reasoning_content 思考流
            if spec["reasoning"]:
                for i in range(0, len(reasoning_text), 8):  # 每 8 字符切分一帧模拟流式吐字
                    chunk = {
                        "id": cid,
                        "object": "chat.completion.chunk",
                        "created": created,
                        "model": spec["model"],
                        "choices": [{"index": 0, "delta": {"reasoning_content": reasoning_text[i : i + 8]}, "finish_reason": None}],
                    }
                    yield f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n"  # 推送 SSE 思考增量帧
                    await asyncio.sleep(spec["tpot"])  # 按模拟单步解码耗时（TPOT）节流

            # 逐段流式输出正文 content
            for i in range(0, len(answer_text), 8):
                chunk = {
                    "id": cid,
                    "object": "chat.completion.chunk",
                    "created": created,
                    "model": spec["model"],
                    "choices": [{"index": 0, "delta": {"content": answer_text[i : i + 8]}, "finish_reason": None}],
                }
                yield f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n"  # 推送 SSE 正文增量帧
                await asyncio.sleep(spec["tpot"])  # 模拟逐帧解码间隔

            # 尾帧附带 finish_reason 与精确 usage（含 cached_tokens），供网关精准折价结算
            final_chunk = {
                "id": cid,
                "object": "chat.completion.chunk",
                "created": created,
                "model": spec["model"],
                "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                "usage": usage_obj,
            }
            yield f"data: {json.dumps(final_chunk, ensure_ascii=False)}\n\n"  # 输出带用量统计的尾帧
            yield "data: [DONE]\n\n"  # 输出标准 OpenAI 流结束哨兵帧

        return StreamingResponse(sse_gen(), media_type="text/event-stream")  # 返回标准 SSE 响应流

    return app  # 返回当前模拟副本的独立 FastAPI 应用对象


async def serve_all_mock_nodes() -> None:
    """在单进程事件循环中同时拉起全部 8 个模拟异构推理端点。"""
    servers = []  # 收集 8 个端口对应的 uvicorn.Server 实例
    for spec in MOCK_NODES:
        cfg = uvicorn.Config(
            create_node_app(spec),  # 为每个端口挂载独立模拟应用
            host="127.0.0.1",  # 仅绑定本机回环地址保障安全
            port=spec["port"],  # 对应 configs/clusters.dev_mock.yaml 中的端口号
            log_level="warning",  # 抑制逐条请求访问日志，保持终端清爽
        )
        servers.append(uvicorn.Server(cfg))  # 封装为可异步并发运行的 Server 对象
    print("=== 誉天模拟异构双集群已启动（6 个 L40S 节点 :9101~9106 + 2 个昇腾 910B1 节点 :9201~9202） ===", flush=True)
    await asyncio.gather(*(s.serve() for s in servers))  # 在单进程内并发监听全部 8 个端口


if __name__ == "__main__":
    asyncio.run(serve_all_mock_nodes())  # 启动异步主事件循环运行模拟双集群
