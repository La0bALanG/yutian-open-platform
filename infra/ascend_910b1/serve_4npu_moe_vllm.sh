#!/usr/bin/env bash
# 誉天开放平台（阶段 1C 对照 — 4×昇腾 910B1）：vllm-ascend 部署 Qwen3-30B-A3B 脚本
# 说明：通过设置 MODEL_PATH 环境变量，也可在 CANN 9.x + vllm-ascend 新版镜像中切换其他 MoE 模型
# 保存路径：section_2_finall_project/infra/ascend_910b1/serve_4npu_moe_vllm.sh
# 运行命令：
#   bash serve_4npu_moe_vllm.sh tp4       # 4 卡 TP=4 跑 BF16 对照基线 (:8101)
#   bash serve_4npu_moe_vllm.sh tp2       # 2 卡 TP=2 跑 BF16 对照基线 (:8101)
#   bash serve_4npu_moe_vllm.sh tp2_w8a8  # 2 卡 TP=2 跑 msModelSlim W8A8 对照 (:8101)
#   bash serve_4npu_moe_vllm.sh stop      # 停服释放显存
set -euo pipefail

# 读取运行模式、模型路径与图捕获开关
MODE="${1:-tp4}"
MODEL_BF16="${MODEL_BF16:-/home/ma-user/Project/models/Qwen3-30B-A3B}"
MODEL_W8A8="${MODEL_W8A8:-/home/ma-user/Project/models/Qwen3-30B-A3B-W8A8}"
SERVED_NAME="${SERVED_NAME:-qwen3-30b-a3b}"
# 镜像缺失 _C_ascend.so 时默认开启 ENFORCE_EAGER=1，避免 ACLGraph 自定义算子加载失败
ENFORCE_EAGER="${ENFORCE_EAGER:-1}"
LOG_DIR="${LOG_DIR:-/home/ma-user/Project/work/yutian_ascend/logs}"
mkdir -p "${LOG_DIR}"

# 激活 vllm-ascend 环境并加载 CANN 8.5 运行库
source /root/miniforge3/etc/profile.d/conda.sh
conda activate vllm-ascend
source /opt/hcie/hcie-env.sh
export HF_HUB_OFFLINE=1
export TRANSFORMERS_OFFLINE=1
export no_proxy="127.0.0.1,localhost,${no_proxy:-}"
export NO_PROXY="${no_proxy}"
unset RANK_TABLE_FILE || true
export HCCL_CONNECT_TIMEOUT=1800
export HCCL_OP_EXPANSION_MODE="AIV"
export PYTORCH_NPU_ALLOC_CONF="expandable_segments:True"

# 优雅停止已有 vllm-ascend 与 MindIE 进程并释放 NPU
stop_all() {
  pkill -f "[v]llm serve" 2>/dev/null || true
  pkill -f "[m]indieservice_daemon" 2>/dev/null || true
  pkill -f "[m]indie_llm_backend" 2>/dev/null || true
  sleep 4
}

if [ "${MODE}" = "stop" ]; then
  stop_all
  npu-smi info | grep -E "910B|No running|HBM-Usage" || true
  exit 0
fi

stop_all

# 按模式选择 NPU 卡组、并行度与权重精度
DEVICES="0,1,2,3"
TP_SIZE=4
MODEL_PATH="${MODEL_BF16}"
EXTRA=()
case "${MODE}" in
  tp4)
    DEVICES="0,1,2,3"
    TP_SIZE=4
    ;;
  tp2)
    DEVICES="0,1"
    TP_SIZE=2
    ;;
  tp2_w8a8)
    DEVICES="0,1"
    TP_SIZE=2
    MODEL_PATH="${MODEL_W8A8}"
    EXTRA+=(--quantization ascend)
    ;;
  *)
    echo "用法: bash $0 {tp4|tp2|tp2_w8a8|stop}" >&2
    exit 1
    ;;
esac

if [ "${ENFORCE_EAGER}" = "1" ]; then
  EXTRA+=(--enforce-eager)
fi

export ASCEND_RT_VISIBLE_DEVICES="${DEVICES}"
LOG_FILE="${LOG_DIR}/vllm_ascend_moe_${MODE}.log"
echo "正在启动 vllm-ascend [${MODE}] | NPUs=${DEVICES} | 模型=${MODEL_PATH}"

# 后台拉起 OpenAI 兼容服务（启用前缀缓存与 Qwen3 思考流解析）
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
SERVER_PID=$!

# 轮询健康检查接口，进程异常退出时 2 秒内快败打印日志（百亿 MoE 加载+预热预留 600 秒）
T0=$(date +%s)
for _ in $(seq 1 300); do
  if ! kill -0 "${SERVER_PID}" 2>/dev/null; then
    echo "[FAIL] vllm-ascend [${MODE}] (PID=${SERVER_PID}) 提前退出，最后 35 行日志：" >&2
    tail -n 35 "${LOG_FILE}" >&2
    exit 1
  fi
  if curl --noproxy '*' -sf "http://127.0.0.1:8101/health" >/dev/null 2>&1; then
    echo "[OK] vllm-ascend [${MODE}] (:8101) 就绪，冷启动耗时 $(( $(date +%s) - T0 )) 秒（PID=${SERVER_PID}）"
    exit 0
  fi
  sleep 2
done

echo "[FAIL] vllm-ascend [${MODE}] 启动超时，最后 35 行日志：" >&2
tail -n 35 "${LOG_FILE}" >&2
exit 1
