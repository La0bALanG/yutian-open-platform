"""誉天开放平台（阶段一 Infra）：12 卡异构集群（8×L40S + 4×昇腾 910B1）显存、KV 并发与定价账本。
保存路径：section_2_finall_project/infra/capacity_planner.py
运行命令：python infra/capacity_planner.py
"""
from dataclasses import dataclass  # 定义结构化的推理池与模型规划条目
import unicodedata  # 按终端等宽显示宽度对齐含中文字符的表格列


@dataclass(frozen=True)  # 设为不可变数据类，防止核算期间被意外改写
class PoolPlan:
    """单个异构推理池的硬件配置、模型规格与成本估算参数。"""
    pool_name: str  # 推理池标识名
    virtual_model: str  # 平台对外暴露的虚拟模型 ID
    hw_desc: str  # 物理卡型与并行拓扑说明
    cards: int  # 占用的加速卡数量
    vram_per_card_gb: float  # 单卡显存容量（GB）
    bw_per_card_gbs: float  # 单卡峰值显存带宽（GB/s）
    total_params_b: float  # 模型总参数量（十亿 B）
    active_params_b: float  # 单 Token 激活参数量（B，MoE 远小于总参数）
    bytes_per_param: float  # 权重单参数字节数（BF16=2.0, FP8/W8A8=1.0）
    kv_bytes_per_tok: int  # 单 Token KV 缓存字节数（考虑 GQA 与 3:1 混合注意力）
    hourly_cost_per_card_cny: float  # 单卡云主机小时参考租金（元/卡·小时）
    est_goodput_out_tps: float  # 按工程经验估算的稳态总输出吞吐（Token/s）


# 定义 8×L40S + 4×昇腾 910B1（共 12 卡）的完整推理池编排计划
# 注：Qwen3.8-27B 为 64 层 3:1 线性混合注意力（仅 16 层 Full Attention, 实测 Hkv=4, dh=256），
#     单 Token BF16 KV = 2 * 16 * 4 * 256 * 2 = 65,536 B（FP8 KV 可再减半至 32,768 B）；
#     Qwen3-30B-A3B 为 48 层 GQA（Hkv=4, dh=128），单 Token BF16 KV = 2 * 48 * 4 * 128 * 2 = 98,304 B。
POOL_PLANS = [
    PoolPlan(
        pool_name="nv-chat-pool (2×TP2)",
        virtual_model="yutian-chat",
        hw_desc="4×L40S (2组TP=2, vLLM)",
        cards=4,
        vram_per_card_gb=45.0,
        bw_per_card_gbs=864.0,
        total_params_b=28.5,  # 阶段 1B 实测 TP=2 单卡权重 14.28 GiB，单组合计 28.56 GiB
        active_params_b=28.5,
        bytes_per_param=1.0,
        kv_bytes_per_tok=65536,  # 16 层 Full Attention BF16 KV
        hourly_cost_per_card_cny=14.0,
        est_goodput_out_tps=1844.0,  # 阶段 1B 实测单组 TP=2 C=32 达 921.9 t/s（ITL<80ms），双副本 1844 t/s
    ),
    PoolPlan(
        pool_name="nv-rag-pool (1×TP2)",
        virtual_model="yutian-rag-long",
        hw_desc="2×L40S (TP=2, SGLang Radix)",
        cards=2,
        vram_per_card_gb=45.0,
        bw_per_card_gbs=864.0,
        total_params_b=28.5,
        active_params_b=28.5,
        bytes_per_param=1.0,
        kv_bytes_per_tok=65536,
        hourly_cost_per_card_cny=14.0,
        est_goodput_out_tps=654.0,  # 阶段 1B 实测 SGLang 受 Mamba 槽位限并发 30 稳态峰值 653.9 t/s
    ),
    PoolPlan(
        pool_name="nv-rag-aux (混部1卡)",
        virtual_model="yutian-embed/rerank",
        hw_desc="1×L40S (0.44+0.44显存隔离)",
        cards=1,
        vram_per_card_gb=45.0,  # 实测 L40S 可用显存 46,068 MiB ≈ 45.0 GiB
        bw_per_card_gbs=864.0,
        total_params_b=15.0,  # Qwen3-Embedding-8B(14.1GiB) + Reranker-8B(14.9GiB) BF16 ≈ 29~30 GB
        active_params_b=15.0,
        bytes_per_param=2.0,
        kv_bytes_per_tok=0,  # 判别/向量化模型无需自回归 KV 缓存
        hourly_cost_per_card_cny=14.0,
        est_goodput_out_tps=25000.0,  # 实测混合 100 路 Embed(90.7 r/s)+Rerank(239.1 r/s) 等效编码吞吐
    ),
    PoolPlan(
        pool_name="nv-flash-pool (1卡)",
        virtual_model="yutian-flash",
        hw_desc="1×L40S (TP=1, vLLM FP8)",
        cards=1,
        vram_per_card_gb=45.0,
        bw_per_card_gbs=864.0,
        total_params_b=8.19,
        active_params_b=8.19,
        bytes_per_param=1.0,
        kv_bytes_per_tok=147456,  # Qwen3-8B 36 层 GQA BF16 KV
        hourly_cost_per_card_cny=14.0,
        est_goodput_out_tps=3500.0,  # 阶段 1A 真机实测 C=64 达 3,526~3,864 t/s、C=96 达 3,540 t/s
    ),
    PoolPlan(
        pool_name="ascend-moe (2×TP2 BF16)",
        virtual_model="yutian-reasoner",
        hw_desc="4×910B1 (2组TP=2, MindIE)",
        cards=4,
        vram_per_card_gb=64.0,
        bw_per_card_gbs=1600.0,
        total_params_b=30.5,
        active_params_b=3.3,  # MoE 单步仅激活 3.3B 参数，带宽极省
        bytes_per_param=2.0,  # 阶段 1C 实测 BF16 权重 29.21 GB/卡（约 58.4 GB / 组）
        kv_bytes_per_tok=98304,  # 48 层 GQA(Hkv=4, dh=128) BF16 KV
        hourly_cost_per_card_cny=16.0,
        est_goodput_out_tps=3112.0,  # 阶段 1C 实测 2×TP=2 C=128 整机 3,112.4 t/s（ITL P99 67.78ms < 80ms）
    ),
    PoolPlan(
        pool_name="ascend-moe (2×TP2 W8A8)",
        virtual_model="yutian-reasoner(量化对照)",
        hw_desc="4×910B1 (2组TP=2, MindIE W8A8)",
        cards=4,
        vram_per_card_gb=64.0,
        bw_per_card_gbs=1600.0,
        total_params_b=30.5,
        active_params_b=3.3,
        bytes_per_param=1.0,  # 阶段 1C 实测 msModelSlim W8A8_DYNAMIC 权重 15.67 GB/卡（KV 扩容 +87%）
        kv_bytes_per_tok=98304,
        hourly_cost_per_card_cny=16.0,
        est_goodput_out_tps=2973.0,  # 阶段 1C 实测 2×TP=2 W8A8 C=128 整机 2,973.3 t/s，24 题质量 23/24(95.8%)
    ),
]


def display_width(text: str) -> int:
    """按终端等宽显示宽度统计字符串列宽（全角汉字计 2，半角计 1）。"""
    return sum(2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1 for ch in text)


def pad_l(text: str, width: int) -> str:
    """按显示宽度左对齐补右侧空格。"""
    return text + " " * max(0, width - display_width(text))


def pad_r(text: str, width: int) -> str:
    """按显示宽度右对齐补左侧空格。"""
    return " " * max(0, width - display_width(text)) + text


def main() -> None:
    """打印 12 卡异构推理池的显存容量账本与每百万 Token 硬件成本/建议挂牌价核算表。"""
    print("=" * 116)
    print("一、誉天开放平台 12 卡（8×L40S + 4×昇腾 910B1）显存分配与 KV 并发容量账本")
    print("=" * 116)
    print(
        f"{pad_l('推理池', 25)} | {pad_l('硬件与引擎拓扑', 30)} | "
        f"{pad_r('单组权重', 9)} | {pad_r('单组KV池', 9)} | {pad_r('32K并发', 8)} | {pad_r('理论TPOT', 9)}"
    )
    print("-" * 116)

    for p in POOL_PLANS:
        # 2×TP2 双活池每组占 2 张卡，其余池按自身卡数核算单组显存
        replicas = 2 if "2×TP2" in p.pool_name else 1
        cards_per_rep = p.cards // replicas
        weight_gb = p.total_params_b * p.bytes_per_param  # 单组静态权重体积（GB）
        active_gb = p.active_params_b * p.bytes_per_param  # 单步 Decode 激活权重体积（GB）
        usable_gb = cards_per_rep * p.vram_per_card_gb * 0.85  # 预留 15% 运行时与激活缓冲
        kv_gb = max(0.0, usable_gb - weight_gb)  # 单组可用 KV 显存池（GB）
        if p.kv_bytes_per_tok > 0:
            kv_32k_gb = (p.kv_bytes_per_tok * 32768) / (1024 ** 3)  # 单条 32K 上下文 KV 体积（GiB）
            conc_32k = int(kv_gb / kv_32k_gb) * replicas  # 整池聚合可驻留 32K 并发条数
            tpot_ideal_ms = (active_gb / (cards_per_rep * p.bw_per_card_gbs)) * 1000.0  # 纯带宽理论下界
            conc_str = f"{conc_32k:>6d}条"
            tpot_str = f"{tpot_ideal_ms:>6.2f}ms"
        else:
            conc_str = "   N/A  "
            tpot_str = "   N/A   "
        print(
            f"{pad_l(p.pool_name, 25)} | {pad_l(p.hw_desc, 30)} | "
            f"{weight_gb:>6.1f} GB | {kv_gb:>6.1f} GB | {conc_str} | {tpot_str}"
        )

    print("\n" + "=" * 116)
    print("二、硬件成本反算与 API 挂牌价建议（按 40% 平均机房利用率 + 45% 目标毛利率测算）")
    print("=" * 116)
    print(
        f"{pad_l('对外虚拟模型', 24)} | {pad_r('卡数', 4)} | {pad_r('小时租金', 9)} | "
        f"{pad_r('有效吞吐', 10)} | {pad_r('硬件成本/M', 10)} | {pad_r('建议输出价/M', 12)} | {pad_r('缓存命中价/M', 12)}"
    )
    print("-" * 116)

    util_ratio = 0.40  # 生产全天波峰波谷综合平均算力利用率取 40%
    margin = 0.45  # 目标毛利率 45%，覆盖网关带宽、研发与空载冗余
    for p in POOL_PLANS:
        hourly_cny = p.cards * p.hourly_cost_per_card_cny  # 该池每小时硬件成本（元）
        eff_tps = p.est_goodput_out_tps * util_ratio  # 折算全天有效产出吞吐（Token/s）
        tokens_per_hour_m = (eff_tps * 3600.0) / 1e6  # 每小时产出百万 Token 数
        cost_per_m = hourly_cny / max(1e-6, tokens_per_hour_m)  # 每百万输出 Token 硬件成本（元）
        suggest_out = cost_per_m / (1.0 - margin)  # 建议对外输出挂牌价（元/M）
        suggest_hit = suggest_out * 0.08  # 前缀缓存命中折价（约输出价 8% / 输入价 1/4）
        print(
            f"{pad_l(p.virtual_model, 24)} | {p.cards:>4d} | ¥{hourly_cny:>7.1f} | "
            f"{eff_tps:>7.0f}t/s | ¥{cost_per_m:>8.2f} | ¥{suggest_out:>10.2f} | ¥{suggest_hit:>10.2f}"
        )

    print("\n说明：以上为阶段 0 理论规划基线；在阶段 1A/1B/1C 分批实机压测后，将用真实 Goodput 自动回填 gen_manifest.py。")


if __name__ == "__main__":  # 脚本独立入口
    main()  # 运行 12 卡异构容量与成本账本
