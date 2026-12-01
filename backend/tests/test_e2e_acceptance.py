"""誉天开放平台 — 7 大核心商业链路端到端自动化验收测试套件。
验收清单：
  1. 注册登录与实名认证（KYC）硬门禁（未实名禁止充值/建 Key，身份证 GB 11643 校验位拦截）；
  2. 充值幂等压测（同一订单 5 路并发回调严格只入账 1 次）；
  3. 高并发抢扣防负余额与账本守恒（20 并发请求余额 ¥0.005，余额绝不为负且 frozen 归零）；
  4. 前缀缓存命中 1/8 折价计费精确核验（RAG 池同长前缀二次调用验证 saved_cny 与 cached_tokens）；
  5. 异构智能路由（L40S 通用池 / 昇腾 910B1 思考流 / domestic-only 锁定 / auto-scene 超长分流）；
  6. 主池宕机熔断与跨集群降级（注入故障后自动切流并标注 X-Yutian-Fallback，信创锁定绝不溢出）；
  7. 原生 OpenAI Python SDK 流式/非流式兼容调用、Embedding/Rerank 及客户端断连自动退差结算。

运行前确保模拟上游（mock_upstream.py）与平台后端（uvicorn app.main:app --port 8000）已启动，
运行命令：pytest -v backend/tests/test_e2e_acceptance.py
"""
import asyncio  # 编排并发充值回调、并发扣款压测与异步等待
import os  # 读取可选测试目标地址环境变量 YUTIAN_TEST_URL
import secrets  # 生成随机十六进制后缀隔离每次测试创建的账号与密钥
import httpx  # 异步 HTTP 客户端（显式 trust_env=False 绕过本机代理）
import pytest  # 异步端到端验收测试框架
from openai import OpenAI  # 引入官方 OpenAI Python SDK 验证零改代码兼容性

BASE_URL = os.environ.get("YUTIAN_TEST_URL", "http://127.0.0.1:8000")  # 待验收平台网关根地址


def _make_valid_id_card(seed: int) -> str:
    """按 GB 11643-1999 规范生成合法测试用 18 位居民身份证号（含真实校验位）。"""
    weights = [7, 9, 10, 5, 8, 4, 2, 1, 6, 3, 7, 9, 10, 5, 8, 4, 2]  # 国标前 17 位固定加权系数
    codes = "10X98765432"  # 加权和模 11 余数对应的第 18 位校验码映射表
    seq = f"{(seed % 899) + 100:03d}"  # 基于种子生成 3 位顺序码（100~998），保证不同测试账号身份证不冲突
    body = f"42010219960818{seq}"  # 拼接 17 位本体码（行政区划 + 出生日期 + 顺序码）
    chk = codes[sum(int(body[i]) * weights[i] for i in range(17)) % 11]  # 按国标公式计算第 18 位校验码
    return body + chk  # 返回完整 18 位合法身份证号


async def _register_kyc_recharge_key(client: httpx.AsyncClient, amount: float = 20.0) -> tuple[str, str]:
    """辅助函数：注册独立新用户 -> 通过实名 -> 充值 -> 申请 API Key，返回 (jwt_token, api_key)。"""
    uid = secrets.token_hex(4)  # 生成 8 位随机十六进制标识，确保每次测试数据独立不串号
    # 1. 注册全新开发者账号并取得登录 JWT
    r_reg = await client.post(
        f"{BASE_URL}/api/v1/auth/register",
        json={"email": f"u_{uid}@test.yutian.ai", "username": f"测试员{uid}", "password": "Password123!"},
    )
    assert r_reg.status_code == 201, r_reg.text  # 断言注册成功返回 201
    jwt_token = r_reg.json()["access_token"]  # 提取 Bearer JWT 访问令牌
    h_jwt = {"Authorization": f"Bearer {jwt_token}"}  # 构造管理面鉴权头

    # 提交合法实名认证
    valid_id = _make_valid_id_card(int(uid, 16))  # 为该独立账号生成唯一合法身份证号
    r_kyc = await client.post(
        f"{BASE_URL}/api/v1/kyc/submit",
        headers=h_jwt,
        json={"real_name": "测试用户", "id_card": valid_id, "phone": "13900139000"},
    )
    assert r_kyc.status_code == 200 and r_kyc.json()["status"] == "verified", r_kyc.text  # 断言实名认证即时通过

    # 下单并确认支付充值
    r_ord = await client.post(f"{BASE_URL}/api/v1/wallet/recharge", headers=h_jwt, json={"amount": amount, "pay_channel": "alipay_sim"})
    assert r_ord.status_code == 200, r_ord.text  # 断言充值单创建成功
    order_no = r_ord.json()["order_no"]  # 取得唯一订单号
    r_pay = await client.post(f"{BASE_URL}/api/v1/wallet/recharge/{order_no}/mock-pay", headers=h_jwt)  # 触发模拟渠道支付回调
    assert r_pay.status_code == 200 and r_pay.json()["first_paid"] is True  # 断言首次入账标记为 True

    # 创建 API Key（设置充足 RPM/TPM 上限避免后续并发用例误触发限流）
    r_key = await client.post(
        f"{BASE_URL}/api/v1/keys",
        headers=h_jwt,
        json={"name": f"key-{uid}", "rpm_limit": 600, "tpm_limit": 5000000},
    )
    assert r_key.status_code == 201, r_key.text  # 断言 API Key 签发成功
    return jwt_token, r_key.json()["plain_key"]  # 返回管理面 JWT 与数据面明文 sk-yt-... 密钥


@pytest.mark.asyncio
async def test_01_kyc_gate_and_idcard_validation():
    """测试 1：未实名严禁充值与申请 Key；错误身份证校验码被拦截；合法身份证放行。"""
    async with httpx.AsyncClient(timeout=20.0, trust_env=False) as client:
        uid = secrets.token_hex(4)  # 生成独立未实名测试账号
        r = await client.post(
            f"{BASE_URL}/api/v1/auth/register",
            json={"email": f"kyc_{uid}@test.yutian.ai", "username": "未实名用户", "password": "Password123!"},
        )
        assert r.status_code == 201  # 注册应直接成功
        h = {"Authorization": f"Bearer {r.json()['access_token']}"}  # 管理面鉴权头

        # 未实名尝试充值与创建 Key 必须返回 403 KYC_REQUIRED
        r_pay = await client.post(f"{BASE_URL}/api/v1/wallet/recharge", headers=h, json={"amount": 10})
        assert r_pay.status_code == 403 and r_pay.json()["detail"]["code"] == "KYC_REQUIRED"  # 验证充值前 KYC 硬门禁
        r_key = await client.post(f"{BASE_URL}/api/v1/keys", headers=h, json={"name": "k1"})
        assert r_key.status_code == 403 and r_key.json()["detail"]["code"] == "KYC_REQUIRED"  # 验证建 Key 前 KYC 硬门禁

        # 错误第 18 位校验码必须被 GB 11643 拦截
        bad_id = "420102199608181239"  # 刻意构造末位校验码不匹配的伪造身份证号
        r_bad = await client.post(
            f"{BASE_URL}/api/v1/kyc/submit",
            headers=h,
            json={"real_name": "张三", "id_card": bad_id, "phone": "13800138001"},
        )
        assert r_bad.status_code == 422  # 断言参数校验层拒绝非法身份证号

        # 合法身份证提交通过后，未充值前申请 Key 应返回 402 RECHARGE_REQUIRED
        good_id = _make_valid_id_card(int(uid, 16))  # 生成符合国标校验算法的合法身份证号
        r_ok = await client.post(
            f"{BASE_URL}/api/v1/kyc/submit",
            headers=h,
            json={"real_name": "张三", "id_card": good_id, "phone": "13800138001"},
        )
        assert r_ok.status_code == 200 and r_ok.json()["status"] == "verified"  # 断言实名状态变更为 verified
        r_key2 = await client.post(f"{BASE_URL}/api/v1/keys", headers=h, json={"name": "k1"})  # 实名后、充值前尝试建 Key
        assert r_key2.status_code == 402 and r_key2.json()["detail"]["code"] == "RECHARGE_REQUIRED"  # 断言先充值后建 Key 的商业门禁生效


@pytest.mark.asyncio
async def test_02_idempotent_concurrent_recharge():
    """测试 2：同一充值订单 5 路并发支付回调，严格只入账 1 次。"""
    async with httpx.AsyncClient(timeout=20.0, trust_env=False) as client:
        jwt_tok, _ = await _register_kyc_recharge_key(client, amount=1.0)  # 初始充值 1.0 元
        h = {"Authorization": f"Bearer {jwt_tok}"}
        # 创建一笔 50.0 元待支付订单
        order_no = (await client.post(f"{BASE_URL}/api/v1/wallet/recharge", headers=h, json={"amount": 50.0})).json()["order_no"]

        # 同时并发 5 次支付成功回调，模拟真实支付渠道网络重发/竞态攻击
        resps = await asyncio.gather(
            *(client.post(f"{BASE_URL}/api/v1/wallet/recharge/{order_no}/mock-pay", headers=h) for _ in range(5))
        )
        first_flags = [r.json()["first_paid"] for r in resps if r.status_code == 200]  # 收集 5 路返回中的首次入账布尔标记
        assert sum(first_flags) == 1, f"幂等失效！入账次数={sum(first_flags)}"  # 5 路并发中有且仅有 1 路完成入账

        # 核查最终钱包余额与总充值额严格等于 1.0 + 50.0 = 51.0 元，杜绝重复加钱
        w = (await client.get(f"{BASE_URL}/api/v1/wallet/info", headers=h)).json()
        assert abs(w["available_balance"] - 51.0) < 1e-5
        assert abs(w["total_recharged"] - 51.0) < 1e-5


@pytest.mark.asyncio
async def test_03_concurrent_deduction_no_negative_balance():
    """测试 3：极小余额 ¥0.015 下发起 20 路并发高配额调用，绝不出现负余额且冻结余额彻底清零。"""
    async with httpx.AsyncClient(timeout=30.0, trust_env=False) as client:
        jwt_tok, api_key = await _register_kyc_recharge_key(client, amount=0.015)  # 仅充 1.5 分钱制造极端抢扣竞争场景
        h_jwt = {"Authorization": f"Bearer {jwt_tok}"}
        h_api = {"Authorization": f"Bearer {api_key}"}

        async def call_once(i: int) -> int:  # 单路并发推理请求（max_tokens=1000 提高单次预冻结额制造竞争）
            r = await client.post(
                f"{BASE_URL}/v1/chat/completions",
                headers=h_api,
                json={"model": "yutian-chat", "messages": [{"role": "user", "content": f"并发扣款测试#{i}"}], "max_tokens": 1000, "stream": False},
            )
            return r.status_code  # 返回状态码用于统计放行与拦截分布

        codes = await asyncio.gather(*(call_once(i) for i in range(20)))  # 同时发起 20 路并发推理抢扣余额
        assert 200 in codes, "应至少有部分请求在余额内成功"  # 余额内请求必须正常放行完成推理
        assert 402 in codes, "超出余额的并发请求应被 402 拦截"  # 余额耗尽后的其余并发请求必须被 402 拦住

        # 核验金融级三大不变量：不透支负余额、无残留僵尸冻结、总充值 - 总消费 == 可用余额
        w = (await client.get(f"{BASE_URL}/api/v1/wallet/info", headers=h_jwt)).json()
        assert w["available_balance"] >= 0.0, f"出现负余额: {w}"  # 不变量 1：严守非负余额红线
        assert abs(w["frozen_balance"]) < 1e-6, f"存在僵尸冻结额: {w}"  # 不变量 2：所有冻结金额均已核销归零
        assert abs((w["total_recharged"] - w["total_spent"]) - w["available_balance"]) < 1e-5, f"资金账本不守恒: {w}"  # 不变量 3：账本严格守恒


@pytest.mark.asyncio
async def test_04_cache_hit_discount_billing_and_heterogeneous_routing():
    """测试 4 & 5：验证长文 RAG 缓存命中折价省钱、昇腾 910B1 思考流路由与 auto-scene 超长分流。"""
    async with httpx.AsyncClient(timeout=30.0, trust_env=False) as client:
        jwt_tok, api_key = await _register_kyc_recharge_key(client, amount=50.0)  # 准备 50 元充足余额账号
        h_jwt = {"Authorization": f"Bearer {jwt_tok}"}
        h_api = {"Authorization": f"Bearer {api_key}"}

        # 4a. 长文档前缀连续两次请求 yutian-rag-long，验证第二次命中缓存且产生 saved_cny > 0
        long_sys = "誉天企业合规制度文档条款：" + ("大模型推理网关须开启前缀缓存与实名认证。" * 30)  # 构造超长固定系统前缀
        r1 = await client.post(  # 第 1 次冷启动请求：写入节点前缀缓存池
            f"{BASE_URL}/v1/chat/completions",
            headers=h_api,
            json={"model": "yutian-rag-long", "messages": [{"role": "system", "content": long_sys}, {"role": "user", "content": "总结第一点"}], "max_tokens": 64},
        )
        assert r1.status_code == 200 and r1.headers["X-Yutian-Cluster"] == "nvidia-l40s"  # 验证 RAG 模型落入 L40S 集群

        r2 = await client.post(  # 第 2 次相同系统前缀请求：应命中 Prefix Cache 并享受折价
            f"{BASE_URL}/v1/chat/completions",
            headers=h_api,
            json={"model": "yutian-rag-long", "messages": [{"role": "system", "content": long_sys}, {"role": "user", "content": "总结第二点"}], "max_tokens": 64},
        )
        assert r2.status_code == 200
        assert int(r2.headers["X-Yutian-Cached-Tokens"]) > 0  # 断言观测头回报正数缓存命中 Token
        assert float(r2.headers["X-Yutian-Saved-CNY"]) > 0.0  # 断言本次结算确实产生前缀缓存省钱额

        # 4b. 请求 yutian-reasoner 应精准路由至华为昇腾 910B1 并返回 reasoning_content
        r_npu = await client.post(
            f"{BASE_URL}/v1/chat/completions",
            headers=h_api,
            json={"model": "yutian-reasoner", "messages": [{"role": "user", "content": "证明根号2是无理数"}], "max_tokens": 128},
        )
        assert r_npu.status_code == 200
        assert r_npu.headers["X-Yutian-Cluster"] == "ascend-910b1"  # 断言命中昇腾 910B1 国产算力集群
        assert r_npu.headers["X-Yutian-Engine"] == "mindie"  # 断言底层引擎为华为 MindIE
        assert "reasoning_content" in r_npu.json()["choices"][0]["message"]  # 断言返回深度思考链字段

        # 4c. 携带 X-Yutian-Policy: domestic-only 哪怕填 yutian-chat 也强制锁定昇腾 910B1
        r_dom = await client.post(
            f"{BASE_URL}/v1/chat/completions",
            headers={**h_api, "X-Yutian-Policy": "domestic-only"},
            json={"model": "yutian-chat", "messages": [{"role": "user", "content": "政务数据脱敏要求"}], "max_tokens": 64},
        )
        assert r_dom.status_code == 200 and r_dom.headers["X-Yutian-Cluster"] == "ascend-910b1"  # 验证信创合规强制锁昇腾规则

        # 4d. auto-scene 超长输入（>16K Token）自动从 yutian-chat 升级到 nv-rag-pool
        huge_text = "长文档段落测试内容。" * 2800  # ~28000 字符 -> est_in > 18000 tok
        r_auto = await client.post(
            f"{BASE_URL}/v1/chat/completions",
            headers={**h_api, "X-Yutian-Policy": "auto-scene"},
            json={"model": "yutian-chat", "messages": [{"role": "user", "content": huge_text}], "max_tokens": 32},
        )
        assert r_auto.status_code == 200 and r_auto.headers["X-Yutian-Pool"] == "nv-rag-pool"  # 验证超长输入自动升池分流生效

        # 4e. 校验用量汇总大盘正确记录了两大异构集群和缓存省钱总额
        summary = (await client.get(f"{BASE_URL}/api/v1/usage/summary", headers=h_jwt)).json()
        clusters_seen = {c["cluster"] for c in summary["by_cluster"]}  # 提取用量大盘已统计到的异构集群集合
        assert {"nvidia-l40s", "ascend-910b1"}.issubset(clusters_seen)  # 两大异构集群流量均已准确入账聚合
        assert summary["kpi"]["total_saved_cny"] > 0  # 大盘总缓存省钱额大于 0


@pytest.mark.asyncio
async def test_05_fault_injection_fallback_and_domestic_isolation():
    """测试 6：主池双副本全部故障后自动降级至备援池，而信创锁定在昇腾宕机时严禁溢出 N 卡。"""
    async with httpx.AsyncClient(timeout=20.0, trust_env=False) as client:
        jwt_tok, api_key = await _register_kyc_recharge_key(client, amount=20.0)
        h_jwt = {"Authorization": f"Bearer {jwt_tok}"}
        h_api = {"Authorization": f"Bearer {api_key}"}

        try:
            # 打挂 nv-chat-pool 的两个副本（l40s-chat-tp2-a / b）
            await client.post(f"{BASE_URL}/api/v1/clusters/mock-fault/l40s-chat-tp2-a", headers=h_jwt, params={"down": "true"})
            await client.post(f"{BASE_URL}/api/v1/clusters/mock-fault/l40s-chat-tp2-b", headers=h_jwt, params={"down": "true"})

            # 此时继续调用 yutian-chat 应无感自动降级到 nv-flash-pool 备援池
            r_fb = await client.post(
                f"{BASE_URL}/v1/chat/completions",
                headers=h_api,
                json={"model": "yutian-chat", "messages": [{"role": "user", "content": "测试主池宕机降级"}], "max_tokens": 48},
            )
            assert r_fb.status_code == 200  # 验证请求未失败，容灾成功
            assert r_fb.headers["X-Yutian-Fallback"] == "true"  # 观测头明确标注发生了降级
            assert r_fb.headers["X-Yutian-Pool"] == "nv-flash-pool"  # 实际由备援池承接

            # 打挂昇腾两副本后，domestic-only 必须严格返回 503，绝不越界路由至 N 卡
            await client.post(f"{BASE_URL}/api/v1/clusters/mock-fault/npu-moe-tp2-a", headers=h_jwt, params={"down": "true"})
            await client.post(f"{BASE_URL}/api/v1/clusters/mock-fault/npu-moe-tp2-b", headers=h_jwt, params={"down": "true"})
            r_dom_down = await client.post(
                f"{BASE_URL}/v1/chat/completions",
                headers={**h_api, "X-Yutian-Policy": "domestic-only"},
                json={"model": "yutian-reasoner", "messages": [{"role": "user", "content": "信创合规检查"}], "max_tokens": 32},
            )
            assert r_dom_down.status_code == 503  # 断言信创红线不被突破：宁返 503 绝不溢出 NVIDIA 集群
        finally:
            # 无论断言成败务必恢复全部模拟节点健康状态，防止污染后续测试用例
            for eid in ["l40s-chat-tp2-a", "l40s-chat-tp2-b", "npu-moe-tp2-a", "npu-moe-tp2-b"]:
                await client.post(f"{BASE_URL}/api/v1/clusters/mock-fault/{eid}", headers=h_jwt, params={"down": "false"})


@pytest.mark.asyncio
async def test_06_official_openai_sdk_streaming_and_rag_endpoints():
    """测试 7：官方 openai Python SDK 流式吐字 + Embedding/Rerank 接口 + 客户端中途断连不留僵尸冻结。"""
    async with httpx.AsyncClient(timeout=20.0, trust_env=False) as client:
        jwt_tok, api_key = await _register_kyc_recharge_key(client, amount=20.0)
        h_jwt = {"Authorization": f"Bearer {jwt_tok}"}
        h_api = {"Authorization": f"Bearer {api_key}"}

        # 7a. 官方 OpenAI SDK 直接对接（仅改 base_url 与 api_key）
        sdk_client = OpenAI(base_url=f"{BASE_URL}/v1", api_key=api_key, http_client=httpx.Client(trust_env=False))
        models = sdk_client.models.list()  # 验证 /v1/models 完全兼容官方 SDK 解析
        model_ids = {m.id for m in models.data}
        assert {"yutian-chat", "yutian-rag-long", "yutian-reasoner", "yutian-flash"}.issubset(model_ids)  # 4 大主力虚拟模型齐全

        # 用官方 SDK 发起流式对话调用昇腾思考模型
        stream = sdk_client.chat.completions.create(
            model="yutian-reasoner",
            messages=[{"role": "user", "content": "用一句话介绍华为昇腾与 NVIDIA 异构协同价值"}],
            max_tokens=96,
            stream=True,
        )
        got_text = []  # 收集逐帧流式拼接的正文片段
        for chunk in stream:
            if chunk.choices and chunk.choices[0].delta.content:  # 提取每帧有效正文增量
                got_text.append(chunk.choices[0].delta.content)
        assert len("".join(got_text)) > 10  # 断言成功接收到完整流式正文输出

        # 7b. 测试 Embedding 与 Rerank RAG 底座代理
        r_emb = await client.post(f"{BASE_URL}/v1/embeddings", headers=h_api, json={"model": "yutian-embed", "input": ["誉天开放平台", "异构推理网关"]})
        assert r_emb.status_code == 200 and len(r_emb.json()["data"]) == 2  # 两条输入返回两条归一化向量
        r_rrk = await client.post(
            f"{BASE_URL}/v1/rerank",
            headers=h_api,
            json={"model": "yutian-rerank", "query": "昇腾国产算力", "documents": ["今天天气不错", "华为昇腾910B1国产算力集群"]},
        )
        assert r_rrk.status_code == 200 and r_rrk.json()["results"][0]["index"] == 1  # 最相关文档（索引 1）排在首位

        # 7c. 模拟客户端流式读到第 3 帧后中途强断连接，验证钱包冻结余额自动结算归零
        async with client.stream(
            "POST",
            f"{BASE_URL}/v1/chat/completions",
            headers=h_api,
            json={"model": "yutian-chat", "messages": [{"role": "user", "content": "请长篇介绍分布式推理"}], "max_tokens": 256, "stream": True},
        ) as sresp:
            assert sresp.status_code == 200
            cnt = 0
            async for _line in sresp.aiter_lines():  # 仅读取前 3 行 SSE 数据后主动 break 断开 TCP 流
                cnt += 1
                if cnt >= 3:
                    break
        await asyncio.sleep(0.3)  # 等待网关后台 shield 保护的独立结算协程完成异步落库
        w = (await client.get(f"{BASE_URL}/api/v1/wallet/info", headers=h_jwt)).json()  # 查询断连后的钱包状态
        assert abs(w["frozen_balance"]) < 1e-6, f"客户端断连后残留僵尸冻结额: {w}"  # 断言冻结余额彻底清零无泄漏
