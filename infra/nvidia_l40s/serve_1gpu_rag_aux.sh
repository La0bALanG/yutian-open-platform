#!/usr/bin/env bash
# 誉天开放平台（阶段 1A — 租 1×L40S）：单卡轻量兜底池与 RAG 检索底座启停及达标自检脚本
# 保存路径：section_2_finall_project/infra/nvidia_l40s/serve_1gpu_rag_aux.sh
# 运行命令：
#   bash serve_1gpu_rag_aux.sh flash    # 在单卡 L40S (:8006) 启动 yutian-flash (Qwen3-8B FP8) 并自检
#   bash serve_1gpu_rag_aux.sh rag_aux  # 在单卡 L40S 串行拉起并硬隔离双启 Embed(:8004) + Rerank(:8005) 并自检
#   bash serve_1gpu_rag_aux.sh verify   # 对当前在线的单卡服务执行字段与语义达标自检
#   bash serve_1gpu_rag_aux.sh stop     # 停止全部单卡测试服务并释放显存
set -euo pipefail

MODE="${1:-flash}"
GPU_ID="${GPU_ID:-0}"
# 显式锁定已验证的 vllm031 环境，避免误调镜像中旧版 vllm 0.11
VLLM_BIN="${VLLM_BIN:-/opt/miniforge/envs/vllm031/bin/vllm}"
if [ ! -x "${VLLM_BIN}" ]; then
  VLLM_BIN="$(command -v vllm)"
fi
VERIFY_PY="${VERIFY_PY:-/opt/miniforge/envs/vllm031/bin/python}"
if [ ! -x "${VERIFY_PY}" ]; then
  VERIFY_PY="$(command -v python3)"
fi
# 将 vllm031/bin 注入 PATH，确保 FlashInfer/Triton JIT 能找到同环境下的 ninja 编译器
export PATH="$(dirname "${VLLM_BIN}"):${PATH}"

# 模型本地路径均支持通过环境变量覆盖，适配不同云主机挂载盘
MODEL_FLASH="${MODEL_FLASH:-/root/nas/stage2_quant/Qwen3-8B-FP8}"
MODEL_EMBED="${MODEL_EMBED:-/root/nas/model/Qwen/Qwen3-Embedding-8B}"
MODEL_RERANK="${MODEL_RERANK:-/root/nas/model/Qwen/Qwen3-Reranker-8B}"
LOG_DIR="${LOG_DIR:-/root/work/yutian_infra/logs}"
mkdir -p "${LOG_DIR}"

# 离线与本地回环代理白名单配置
export HF_HUB_OFFLINE=1
export TRANSFORMERS_OFFLINE=1
export no_proxy="127.0.0.1,localhost,${no_proxy:-}"
export NO_PROXY="${no_proxy}"

# 优雅清理已有单卡服务，避免显存残留
stop_all() {
  pkill -f "[v]llm serve.*--port 800[456]" 2>/dev/null || true
  sleep 3
}

# 等待指定端口的 /health 接口返回 200
wait_health() {
  local port="$1"
  local name="$2"
  local logf="$3"
  local t0
  t0=$(date +%s)
  for _ in $(seq 1 120); do
    if curl --noproxy '*' -sf "http://127.0.0.1:${port}/health" >/dev/null 2>&1; then
      echo "[就绪] ${name} (127.0.0.1:${port}) 冷启动耗时 $(( $(date +%s) - t0 )) 秒"
      return 0
    fi
    sleep 2
  done
  echo "[超时] ${name} 启动失败，最后 30 行日志如下：" >&2
  tail -n 30 "${logf}" >&2
  return 1
}

# 自检 yutian-flash：确认 usage.prompt_tokens_details 字段存在（防止缓存折价计费静默失效）
verify_flash() {
  "${VERIFY_PY}" - <<'PYEOF'
import httpx, sys
url = "http://127.0.0.1:8006/v1/chat/completions"
payload = {
    "model": "qwen3-8b-fp8",
    "messages": [{"role": "user", "content": "只回复数字 1"}],
    "max_tokens": 8,
    "temperature": 0.0,
    "chat_template_kwargs": {"enable_thinking": False},
}
r = httpx.post(url, json=payload, trust_env=False, timeout=30)
r.raise_for_status()
data = r.json()
usage = data.get("usage") or {}
details = usage.get("prompt_tokens_details")
if details is None or "cached_tokens" not in details:
    print(f"[自检失败] yutian-flash 未上报 prompt_tokens_details.cached_tokens: {usage}", file=sys.stderr)
    sys.exit(1)
print(f"[自检通过] yutian-flash (:8006) usage={usage}")
PYEOF
}

# 自检 RAG 双底座：确认 Embedding 4096 维且 Reranker 语义打分无倒挂
verify_rag_aux() {
  "${VERIFY_PY}" - <<'PYEOF'
import httpx, sys
re_emb = httpx.post(
    "http://127.0.0.1:8004/v1/embeddings",
    json={"model": "yutian-embed", "input": "誉天开放平台前缀缓存折价测试"},
    trust_env=False,
    timeout=30,
)
re_emb.raise_for_status()
dim = len(re_emb.json()["data"][0]["embedding"])
if dim != 4096:
    print(f"[自检失败] yutian-embed 向量维度异常: {dim}", file=sys.stderr)
    sys.exit(1)
print(f"[自检通过] yutian-embed (:8004) 向量维度={dim}")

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
    print(f"[自检失败] yutian-rerank 语义区分度异常（疑缺失 chat_template）：相关={rel:.4f}, 无关={irrel:.4f}", file=sys.stderr)
    sys.exit(1)
print(f"[自检通过] yutian-rerank (:8005) 相关分={rel:.4f} vs 无关分={irrel:.6f}")
PYEOF
}

if [ "${MODE}" = "stop" ]; then
  stop_all
  nvidia-smi --query-gpu=index,name,memory.used,memory.total --format=csv
  exit 0
fi

if [ "${MODE}" = "verify" ]; then
  curl --noproxy '*' -sf "http://127.0.0.1:8006/health" >/dev/null 2>&1 && verify_flash
  if curl --noproxy '*' -sf "http://127.0.0.1:8004/health" >/dev/null 2>&1 && curl --noproxy '*' -sf "http://127.0.0.1:8005/health" >/dev/null 2>&1; then
    verify_rag_aux
  fi
  exit 0
fi

stop_all

case "${MODE}" in
  flash)
    # 单张 L40S 运行 Qwen3-8B FP8，兼作极速低价档与通用池故障降级备援
    # 必须开启 --enable-prompt-tokens-details 才会向网关回报 cached_tokens（用于 1/4 折价计费）
    LOG_F="${LOG_DIR}/l40s_flash_8006.log"
    echo "正在单卡 GPU=${GPU_ID} 启动 yutian-flash (:8006) -> ${MODEL_FLASH}"
    CUDA_VISIBLE_DEVICES="${GPU_ID}" nohup "${VLLM_BIN}" serve "${MODEL_FLASH}" \
      --served-model-name qwen3-8b-fp8 \
      --host 127.0.0.1 \
      --port 8006 \
      --max-model-len 32768 \
      --gpu-memory-utilization 0.88 \
      --enable-prefix-caching \
      --enable-prompt-tokens-details \
      --enable-force-include-usage \
      --max-num-batched-tokens 2048 \
      >"${LOG_F}" 2>&1 &
    wait_health 8006 "yutian-flash" "${LOG_F}"
    verify_flash
    ;;

  rag_aux)
    # 同一张 46 GB L40S 上通过 0.44 + 0.44 显存硬隔离与 --enforce-eager，顺序双启 8B Embedding 与 8B Reranker
    # vLLM 0.31 使用 --runner pooling 与 --convert embed/classify（替代旧版 --task）
    LOG_E="${LOG_DIR}/l40s_embed_8004.log"
    LOG_R="${LOG_DIR}/l40s_rerank_8005.log"
    echo "正在单卡 GPU=${GPU_ID} 顺序双启 Embedding(:8004, 0.44) + Rerank(:8005, 0.44)..."
    CUDA_VISIBLE_DEVICES="${GPU_ID}" nohup "${VLLM_BIN}" serve "${MODEL_EMBED}" \
      --served-model-name yutian-embed \
      --runner pooling \
      --convert embed \
      --host 127.0.0.1 \
      --port 8004 \
      --max-model-len 8192 \
      --gpu-memory-utilization 0.44 \
      --enforce-eager \
      >"${LOG_E}" 2>&1 &
    wait_health 8004 "yutian-embed" "${LOG_E}"

    # Qwen3-Reranker 底层为 CausalLM，需通过 --hf-overrides 启用 yes/no LogitScore 适配器
    # 且必须显式传入 --chat-template "${MODEL_RERANK}/chat_template.jinja"，否则相关性打分严重失真
    CUDA_VISIBLE_DEVICES="${GPU_ID}" nohup "${VLLM_BIN}" serve "${MODEL_RERANK}" \
      --served-model-name yutian-rerank \
      --runner pooling \
      --convert classify \
      --hf-overrides '{"architectures":["Qwen3ForSequenceClassification"],"classifier_from_token":["no","yes"],"is_original_qwen3_reranker":true}' \
      --chat-template "${MODEL_RERANK}/chat_template.jinja" \
      --host 127.0.0.1 \
      --port 8005 \
      --max-model-len 8192 \
      --gpu-memory-utilization 0.44 \
      --enforce-eager \
      >"${LOG_R}" 2>&1 &
    wait_health 8005 "yutian-rerank" "${LOG_R}"
    verify_rag_aux
    ;;

  *)
    echo "未知模式: ${MODE}（支持: flash|rag_aux|verify|stop）" >&2
    exit 1
    ;;
esac
