"""誉天开放平台（阶段 2 — 12 卡终极异构生产合体）：全链路自动化验收与 12 卡混跑聚合压测脚本。
覆盖五大核心验收模块：
  1. 12 卡拓扑与全池健康度核验（6 池 8 物理副本全绿 + 跨集群 SSH 隧道探活延迟）；
  2. 商业控制面实机闭环（注册、JWT、未实名 403、GB 11643 实名、幂等并发充值、签发 Key）；
  3. 全 6 虚拟模型与 5 级智能路由真机实测（双副本前缀哈希均衡、1/8 与 1/4 缓存折价、auto-scene 超 16K 升池、
     domestic-only 信创锁定、Embed+Rerank+RAG-Long 完整 RAG 闭环、官方 openai SDK 流式兼容）；
  4. 商业网关安全与账务防线（流式断连主动退差、¥0.015 极小余额 20 并发零负余额抢扣、RPM 限流 429 拦截）；
  5. 12 卡全池异构混跑并发聚合压测（同时压测 8×L40S 四池 + 4×910B1 昇腾双活池，核验吞吐、缓存省钱与复式账本守恒）。

保存路径：section_2_finall_project/infra/benchmark/stage2_acceptance.py
运行命令：
  python infra/benchmark/stage2_acceptance.py --base-url http://127.0.0.1:9001 --out infra/benchmark/results/stage2/2_full_acceptance.json
"""
import argparse  # 解析命令行网关地址与 JSON 报告输出路径
import asyncio  # 编排全链路异步测试与 12 卡并发混跑协程
import json  # 序列化结构化验收指标并落盘 JSON
import math  # 计算余弦相似度与百分位延迟索引
import os  # 确保输出报告父目录存在
import secrets  # 生成随机运行盐值隔离测试账号与前缀缓存冷启动
import time  # 高精度单调计时（统计 TTFT、总耗时与整机吞吐）
from collections import Counter  # 统计多副本路由命中分布与状态码分布
from datetime import datetime  # 记录验收报告生成时间

import httpx  # 异步 HTTP 客户端（trust_env=False 绕过代理直连网关）
from openai import OpenAI  # 引入官方 OpenAI Python SDK 校验零改动流式兼容


def make_valid_id_card(seed: int) -> str:
    """按国标 GB 11643-1999 算法构造合法 18 位测试身份证号（含真实第 18 位校验码）。"""
    weights = [7, 9, 10, 5, 8, 4, 2, 1, 6, 3, 7, 9, 10, 5, 8, 4, 2]  # 前 17 位固定加权因子
    codes = "10X98765432"  # 加权和模 11 对应的校验字符映射表
    seq = f"{(seed % 899) + 100:03d}"  # 3 位顺序码，防止并发或多次运行身份证哈希冲突
    body = f"42010219960818{seq}"  # 拼接 17 位本体码
    chk = codes[sum(int(body[i]) * weights[i] for i in range(17)) % 11]  # 计算校验位
    return body + chk  # 返回合法 18 位身份证号


def percentile(values: list[float], p: float) -> float:
    """计算延迟列表的指定分位数（P50 / P95 / P99）。"""
    if not values:
        return 0.0
    xs = sorted(values)  # 升序排列全部耗时样本
    idx = min(len(xs) - 1, max(0, math.ceil(len(xs) * p / 100.0) - 1))  # 向上取整定位分位下标
    return round(xs[idx], 2)  # 保留两位小数返回


def cosine_sim(a: list[float], b: list[float]) -> float:
    """计算两条 Embedding 向量的余弦相似度，验证向量空间语义区分度。"""
    dot = sum(x * y for x, y in zip(a, b))  # 向量点积
    na = math.sqrt(sum(x * x for x in a))  # 向量 A 的 L2 范数
    nb = math.sqrt(sum(y * y for y in b))  # 向量 B 的 L2 范数
    return round(dot / max(na * nb, 1e-12), 6)  # 归一化得到余弦相似度


def build_long_context(salt: str, tag: str, repeat: int = 160) -> str:
    """构造带唯一盐值的长文档系统前缀（用于确保首轮冷启动、次轮精准命中前缀缓存）。"""
    unit = (
        f"[文档标识:{salt}-{tag}] 誉天开放平台采用 8×NVIDIA L40S 与 4×华为昇腾 910B1 异构双集群架构，"
        "推理网关提供 OpenAI 兼容协议、GB 11643 实名认证、不可篡改复式资金账本、Cache-Aware 一致性哈希、"
        "vLLM Chunked Prefill 512 通用问答双活、SGLang UnifiedRadixCache 长文 RAG 1/8 折价、"
        "以及 MindIE 2.3 ATB 静态图 W8A8 百亿 MoE 信创合规专线服务。"
    )  # 约 180 汉字 / 块，经分词后约 95~110 tokens
    return "\n".join(f"第{i:03d}条：{unit}" for i in range(1, repeat + 1))


async def create_verified_account(
    client: httpx.AsyncClient,
    base_url: str,
    amount: float = 200.0,
    rpm_limit: int = 1000,
    tpm_limit: int = 10_000_000,
    budget_limit_cny: float | None = None,
) -> dict:
    """走完真实注册 -> 实名 -> 充值 -> 签发 API Key 闭环，返回账号凭据字典。"""
    uid = secrets.token_hex(4)  # 生成独立 8 位随机后缀
    email = f"s2_{uid}@yutian.ai"  # 独立测试邮箱
    r_reg = await client.post(
        f"{base_url}/api/v1/auth/register",
        json={"email": email, "username": f"验收官_{uid}", "password": "Password123!"},
    )
    assert r_reg.status_code == 201, f"注册失败: {r_reg.text}"
    jwt_tok = r_reg.json()["access_token"]  # 获取管理面 JWT
    h_jwt = {"Authorization": f"Bearer {jwt_tok}"}

    # 提交国标合法身份证通过实名认证
    id_card = make_valid_id_card(int(uid, 16))
    r_kyc = await client.post(
        f"{base_url}/api/v1/kyc/submit",
        headers=h_jwt,
        json={"real_name": "誉天验收官", "id_card": id_card, "phone": "13900139000"},
    )
    assert r_kyc.status_code == 200 and r_kyc.json()["status"] == "verified", f"实名失败: {r_kyc.text}"

    # 发起充值下单并完成支付回调
    r_ord = await client.post(
        f"{base_url}/api/v1/wallet/recharge",
        headers=h_jwt,
        json={"amount": amount, "pay_channel": "alipay_sim"},
    )
    assert r_ord.status_code == 200, f"下单失败: {r_ord.text}"
    order_no = r_ord.json()["order_no"]
    r_pay = await client.post(f"{base_url}/api/v1/wallet/recharge/{order_no}/mock-pay", headers=h_jwt)
    assert r_pay.status_code == 200 and r_pay.json()["first_paid"] is True, f"支付失败: {r_pay.text}"

    # 签发数据面 API Key
    key_payload = {"name": f"key-{uid}", "rpm_limit": rpm_limit, "tpm_limit": tpm_limit}
    if budget_limit_cny is not None:
        key_payload["budget_limit_cny"] = budget_limit_cny
    r_key = await client.post(f"{base_url}/api/v1/keys", headers=h_jwt, json=key_payload)
    assert r_key.status_code == 201, f"建 Key 失败: {r_key.text}"
    return {
        "uid": uid,
        "email": email,
        "jwt": jwt_tok,
        "h_jwt": h_jwt,
        "api_key": r_key.json()["plain_key"],
        "h_api": {"Authorization": f"Bearer {r_key.json()['plain_key']}"},
    }


async def assert_wallet_conservation(client: httpx.AsyncClient, base_url: str, h_jwt: dict) -> dict:
    """校验复式资金账本金融级三大不变量：非负余额、零僵尸冻结、收支严格守恒。"""
    w = (await client.get(f"{base_url}/api/v1/wallet/info", headers=h_jwt)).json()
    avail = float(w["available_balance"])  # 当前可用余额
    frozen = float(w["frozen_balance"])  # 当前冻结余额（稳态必须为 0）
    recharged = float(w["total_recharged"])  # 累计充值总额
    spent = float(w["total_spent"])  # 累计真实消费总额
    diff = abs((recharged - spent) - (avail + frozen))  # 复式账本恒等式误差
    assert avail >= -1e-6, f"出现负余额: {w}"
    assert abs(frozen) < 1e-5, f"存在未核销僵尸冻结额: {w}"
    assert diff < 1e-4, f"复式资金账本不守恒 (diff={diff}): {w}"
    return {
        "available_balance": round(avail, 6),
        "frozen_balance": round(frozen, 6),
        "total_recharged": round(recharged, 6),
        "total_spent": round(spent, 6),
        "conservation_diff": round(diff, 8),
    }


async def run_part_a_topology(client: httpx.AsyncClient, base_url: str, h_jwt: dict) -> dict:
    """Part A：校验 12 卡全池拓扑（6 推理池 8 物理副本全绿）与 OpenAI /v1/models。"""
    print("\n=== [Part A] 12 卡拓扑健康度与模型列表核验 ===")
    # 先触发一次主动探活确保拿到最新毫秒级 RTT（探活接口需要登录态 JWT 鉴权）
    r_probe = await client.post(f"{base_url}/api/v1/clusters/probe", headers=h_jwt)
    assert r_probe.status_code == 200, f"探活失败: {r_probe.text}"
    st = r_probe.json()
    env_mode = st.get("env_mode")
    pools = st.get("pools", [])
    total_eps = sum(p["total_count"] for p in pools)
    healthy_eps = sum(p["healthy_count"] for p in pools)
    print(f"  env_mode={env_mode} | 推理池={len(pools)} | 物理副本健康={healthy_eps}/{total_eps}")

    ep_summary = []
    for p in pools:
        for ep in p["endpoints"]:
            ep_summary.append(
                {
                    "pool": p["name"],
                    "cluster": p["cluster"],
                    "id": ep["id"],
                    "engine": ep["engine"],
                    "devices": ep["devices"],
                    "healthy": ep["healthy"],
                    "latency_ms": ep["last_latency_ms"],
                }
            )
            print(f"    - [{p['cluster']}] {ep['id']} ({ep['engine']} | {ep['devices']}): healthy={ep['healthy']} RTT={ep['last_latency_ms']} ms")

    assert env_mode == "prod_12gpu", f"环境模式非 prod_12gpu: {env_mode}"
    assert total_eps == 8 and healthy_eps == 8, f"物理副本未全绿: {healthy_eps}/{total_eps}"

    # 校验标准 OpenAI /v1/models 列表包含全部 6 个虚拟模型
    r_models = await client.get(f"{base_url}/v1/models")
    assert r_models.status_code == 200
    m_ids = sorted(m["id"] for m in r_models.json()["data"])
    expected = sorted(["yutian-chat", "yutian-rag-long", "yutian-reasoner", "yutian-flash", "yutian-embed", "yutian-rerank"])
    assert m_ids == expected, f"虚拟模型列表不匹配: {m_ids}"
    print(f"  [PASS] /v1/models 完整暴露 6 个虚拟模型: {m_ids}")
    return {"env_mode": env_mode, "healthy_endpoints": healthy_eps, "total_endpoints": total_eps, "endpoints": ep_summary, "models": m_ids}


async def run_part_b_control_plane(client: httpx.AsyncClient, base_url: str) -> dict:
    """Part B：实机验证 KYC 门禁、GB 11643 身份证校验与 5 路并发支付幂等。"""
    print("\n=== [Part B] 商业控制面实机合规门禁与幂等充值验收 ===")
    uid = secrets.token_hex(4)
    r_reg = await client.post(
        f"{base_url}/api/v1/auth/register",
        json={"email": f"cp_{uid}@yutian.ai", "username": f"门禁验收_{uid}", "password": "Password123!"},
    )
    assert r_reg.status_code == 201
    h_jwt = {"Authorization": f"Bearer {r_reg.json()['access_token']}"}

    # 1. 未实名禁止充值与申请 Key
    r_no_kyc_pay = await client.post(f"{base_url}/api/v1/wallet/recharge", headers=h_jwt, json={"amount": 10})
    r_no_kyc_key = await client.post(f"{base_url}/api/v1/keys", headers=h_jwt, json={"name": "blocked"})
    assert r_no_kyc_pay.status_code == 403 and r_no_kyc_key.status_code == 403

    # 2. 伪造校验位身份证被 GB 11643 拦截返回 422
    r_bad_id = await client.post(
        f"{base_url}/api/v1/kyc/submit",
        headers=h_jwt,
        json={"real_name": "伪造测试", "id_card": "420102199608181239", "phone": "13800138000"},
    )
    assert r_bad_id.status_code == 422

    # 3. 合法身份证通过实名，但未充值前申请 Key 返回 402
    r_ok_kyc = await client.post(
        f"{base_url}/api/v1/kyc/submit",
        headers=h_jwt,
        json={"real_name": "合规测试员", "id_card": make_valid_id_card(int(uid, 16)), "phone": "13800138000"},
    )
    assert r_ok_kyc.status_code == 200 and r_ok_kyc.json()["status"] == "verified"
    r_no_bal_key = await client.post(f"{base_url}/api/v1/keys", headers=h_jwt, json={"name": "k0"})
    assert r_no_bal_key.status_code == 402

    # 4. 同一充值单 5 路并发模拟支付回调，严格只入账 1 次
    order_no = (await client.post(f"{base_url}/api/v1/wallet/recharge", headers=h_jwt, json={"amount": 50.0})).json()["order_no"]
    resps = await asyncio.gather(*(client.post(f"{base_url}/api/v1/wallet/recharge/{order_no}/mock-pay", headers=h_jwt) for _ in range(5)))
    first_paid_cnt = sum(1 for r in resps if r.status_code == 200 and r.json().get("first_paid") is True)
    assert first_paid_cnt == 1, f"幂等校验失败: first_paid_cnt={first_paid_cnt}"
    w = await assert_wallet_conservation(client, base_url, h_jwt)
    assert abs(w["available_balance"] - 50.0) < 1e-5
    print(f"  [PASS] 未实名 403 / GB 11643 拦截 422 / 未充值 402 / 5 路并发支付入账 {first_paid_cnt} 次 (余额=¥{w['available_balance']:.2f})")
    return {"kyc_gate": "PASS", "id_card_gb11643": "PASS", "recharge_gate": "PASS", "idempotent_first_paid": first_paid_cnt, "wallet": w}


async def run_part_c_routing_and_models(client: httpx.AsyncClient, base_url: str, acc: dict) -> dict:
    """Part C：全 6 虚拟模型真机调用、双副本哈希均衡、1/8 与 1/4 缓存折价、auto-scene、RAG 闭环与 OpenAI SDK。"""
    print("\n=== [Part C] 全 6 模型与 5 级智能路由真机实测 ===")
    h_api = acc["h_api"]
    salt = secrets.token_hex(3)  # 本轮唯一前缀盐值，隔离历史 KV 缓存
    out = {}

    # C1. yutian-chat（GPU 0-3 双活 vLLM）：测试 6 个前缀各 2 轮，验证同前缀亲和 + 双副本覆盖 + 1/4 缓存折价
    print("  [C1] 测试 yutian-chat (4×L40S 双活 vLLM) 前缀一致性哈希与 1/4 缓存折价...")
    chat_ep_counts = Counter()
    chat_affinity_hits = 0
    chat_cache_records = []
    for idx in range(6):
        sys_txt = build_long_context(salt, f"chat-doc-{idx}", repeat=55)  # 约 5.5K~6.5K tokens
        ep_pair = []
        for turn in (1, 2):
            t0 = time.perf_counter()
            r = await client.post(
                f"{base_url}/v1/chat/completions",
                headers=h_api,
                json={
                    "model": "yutian-chat",
                    "messages": [
                        {"role": "system", "content": sys_txt},
                        {"role": "user", "content": f"第{turn}轮提问：简述誉天平台两类硬件集群，不超过20字。"},
                    ],
                    "max_tokens": 48,
                    "temperature": 0.0,
                    "chat_template_kwargs": {"enable_thinking": False},
                },
            )
            ms = round((time.perf_counter() - t0) * 1000, 1)
            assert r.status_code == 200, f"yutian-chat 失败: {r.text}"
            ep_id = r.headers["X-Yutian-Endpoint"]
            ep_pair.append(ep_id)
            chat_ep_counts[ep_id] += 1
            if turn == 2:
                chat_cache_records.append(
                    {
                        "prefix_idx": idx,
                        "endpoint": ep_id,
                        "prompt_tokens": r.json()["usage"]["prompt_tokens"],
                        "cached_tokens": int(r.headers["X-Yutian-Cached-Tokens"]),
                        "cost_cny": float(r.headers["X-Yutian-Cost-CNY"]),
                        "saved_cny": float(r.headers["X-Yutian-Saved-CNY"]),
                        "latency_ms": ms,
                    }
                )
        if ep_pair[0] == ep_pair[1]:
            chat_affinity_hits += 1
    assert chat_affinity_hits == 6, f"前缀一致性哈希未 100% 命中同一副本: {chat_affinity_hits}/6"
    assert len(chat_ep_counts) == 2, f"6 个不同前缀未覆盖两个 vLLM 副本: {dict(chat_ep_counts)}"
    assert all(rec["cached_tokens"] > 0 and rec["saved_cny"] > 0 for rec in chat_cache_records), f"缓存未命中: {chat_cache_records}"
    print(f"    [PASS] 副本分布={dict(chat_ep_counts)} | 前缀亲和=6/6 | 次轮均值 cached={sum(x['cached_tokens'] for x in chat_cache_records)//6} tok, 省费=¥{sum(x['saved_cny'] for x in chat_cache_records):.6f}")
    out["c1_chat_dual_vllm"] = {"endpoint_counts": dict(chat_ep_counts), "affinity_hits": chat_affinity_hits, "turn2_samples": chat_cache_records}

    # C2a. yutian-rag-long（GPU 4-5 SGLang UnifiedRadixCache）：10K 文档 2 轮，核验 1/8 极致折价与延迟骤降
    print("  [C2a] 测试 yutian-rag-long (2×L40S SGLang) 10K 长文 1/8 缓存折价...")
    rag_doc = build_long_context(salt, "rag-10k", repeat=105)  # 约 10K~12K tokens
    rag_turns = []
    for turn in (1, 2):
        t0 = time.perf_counter()
        r = await client.post(
            f"{base_url}/v1/chat/completions",
            headers=h_api,
            json={
                "model": "yutian-rag-long",
                "messages": [
                    {"role": "system", "content": rag_doc},
                    {"role": "user", "content": f"第{turn}轮检索问答：SGLang 池享受几分之一缓存折价？15字内作答。"},
                ],
                "max_tokens": 48,
                "temperature": 0.0,
                "chat_template_kwargs": {"enable_thinking": False},
            },
        )
        ms = round((time.perf_counter() - t0) * 1000, 1)
        assert r.status_code == 200 and r.headers["X-Yutian-Engine"] == "sglang", r.text
        rag_turns.append(
            {
                "turn": turn,
                "endpoint": r.headers["X-Yutian-Endpoint"],
                "prompt_tokens": r.json()["usage"]["prompt_tokens"],
                "cached_tokens": int(r.headers["X-Yutian-Cached-Tokens"]),
                "cost_cny": float(r.headers["X-Yutian-Cost-CNY"]),
                "saved_cny": float(r.headers["X-Yutian-Saved-CNY"]),
                "latency_ms": ms,
            }
        )
    assert rag_turns[1]["cached_tokens"] > 5000 and rag_turns[1]["saved_cny"] > 0.008, f"SGLang 缓存折价异常: {rag_turns}"
    print(f"    [PASS] Turn1={rag_turns[0]['latency_ms']} ms (¥{rag_turns[0]['cost_cny']:.6f}) -> Turn2={rag_turns[1]['latency_ms']} ms (cached={rag_turns[1]['cached_tokens']}, ¥{rag_turns[1]['cost_cny']:.6f}, 省 ¥{rag_turns[1]['saved_cny']:.6f})")
    out["c2a_rag_sglang_discount"] = rag_turns

    # C2b. auto-scene 超 16K 自动升级分流（请求 yutian-chat 但自动路由至 nv-rag-pool / sglang）
    print("  [C2b] 测试 X-Yutian-Policy: auto-scene 超 16K 上下文自动升池分流...")
    huge_doc = build_long_context(salt, "auto-18k", repeat=165)  # >28,000 字符 -> est_in > 18,000 >= 16,384
    t0 = time.perf_counter()
    r_auto = await client.post(
        f"{base_url}/v1/chat/completions",
        headers={**h_api, "X-Yutian-Policy": "auto-scene"},
        json={
            "model": "yutian-chat",
            "messages": [{"role": "user", "content": huge_doc + "\n请回复收到两字。"}],
            "max_tokens": 16,
            "temperature": 0.0,
            "chat_template_kwargs": {"enable_thinking": False},
        },
    )
    auto_ms = round((time.perf_counter() - t0) * 1000, 1)
    assert r_auto.status_code == 200, r_auto.text
    assert r_auto.headers["X-Yutian-Pool"] == "nv-rag-pool" and r_auto.headers["X-Yutian-Engine"] == "sglang", dict(r_auto.headers)
    print(f"    [PASS] yutian-chat (prompt={r_auto.json()['usage']['prompt_tokens']} tok) 自动升池 -> {r_auto.headers['X-Yutian-Pool']} ({r_auto.headers['X-Yutian-Engine']}, {auto_ms} ms)")
    out["c2b_auto_scene_upgrade"] = {
        "requested_model": "yutian-chat",
        "routed_pool": r_auto.headers["X-Yutian-Pool"],
        "routed_engine": r_auto.headers["X-Yutian-Engine"],
        "prompt_tokens": r_auto.json()["usage"]["prompt_tokens"],
        "latency_ms": auto_ms,
    }

    # C3. yutian-reasoner（4×910B1 昇腾 MindIE W8A8 双活经 SSH 隧道）：验证信创锁定、双副本均衡与 1/4 折价
    print("  [C3] 测试 yutian-reasoner (4×910B1 MindIE W8A8 跨集群隧道) 信创锁定、双副本分布与 1/4 折价...")
    npu_ep_counts = Counter()
    npu_turns_sample = []
    for idx in range(6):
        sys_txt = build_long_context(salt, f"npu-doc-{idx}", repeat=60)  # 约 6K~7K tokens
        for turn in (1, 2):
            t0 = time.perf_counter()
            r = await client.post(
                f"{base_url}/v1/chat/completions",
                headers={**h_api, "X-Yutian-Policy": "domestic-only"},
                json={
                    "model": "yutian-chat" if idx == 0 else "yutian-reasoner",  # 第 0 组故意传 yutian-chat 验证 domestic-only 强制锁昇腾
                    "messages": [
                        {"role": "system", "content": sys_txt},
                        {"role": "user", "content": f"第{turn}轮信创问答：昇腾910B1部署的MoE模型名是什么？20字内。"},
                    ],
                    "max_tokens": 64,
                    "temperature": 0.0,
                },
            )
            ms = round((time.perf_counter() - t0) * 1000, 1)
            assert r.status_code == 200, f"昇腾隧道推理失败: {r.text}"
            assert r.headers["X-Yutian-Cluster"] == "ascend-910b1" and r.headers["X-Yutian-Engine"] == "mindie"
            ep_id = r.headers["X-Yutian-Endpoint"]
            npu_ep_counts[ep_id] += 1
            if idx == 1:
                msg = r.json()["choices"][0]["message"]
                npu_turns_sample.append(
                    {
                        "turn": turn,
                        "endpoint": ep_id,
                        "prompt_tokens": r.json()["usage"]["prompt_tokens"],
                        "cached_tokens": int(r.headers["X-Yutian-Cached-Tokens"]),
                        "cost_cny": float(r.headers["X-Yutian-Cost-CNY"]),
                        "saved_cny": float(r.headers["X-Yutian-Saved-CNY"]),
                        "latency_ms": ms,
                        "has_think_or_reasoning": bool(msg.get("reasoning_content") or "<think>" in (msg.get("content") or "")),
                    }
                )
    assert len(npu_ep_counts) == 2, f"6 个前缀未均匀覆盖昇腾双副本: {dict(npu_ep_counts)}"
    assert npu_turns_sample[1]["cached_tokens"] > 4000 and npu_turns_sample[1]["saved_cny"] > 0.005, npu_turns_sample
    print(f"    [PASS] 昇腾双副本分布={dict(npu_ep_counts)} | Turn1={npu_turns_sample[0]['latency_ms']} ms (¥{npu_turns_sample[0]['cost_cny']:.6f}) -> Turn2={npu_turns_sample[1]['latency_ms']} ms (cached={npu_turns_sample[1]['cached_tokens']}, 省 ¥{npu_turns_sample[1]['saved_cny']:.6f})")
    out["c3_ascend_reasoner_tunnel"] = {"endpoint_counts": dict(npu_ep_counts), "sample_turns": npu_turns_sample}

    # C4. yutian-flash（GPU 7 单卡极速档）
    print("  [C4] 测试 yutian-flash (1×L40S 极速兜底池)...")
    t0 = time.perf_counter()
    r_fl = await client.post(
        f"{base_url}/v1/chat/completions",
        headers=h_api,
        json={
            "model": "yutian-flash",
            "messages": [{"role": "user", "content": "1+1等于几？只回答数字。"}],
            "max_tokens": 16,
            "temperature": 0.0,
            "chat_template_kwargs": {"enable_thinking": False},
        },
    )
    fl_ms = round((time.perf_counter() - t0) * 1000, 1)
    assert r_fl.status_code == 200 and r_fl.headers["X-Yutian-Pool"] == "nv-flash-pool"
    print(f"    [PASS] yutian-flash -> {r_fl.headers['X-Yutian-Endpoint']} ({fl_ms} ms, ¥{r_fl.headers['X-Yutian-Cost-CNY']})")
    out["c4_flash"] = {"endpoint": r_fl.headers["X-Yutian-Endpoint"], "latency_ms": fl_ms, "cost_cny": float(r_fl.headers["X-Yutian-Cost-CNY"])}

    # C5. 完整真实 RAG 闭环：yutian-embed -> yutian-rerank -> yutian-rag-long
    print("  [C5] 测试完整企业级 RAG 闭环 (Embed-8B -> Reranker-8B -> SGLang RAG-Long)...")
    query = "誉天开放平台如何保障政务信创业务不溢出到境外GPU？"
    docs = [
        "今天下午公园阳光明媚，适合慢跑与亲子郊游。",
        "誉天开放平台通过 X-Yutian-Policy: domestic-only 策略强制锁定华为昇腾 910B1 集群，主池宕机时严守合规红线返回 HTTP 503，绝不跨池溢出至 NVIDIA L40S。",
        "誉天开放平台前缀缓存命中后，yutian-rag-long 输入侧享受 1/8 折价（¥0.25/M），显著降低多文档 RAG 成本。",
        "煮咖啡时建议水温保持在 90 到 93 摄氏度之间，萃取风味更均衡。",
    ]
    r_emb = await client.post(f"{base_url}/v1/embeddings", headers=h_api, json={"model": "yutian-embed", "input": [query] + docs})
    assert r_emb.status_code == 200, r_emb.text
    vecs = [item["embedding"] for item in r_emb.json()["data"]]
    assert len(vecs[0]) == 4096
    sims = [cosine_sim(vecs[0], vecs[i + 1]) for i in range(len(docs))]
    top_emb_idx = max(range(len(sims)), key=lambda i: sims[i])
    assert top_emb_idx == 1, f"Embedding 召回首位错误: sims={sims}"

    r_rrk = await client.post(f"{base_url}/v1/rerank", headers=h_api, json={"model": "yutian-rerank", "query": query, "documents": docs})
    assert r_rrk.status_code == 200, r_rrk.text
    rrk_res = sorted(r_rrk.json()["results"], key=lambda x: x["relevance_score"], reverse=True)
    assert rrk_res[0]["index"] == 1 and rrk_res[0]["relevance_score"] > 0.80 and rrk_res[-1]["relevance_score"] < 0.05, rrk_res

    top_doc = docs[rrk_res[0]["index"]]
    r_rag_ans = await client.post(
        f"{base_url}/v1/chat/completions",
        headers=h_api,
        json={
            "model": "yutian-rag-long",
            "messages": [
                {"role": "system", "content": f"仅根据以下检索文档简明回答：\n{top_doc}"},
                {"role": "user", "content": query},
            ],
            "max_tokens": 96,
            "temperature": 0.0,
            "chat_template_kwargs": {"enable_thinking": False},
        },
    )
    assert r_rag_ans.status_code == 200
    rag_answer = (r_rag_ans.json()["choices"][0]["message"].get("content") or "").strip()
    assert "domestic-only" in rag_answer or "503" in rag_answer or "昇腾" in rag_answer, rag_answer
    print(f"    [PASS] Embed(4096维, top1 sim={sims[1]:.4f}) -> Rerank(top1={rrk_res[0]['relevance_score']:.4f} vs irrelev={rrk_res[-1]['relevance_score']:.6f}) -> RAG回答: {rag_answer[:55]}...")
    out["c5_e2e_rag_pipeline"] = {
        "embed_dim": len(vecs[0]),
        "embed_sims": sims,
        "rerank_top1": rrk_res[0],
        "rerank_bottom1": rrk_res[-1],
        "rag_answer_preview": rag_answer[:120],
    }

    # C6. 官方 OpenAI Python SDK 零改动流式兼容（遍历四大生成模型）
    print("  [C6] 测试官方 OpenAI Python SDK 零改动流式接入全部四大生成模型...")
    sdk_client = OpenAI(base_url=f"{base_url}/v1", api_key=acc["api_key"], http_client=httpx.Client(trust_env=False, timeout=90.0))
    sdk_results = {}
    for m_id in ("yutian-chat", "yutian-rag-long", "yutian-reasoner", "yutian-flash"):
        t0 = time.perf_counter()
        ttft = None
        chunks = []
        stream = sdk_client.chat.completions.create(
            model=m_id,
            messages=[{"role": "user", "content": "用一句简短中文说明你的模型角色。"}],
            max_tokens=48,
            temperature=0.0,
            stream=True,
        )
        for ch in stream:
            if ch.choices:
                delta = ch.choices[0].delta
                piece = getattr(delta, "content", None) or getattr(delta, "reasoning_content", None) or ""
                if piece:
                    if ttft is None:
                        ttft = round((time.perf_counter() - t0) * 1000, 1)
                    chunks.append(piece)
        text = "".join(chunks).strip()
        assert len(text) > 2, f"SDK 流式 {m_id} 无输出"
        sdk_results[m_id] = {"ttft_ms": ttft, "chars": len(text)}
        print(f"    - [SDK PASS] {m_id}: TTFT={ttft} ms, 输出 {len(text)} 字符")
    out["c6_openai_sdk_streaming"] = sdk_results
    return out


async def run_part_d_security_and_load(client: httpx.AsyncClient, base_url: str) -> dict:
    """Part D：流式断连退差、极小余额 20 路并发抢扣、RPM 限流 429 与 12 卡全池 72 路异构混跑压测。"""
    print("\n=== [Part D] 网关安全防线与 12 卡全池异构混跑压测 ===")
    out = {}

    # D1. 流式断连主动取消上游 + asyncio.shield 退差（验证 frozen_balance 彻底清零）
    print("  [D1] 测试 SSE 流式中途强断连接退差结算...")
    acc_disc = await create_verified_account(client, base_url, amount=10.0)
    frames = 0
    async with client.stream(
        "POST",
        f"{base_url}/v1/chat/completions",
        headers=acc_disc["h_api"],
        json={
            "model": "yutian-chat",
            "messages": [{"role": "user", "content": "请详细写一篇 800 字的大模型推理架构演进长文。"}],
            "max_tokens": 512,
            "stream": True,
        },
    ) as resp:
        assert resp.status_code == 200
        async for line in resp.aiter_lines():
            if line.startswith("data:") and "[DONE]" not in line:
                frames += 1
                if frames >= 6:
                    break  # 收到前 6 帧后主动强断 TCP 连接
    await asyncio.sleep(2.5)  # 等待后台 shield 结算任务落库
    w_disc = await assert_wallet_conservation(client, base_url, acc_disc["h_jwt"])
    assert w_disc["total_spent"] > 0.0 and w_disc["frozen_balance"] == 0.0
    print(f"    [PASS] 收到 {frames} 帧后强断连接，已退差实扣 ¥{w_disc['total_spent']:.6f}，frozen={w_disc['frozen_balance']:.6f}")
    out["d1_stream_disconnect_settle"] = {"frames_before_abort": frames, "wallet": w_disc}

    # D2. 极小余额 ¥0.002 下 20 路并发打向 yutian-chat (max_tokens=500 -> 单次预冻 ¥0.00202) 抢扣零负余额
    print("  [D2] 测试极小余额 ¥0.005 下 20 路并发抢扣零负余额与账本守恒...")
    acc_race = await create_verified_account(client, base_url, amount=0.005, rpm_limit=500)

    async def race_call(i: int) -> int:
        r = await client.post(
            f"{base_url}/v1/chat/completions",
            headers=acc_race["h_api"],
            json={
                "model": "yutian-chat",
                "messages": [{"role": "user", "content": f"并发余额抢扣测试 #{i}，只回复 OK。"}],
                "max_tokens": 500,  # 单次预冻结 ~¥0.00201，¥0.005 最多同时放行 2 笔，其余立即 402 拦截
                "temperature": 0.0,
                "chat_template_kwargs": {"enable_thinking": False},
            },
        )
        return r.status_code

    race_codes = Counter(await asyncio.gather(*(race_call(i) for i in range(20))))
    assert race_codes[200] >= 1 and race_codes[402] >= 1, f"并发抢扣状态码异常: {dict(race_codes)}"
    w_race = await assert_wallet_conservation(client, base_url, acc_race["h_jwt"])
    print(f"    [PASS] 20 路并发状态分布={dict(race_codes)} | 剩余=¥{w_race['available_balance']:.6f} | frozen={w_race['frozen_balance']:.6f} | 误差={w_race['conservation_diff']}")
    out["d2_concurrent_race_billing"] = {"status_counts": dict(race_codes), "wallet": w_race}

    # D3. 滑动窗口 RPM 限流 429 拦截验证
    print("  [D3] 测试单 Key 滑动窗口 RPM=4 限流 429 与 Retry-After 拦截...")
    acc_rl = await create_verified_account(client, base_url, amount=10.0, rpm_limit=4, tpm_limit=1_000_000)

    async def rl_call(i: int) -> tuple[int, str | None]:
        r = await client.post(
            f"{base_url}/v1/chat/completions",
            headers=acc_rl["h_api"],
            json={
                "model": "yutian-flash",
                "messages": [{"role": "user", "content": f"限流测试 {i}"}],
                "max_tokens": 8,
                "chat_template_kwargs": {"enable_thinking": False},
            },
        )
        return r.status_code, r.headers.get("retry-after")

    rl_res = await asyncio.gather(*(rl_call(i) for i in range(8)))
    rl_codes = Counter(code for code, _ in rl_res)
    retry_afters = [ra for code, ra in rl_res if code == 429 and ra is not None]
    assert rl_codes[200] == 4 and rl_codes[429] == 4 and len(retry_afters) == 4, f"限流异常: {rl_res}"
    w_rl = await assert_wallet_conservation(client, base_url, acc_rl["h_jwt"])
    print(f"    [PASS] 8 路突发精确放行 4 路、429 拦截 4 路 (Retry-After={retry_afters[0]}s)，被拦截请求零扣费")
    out["d3_rpm_rate_limit"] = {"status_counts": dict(rl_codes), "retry_after_sec": retry_afters[0], "wallet": w_rl}

    # D4. 12 卡全池异构混跑并发压测（72 路并发同时压测 8×L40S 四池 + 4×910B1 双活池！）
    print("  [D4] 启动 12 卡全池 72 路异构并发混跑聚合压测（约 30~50 秒）...")
    acc_load = await create_verified_account(client, base_url, amount=500.0, rpm_limit=5000, tpm_limit=10_000_000)
    h_load = acc_load["h_api"]
    salt = secrets.token_hex(3)

    # 预先准备共享长前缀（让压测期间既有新计算也有真实前缀缓存复用）
    chat_prefixes = [build_long_context(salt, f"load-chat-{k}", repeat=20) for k in range(2)]  # ~2K tok
    rag_prefix = build_long_context(salt, "load-rag", repeat=45)  # ~4.5K tok
    npu_prefixes = [build_long_context(salt, f"load-npu-{k}", repeat=20) for k in range(2)]  # ~2K tok

    # 压测统计桶
    pool_stats: dict[str, dict] = {
        "yutian-chat": {"ok": 0, "err": 0, "prompt_tok": 0, "cached_tok": 0, "comp_tok": 0, "ttft_ms": [], "lat_ms": [], "eps": Counter()},
        "yutian-rag-long": {"ok": 0, "err": 0, "prompt_tok": 0, "cached_tok": 0, "comp_tok": 0, "ttft_ms": [], "lat_ms": [], "eps": Counter()},
        "yutian-reasoner": {"ok": 0, "err": 0, "prompt_tok": 0, "cached_tok": 0, "comp_tok": 0, "ttft_ms": [], "lat_ms": [], "eps": Counter()},
        "yutian-flash": {"ok": 0, "err": 0, "prompt_tok": 0, "cached_tok": 0, "comp_tok": 0, "ttft_ms": [], "lat_ms": [], "eps": Counter()},
        "yutian-embed": {"ok": 0, "err": 0, "lat_ms": []},
        "yutian-rerank": {"ok": 0, "err": 0, "lat_ms": []},
    }

    async def stream_chat_worker(model: str, worker_id: int, rounds: int, prefixes: list[str] | None, max_tok: int, extra_headers: dict | None = None):
        """流式对话压测协程：记录真实 TTFT、总延迟、精确 Token 与缓存命中数。"""
        st_bucket = pool_stats[model]
        hdrs = {**h_load, **(extra_headers or {})}
        for rd in range(rounds):
            msgs = []
            if prefixes:
                msgs.append({"role": "system", "content": prefixes[worker_id % len(prefixes)]})
            msgs.append({"role": "user", "content": f"压测请求 W{worker_id}-R{rd}：请简述异构算力调度中前缀缓存的工程收益。"})
            payload = {
                "model": model,
                "messages": msgs,
                "max_tokens": max_tok,
                "temperature": 0.1,
                "stream": True,
            }
            if model != "yutian-reasoner":
                payload["chat_template_kwargs"] = {"enable_thinking": False}
            t0 = time.perf_counter()
            t_first = None
            p_tok = c_tok = o_tok = 0
            try:
                async with client.stream("POST", f"{base_url}/v1/chat/completions", headers=hdrs, json=payload) as resp:
                    if resp.status_code != 200:
                        st_bucket["err"] += 1
                        continue
                    ep_id = resp.headers.get("X-Yutian-Endpoint", "unknown")
                    async for line in resp.aiter_lines():
                        if not line.startswith("data:"):
                            continue
                        raw = line[5:].strip()
                        if raw == "[DONE]":
                            break
                        try:
                            obj = json.loads(raw)
                        except json.JSONDecodeError:
                            continue
                        ch = obj.get("choices") or []
                        if ch and t_first is None:
                            delta = ch[0].get("delta") or {}
                            if delta.get("content") or delta.get("reasoning_content"):
                                t_first = (time.perf_counter() - t0) * 1000.0
                        usage = obj.get("usage")
                        if usage:
                            p_tok = int(usage.get("prompt_tokens") or p_tok)
                            o_tok = int(usage.get("completion_tokens") or o_tok)
                            c_tok = int((usage.get("prompt_tokens_details") or {}).get("cached_tokens") or c_tok)
                    total_ms = (time.perf_counter() - t0) * 1000.0
                    st_bucket["ok"] += 1
                    st_bucket["prompt_tok"] += p_tok
                    st_bucket["cached_tok"] += c_tok
                    st_bucket["comp_tok"] += o_tok
                    st_bucket["ttft_ms"].append(t_first if t_first is not None else total_ms)
                    st_bucket["lat_ms"].append(total_ms)
                    st_bucket["eps"][ep_id] += 1
            except Exception:
                st_bucket["err"] += 1

    async def embed_worker(worker_id: int, rounds: int):
        """GPU 6 Embedding 并发压测协程。"""
        st_b = pool_stats["yutian-embed"]
        for rd in range(rounds):
            t0 = time.perf_counter()
            try:
                r = await client.post(
                    f"{base_url}/v1/embeddings",
                    headers=h_load,
                    json={"model": "yutian-embed", "input": [f"誉天异构检索文档 #{worker_id}-{rd}", "昇腾910B1与L40S混合推理网关"]},
                )
                if r.status_code == 200:
                    st_b["ok"] += 1
                    st_b["lat_ms"].append((time.perf_counter() - t0) * 1000.0)
                else:
                    st_b["err"] += 1
            except Exception:
                st_b["err"] += 1

    async def rerank_worker(worker_id: int, rounds: int):
        """GPU 6 Reranker 并发压测协程。"""
        st_b = pool_stats["yutian-rerank"]
        for rd in range(rounds):
            t0 = time.perf_counter()
            try:
                r = await client.post(
                    f"{base_url}/v1/rerank",
                    headers=h_load,
                    json={
                        "model": "yutian-rerank",
                        "query": f"前缀缓存折价计费规则 {worker_id}-{rd}",
                        "documents": ["前缀缓存命中享1/8折价计费", "今天天气晴朗适合郊游", "国产昇腾集群支持信创合规专线"],
                    },
                )
                if r.status_code == 200:
                    st_b["ok"] += 1
                    st_b["lat_ms"].append((time.perf_counter() - t0) * 1000.0)
                else:
                    st_b["err"] += 1
            except Exception:
                st_b["err"] += 1

    # 同时发射 72 路并发任务轰炸全部 12 张卡（6 池 8 实例）
    t_wall0 = time.perf_counter()
    tasks = []
    for i in range(16):
        tasks.append(stream_chat_worker("yutian-chat", i, rounds=4, prefixes=chat_prefixes, max_tok=128))
    for i in range(8):
        tasks.append(stream_chat_worker("yutian-rag-long", i, rounds=3, prefixes=[rag_prefix], max_tok=128))
    for i in range(16):
        tasks.append(stream_chat_worker("yutian-reasoner", i, rounds=4, prefixes=npu_prefixes, max_tok=128, extra_headers={"X-Yutian-Policy": "domestic-only"}))
    for i in range(16):
        tasks.append(stream_chat_worker("yutian-flash", i, rounds=5, prefixes=None, max_tok=128))
    for i in range(8):
        tasks.append(embed_worker(i, rounds=8))
    for i in range(8):
        tasks.append(rerank_worker(i, rounds=8))

    await asyncio.gather(*tasks)
    wall_sec = round(time.perf_counter() - t_wall0, 2)
    await asyncio.sleep(1.5)  # 等待异步结算尾帧全部落库

    # 汇总各池吞吐、延迟与 12 卡整机聚合指标
    summary_pools = {}
    total_ok = total_err = total_comp = total_prompt = total_cached = 0
    for m_id, s in pool_stats.items():
        total_ok += s["ok"]
        total_err += s["err"]
        if "comp_tok" in s:
            total_comp += s["comp_tok"]
            total_prompt += s["prompt_tok"]
            total_cached += s["cached_tok"]
            hit_rate = round(100.0 * s["cached_tok"] / max(1, s["prompt_tok"]), 1)
            tok_s = round(s["comp_tok"] / max(0.01, wall_sec), 1)
            summary_pools[m_id] = {
                "ok": s["ok"],
                "err": s["err"],
                "prompt_tokens": s["prompt_tok"],
                "cached_tokens": s["cached_tok"],
                "cache_hit_pct": hit_rate,
                "completion_tokens": s["comp_tok"],
                "agg_out_tok_s": tok_s,
                "ttft_p50_ms": percentile(s["ttft_ms"], 50),
                "ttft_p95_ms": percentile(s["ttft_ms"], 95),
                "lat_p50_ms": percentile(s["lat_ms"], 50),
                "lat_p95_ms": percentile(s["lat_ms"], 95),
                "endpoints": dict(s["eps"]),
            }
            print(f"    - {m_id:16s}: ok={s['ok']:3d} err={s['err']} | out={tok_s:7.1f} tok/s | TTFT P50={summary_pools[m_id]['ttft_p50_ms']:6.1f} ms P95={summary_pools[m_id]['ttft_p95_ms']:6.1f} ms | cache={hit_rate:5.1f}% | eps={dict(s['eps'])}")
        else:
            qps = round(s["ok"] / max(0.01, wall_sec), 2)
            summary_pools[m_id] = {
                "ok": s["ok"],
                "err": s["err"],
                "qps": qps,
                "lat_p50_ms": percentile(s["lat_ms"], 50),
                "lat_p95_ms": percentile(s["lat_ms"], 95),
            }
            print(f"    - {m_id:16s}: ok={s['ok']:3d} err={s['err']} | QPS={qps:6.2f} | Lat P50={summary_pools[m_id]['lat_p50_ms']:6.1f} ms P95={summary_pools[m_id]['lat_p95_ms']:6.1f} ms")

    agg_out_tok_s = round(total_comp / max(0.01, wall_sec), 1)
    agg_total_tok_s = round((total_prompt + total_comp) / max(0.01, wall_sec), 1)
    w_load = await assert_wallet_conservation(client, base_url, acc_load["h_jwt"])

    # 校验用量大盘 API 与 CSV 导出接口在压测后的一致性
    r_sum = await client.get(f"{base_url}/api/v1/usage/summary", headers=acc_load["h_jwt"])
    assert r_sum.status_code == 200
    usage_sum = r_sum.json()
    r_csv = await client.get(f"{base_url}/api/v1/usage/export.csv", headers=acc_load["h_jwt"])
    assert r_csv.status_code == 200 and r_csv.content.startswith(b"\xef\xbb\xbf")  # 校验 UTF-8-BOM Excel 友好格式
    csv_lines = len(r_csv.text.strip().splitlines()) - 1  # 扣除表头行后的有效记录行数

    assert total_err == 0, f"12 卡并发混跑出现错误: total_err={total_err}"
    print(
        f"  [PASS] 12 卡全池 72 路混跑完成！墙钟={wall_sec}s | 成功={total_ok}/{total_ok+total_err} (0 错误) | "
        f"整机输出吞吐={agg_out_tok_s} tok/s (总 Token 吞吐={agg_total_tok_s} tok/s) | "
        f"实扣=¥{w_load['total_spent']:.6f} | 缓存省钱=¥{usage_sum['kpi']['total_saved_cny']:.6f} | "
        f"账本误差={w_load['conservation_diff']} | CSV 导出={csv_lines} 行"
    )
    out["d4_12gpu_mixed_load"] = {
        "wall_sec": wall_sec,
        "concurrency_total": 72,
        "total_ok": total_ok,
        "total_err": total_err,
        "total_prompt_tokens": total_prompt,
        "total_cached_tokens": total_cached,
        "total_completion_tokens": total_comp,
        "agg_output_tok_s": agg_out_tok_s,
        "agg_total_tok_s": agg_total_tok_s,
        "pools": summary_pools,
        "wallet": w_load,
        "usage_kpi": usage_sum["kpi"],
        "usage_by_cluster": usage_sum["by_cluster"],
        "csv_rows": csv_lines,
    }
    return out


async def main_async(base_url: str, out_path: str) -> None:
    """顺序串联 Part A~D 全套 12 卡生产验收，并将完整 JSON 证据落盘。"""
    limits = httpx.Limits(max_connections=200, max_keepalive_connections=100)
    timeout = httpx.Timeout(240.0, connect=15.0)
    async with httpx.AsyncClient(limits=limits, timeout=timeout, trust_env=False) as client:
        acc_main = await create_verified_account(client, base_url, amount=200.0)
        report = {
            "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "base_url": base_url,
            "part_a_topology": await run_part_a_topology(client, base_url, acc_main["h_jwt"]),
            "part_b_control_plane": await run_part_b_control_plane(client, base_url),
        }
        report["part_c_routing_and_models"] = await run_part_c_routing_and_models(client, base_url, acc_main)
        report["part_c_wallet_conservation"] = await assert_wallet_conservation(client, base_url, acc_main["h_jwt"])
        report["part_d_security_and_load"] = await run_part_d_security_and_load(client, base_url)

    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(report, f, indent=2, ensure_ascii=False)
    print(f"\n=== 12 卡全链路生产验收 100% 通过！报告已归档至: {out_path} ===")


def main() -> None:
    parser = argparse.ArgumentParser(description="誉天开放平台阶段 2：12 卡全链路生产验收与混跑压测")
    parser.add_argument("--base-url", default="http://127.0.0.1:9001", help="平台网关根地址")
    parser.add_argument("--out", default="infra/benchmark/results/stage2/2_full_acceptance.json", help="验收 JSON 报告输出路径")
    args = parser.parse_args()
    asyncio.run(main_async(args.base_url.rstrip("/"), args.out))


if __name__ == "__main__":
    main()
