#!/usr/bin/env bash
# 誉天开放平台（阶段 1C 对照 — 4×昇腾 910B1）：vllm-ascend 部署 Qwen3-30B-A3B 脚本
# 说明：通过设置 MODEL_PATH 环境变量，也可在 CANN 9.x + vllm-ascend v0.30 镜像中无缝切换至 Qwen3.5-35B-A3B
# 保存路径：section_2_finall_project/infra/ascend_910b1/serve_4npu_moe_vllm.sh
# 运行命令：
#   bash serve_4npu_moe_vllm.sh tp4    # 4 卡 TP=4 跑 BF16 对照基线 (:8101)
#   bash serve_4npu_moe_vllm.sh tp2    # 2 卡 TP=2 跑 BF16 对照基线 (:8101)
#   bash serve_4npu_moe_vllm.sh stop   # 停服释放显存
set -euo pipefail

MODE="${1:-tp4}"
MODEL_PATH="${MODEL_PATH:-/home/ma-user/Project/models/Qwen3-30B-A3B}"
SERVED_NAME="${SERVED_NAME:-qwen3-30b-a3b}"
# 若容器镜像未编译 _C_ascend.so，可通过 ENFORCE_EAGER=1 自动回退 Eager 避免图捕获报错
ENFORCE_EAGER="${ENFORCE_EAGER:-0}"
LOG_DIR="${LOG_DIR:-/home/ma-user/Project/work/yutian_ascend/logs}"
mkdir -p "${LOG_DIR}"

source /root/miniforge3/etc/profile.d/conda.sh
conda activate vllm-ascend
source /opt/hcie/hcie-env.sh
export HF_HUB_OFFLINE=1
export TRANSFORMERS_OFFLINE=1
export no_proxy="127.0.0.1,localhost,${no_proxy:-}"
export NO_PROXY="${no_proxy}"
export HCCL_CONNECT_TIMEOUT=1800
export HCCL_OP_EXPANSION_MODE="AIV"
export PYTORCH_NPU_ALLOC_CONF="expandable_segments:True"

stop_all() {
  pkill -f "[v]llm serve.*--port 810" 2>/dev/null || true
  sleep 3
}

if [ "${MODE}" = "stop" ]; then
  stop_all
  npu-smi info | grep -E "910B|No running|HBM-Usage" || true
  exit 0
fi

stop_all

DEVICES="0,1,2,3"
TP_SIZE=4
if [ "${MODE}" = "tp2" ]; then
  DEVICES="0,1"
  TP_SIZE=2
fi

EXTRA=()
if [ "${ENFORCE_EAGER}" = "1" ]; then
  EXTRA+=(--enforce-eager)
fi

export ASCEND_RT_VISIBLE_DEVICES="${DEVICES}"
LOG_FILE="${LOG_DIR}/vllm_ascend_moe_${MODE}.log"
echo "正在启动 vllm-ascend [${MODE}] | NPUs=${DEVICES} | 模型=${MODEL_PATH}"

nohup vllm serve "${MODEL_PATH}" \
  --served-model-name "${SERVED_NAME}" \
  --host 127.0.0.1 \
  --port 8101 \
  --tensor-parallel-size "${TP_SIZE}" \
  --dtype bfloat16 \
  --max-model-len 32768 \
  --gpu-memory-utilization 0.85 \
  --enable-prefix-caching \
  --reasoning-parser qwen3 \
  "${EXTRA[@]}" \
  >"${LOG_FILE}" 2>&1 &

T0=$(date +%s)
for _ in $(seq 1 180); do
  if curl --noproxy '*' -sf "http://127.0.0.1:8101/health" >/dev/null 2>&1; then
    echo "[OK] vllm-ascend [${MODE}] (:8101) 就绪，冷启动耗时 $(( $(date +%s) - T0 )) 秒"
    exit 0
  fi
  sleep 2
done

echo "[FAIL] vllm-ascend [${MODE}] 启动超时，最后 35 行日志：" >&2
tail -n 35 "${LOG_FILE}" >&2
exit 1
