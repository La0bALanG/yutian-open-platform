#!/usr/bin/env bash
# 誉天开放平台（阶段 2 — 单机 8×L40S 生产合体）：全 4 池 6 实例一键启停与达标自检编排脚本
# 卡位拓扑（全部底层推理端口仅绑定 127.0.0.1，严禁直接裸露公网，统一由网关 :9001 鉴权计费转发）：
#   GPU 0,1 -> :8001  vLLM 0.31 Qwen3.8-27B FP8 (通用问答主池副本 A, --language-model-only, Chunked=512)
#   GPU 2,3 -> :8002  vLLM 0.31 Qwen3.8-27B FP8 (通用问答主池副本 B, --language-model-only, Chunked=512)
#   GPU 4,5 -> :8003  SGLang 0.5.22 Qwen3.8-27B FP8 (长文本 RAG 64K 专享池, UnifiedRadixCache + FCFS)
#   GPU 6   -> :8004  vLLM 0.31 Qwen3-Embedding-8B (0.44) -> 就绪后再串行拉起 :8005 Qwen3-Reranker-8B (0.44 + chat_template)
#   GPU 7   -> :8006  vLLM 0.31 Qwen3-8B FP8 (极速低价档 + 通用池故障降级兜底, 开启 cached_tokens 上报)
# 保存路径：section_2_finall_project/infra/nvidia_l40s/serve_8gpu_prod.sh
# 运行命令：bash serve_8gpu_prod.sh {start|status|verify|stop}
set -euo pipefail

CMD="${1:-status}"
# 显式锁定已验证的 vllm031 与 sglang 可执行文件路径，不依赖交互式 conda activate
VLLM_BIN="${VLLM_BIN:-/opt/miniforge/envs/vllm031/bin/vllm}"
if [ ! -x "${VLLM_BIN}" ]; then
  VLLM_BIN="$(command -v vllm)"
fi
VERIFY_PY="${VERIFY_PY:-/opt/miniforge/envs/vllm031/bin/python}"
if [ ! -x "${VERIFY_PY}" ]; then
  VERIFY_PY="$(command -v python3)"
fi
SGLANG_PYTHON="${SGLANG_PYTHON:-/opt/miniforge/envs/sglang/bin/python}"
# 关键（阶段 1B 实测排坑）：必须将环境 bin 注入 PATH，否则 FlashInfer/Triton JIT 找不到 ninja 报错退出
VLLM_BIN_DIR="$(dirname "${VLLM_BIN}")"
SGLANG_BIN_DIR="$(dirname "${SGLANG_PYTHON}")"

MODEL_27B="${MODEL_27B:-/root/nas/test01/Qwen3.8-27B-FP8}"
MODEL_FLASH="${MODEL_FLASH:-/root/nas/stage2_quant/Qwen3-8B-FP8}"
MODEL_EMBED="${MODEL_EMBED:-/root/nas/model/Qwen/Qwen3-Embedding-8B}"
MODEL_RERANK="${MODEL_RERANK:-/root/nas/model/Qwen/Qwen3-Reranker-8B}"
# 阶段 1B 实测：SGLang 0.5.22 在 398K UnifiedRadixCache 下，fcfs 多文档并发总耗时 8.48s/命中率 73.6% 优于 lpm (12.71s/58.1%)
RAG_POLICY="${RAG_POLICY:-fcfs}"
LOG_DIR="${LOG_DIR:-/root/work/yutian_infra/logs}"
mkdir -p "${LOG_DIR}"

export HF_HUB_OFFLINE=1
export TRANSFORMERS_OFFLINE=1
export no_proxy="127.0.0.1,localhost,${no_proxy:-}"
export NO_PROXY="${no_proxy}"

# 清理 8001~8006 端口上的全部推理主进程及 SGLang 子 Worker（TP=2 优雅退出需约 6 秒）
stop_all() {
  pkill -f "[v]llm serve.*--port 800[1-6]" 2>/dev/null || true
  pkill -f "[s]glang.*--port 8003" 2>/dev/null || true
  pkill -f "[s]glang::" 2>/dev/null || true
  sleep 6
}

# 轮询指定端口的 /health 接口直至就绪（可选传入 PID 实现崩溃快败）
wait_health() {
  local port="$1"
  local name="$2"
  local logf="$3"
  local pid="${4:-}"
  local t0
  t0=$(date +%s)
  for _ in $(seq 1 240); do
    if curl --noproxy '*' -sf "http://127.0.0.1:${port}/health" >/dev/null 2>&1; then
      echo "  [OK] ${name} (127.0.0.1:${port}) 就绪，耗时 $(( $(date +%s) - t0 ))s"
      return 0
    fi
    if [ -n "${pid}" ] && ! kill -0 "${pid}" 2>/dev/null; then
      echo "  [CRASH] ${name} (:${port}) 进程提前退出，最后 30 行日志：" >&2
      tail -n 30 "${logf}" >&2
      return 1
    fi
    sleep 2
  done
  echo "  [FAIL] ${name} (:${port}) 超时，请查看 ${logf}" >&2
  return 1
}

# 快速端口健康概览
show_status() {
  echo "=== 8×L40S 生产推理服务状态检查 ==="
  for entry in "8001:yutian-chat-A(vLLM)" "8002:yutian-chat-B(vLLM)" "8003:yutian-rag-long(SGLang)" "8004:yutian-embed" "8005:yutian-rerank" "8006:yutian-flash"; do
    local p="${entry%%:*}"
    local n="${entry#*:}"
    if curl --noproxy '*' -sf "http://127.0.0.1:${p}/health" >/dev/null 2>&1; then
      echo "  [健康] :${p} ${n}"
    else
      echo "  [离线] :${p} ${n}"
    fi
  done
}

# 生产启动后达标自检：验证 Chat/RAG/Flash 上报 cached_tokens、Embed 4096 维、Rerank 语义区分度
verify_all() {
  echo "=== 8×L40S 生产实例字段与语义达标自检 ==="
  "${VERIFY_PY}" - <<'PYEOF'
import httpx, sys

def check_chat(port: int, model: str, label: str, require_details: bool = True) -> None:
    r = httpx.post(
        f"http://127.0.0.1:{port}/v1/chat/completions",
        json={
            "model": model,
            "messages": [{"role": "user", "content": "只回复数字 1"}],
            "max_tokens": 8,
            "temperature": 0.0,
            "chat_template_kwargs": {"enable_thinking": False},
        },
        trust_env=False,
        timeout=60,
    )
    r.raise_for_status()
    usage = r.json().get("usage") or {}
    if require_details:
        details = usage.get("prompt_tokens_details")
        if details is None or "cached_tokens" not in details:
            print(f"  [FAIL] {label} (:{port}) 缺失 prompt_tokens_details.cached_tokens: {usage}", file=sys.stderr)
            sys.exit(1)
    print(f"  [PASS] {label} (:{port}) prompt={usage.get('prompt_tokens')} cached={(usage.get('prompt_tokens_details') or {}).get('cached_tokens')}")

check_chat(8001, "qwen3.8-27b-fp8", "yutian-chat-A", True)
check_chat(8002, "qwen3.8-27b-fp8", "yutian-chat-B", True)
check_chat(8003, "qwen3.8-27b-fp8", "yutian-rag-long", True)
check_chat(8006, "qwen3-8b-fp8", "yutian-flash", True)

# 校验 Embedding 向量维度
re_emb = httpx.post(
    "http://127.0.0.1:8004/v1/embeddings",
    json={"model": "yutian-embed", "input": "誉天开放平台生产自检"},
    trust_env=False,
    timeout=30,
)
re_emb.raise_for_status()
dim = len(re_emb.json()["data"][0]["embedding"])
if dim != 4096:
    print(f"  [FAIL] yutian-embed (:8004) 维度异常: {dim}", file=sys.stderr)
    sys.exit(1)
print(f"  [PASS] yutian-embed (:8004) 向量维度={dim}")

# 校验 Reranker 语义排序无倒挂
re_rrk = httpx.post(
    "http://127.0.0.1:8005/v1/rerank",
    json={
        "model": "yutian-rerank",
        "query": "缓存折价",
        "documents": ["前缀缓存命中享1/8折价计费", "今天天气晴朗适合去公园散步"],
    },
    trust_env=False,
    timeout=30,
)
re_rrk.raise_for_status()
scores = {item["index"]: float(item["relevance_score"]) for item in re_rrk.json().get("results", [])}
rel, irrel = scores.get(0, 0.0), scores.get(1, 1.0)
if not (rel > 0.80 and irrel < 0.10):
    print(f"  [FAIL] yutian-rerank (:8005) 语义区分度异常: 相关={rel:.4f} vs 无关={irrel:.4f}", file=sys.stderr)
    sys.exit(1)
print(f"  [PASS] yutian-rerank (:8005) 相关分={rel:.4f} vs 无关分={irrel:.6f}")
print("=== 全部 6 个生产推理实例达标自检通过！ ===")
PYEOF
}

case "${CMD}" in
  start)
    stop_all
    echo "正在拉起 8×L40S 全部 4 池 6 实例（跨卡并行，GPU 6 双检索进程内部串行防冷启动竞态 OOM）..."

    # 1. GPU 0,1：通用问答主池副本 A（阶段 1B 实测锁定 --language-model-only 与 chunk=512）
    PATH="${VLLM_BIN_DIR}:${PATH}" CUDA_VISIBLE_DEVICES=0,1 nohup "${VLLM_BIN}" serve "${MODEL_27B}" \
      --served-model-name qwen3.8-27b-fp8 \
      --host 127.0.0.1 --port 8001 --tensor-parallel-size 2 --language-model-only \
      --max-model-len 32768 --gpu-memory-utilization 0.88 \
      --enable-prefix-caching --enable-prompt-tokens-details --enable-force-include-usage \
      --enable-chunked-prefill --max-num-batched-tokens 512 \
      >"${LOG_DIR}/prod_8001_chat_a.log" 2>&1 </dev/null &
    PID_8001=$!

    # 2. GPU 2,3：通用问答主池副本 B（与副本 A 配合网关前缀哈希路由实现高可用与高缓存命中）
    PATH="${VLLM_BIN_DIR}:${PATH}" CUDA_VISIBLE_DEVICES=2,3 nohup "${VLLM_BIN}" serve "${MODEL_27B}" \
      --served-model-name qwen3.8-27b-fp8 \
      --host 127.0.0.1 --port 8002 --tensor-parallel-size 2 --language-model-only \
      --max-model-len 32768 --gpu-memory-utilization 0.88 \
      --enable-prefix-caching --enable-prompt-tokens-details --enable-force-include-usage \
      --enable-chunked-prefill --max-num-batched-tokens 512 \
      >"${LOG_DIR}/prod_8002_chat_b.log" 2>&1 </dev/null &
    PID_8002=$!

    # 3. GPU 4,5：长文本 RAG 专享池（SGLang 0.5.22 UnifiedRadixCache 64K，实测锁定 --cuda-graph-max-bs-decode 128 与 fcfs）
    PATH="${SGLANG_BIN_DIR}:${PATH}" CUDA_VISIBLE_DEVICES=4,5 nohup "${SGLANG_PYTHON}" -m sglang.launch_server \
      --model-path "${MODEL_27B}" --served-model-name qwen3.8-27b-fp8 \
      --host 127.0.0.1 --port 8003 --tp 2 --context-length 65536 \
      --mem-fraction-static 0.86 --schedule-policy "${RAG_POLICY}" --enable-cache-report --cuda-graph-max-bs-decode 128 \
      >"${LOG_DIR}/prod_8003_rag.log" 2>&1 </dev/null &
    PID_8003=$!

    # 4. GPU 6：独立子任务内严格串行拉起 Embed(:8004) -> 待就绪后再起 Rerank(:8005)，彻底规避同卡初始化峰值竞态 OOM
    (
      PATH="${VLLM_BIN_DIR}:${PATH}" CUDA_VISIBLE_DEVICES=6 nohup "${VLLM_BIN}" serve "${MODEL_EMBED}" \
        --served-model-name yutian-embed --runner pooling --convert embed \
        --host 127.0.0.1 --port 8004 --max-model-len 8192 \
        --gpu-memory-utilization 0.44 --enforce-eager \
        >"${LOG_DIR}/prod_8004_embed.log" 2>&1 </dev/null &
      wait_health 8004 "yutian-embed" "${LOG_DIR}/prod_8004_embed.log" "$!"

      PATH="${VLLM_BIN_DIR}:${PATH}" CUDA_VISIBLE_DEVICES=6 nohup "${VLLM_BIN}" serve "${MODEL_RERANK}" \
        --served-model-name yutian-rerank --runner pooling --convert classify \
        --hf-overrides '{"architectures":["Qwen3ForSequenceClassification"],"classifier_from_token":["no","yes"],"is_original_qwen3_reranker":true}' \
        --chat-template "${MODEL_RERANK}/chat_template.jinja" \
        --host 127.0.0.1 --port 8005 --max-model-len 8192 \
        --gpu-memory-utilization 0.44 --enforce-eager \
        >"${LOG_DIR}/prod_8005_rerank.log" 2>&1 </dev/null &
      wait_health 8005 "yutian-rerank" "${LOG_DIR}/prod_8005_rerank.log" "$!"
    ) &
    GPU6_PID=$!

    # 5. GPU 7：轻量极速档与故障兜底池（阶段 1A 实测锁定，开启 cached_tokens 上报）
    PATH="${VLLM_BIN_DIR}:${PATH}" CUDA_VISIBLE_DEVICES=7 nohup "${VLLM_BIN}" serve "${MODEL_FLASH}" \
      --served-model-name qwen3-8b-fp8 \
      --host 127.0.0.1 --port 8006 --max-model-len 32768 --gpu-memory-utilization 0.88 \
      --enable-prefix-caching --enable-prompt-tokens-details --enable-force-include-usage \
      --max-num-batched-tokens 2048 \
      >"${LOG_DIR}/prod_8006_flash.log" 2>&1 </dev/null &
    PID_8006=$!

    # 等待全部 6 个实例健康就绪并执行达标自检
    wait "${GPU6_PID}"
    wait_health 8006 "yutian-flash" "${LOG_DIR}/prod_8006_flash.log" "${PID_8006}"
    wait_health 8001 "yutian-chat-A" "${LOG_DIR}/prod_8001_chat_a.log" "${PID_8001}"
    wait_health 8002 "yutian-chat-B" "${LOG_DIR}/prod_8002_chat_b.log" "${PID_8002}"
    wait_health 8003 "yutian-rag-long" "${LOG_DIR}/prod_8003_rag.log" "${PID_8003}"
    verify_all
    ;;
  verify)
    verify_all
    ;;
  stop)
    stop_all
    nvidia-smi --query-gpu=index,name,memory.used,memory.total --format=csv
    ;;
  status)
    show_status
    ;;
  *)
    echo "用法: bash $0 {start|status|verify|stop}" >&2
    exit 1
    ;;
esac
