"""誉天开放平台（阶段一 Infra 统一压测套件）：支持 N 卡 vLLM/SGLang 与昇腾 MindIE 同口径压测并导出 JSON 报告。
支持 5 种压测场景：
  throughput : 闭环多并发梯度压测（C=1/8/32/64）
  openloop   : 开环泊松到达压测（测算 SLO 达标 Goodput 拐点）
  tune       : 长短混合干扰压测（评估 Chunked Prefill 对 ITL P99 保护效果）
  rag_prefix : 长文档（默认 8K~16K）多轮前缀缓存复用压测与 cached_tokens 上报核验
  embed      : Embedding / Rerank 检索底座并发压测
保存路径：section_2_finall_project/infra/benchmark/bench_cluster.py
运行示例：
  python bench_cluster.py --url http://127.0.0.1:8001 --model qwen3.8-27b-fp8 --label nv-chat-tp2 --mode throughput --out-json results/nv_chat.json
"""
import argparse  # 解析压测入参
import asyncio  # 驱动高并发异步 HTTP/SSE 负载
import json  # 解析 SSE 数据帧与保存标准 JSON 报告
import math  # 计算泊松到达间隔与统计指标
import os  # 创建报告输出目录
import random  # 生成固定种子的泊松随机到达序列
import statistics  # 计算中位数与均值
import time  # 单调高精度计时
import httpx  # 异步 HTTP 客户端（显式 trust_env=False 绕过云代理）


def percentile(vals: list[float], p: float) -> float:
    """线性插值计算第 p 百分位数。"""
    if not vals:  # 空样本直接返回 0.0 避免越界
        return 0.0
    s = sorted(vals)  # 先升序排序样本序列
    k = (len(s) - 1) * (p / 100.0)  # 计算目标分位在排序数组中的连续浮点索引位置
    f = int(k)  # 向下取整得到左邻近索引
    c = min(f + 1, len(s) - 1)  # 计算右邻近索引（钳制不超过末位）
    return s[f] + (s[c] - s[f]) * (k - f)  # 在左右相邻样本之间做线性插值得到精确分位值


async def stream_chat(
    client: httpx.AsyncClient,
    url: str,
    model: str,
    messages: list[dict],
    max_tokens: int,
    enable_thinking: bool = False,
) -> dict:
    """发起一条流式 Chat 请求，采集 TTFT、TPOT、ITL 列表、Token 用量与 cached_tokens。"""
    payload = {
        "model": model,  # 上游推理模型标识
        "messages": messages,  # 对话输入消息列表
        "max_tokens": max_tokens,  # 最大生成 Token 数限制
        "temperature": 0.0,  # 贪心解码确保压测输出长度与分布稳定可复现
        "stream": True,  # 强制开启流式吐字以精确采集首字与逐字间隔指标
        "stream_options": {"include_usage": True},  # 要求上游在尾帧回报精确 Token 与 cached_tokens 用量
        "chat_template_kwargs": {"enable_thinking": enable_thinking},  # 显式控制 Qwen3 思考模式开关，统一压测口径
    }
    t0 = time.perf_counter()  # 记录请求发出时刻（单调时钟不受系统时间回拨影响）
    t_first = None  # 首个有效吐字帧到达时刻
    t_prev = None  # 上一个有效吐字帧到达时刻（用于计算相邻帧间隔 ITL）
    itls_ms: list[float] = []  # 收集本请求所有相邻 Token 间隔（毫秒）
    chunks: list[str] = []  # 收集所有吐字片段（上游未回传 usage 时用于兜底计数）
    prompt_tokens = 0  # 上游回传的精确输入 Token 数
    cached_tokens = 0  # 上游回传的前缀缓存命中 Token 数
    comp_tokens = 0  # 上游回传的精确输出 Token 数

    async with client.stream("POST", f"{url}/v1/chat/completions", json=payload) as resp:  # 发起异步流式请求
        resp.raise_for_status()  # 非 2xx 状态立即抛错暴露服务端瓶颈或配置异常
        async for line in resp.aiter_lines():  # 逐行消费 SSE 事件流
            if not line or not line.startswith("data:"):  # 跳过空行与非数据注释行
                continue
            data_str = line[5:].strip()  # 剥离 "data:" 前缀
            if data_str == "[DONE]":  # 收到流式结束哨兵后退出消费循环
                break
            obj = json.loads(data_str)  # 反序列化单帧 JSON
            usage = obj.get("usage")  # 检查是否携带尾帧精确 usage 字段
            if usage:
                prompt_tokens = int(usage.get("prompt_tokens") or prompt_tokens)  # 更新精确输入 Token
                comp_tokens = int(usage.get("completion_tokens") or comp_tokens)  # 更新精确输出 Token
                details = usage.get("prompt_tokens_details") or {}  # 提取 OpenAI 缓存命中详情子字段
                if details.get("cached_tokens") is not None:
                    cached_tokens = int(details["cached_tokens"])  # 记录命中的前缀缓存 Token 数
            choices = obj.get("choices") or []  # 取出增量候选列表
            if not choices:  # 纯 usage 尾帧无 choices 时跳过吐字计时
                continue
            delta = choices[0].get("delta") or {}  # 提取 delta 增量体
            piece = delta.get("content") or delta.get("reasoning_content") or ""  # 兼容正文与深度思考流
            if piece:  # 仅当本帧包含实际文本吐字时打点计时
                now = time.perf_counter()
                if t_first is None:  # 首次吐字：记录 TTFT 终点时刻
                    t_first = now
                else:  # 后续吐字：记录与上一帧的时间差作为单步 ITL（毫秒）
                    itls_ms.append((now - t_prev) * 1000.0)
                t_prev = now  # 刷新上一帧时间戳
                chunks.append(piece)  # 缓存文本片段

    t_end = time.perf_counter()  # 记录整条流彻底结束的时刻
    if comp_tokens <= 0:  # 若上游引擎未返回 usage.completion_tokens，用收到的帧数作近似兜底
        comp_tokens = max(1, len(chunks))
    ttft_ms = ((t_first or t_end) - t0) * 1000.0  # 首字延迟 TTFT = 首帧时刻 - 请求发送时刻（ms）
    e2e_ms = (t_end - t0) * 1000.0  # 端到端总耗时 E2E（ms）
    # 平均每输出 Token 耗时 TPOT = 解码阶段总耗时 / (输出 Token 数 - 1)，排除首字 Prefill 时间
    tpot_ms = max(0.01, e2e_ms - ttft_ms) / max(1, comp_tokens - 1)
    return {
        "ttft_ms": ttft_ms,  # 首字延迟（ms）
        "tpot_ms": tpot_ms,  # 单请求平均每 Token 解码耗时（ms）
        "e2e_ms": e2e_ms,  # 端到端总延迟（ms）
        "prompt_tokens": prompt_tokens,  # 输入 Token 数
        "cached_tokens": cached_tokens,  # 前缀缓存命中 Token 数
        "completion_tokens": comp_tokens,  # 输出 Token 数
        "itls_ms": itls_ms,  # 逐帧时间间隔列表（用于聚合 ITL P99 衡量卡顿抖动）
    }


async def run_throughput(url: str, model: str, label: str, concs: list[int], max_tokens: int) -> dict:
    """闭环多并发梯度压测：输出各并发档位的 TTFT/TPOT/ITL P99 与系统聚合 OutTPS。"""
    limits = httpx.Limits(max_connections=256, max_keepalive_connections=128)  # 调大连接池上限避免客户端侧 TCP 排队失真
    async with httpx.AsyncClient(limits=limits, timeout=httpx.Timeout(300.0, connect=30.0), trust_env=False) as client:
        for w in range(2):  # 先执行 2 次短预热，消除冷启动编译或首次 CUDA/CANN 图缓存抖动
            await stream_chat(client, url, model, [{"role": "user", "content": f"预热请求 #{w}"}], 16)
        print(f"=== [{label}] 闭环多并发梯度压测 | max_tokens={max_tokens} ===")
        print(f"{'并发C':>6} | {'TTFT P50':>10} | {'TTFT P99':>10} | {'TPOT P50':>10} | {'ITL P99':>10} | {'OutTPS':>11}")
        print("-" * 74)
        rows = []  # 保存全部并发梯度档位的结构化指标行
        for c in concs:  # 逐档测试（如 C=1, 8, 32, 64）
            # 构造 C 路互异提示词（带唯一序号避免全命中 Prefix Cache 虚高首字性能）
            tasks = [
                stream_chat(
                    client,
                    url,
                    model,
                    [{"role": "user", "content": f"压测序号{c}-{i}：请分三点总结企业私有化大模型推理网关的限流与计费设计。"}],
                    max_tokens,
                )
                for i in range(c)
            ]
            t_s = time.perf_counter()  # 记录本并发档位墙钟起始时间
            res = await asyncio.gather(*tasks)  # 闭环齐发 C 路并发并等待全部完成
            wall_s = time.perf_counter() - t_s  # 本轮压测总墙钟耗时（秒）
            ttfts = [r["ttft_ms"] for r in res]  # 汇总所有请求的首字延迟
            tpots = [r["tpot_ms"] for r in res]  # 汇总所有请求的平均 TPOT
            itls = [x for r in res for x in r["itls_ms"]]  # 展平所有请求的逐帧 ITL 样本
            tot_out = sum(r["completion_tokens"] for r in res)  # 累计本轮全部输出 Token 总量
            out_tps = tot_out / wall_s  # 系统聚合输出吞吐 OutTPS（tok/s）
            row = {
                "concurrency": c,  # 当前并发档位 C
                "ttft_p50_ms": round(percentile(ttfts, 50), 2),  # TTFT 中位数
                "ttft_p99_ms": round(percentile(ttfts, 99), 2),  # TTFT 99 分位尾延迟
                "tpot_p50_ms": round(percentile(tpots, 50), 2),  # TPOT 中位数
                "itl_p99_ms": round(percentile(itls, 99), 2),  # 逐字间隔 P99（反映高并发下吐字卡顿程度）
                "out_tps": round(out_tps, 1),  # 系统聚合输出吞吐量
            }
            rows.append(row)
            print(
                f"{c:>6d} | {row['ttft_p50_ms']:>7.1f} ms | {row['ttft_p99_ms']:>7.1f} ms | "
                f"{row['tpot_p50_ms']:>7.2f} ms | {row['itl_p99_ms']:>7.2f} ms | {row['out_tps']:>7.1f} t/s"
            )
        return {"mode": "throughput", "label": label, "model": model, "url": url, "rows": rows}


async def run_openloop(
    url: str, model: str, label: str, qps_list: list[float], duration_s: float, max_tokens: int, slo_ttft: float, slo_itl: float
) -> dict:
    """开环泊松到达压测：测定在不同到达率 λ（req/s）下满足 SLO 的有效吞吐 Goodput。"""
    rng = random.Random(42)  # 固定随机种子确保跨引擎/跨集群对比时泊松到达序列完全一致
    limits = httpx.Limits(max_connections=256, max_keepalive_connections=128)  # 充足连接池防止客户端人为限速
    async with httpx.AsyncClient(limits=limits, timeout=httpx.Timeout(300.0, connect=30.0), trust_env=False) as client:
        await stream_chat(client, url, model, [{"role": "user", "content": "预热"}], 16)  # 预热单条短请求
        print(f"=== [{label}] 开环泊松 Goodput 压测 | SLO: TTFT<={slo_ttft}ms, ITL P99<={slo_itl}ms ===")
        print(f"{'到达率λ':>9} | {'总请求':>6} | {'TTFT P99':>10} | {'ITL P99':>10} | {'SLO达标率':>10} | {'Goodput':>10}")
        print("-" * 74)
        rows = []
        for qps in qps_list:  # 逐档测试不同泊松到达率 λ（如 2/4/8/12 req/s）
            # 按指数分布生成泊松到达时间轴（逆变换采样：Δt = -ln(U) / λ）
            offsets: list[float] = []
            cur = 0.0
            while cur < duration_s:
                cur += -math.log(max(1e-9, rng.random())) / qps  # 防止 log(0) 下溢
                if cur < duration_s:
                    offsets.append(cur)  # 记录每条请求的发车延迟秒数

            async def send_at(delay_s: float, idx: int) -> dict:  # 按既定泊松时刻独立发车（开环不等待前序返回）
                await asyncio.sleep(delay_s)  # 休眠至预定到达时刻
                return await stream_chat(
                    client,
                    url,
                    model,
                    [{"role": "user", "content": f"开环#{qps}-{idx}：简述前缀缓存如何降低长文本首字延迟。"}],
                    max_tokens,
                )

            t0 = time.perf_counter()  # 记录本档位总墙钟起点
            res = await asyncio.gather(*(send_at(d, i) for i, d in enumerate(offsets)))  # 并发调度时间轴上的全部开环请求
            wall = time.perf_counter() - t0  # 计算含尾请求排空的总墙钟耗时
            ttfts = [r["ttft_ms"] for r in res]
            itls = [x for r in res for x in r["itls_ms"]]
            # 统计同时满足“首字延迟 <= SLO”与“单请求 ITL P99 <= SLO”的有效达标请求数
            good = sum(1 for r in res if r["ttft_ms"] <= slo_ttft and percentile(r["itls_ms"], 99) <= slo_itl)
            ratio = (good / max(1, len(res))) * 100.0  # SLO 达标率（%）
            goodput = good / wall  # 有效吞吐 Goodput（达标请求数 / 总耗时，单位 req/s）
            row = {
                "qps": qps,  # 目标泊松到达率 λ
                "total_reqs": len(res),  # 实际发出的总请求数
                "ttft_p99_ms": round(percentile(ttfts, 99), 2),  # 全局 TTFT P99
                "itl_p99_ms": round(percentile(itls, 99), 2),  # 全局 ITL P99
                "slo_pass_pct": round(ratio, 1),  # 满足双 SLO 的请求占比
                "goodput_rps": round(goodput, 2),  # 有效达标吞吐量
            }
            rows.append(row)
            print(
                f"{qps:>6.1f} r/s | {len(res):>6d} | {row['ttft_p99_ms']:>7.1f} ms | "
                f"{row['itl_p99_ms']:>7.2f} ms | {row['slo_pass_pct']:>8.1f}% | {row['goodput_rps']:>7.2f} r/s"
            )
        return {"mode": "openloop", "label": label, "model": model, "url": url, "rows": rows}


async def run_tune(url: str, model: str, label: str) -> dict:
    """长短混合干扰压测：8 路稳态 Decode 突发注入 4 路 4K 长 Prefill，校验 Chunked Prefill 收益。"""
    # 拼接约 4K Token 长度的企业知识库模拟长文档
    long_doc = "\n".join(
        f"[知识库条款 {i:03d}] 誉天开放平台推理网关基于异步流式代理、缓存折价账本与多活异构路由保障金融级 SLA。"
        for i in range(1, 100)
    )
    async with httpx.AsyncClient(timeout=httpx.Timeout(300.0, connect=30.0), trust_env=False) as client:
        await stream_chat(client, url, model, [{"role": "user", "content": "预热"}], 16)  # 预热引擎
        # 第一阶段：先起 8 路中长输出（160 Token）对话任务进入稳态 Decode 流式解码
        decode_tasks = [
            asyncio.create_task(
                stream_chat(client, url, model, [{"role": "user", "content": f"对话#{i}：请详细说明连续批处理与分页注意力的协同原理。"}], 160)
            )
            for i in range(8)
        ]
        await asyncio.sleep(0.4)  # 等待 400ms 确保 8 路短对话已越过 Prefill 稳定处于 Decode 吐字阶段
        # 第二阶段：突发注入 4 路带不同前缀盐值（防命中前缀缓存）的 4K 长 Prefill 干扰流量
        prefill_tasks = [
            asyncio.create_task(
                stream_chat(client, url, model, [{"role": "user", "content": f"长文#{j}（盐值{j*131}）：\n{long_doc}\n请一句话概括核心。"}], 24)
            )
            for j in range(4)
        ]
        t0 = time.perf_counter()  # 计时干扰开始后的剩余耗时
        d_res = await asyncio.gather(*decode_tasks)  # 等待全部 8 路解码任务完成
        p_res = await asyncio.gather(*prefill_tasks)  # 等待全部 4 路长 Prefill 任务完成
        wall = time.perf_counter() - t0 + 0.4  # 补回前期 0.4s 偏移得到完整墙钟耗时
        d_itls = [x for r in d_res for x in r["itls_ms"]]  # 提取全部稳态 Decode 流的逐帧间隔（检验是否被长 Prefill 卡顿）
        p_ttfts = [r["ttft_ms"] for r in p_res]  # 提取 4 路长 Prefill 的首字延迟
        smooth = sum(1 for x in d_itls if x <= 80.0) / max(1, len(d_itls)) * 100.0  # 计算吐字间隔 <=80ms 的流畅帧占比
        tot_tok = sum(r["completion_tokens"] for r in d_res) + sum(r["completion_tokens"] for r in p_res)  # 汇总总输出 Token
        summary = {
            "mode": "tune",
            "label": label,
            "decode_itl_p50_ms": round(percentile(d_itls, 50), 2),  # Decode 侧 ITL 中位数
            "decode_itl_p99_ms": round(percentile(d_itls, 99), 2),  # Decode 侧 ITL P99（Chunked Prefill 核心观测指标）
            "smooth_le_80ms_pct": round(smooth, 1),  # 顺畅吐字帧占比（%）
            "prefill_ttft_p50_ms": round(percentile(p_ttfts, 50), 1),  # 长文突发请求的 TTFT 中位数
            "total_tps": round(tot_tok / wall, 1),  # 混合负载下的总体输出吞吐量
        }
        print(f"=== [{label}] 长短混合干扰压测（8 路 Decode + 突发 4 路长 Prefill） ===")
        print(
            f"Decode ITL P50={summary['decode_itl_p50_ms']} ms | P99={summary['decode_itl_p99_ms']} ms | "
            f"<=80ms顺畅率={summary['smooth_le_80ms_pct']}% | 长Prefill TTFT={summary['prefill_ttft_p50_ms']} ms | 总吞吐={summary['total_tps']} t/s"
        )
        return summary


async def run_rag_prefix(url: str, model: str, label: str, repeat_blocks: int) -> dict:
    """长文档 RAG 前缀缓存压测：测量冷启动与 5 轮复用 TTFT 加速比，并核验上游 cached_tokens 上报字段。"""
    # 按指定段落数拼接模拟企业长文档作为固定 System Prompt 前缀（默认 200 段约 8K~16K Token）
    doc = "\n".join(
        f"[企业合规手册 第{i:03d}条] 在异构算力平台（NVIDIA L40S 与华为昇腾 910B1）上，所有面向外部的 API 请求须经过实名认证、预冻结扣费与敏感数据审计。"
        for i in range(1, repeat_blocks + 1)
    )
    async with httpx.AsyncClient(timeout=httpx.Timeout(300.0, connect=30.0), trust_env=False) as client:
        # 第 1 轮冷启动：完整执行长文档 Prefill 并将 KV Cache 写入显存前缀池
        r_cold = await stream_chat(
            client, url, model, [{"role": "system", "content": doc}, {"role": "user", "content": "请概括第 001 条规定。"}], 32
        )
        warm_ttfts = []  # 记录 5 轮热复用请求的首字延迟
        warm_cached = []  # 记录上游每轮回传的 cached_tokens 数值（用于验收折价计费字段可用性）
        for q in range(1, 6):  # 复用同一 system 长文档连续追问 5 个不同条款
            rw = await stream_chat(
                client, url, model, [{"role": "system", "content": doc}, {"role": "user", "content": f"请概括第 {q:03d} 条规定。"}], 32
            )
            warm_ttfts.append(rw["ttft_ms"])
            warm_cached.append(rw["cached_tokens"])
        med = statistics.median(warm_ttfts)  # 取 5 轮热复用 TTFT 中位数过滤偶发毛刺
        speedup = r_cold["ttft_ms"] / max(0.01, med)  # 计算前缀缓存带来的 TTFT 加速倍数
        summary = {
            "mode": "rag_prefix",
            "label": label,
            "prompt_tokens": r_cold["prompt_tokens"],  # 长文档总输入 Token 数
            "cold_ttft_ms": round(r_cold["ttft_ms"], 1),  # 冷启动 TTFT（ms）
            "warm_median_ttft_ms": round(med, 1),  # 缓存复用中位 TTFT（ms）
            "speedup": round(speedup, 2),  # TTFT 加速比
            "warm_cached_tokens": warm_cached,  # 各轮命中缓存 Token 明细列表
        }
        print(f"=== [{label}] 长文档 RAG 前缀缓存复用实测（Prompt≈{r_cold['prompt_tokens']} tokens） ===")
        print(f"冷启动 TTFT: {summary['cold_ttft_ms']} ms | 复用中位 TTFT: {summary['warm_median_ttft_ms']} ms | 加速比: {summary['speedup']}x")
        print(f"上游回传 cached_tokens 明细: {warm_cached}（用于网关缓存命中折价计费）")
        return summary


async def run_rag_groups(
    url: str, model: str, label: str, num_groups: int, reqs_per_group: int, repeat_blocks: int
) -> dict:
    """多文档并发 RAG 组压测：交错并发注入多组长前缀文档，对比 FCFS 与 LPM 调度的总耗时、TTFT 与缓存命中率。"""
    docs = [  # 为每组知识库构造独立且互不重叠的长前缀文档
        "\n".join(
            f"[知识库分卷 G{g:02d} 第{i:03d}条] 誉天开放平台企业知识库分卷 {g} 规范：跨集群推理须满足实名门禁、缓存折价与故障熔断。"
            for i in range(1, repeat_blocks + 1)
        )
        for g in range(num_groups)
    ]
    # 按轮次交错排布（G0-R0, G1-R0, ..., G0-R1, G1-R1），模拟多租户长文并发混合到达
    requests_plan = [(g, r) for r in range(reqs_per_group) for g in range(num_groups)]
    limits = httpx.Limits(max_connections=128, max_keepalive_connections=64)
    async with httpx.AsyncClient(limits=limits, timeout=httpx.Timeout(300.0, connect=30.0), trust_env=False) as client:
        await stream_chat(client, url, model, [{"role": "user", "content": "预热"}], 8)  # 预热一次
        t0 = time.perf_counter()  # 记录多组并发墙钟起点
        tasks = [
            stream_chat(
                client,
                url,
                model,
                [
                    {"role": "system", "content": docs[g]},
                    {"role": "user", "content": f"请概括分卷 G{g:02d} 第 {(r + 1):03d} 条核心约束。"},
                ],
                32,
            )
            for g, r in requests_plan
        ]
        res = await asyncio.gather(*tasks)  # 同时发起全部多组文档追问请求
        wall_s = time.perf_counter() - t0  # 统计总完成耗时

        ttfts = [x["ttft_ms"] for x in res]
        tot_prompt = sum(x["prompt_tokens"] for x in res)
        tot_cached = sum(x["cached_tokens"] for x in res)
        hit_pct = (tot_cached / max(1, tot_prompt)) * 100.0  # 计算整体前缀缓存命中率
        summary = {
            "mode": "rag_groups",
            "label": label,
            "num_groups": num_groups,
            "reqs_per_group": reqs_per_group,
            "total_reqs": len(res),
            "avg_prompt_tokens": round(tot_prompt / max(1, len(res)), 1),
            "wall_time_s": round(wall_s, 2),
            "ttft_p50_ms": round(percentile(ttfts, 50), 1),
            "ttft_p99_ms": round(percentile(ttfts, 99), 1),
            "total_prompt_tokens": tot_prompt,
            "total_cached_tokens": tot_cached,
            "cache_hit_pct": round(hit_pct, 1),
        }
        print(
            f"=== [{label}] 多文档并发 RAG 压测（{num_groups} 组 × {reqs_per_group} 轮 = {len(res)} 并发，单篇≈{summary['avg_prompt_tokens']} tok） ==="
        )
        print(
            f"总完成耗时={summary['wall_time_s']} s | TTFT P50={summary['ttft_p50_ms']} ms | "
            f"TTFT P99={summary['ttft_p99_ms']} ms | 缓存命中率={summary['cache_hit_pct']}% ({tot_cached}/{tot_prompt})"
        )
        return summary


async def run_embed(url: str, model: str, label: str, concurrency: int) -> dict:
    """压测 RAG Embedding 服务并发 QPS 与 P99 延迟。"""
    limits = httpx.Limits(max_connections=128)  # 保障 100 路并发连接池充足
    async with httpx.AsyncClient(limits=limits, timeout=httpx.Timeout(60.0), trust_env=False) as client:
        async def one_embed(i: int) -> float:  # 单次向量化调用并返回毫秒耗时
            t0 = time.perf_counter()
            r = await client.post(
                f"{url}/v1/embeddings",
                json={"model": model, "input": f"誉天开放平台文档检索切片 #{i}：支持国产昇腾与 NVIDIA 异构算力调度。"},
            )
            r.raise_for_status()  # 确保每笔请求均返回 200
            return (time.perf_counter() - t0) * 1000.0

        t_s = time.perf_counter()  # 墙钟起始时间
        lats = await asyncio.gather(*(one_embed(i) for i in range(concurrency)))  # 齐发全部并发 Embedding 请求
        wall = time.perf_counter() - t_s  # 总墙钟耗时（秒）
        summary = {
            "mode": "embed",
            "label": label,
            "requests": concurrency,
            "qps": round(concurrency / wall, 1),  # 向量化吞吐 QPS（req/s）
            "p50_ms": round(percentile(lats, 50), 2),  # 延迟中位数
            "p99_ms": round(percentile(lats, 99), 2),  # 延迟 P99 尾值
        }
        print(f"=== [{label}] Embedding 并发压测 ({concurrency} 路) ===")
        print(f"QPS={summary['qps']} req/s | P50={summary['p50_ms']} ms | P99={summary['p99_ms']} ms")
        return summary


async def run_rerank(url: str, model: str, label: str, concurrency: int) -> dict:
    """压测 RAG Reranker (/v1/rerank) 并发 QPS、P99 延迟与相关性排序正确性。"""
    limits = httpx.Limits(max_connections=128)
    # 构造 2 篇强相关技术文档 + 2 篇无关生活干扰文档，同时检验排序质量与并发吞吐
    docs = [
        "誉天开放平台基于异构算力（NVIDIA L40S 与华为昇腾 910B1）提供企业级大模型 API 与缓存折价计费。",
        "今天天气晴朗，适合去公园散步和骑行。",
        "vLLM 0.31 通过 --enable-prompt-tokens-details 向网关上报 cached_tokens 实现前缀缓存折价。",
        "西红柿炒鸡蛋是一道家常菜，需要先打散鸡蛋再下锅翻炒。",
    ]
    async with httpx.AsyncClient(limits=limits, timeout=httpx.Timeout(60.0), trust_env=False) as client:
        # 先做一次语义相关性排序核验，确认最相关文档得分显著高于无关文档
        r_chk = await client.post(
            f"{url}/v1/rerank",
            json={"model": model, "query": "誉天开放平台如何实现前缀缓存折价计费？", "documents": docs},
        )
        r_chk.raise_for_status()
        chk_results = r_chk.json().get("results") or []  # 提取按相关性降序排列的结果数组
        top_idx = chk_results[0]["index"] if chk_results else -1  # 得分最高文档的原始下标
        top_score = round(float(chk_results[0]["relevance_score"]), 4) if chk_results else 0.0  # 最高相关性得分
        low_score = round(float(chk_results[-1]["relevance_score"]), 4) if chk_results else 0.0  # 最低无关文档得分

        async def one_rerank(i: int) -> float:  # 单次并发重排调用并返回毫秒延迟
            t0 = time.perf_counter()
            r = await client.post(
                f"{url}/v1/rerank",
                json={"model": model, "query": f"检索测试#{i}：誉天开放平台异构推理网关架构", "documents": docs},
            )
            r.raise_for_status()
            return (time.perf_counter() - t0) * 1000.0

        t_s = time.perf_counter()  # 墙钟起点
        lats = await asyncio.gather(*(one_rerank(i) for i in range(concurrency)))  # 并发执行多路重排压测
        wall = time.perf_counter() - t_s  # 总墙钟耗时
        summary = {
            "mode": "rerank",
            "label": label,
            "requests": concurrency,
            "docs_per_req": len(docs),  # 单次请求携带的候选文档数
            "qps": round(concurrency / wall, 1),  # 重排并发 QPS
            "p50_ms": round(percentile(lats, 50), 2),  # 延迟 P50
            "p99_ms": round(percentile(lats, 99), 2),  # 延迟 P99
            "top_doc_index": top_idx,  # 质量核验 Top-1 文档下标
            "top_score": top_score,  # Top-1 相关性分值
            "lowest_score": low_score,  # 末位无关文档分值
        }
        print(f"=== [{label}] Reranker 并发压测 ({concurrency} 路 × {len(docs)} 文档) ===")
        print(f"QPS={summary['qps']} req/s | P50={summary['p50_ms']} ms | P99={summary['p99_ms']} ms | TopDoc=#{top_idx} (score={top_score} vs {low_score})")
        return summary


def main() -> None:
    parser = argparse.ArgumentParser(description="誉天开放平台异构推理池统一压测脚本")  # 初始化命令行参数解析器
    parser.add_argument("--url", default="http://127.0.0.1:8001", help="推理服务地址")
    parser.add_argument("--model", required=True, help="上游模型名称")
    parser.add_argument("--label", default="Pool", help="压测标签")
    parser.add_argument("--mode", choices=["throughput", "openloop", "tune", "rag_prefix", "rag_groups", "embed", "rerank"], required=True)
    parser.add_argument("--concs", default="1,8,32,64", help="throughput 模式并发档位")
    parser.add_argument("--qps", default="2,4,8,12", help="openloop 模式到达率列表")
    parser.add_argument("--duration", type=float, default=15.0, help="openloop 单档持续秒数")
    parser.add_argument("--max-tokens", type=int, default=128, help="最大生成 Token 数")
    parser.add_argument("--slo-ttft", type=float, default=1500.0, help="TTFT SLO 阈值(ms)")
    parser.add_argument("--slo-itl", type=float, default=80.0, help="ITL P99 SLO 阈值(ms)")
    parser.add_argument("--repeat-blocks", type=int, default=200, help="长文档段落数（约 8K~16K tok）")
    parser.add_argument("--groups", type=int, default=6, help="rag_groups 模式的独立知识库文档组数")
    parser.add_argument("--reqs-per-group", type=int, default=4, help="rag_groups 模式下每组文档的并发追问数")
    parser.add_argument("--out-json", default="", help="可选：保存结构化 JSON 压测结果路径")
    args = parser.parse_args()  # 解析全部入参

    # 按 --mode 参数分发执行对应的异步压测场景
    if args.mode == "throughput":
        concs = [int(x) for x in args.concs.split(",") if x.strip()]  # 将逗号分隔的并发档位解析为整数列表
        result = asyncio.run(run_throughput(args.url, args.model, args.label, concs, args.max_tokens))
    elif args.mode == "openloop":
        qps_list = [float(x) for x in args.qps.split(",") if x.strip()]  # 解析到达率浮点列表
        result = asyncio.run(run_openloop(args.url, args.model, args.label, qps_list, args.duration, args.max_tokens, args.slo_ttft, args.slo_itl))
    elif args.mode == "tune":
        result = asyncio.run(run_tune(args.url, args.model, args.label))
    elif args.mode == "rag_prefix":
        result = asyncio.run(run_rag_prefix(args.url, args.model, args.label, args.repeat_blocks))
    elif args.mode == "rag_groups":
        result = asyncio.run(run_rag_groups(args.url, args.model, args.label, args.groups, args.reqs_per_group, args.repeat_blocks))
    elif args.mode == "embed":
        result = asyncio.run(run_embed(args.url, args.model, args.label, 100))  # 默认 100 路并发压测 Embedding
    else:
        result = asyncio.run(run_rerank(args.url, args.model, args.label, 100))  # 默认 100 路并发压测 Reranker

    # 如指定了 --out-json，则自动建目录并归档格式化 JSON 报告用于交付验收
    if args.out_json:
        os.makedirs(os.path.dirname(os.path.abspath(args.out_json)), exist_ok=True)
        with open(args.out_json, "w", encoding="utf-8") as f:
            json.dump(result, f, indent=2, ensure_ascii=False)
        print(f"[已归档] 压测 JSON 结果 -> {args.out_json}")


if __name__ == "__main__":
    main()  # 命令行直接执行入口
