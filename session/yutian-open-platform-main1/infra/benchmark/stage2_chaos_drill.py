"""誉天开放平台（阶段 2 — 混沌工程与容灾演练探针脚本）：
配合外层故障注入动作（停单副本、停全池、拔跨集群隧道、一键自愈）执行精准流量探测、
路由响应头核验与复式资金账本零误差校验。

支持探测阶段（--phase）：
  - init               : 创建专用演练账号与 Key 并保存上下文 JSON
  - single_replica     : 验证单副本宕机后双活池无感切流至存活副本（X-Yutian-Fallback=false）
  - nv_pool_fallback   : 验证 nv-chat-pool 全离线后自动跨池降级至 nv-flash-pool（X-Yutian-Fallback=true）
  - ascend_net_cut     : 验证掐断跨集群 SSH 隧道后：default 跨集群降级到 N 卡，domestic-only 严守 503 红线
  - recovery           : 验证全部节点与隧道拉起后 8/8 自动自愈回流且账本严格守恒

保存路径：section_2_finall_project/infra/benchmark/stage2_chaos_drill.py
"""
import argparse  # 解析命令行探针阶段、网关地址与上下文文件路径
import json  # 读写演练状态与最终归档 JSON
import os  # 确保目录存在
import secrets  # 生成独立账号与防缓存随机后缀
import time  # 计时与等待探活周期
from collections import Counter  # 统计命中副本分布

import httpx  # 同步/异步 HTTP 客户端（禁用代理直连本地网关）


def make_valid_id_card(seed: int) -> str:
    """按 GB 11643-1999 生成合法测试身份证号。"""
    weights = [7, 9, 10, 5, 8, 4, 2, 1, 6, 3, 7, 9, 10, 5, 8, 4, 2]
    codes = "10X98765432"
    seq = f"{(seed % 899) + 100:03d}"
    body = f"42010219960818{seq}"
    chk = codes[sum(int(body[i]) * weights[i] for i in range(17)) % 11]
    return body + chk


def force_probe(client: httpx.Client, base_url: str, jwt: str) -> dict:
    """触发连续 2 次主动探活，使已宕机节点立刻满足连续失败 >= 2 的熔断条件并刷新健康表。"""
    st = {}
    h_jwt = {"Authorization": f"Bearer {jwt}"}
    for _ in range(2):
        r = client.post(f"{base_url}/api/v1/clusters/probe", headers=h_jwt)
        r.raise_for_status()
        st = r.json()
        time.sleep(0.3)
    return st


def check_wallet(client: httpx.Client, base_url: str, jwt: str) -> dict:
    """核查复式资金账本非负、零僵尸冻结且收支守恒。"""
    w = client.get(f"{base_url}/api/v1/wallet/info", headers={"Authorization": f"Bearer {jwt}"}).json()
    avail = float(w["available_balance"])
    frozen = float(w["frozen_balance"])
    recharged = float(w["total_recharged"])
    spent = float(w["total_spent"])
    diff = abs((recharged - spent) - (avail + frozen))
    assert avail >= -1e-6 and abs(frozen) < 1e-5 and diff < 1e-4, f"账本异常: {w}"
    return {
        "available_balance": round(avail, 6),
        "frozen_balance": round(frozen, 6),
        "total_recharged": round(recharged, 6),
        "total_spent": round(spent, 6),
        "conservation_diff": round(diff, 8),
    }


def load_state(path: str) -> dict:
    """读取演练状态上下文文件。"""
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    return {"phases": {}}


def save_state(path: str, data: dict) -> None:
    """保存演练状态与阶段证据 JSON（保存时脱敏 JWT/API Key 副本用于归档）。"""
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)


def main() -> None:
    parser = argparse.ArgumentParser(description="誉天开放平台阶段 2：真实 12 卡混沌容灾演练探针")
    parser.add_argument("--base-url", default="http://127.0.0.1:9001", help="平台网关地址")
    parser.add_argument("--phase", required=True, choices=["init", "single_replica", "nv_pool_fallback", "ascend_net_cut", "recovery"])
    parser.add_argument("--state", default="/tmp/yutian_chaos_state.json", help="演练状态临时文件（含运行期临时凭据）")
    parser.add_argument("--out", default="infra/benchmark/results/stage2/2_chaos_drill.json", help="脱敏后的最终归档报告路径")
    args = parser.parse_args()

    base = args.base_url.rstrip("/")
    state = load_state(args.state)

    with httpx.Client(timeout=120.0, trust_env=False) as client:
        if args.phase == "init":
            uid = secrets.token_hex(4)
            r_reg = client.post(
                f"{base}/api/v1/auth/register",
                json={"email": f"chaos_{uid}@yutian.ai", "username": f"容灾演练_{uid}", "password": "Password123!"},
            )
            assert r_reg.status_code == 201, r_reg.text
            jwt = r_reg.json()["access_token"]
            h_jwt = {"Authorization": f"Bearer {jwt}"}
            r_kyc = client.post(
                f"{base}/api/v1/kyc/submit",
                headers=h_jwt,
                json={"real_name": "容灾演练员", "id_card": make_valid_id_card(int(uid, 16)), "phone": "13900139000"},
            )
            assert r_kyc.status_code == 200
            ord_no = client.post(f"{base}/api/v1/wallet/recharge", headers=h_jwt, json={"amount": 50.0}).json()["order_no"]
            client.post(f"{base}/api/v1/wallet/recharge/{ord_no}/mock-pay", headers=h_jwt).raise_for_status()
            api_key = client.post(
                f"{base}/api/v1/keys",
                headers=h_jwt,
                json={"name": f"chaos-{uid}", "rpm_limit": 500, "tpm_limit": 10_000_000},
            ).json()["plain_key"]
            st = force_probe(client, base, jwt)
            healthy = sum(p["healthy_count"] for p in st["pools"])
            total = sum(p["total_count"] for p in st["pools"])
            assert healthy == 8 and total == 8, f"演练前基线未全绿: {healthy}/{total}"
            state["jwt"] = jwt
            state["api_key"] = api_key
            state["phases"]["init"] = {"baseline_healthy": f"{healthy}/{total}", "wallet": check_wallet(client, base, jwt)}
            save_state(args.state, state)
            print(f"[PASS init] 容灾演练账号就绪，基线健康度 {healthy}/{total}")
            return

        jwt = state["jwt"]
        h_api = {"Authorization": f"Bearer {state['api_key']}"}

        if args.phase == "single_replica":
            st = force_probe(client, base, jwt)
            ep_map = {ep["id"]: ep["healthy"] for p in st["pools"] for ep in p["endpoints"]}
            assert ep_map["l40s-chat-tp2-a"] is True and ep_map["l40s-chat-tp2-b"] is False, ep_map
            assert ep_map["npu-moe-tp2-a"] is True and ep_map["npu-moe-tp2-b"] is False, ep_map

            # 分别向 yutian-chat 与 yutian-reasoner 发送 4 次不同前缀请求，必须 100% 切流至存活的副本 A 且不降级
            nv_hits = Counter()
            npu_hits = Counter()
            for i in range(4):
                r_nv = client.post(
                    f"{base}/v1/chat/completions",
                    headers=h_api,
                    json={
                        "model": "yutian-chat",
                        "messages": [{"role": "user", "content": f"N卡单副本切流演练 #{i}-{secrets.token_hex(2)}，回复OK"}],
                        "max_tokens": 16,
                        "chat_template_kwargs": {"enable_thinking": False},
                    },
                )
                assert r_nv.status_code == 200 and r_nv.headers["X-Yutian-Fallback"] == "false", r_nv.text
                nv_hits[r_nv.headers["X-Yutian-Endpoint"]] += 1

                r_npu = client.post(
                    f"{base}/v1/chat/completions",
                    headers={**h_api, "X-Yutian-Policy": "domestic-only"},
                    json={
                        "model": "yutian-reasoner",
                        "messages": [{"role": "user", "content": f"昇腾单副本切流演练 #{i}-{secrets.token_hex(2)}，回复OK"}],
                        "max_tokens": 24,
                    },
                )
                assert r_npu.status_code == 200 and r_npu.headers["X-Yutian-Fallback"] == "false", r_npu.text
                npu_hits[r_npu.headers["X-Yutian-Endpoint"]] += 1

            assert list(nv_hits.keys()) == ["l40s-chat-tp2-a"] and nv_hits["l40s-chat-tp2-a"] == 4
            assert list(npu_hits.keys()) == ["npu-moe-tp2-a"] and npu_hits["npu-moe-tp2-a"] == 4
            w = check_wallet(client, base, jwt)
            state["phases"]["single_replica"] = {
                "endpoint_health": ep_map,
                "nv_chat_hits": dict(nv_hits),
                "ascend_reasoner_hits": dict(npu_hits),
                "fallback_triggered": False,
                "wallet": w,
            }
            save_state(args.state, state)
            print(f"[PASS single_replica] 双活单副本宕机零中断切流: nv={dict(nv_hits)}, npu={dict(npu_hits)}")

        elif args.phase == "nv_pool_fallback":
            st = force_probe(client, base, jwt)
            ep_map = {ep["id"]: ep["healthy"] for p in st["pools"] for ep in p["endpoints"]}
            assert ep_map["l40s-chat-tp2-a"] is False and ep_map["l40s-chat-tp2-b"] is False, ep_map
            assert ep_map["l40s-flash-1p"] is True, ep_map

            # 请求 yutian-chat，必须自动跨池降级至 nv-flash-pool (l40s-flash-1p) 并标注 X-Yutian-Fallback=true
            r_fb = client.post(
                f"{base}/v1/chat/completions",
                headers=h_api,
                json={
                    "model": "yutian-chat",
                    "messages": [{"role": "user", "content": "主池全宕机跨池降级演练，请简短回复已收到。"}],
                    "max_tokens": 32,
                    "chat_template_kwargs": {"enable_thinking": False},
                },
            )
            assert r_fb.status_code == 200, r_fb.text
            assert r_fb.headers["X-Yutian-Fallback"] == "true"
            assert r_fb.headers["X-Yutian-Pool"] == "nv-flash-pool"
            assert r_fb.headers["X-Yutian-Endpoint"] == "l40s-flash-1p"
            w = check_wallet(client, base, jwt)
            state["phases"]["nv_pool_fallback"] = {
                "requested_model": "yutian-chat",
                "routed_pool": r_fb.headers["X-Yutian-Pool"],
                "routed_endpoint": r_fb.headers["X-Yutian-Endpoint"],
                "x_yutian_fallback": r_fb.headers["X-Yutian-Fallback"],
                "cost_cny": float(r_fb.headers["X-Yutian-Cost-CNY"]),
                "wallet": w,
            }
            save_state(args.state, state)
            print(f"[PASS nv_pool_fallback] nv-chat-pool 全离线 -> 自动降级至 {r_fb.headers['X-Yutian-Pool']} ({r_fb.headers['X-Yutian-Endpoint']}), Fallback=true")

        elif args.phase == "ascend_net_cut":
            st = force_probe(client, base, jwt)
            ep_map = {ep["id"]: ep["healthy"] for p in st["pools"] for ep in p["endpoints"]}
            assert ep_map["npu-moe-tp2-a"] is False and ep_map["npu-moe-tp2-b"] is False, ep_map

            # 1. 普通模式（default）请求 yutian-reasoner：允许跨集群降级至 NVIDIA nv-chat-pool 保业务不中断
            r_def = client.post(
                f"{base}/v1/chat/completions",
                headers=h_api,
                json={
                    "model": "yutian-reasoner",
                    "messages": [{"role": "user", "content": "昇腾断链普通模式跨集群降级测试，简短回答OK。"}],
                    "max_tokens": 32,
                    "chat_template_kwargs": {"enable_thinking": False},
                },
            )
            assert r_def.status_code == 200, r_def.text
            assert r_def.headers["X-Yutian-Fallback"] == "true"
            assert r_def.headers["X-Yutian-Cluster"] == "nvidia-l40s"
            assert r_def.headers["X-Yutian-Pool"] == "nv-chat-pool"

            # 2. 信创合规模式（domestic-only）请求 yutian-reasoner：必须严格返回 HTTP 503，绝不溢出到 N 卡，且零扣款
            w_before = check_wallet(client, base, jwt)
            r_dom = client.post(
                f"{base}/v1/chat/completions",
                headers={**h_api, "X-Yutian-Policy": "domestic-only"},
                json={
                    "model": "yutian-reasoner",
                    "messages": [{"role": "user", "content": "信创合规断链红线验证"}],
                    "max_tokens": 32,
                },
            )
            assert r_dom.status_code == 503, f"信创红线被突破！status={r_dom.status_code} body={r_dom.text}"
            w_after = check_wallet(client, base, jwt)
            assert abs(w_after["total_spent"] - w_before["total_spent"]) < 1e-6, "503 拒服不应扣费！"

            state["phases"]["ascend_net_cut"] = {
                "endpoint_health": ep_map,
                "default_cross_cluster_fallback": {
                    "status_code": r_def.status_code,
                    "routed_cluster": r_def.headers["X-Yutian-Cluster"],
                    "routed_pool": r_def.headers["X-Yutian-Pool"],
                    "routed_endpoint": r_def.headers["X-Yutian-Endpoint"],
                    "x_yutian_fallback": r_def.headers["X-Yutian-Fallback"],
                },
                "domestic_only_strict_reject": {
                    "status_code": r_dom.status_code,
                    "detail": r_dom.json().get("detail"),
                    "zero_charge_verified": True,
                },
                "wallet": w_after,
            }
            save_state(args.state, state)
            print(f"[PASS ascend_net_cut] 拔网线演练：default 跨集群降级至 {r_def.headers['X-Yutian-Cluster']}/{r_def.headers['X-Yutian-Pool']}，domestic-only 严守 503 零扣费！")

        elif args.phase == "recovery":
            st = force_probe(client, base, jwt)
            healthy = sum(p["healthy_count"] for p in st["pools"])
            total = sum(p["total_count"] for p in st["pools"])
            assert healthy == 8 and total == 8, f"自愈后未恢复 8/8: {healthy}/{total}"

            # 分别发请求验证 yutian-chat 与 yutian-reasoner 均自动回流各自原主池且 Fallback=false
            r_nv = client.post(
                f"{base}/v1/chat/completions",
                headers=h_api,
                json={"model": "yutian-chat", "messages": [{"role": "user", "content": "自愈回流测试"}], "max_tokens": 16, "chat_template_kwargs": {"enable_thinking": False}},
            )
            r_npu = client.post(
                f"{base}/v1/chat/completions",
                headers={**h_api, "X-Yutian-Policy": "domestic-only"},
                json={"model": "yutian-reasoner", "messages": [{"role": "user", "content": "昇腾自愈回流测试"}], "max_tokens": 24},
            )
            assert r_nv.status_code == 200 and r_nv.headers["X-Yutian-Cluster"] == "nvidia-l40s" and r_nv.headers["X-Yutian-Fallback"] == "false"
            assert r_npu.status_code == 200 and r_npu.headers["X-Yutian-Cluster"] == "ascend-910b1" and r_npu.headers["X-Yutian-Fallback"] == "false"
            w = check_wallet(client, base, jwt)
            state["phases"]["recovery"] = {
                "recovered_healthy": f"{healthy}/{total}",
                "nv_back_to_primary": {"pool": r_nv.headers["X-Yutian-Pool"], "endpoint": r_nv.headers["X-Yutian-Endpoint"], "fallback": r_nv.headers["X-Yutian-Fallback"]},
                "ascend_back_to_primary": {"pool": r_npu.headers["X-Yutian-Pool"], "endpoint": r_npu.headers["X-Yutian-Endpoint"], "fallback": r_npu.headers["X-Yutian-Fallback"]},
                "wallet": w,
            }
            save_state(args.state, state)

            # 导出脱敏归档报告（严禁包含临时 jwt 与 api_key）
            clean_report = {"phases": state["phases"]}
            save_state(args.out, clean_report)
            print(f"[PASS recovery] 全部 8/8 节点自愈回流，账本误差={w['conservation_diff']}，脱敏报告已归档至 {args.out}")


if __name__ == "__main__":
    main()
