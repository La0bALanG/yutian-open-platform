#!/usr/bin/env bash
# 誉天开放平台（阶段 1B — 租 4×L40S）：主力模型 Qwen3.8-27B (FP8) 通用池与长文 RAG 池正交调优脚本
# 保存路径：section_2_finall_project/infra/nvidia_l40s/serve_4gpu_pools.sh
# 运行命令：
#   bash serve_4gpu_pools.sh tune_512   # GPU 0,1 跑 vLLM 通用池 (Chunked Prefill=512，护航 ITL P99)
#   bash serve_4gpu_pools.sh tune_2048  # GPU 0,1 跑 vLLM 通用池 (Chunked Prefill=2048)
#   bash serve_4gpu_pools.sh tune_8192  # GPU 0,1 跑 vLLM 通用池 (Chunked Prefill=8192)
#   bash serve_4gpu_pools.sh rag_sglang # GPU 2,3 跑 SGLang 长文 RAG 池 (RadixAttention 64K + LPM)
#   bash serve_4gpu_pools.sh both       # 4 卡同时拉起通用池(:8001) + 长文 RAG 池(:8003) 联调
#   bash serve_4gpu_pools.sh stop       # 停止全部 4 卡服务并释放显存
set -euo pipefail

MODE="${1:-both}"
# 显式锁定已验证的 vllm031 与 sglang 可执行文件路径
VLLM_BIN="${VLLM_BIN:-/opt/miniforge/envs/vllm031/bin/vllm}"
if [ ! -x "${VLLM_BIN}" ]; then
  VLLM_BIN="$(command -v vllm)"
fi
# 支持按云机实际路径或备选模型一键覆盖（实机预置路径 /root/nas/test01/Qwen3.8-27B-FP8）
MODEL_27B="${MODEL_27B:-/root/nas/test01/Qwen3.8-27B-FP8}"
SGLANG_PYTHON="${SGLANG_PYTHON:-/opt/miniforge/envs/sglang/bin/python}"
LOG_DIR="${LOG_DIR:-/root/work/yutian_infra/logs}"
mkdir -p "${LOG_DIR}"

export HF_HUB_OFFLINE=1
export TRANSFORMERS_OFFLINE=1
export no_proxy="127.0.0.1,localhost,${no_proxy:-}"
export NO_PROXY="${no_proxy}"

# 清理 8001 与 8003 端口上的 vLLM / SGLang 进程
stop_all() {
  pkill -f "[v]llm serve.*--port 8001" 2>/dev/null || true
  pkill -f "[s]glang.*--port 8003" 2>/dev/null || true
  sleep 4
}

# 等待服务就绪（兼容 vLLM /health 与 SGLang /health）
wait_health() {
  local port="$1"
  local name="$2"
  local logf="$3"
  local t0
  t0=$(date +%s)
  for _ in $(seq 1 180); do
    if curl --noproxy '*' -sf "http://127.0.0.1:${port}/health" >/dev/null 2>&1; then
      echo "[就绪] ${name} (127.0.0.1:${port}) 冷启动耗时 $(( $(date +%s) - t0 )) 秒"
      return 0
    fi
    sleep 2
  done
  echo "[超时] ${name} 启动失败，最后 40 行日志：" >&2
  tail -n 40 "${logf}" >&2
  return 1
}

# 启动 GPU 0,1 的 vLLM 通用问答主池（支持传入不同 max_num_batched_tokens 做正交调优）
start_vllm_chat() {
  local chunk_tokens="$1"
  local logf="${LOG_DIR}/l40s_chat_vllm_${chunk_tokens}.log"
  echo "正在 GPU 0,1 启动 vLLM 通用池 (:8001) | max_num_batched_tokens=${chunk_tokens} | 模型=${MODEL_27B}"
  CUDA_VISIBLE_DEVICES=0,1 nohup "${VLLM_BIN}" serve "${MODEL_27B}" \
    --served-model-name qwen3.8-27b-fp8 \
    --host 127.0.0.1 \
    --port 8001 \
    --tensor-parallel-size 2 \
    --max-model-len 32768 \
    --gpu-memory-utilization 0.88 \
    --enable-prefix-caching \
    --enable-prompt-tokens-details \
    --enable-force-include-usage \
    --enable-chunked-prefill \
    --max-num-batched-tokens "${chunk_tokens}" \
    >"${logf}" 2>&1 &
  wait_health 8001 "vLLM-Chat(chunk=${chunk_tokens})" "${logf}"
}

# 启动 GPU 2,3 的 SGLang 长文本 RAG 专享池（RadixAttention + LPM 最长前缀优先调度）
start_sglang_rag() {
  local logf="${LOG_DIR}/l40s_rag_sglang.log"
  echo "正在 GPU 2,3 启动 SGLang 长文 RAG 池 (:8003) | RadixAttention 64K | 模型=${MODEL_27B}"
  CUDA_VISIBLE_DEVICES=2,3 nohup "${SGLANG_PYTHON}" -m sglang.launch_server \
    --model-path "${MODEL_27B}" \
    --served-model-name qwen3.8-27b-fp8 \
    --host 127.0.0.1 \
    --port 8003 \
    --tp 2 \
    --context-length 65536 \
    --mem-fraction-static 0.86 \
    --schedule-policy lpm \
    --enable-cache-report \
    --cuda-graph-max-bs 128 \
    >"${logf}" 2>&1 &
  wait_health 8003 "SGLang-RAG-Long" "${logf}"
}

if [ "${MODE}" = "stop" ]; then
  stop_all
  nvidia-smi --query-gpu=index,name,memory.used,memory.total --format=csv
  exit 0
fi

stop_all

case "${MODE}" in
  tune_512)
    start_vllm_chat 512
    ;;
  tune_2048)
    start_vllm_chat 2048
    ;;
  tune_8192)
    start_vllm_chat 8192
    ;;
  rag_sglang)
    start_sglang_rag
    ;;
  both)
    # 4 卡同时拉起通用问答池（最优 512 分块）与长文 RAG 池
    start_vllm_chat 512
    start_sglang_rag
    ;;
  *)
    echo "未知模式: ${MODE}（支持: tune_512|tune_2048|tune_8192|rag_sglang|both|stop）" >&2
    exit 1
    ;;
esac
