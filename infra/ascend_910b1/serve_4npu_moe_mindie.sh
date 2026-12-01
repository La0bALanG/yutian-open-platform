#!/usr/bin/env bash
# 誉天开放平台（阶段 1C / 阶段 2 — 4×昇腾 910B1）：华为官方 MindIE 2.3.0 部署 Qwen3-30B-A3B 启停脚本
# 自动封装第 51 讲总结的四项信创修复：cxx_abi_0、440 动态库权限、mindie_llm_backend 入口、清除软链 RANK_TABLE_FILE
# 支持三种实测模式：
#   bash serve_4npu_moe_mindie.sh tp4            # 4 卡合成单组 TP=4 (:8101, BF16 + prefix_cache)
#   bash serve_4npu_moe_mindie.sh dual_tp2       # 4 卡拆为双活 2×TP=2 (:8101 NPU 0,1 + :8102 NPU 2,3, BF16)
#   bash serve_4npu_moe_mindie.sh dual_tp2_w8a8  # 4 卡双活 2×TP=2 (加载 msModelSlim W8A8 量化权重)
#   bash serve_4npu_moe_mindie.sh status         # 检查昇腾推理副本健康状态与 NPU 显存
#   bash serve_4npu_moe_mindie.sh stop           # 停止全部 MindIE 守护与工作进程并释放 NPU
# 保存路径：section_2_finall_project/infra/ascend_910b1/serve_4npu_moe_mindie.sh
set -euo pipefail

MODE="${1:-dual_tp2}"
MODEL_BF16="${MODEL_BF16:-/home/ma-user/Project/models/Qwen3-30B-A3B}"
MODEL_W8A8="${MODEL_W8A8:-/home/ma-user/Project/models/Qwen3-30B-A3B-W8A8}"
MINDIE_ROOT="/usr/local/Ascend/mindie/latest/mindie-service"
WORK_ROOT="${WORK_ROOT:-/home/ma-user/Project/work/yutian_ascend}"
LOG_DIR="${WORK_ROOT}/logs"
mkdir -p "${LOG_DIR}" "${HOME}/log/mindie"

# 激活预装 MindIE 环境并加载 CANN 8.5 / ATB 运行库
source /root/miniforge3/etc/profile.d/conda.sh
conda activate MindIE
source /opt/hcie/hcie-env.sh
# 强制切换至 cxx_abi_0 与 MindIE 的 torch 2.1.0 / atb-models 保持 ABI 一致
export LD_LIBRARY_PATH="${LD_LIBRARY_PATH//cxx_abi_1/cxx_abi_0}"
export PATH="${PATH//cxx_abi_1/cxx_abi_0}"
set +u
source /usr/local/Ascend/nnal/atb/set_env.sh --cxx_abi=0
set -u
export ATB_CONTEXT_HOSTTILING_RING=1
export ATB_CONTEXT_HOSTTILING_SIZE=102400
export ATB_USE_TILING_COPY_STREAM=0
export ATB_OPSRUNNER_KERNEL_CACHE_LOCAL_COUNT=1
export ATB_OPSRUNNER_KERNEL_CACHE_GLOABL_COUNT=16

# 放行本机回环绕过云端代理，并清除平台默认注入的软链 RANK_TABLE_FILE
export no_proxy="127.0.0.1,localhost,${no_proxy:-}"
export NO_PROXY="${no_proxy}"
unset RANK_TABLE_FILE || true

# 若镜像未安装 mindie_llm_backend 入口脚本，自动在工作区补齐轻量启动器
if ! command -v mindie_llm_backend >/dev/null 2>&1; then
  SHIM_DIR="${WORK_ROOT}/bin"
  mkdir -p "${SHIM_DIR}"
  cat > "${SHIM_DIR}/mindie_llm_backend" <<'SHIM'
#!/usr/bin/env python
import sys
from mindie_llm.connector.main import main
sys.exit(main())
SHIM
  chmod 750 "${SHIM_DIR}/mindie_llm_backend"
  export PATH="${SHIM_DIR}:${PATH}"
fi

# 修复 MindIE 核心动态库权限满足 440 只读安全门禁
chmod 440 "${MINDIE_ROOT}/lib/libmindieservice_llm_engine.so" 2>/dev/null || true

# 首次运行前备份官方原始模板
if [ ! -f "${MINDIE_ROOT}/conf/config.json.bak" ]; then
  cp "${MINDIE_ROOT}/conf/config.json" "${MINDIE_ROOT}/conf/config.json.bak"
fi

# 优雅停止全部已有 MindIE 实例并等待端口彻底释放
stop_all() {
  pkill -f "[m]indieservice_daemon" 2>/dev/null || true
  pkill -f "[m]indie_llm_backend" 2>/dev/null || true
  for _ in $(seq 1 20); do
    if ! pgrep -f "[m]indieservice_daemon|[m]indie_llm_backend" >/dev/null 2>&1; then
      break
    fi
    sleep 1
  done
  pkill -9 -f "[m]indieservice_daemon|[m]indie_llm_backend" 2>/dev/null || true
  sleep 2
}

# 启动单个 MindIE 独立实例（支持多副本隔离独立工作目录与管理/指标端口，避免双活端口冲突）
launch_mindie_instance() {
  local tag="$1"
  local port="$2"
  local mgmt_port="$3"
  local metrics_port="$4"
  local world_size="$5"
  local npu_ids_json="$6"
  local model_path="$7"

  chmod -R go-w "${model_path}" 2>/dev/null || true

  # 为当前实例建立独立配置工作区（使用软链指向二进制与库，独立 conf/config.json 支持同机多副本）
  local inst_dir="${WORK_ROOT}/inst_${tag}"
  mkdir -p "${inst_dir}/conf" "${inst_dir}/logs"
  ln -sfn "${MINDIE_ROOT}/bin" "${inst_dir}/bin"
  ln -sfn "${MINDIE_ROOT}/lib" "${inst_dir}/lib"
  ln -sfn "${MINDIE_ROOT}/security" "${inst_dir}/security" 2>/dev/null || true

  local conf_path="${inst_dir}/conf/config.json"
  python - "${MINDIE_ROOT}/conf/config.json.bak" "${conf_path}" "${port}" "${mgmt_port}" "${metrics_port}" "${world_size}" "${npu_ids_json}" "${model_path}" <<'PY'
import json
import sys

src, dst, port, mgmt_p, met_p, ws, npu_json, mpath = sys.argv[1:9]
with open(src, "r", encoding="utf-8") as f:
    cfg = json.load(f)

# 配置服务端口与 OpenAI vLLM 协议兼容模式
srv = cfg["ServerConfig"]
srv["ipAddress"] = "127.0.0.1"
srv["managementIpAddress"] = "127.0.0.1"
srv["port"] = int(port)
srv["managementPort"] = int(mgmt_p)
srv["metricsPort"] = int(met_p)
srv["httpsEnabled"] = False
srv["interCommTLSEnabled"] = False
srv["openAiSupport"] = "vllm"

# 配置 Qwen3-30B-A3B MoE 模型与前缀缓存插件（支持 32K~64K 上下文）
bk = cfg["BackendConfig"]
bk["npuDeviceIds"] = [json.loads(npu_json)]
bk["tokenizerProcessNumber"] = 4
bk["interNodeTLSEnabled"] = False
bk["ModelDeployConfig"]["maxSeqLen"] = 32768
bk["ModelDeployConfig"]["maxInputTokenLen"] = 24576
mc = bk["ModelDeployConfig"]["ModelConfig"][0]
mc["modelName"] = "qwen3-30b-a3b"
mc["modelWeightPath"] = mpath
mc["worldSize"] = int(ws)
mc["npuMemSize"] = -1
mc["backendType"] = "atb"
mc["trustRemoteCode"] = False
mc["plugin_params"] = '{"plugin_type":"prefix_cache"}'

# 开启调度器前缀缓存与高并发批处理参数
sc = bk["ScheduleConfig"]
sc["maxPrefillBatchSize"] = 64
sc["maxPrefillTokens"] = 8192
sc["maxBatchSize"] = 128
sc["maxIterTimes"] = 2048
sc["enablePrefixCache"] = True

with open(dst, "w", encoding="utf-8") as f:
    json.dump(cfg, f, indent=4, ensure_ascii=False)
PY
  chmod 640 "${conf_path}"

  local log_file="${LOG_DIR}/mindie_${tag}_${port}.log"
  echo "正在启动 MindIE [${tag}] | 端口=${port} | worldSize=${world_size} | NPUs=${npu_ids_json} | 模型=${model_path}"
  (
    cd "${inst_dir}"
    export MINDIE_SERVICE_CONFIG_PATH="${conf_path}"
    nohup ./bin/mindieservice_daemon >"${log_file}" 2>&1 &
  )
}

# 轮询 /v1/models 等待 MindIE 就绪
wait_mindie() {
  local port="$1"
  local tag="$2"
  local logf="${LOG_DIR}/mindie_${tag}_${port}.log"
  local t0
  t0=$(date +%s)
  for _ in $(seq 1 240); do
    if curl --noproxy '*' -sf "http://127.0.0.1:${port}/v1/models" >/dev/null 2>&1; then
      echo "  [OK] MindIE [${tag}] (127.0.0.1:${port}) 就绪，冷启动耗时 $(( $(date +%s) - t0 )) 秒"
      return 0
    fi
    sleep 2
  done
  echo "  [FAIL] MindIE [${tag}] 启动超时，最后 30 行日志：" >&2
  tail -n 30 "${logf}" >&2
  return 1
}

show_status() {
  echo "=== 昇腾 4×910B1 MindIE 推理副本状态 ==="
  for p in 8101 8102; do
    if curl --noproxy '*' -sf "http://127.0.0.1:${p}/v1/models" >/dev/null 2>&1; then
      echo "  [健康] 127.0.0.1:${p} (Qwen3-30B-A3B)"
    else
      echo "  [离线] 127.0.0.1:${p}"
    fi
  done
  npu-smi info | grep -E "910B|No running|HBM-Usage" || true
}

case "${MODE}" in
  tp4)
    stop_all
    launch_mindie_instance "tp4" 8101 1126 1127 4 "[0, 1, 2, 3]" "${MODEL_BF16}"
    wait_mindie 8101 "tp4"
    ;;
  dual_tp2)
    stop_all
    # 双活模式：副本 A 占 NPU 0,1 (:8101)，副本 B 占 NPU 2,3 (:8102)，用于演练昇腾双活与单点容灾
    launch_mindie_instance "tp2_a" 8101 1126 1127 2 "[0, 1]" "${MODEL_BF16}"
    launch_mindie_instance "tp2_b" 8102 1226 1227 2 "[2, 3]" "${MODEL_BF16}"
    wait_mindie 8101 "tp2_a"
    wait_mindie 8102 "tp2_b"
    ;;
  dual_tp2_w8a8)
    stop_all
    launch_mindie_instance "tp2_w8a8_a" 8101 1126 1127 2 "[0, 1]" "${MODEL_W8A8}"
    launch_mindie_instance "tp2_w8a8_b" 8102 1226 1227 2 "[2, 3]" "${MODEL_W8A8}"
    wait_mindie 8101 "tp2_w8a8_a"
    wait_mindie 8102 "tp2_w8a8_b"
    ;;
  status)
    show_status
    ;;
  stop)
    stop_all
    show_status
    ;;
  *)
    echo "用法: bash $0 {tp4|dual_tp2|dual_tp2_w8a8|status|stop}" >&2
    exit 1
    ;;
esac
