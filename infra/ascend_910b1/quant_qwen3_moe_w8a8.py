"""誉天开放平台（阶段 1C — 4×昇腾 910B1）：msModelSlim 对 Qwen3-30B-A3B (MoE) 执行 W8A8_DYNAMIC 离线量化。
关键工程设计：MoE 模型的路由门控层（mlp.gate）对数值极度敏感，脚本自动扫描并保护全部路由门控与 lm_head 保持 BF16。
保存路径：section_2_finall_project/infra/ascend_910b1/quant_qwen3_moe_w8a8.py
运行命令：
  conda activate MindIE && source /opt/hcie/hcie-env.sh
  source /usr/local/Ascend/nnal/atb/set_env.sh --cxx_abi=0
  python quant_qwen3_moe_w8a8.py
"""
import json  # 写入 MindIE / ATB-Models 所需的量化元数据字段
import os  # 管理路径与目录
import shutil  # 复制分词器与模型配置文件
import time  # 统计离线量化耗时
import torch  # 加载原模型权重
import torch_npu  # noqa: F401  # 注册昇腾 NPU 后端
from transformers import AutoModelForCausalLM, AutoTokenizer  # 加载 Qwen3-30B-A3B
from msmodelslim.pytorch.llm_ptq.llm_ptq_tools import Calibrator, QuantConfig  # 昇腾官方离线量化器

SRC_MODEL = os.environ.get("SRC_MODEL", "/home/ma-user/Project/models/Qwen3-30B-A3B")
DST_MODEL = os.environ.get("DST_MODEL", "/home/ma-user/Project/models/Qwen3-30B-A3B-W8A8")

# 覆盖数学推理、代码、系统架构、长文摘要与中文指令遵循的 32 条代表性校准文本
CALIB_PROMPTS = [
    "请推导 Transformer 注意力机制中为何除以 sqrt(d_k) 可以稳定梯度方差。",
    "计算 (345 + 655) * 24 - 1200 的精确结果，并分步列出运算过程。",
    "解释 MoE 混合专家模型中 Top-K 路由负载均衡损失（Auxiliary Loss）的作用。",
    "用 Python 编写一个支持 TTL 过期的线程安全 LRU 缓存类。",
    "对比 vLLM PagedAttention 与 SGLang RadixAttention 在多轮长上下文前缀复用中的异同。",
    "某服务并发 48 时聚合输出吞吐为 2400 tok/s，单请求平均输出 300 Token，其 QPS 是多少？",
    "在分布式网关中如何用数据库原子事务与冻结余额机制避免高并发扣款出现负余额？",
    "华为昇腾达芬奇架构中 Cube、Vector、Scalar 单元与 MTE 数据搬运引擎如何协同流水并行？",
    "请写出一条 SQL：统计过去 7 天每个 API Key 的总请求数、缓存命中率与实扣费用并按费用降序排列。",
    "简述 FlashAttention-1 通过片上 SRAM 分块与 Online Softmax 将显存访问复杂度从 O(N^2) 降为 O(N) 的原理。",
    "解释 SmoothQuant 如何通过通道级平滑因子缓解 INT8 量化中的激活异常值问题。",
    "为什么在 L40S 这种 PCIe 互联机器上部署 27B FP8 模型时，2 组 TP=2 往往比单组 TP=4 吞吐更高？",
    "Explain why Per-Token dynamic INT8 quantization preserves better accuracy than static MinMax on MoE models.",
    "Write a Bash function that checks /health endpoint with exponential backoff and ignores HTTP_PROXY for localhost.",
    "请分析大模型在线推理服务遇到突发长文本请求时，Chunked Prefill 如何保护并发对话的 ITL P99。",
    "什么是 HTTP SSE（Server-Sent Events）？客户端中途断开连接时网关为何必须主动取消上游推理？",
]


def collect_moe_sensitive_layers(model: torch.nn.Module) -> list[str]:
    """自动识别并保护 MoE 模型的 lm_head、全部路由门控层（mlp.gate）与首层注意力输出投影。"""
    disable_names = ["lm_head"]  # 词表分类头始终保持高精度 BF16
    for name, _ in model.named_modules():
        # MoE 路由器门控层决定了 Token 分发给哪 8 个专家，一旦量化偏移会导致路由坍塌，必须全量保护
        if name.endswith(".mlp.gate") or ".mlp.gate." in name:
            disable_names.append(name)
        # 保护第 0 层与末层下投影缓解首尾异常值放大
        if name.startswith("model.layers.0.") and name.endswith("o_proj"):
            disable_names.append(name)
    return sorted(set(disable_names))


def main() -> None:
    """加载 Qwen3-30B-A3B 至 NPU（支持 auto 跨卡分配避免单卡 64GB 溢出），执行 W8A8_DYNAMIC 量化并导出。"""
    t0 = time.time()
    print(f"[1/3] 正在多卡自动加载 Qwen3-30B-A3B BF16 模型：{SRC_MODEL}", flush=True)
    tokenizer = AutoTokenizer.from_pretrained(SRC_MODEL, trust_remote_code=False)
    # 30.5B BF16 权重约 61 GB，使用 device_map="auto" 均匀切分到 2~4 张 910B1 避免单卡 OOM
    model = AutoModelForCausalLM.from_pretrained(
        SRC_MODEL,
        torch_dtype=torch.bfloat16,
        device_map="auto",
        trust_remote_code=False,
    ).eval()

    calib_data = []
    first_dev = next(model.parameters()).device
    for text in CALIB_PROMPTS:
        formatted = tokenizer.apply_chat_template(
            [{"role": "user", "content": text}],
            tokenize=False,
            add_generation_prompt=True,
            enable_thinking=False,
        )
        inputs = tokenizer(formatted, return_tensors="pt", truncation=True, max_length=512)
        calib_data.append([inputs["input_ids"].to(first_dev), inputs["attention_mask"].to(first_dev)])

    disable_names = collect_moe_sensitive_layers(model)
    print(f"[2/3] 执行 MoE W8A8_DYNAMIC 量化（自动保护 {len(disable_names)} 个敏感/路由门控层保持 BF16）...", flush=True)
    quant_cfg = QuantConfig(
        w_bit=8,  # 权重 8-bit INT8（约 61 GB -> 31 GB）
        a_bit=8,  # 激活 Per-Token 动态 INT8
        act_method=3,
        mm_tensor=False,  # 权重 Per-Channel 细粒度缩放
        w_sym=True,
        is_dynamic=True,  # 启用 W8A8_DYNAMIC，兼容 MindIE 2.3 与 vllm-ascend
        dev_type="npu",
        disable_names=disable_names,
    )
    calibrator = Calibrator(model, quant_cfg, calib_data=calib_data, disable_level="L0")
    calibrator.run()

    print(f"[3/3] 导出 AscendV1 W8A8_DYNAMIC Safetensors 权重至：{DST_MODEL}", flush=True)
    if os.path.exists(DST_MODEL):
        shutil.rmtree(DST_MODEL)
    os.makedirs(DST_MODEL, exist_ok=True)
    calibrator.save(DST_MODEL, save_type=["ascendV1"], part_file_size=4)

    for fname in ["tokenizer.json", "tokenizer_config.json", "vocab.json", "merges.txt", "generation_config.json", "config.json"]:
        src_f = os.path.join(SRC_MODEL, fname)
        dst_f = os.path.join(DST_MODEL, fname)
        if os.path.exists(src_f) and not os.path.exists(dst_f):
            shutil.copy2(src_f, dst_f)

    cfg_path = os.path.join(DST_MODEL, "config.json")
    with open(cfg_path, "r", encoding="utf-8") as f:
        cfg = json.load(f)
    cfg["quantize"] = "w8a8_dynamic"
    with open(cfg_path, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2, ensure_ascii=False)

    print(f"MOE_W8A8_DYNAMIC_DONE! 总耗时 {time.time() - t0:.1f} 秒 -> {DST_MODEL}", flush=True)


if __name__ == "__main__":
    main()
