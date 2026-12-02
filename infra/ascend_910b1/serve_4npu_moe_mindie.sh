#!/usr/bin/env bash
# 誉天开放平台（阶段 1C / 阶段 2 — 4×昇腾 910B1）：华为官方 MindIE 2.3.0 部署 Qwen3-30B-A3B 启停脚本
# 自动封装昇腾 910B1 信创环境五项关键排雷：
#   1) 强制 cxx_abi_0 与 MindIE 内置 torch 2.1.0 / ATB-Models 对齐；
#   2) 修复 libmindieservice_llm_engine.so 440 只读权限门禁与 config.json 640 权限；
#   3) 自动补齐缺失的 mindie_llm_backend 启动入口；
#   4) 清除平台默认注入的软链 RANK_TABLE_FILE 并放行本地代理白名单；
#   5) 同机双活（2×TP=2）时通过独立 MIES_INSTALL_PATH 隔离 conf/logs 与 5 组监听端口。
# 支持模式：
#   bash serve_4npu_moe_mindie.sh tp4            # 4 卡合成单组 TP=4 (:8101, BF16 + prefix_cache)
#   bash serve_4npu_moe_mindie.sh dual_tp2       # 4 卡拆为双活 2×TP=2 (:8101 NPU 0,1 + :8102 NPU 2,3, BF16)
#   bash serve_4npu_moe_mindie.sh dual_tp2_w8a8  # 4 卡双活 2×TP=2 (加载 msModelSlim W8A8_DYNAMIC 量化权重)
#   bash serve_4npu_moe_mindie.sh tp4_w8a8       # 4 卡合成单组 TP=4 (加载 msModelSlim W8A8_DYNAMIC 量化权重)
#   bash serve_4npu_moe_mindie.sh status         # 检查昇腾推理副本健康状态与 NPU 显存
#   bash serve_4npu_moe_mindie.sh stop           # 停止全部 MindIE 守护与工作进程并释放 NPU
# 保存路径：section_2_finall_project/infra/ascend_910b1/serve_4npu_moe_mindie.sh
set -euo pipefail

# 读取启动模式与模型路径（支持环境变量覆盖）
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

# 优雅停止全部已有 MindIE / vllm-ascend 进程并等待 NPU 显存彻底释放
stop_all() {
  pkill -f "[m]indieservice_daemon" 2>/dev/null || true
  pkill -f "[m]indie_llm_backend" 2>/dev/null || true
  pkill -f "[v]llm serve" 2>/dev/null || true
  for _ in $(seq 1 25); do
    if ! pgrep -f "[m]indieservice_daemon|[m]indie_llm_backend|[v]llm serve" >/dev/null 2>&1; then
      break
    fi
    sleep 1
  done
  pkill -9 -f "[m]indieservice_daemon|[m]indie_llm_backend" 2>/dev/null || true
  sleep 3
}

# 记录最近一次拉起的守护进程 PID（供 wait_mindie 快败检查）
LAST_DAEMON_PID=""

# 启动单个 MindIE 独立实例（通过独立 MIES_INSTALL_PATH、5 组服务端口与 LCAL_COMM_ID 隔离同机多副本）
launch_mindie_instance() {
  local tag="$1"
  local port="$2"
  local mgmt_port="$3"
  local metrics_port="$4"
  local inter_port="$5"
  local mn_port="$6"
  local world_size="$7"
  local npu_ids_json="$8"
  local model_path="$9"
  local lcal_comm_id="${10:-127.0.0.1:10068}"  # LCAL 同机高速通信建链地址，多实例必须使用不同端口

  # 满足 MindIE 权重目录安全门禁（移除 group/other 写权限）
  chmod -R go-w "${model_path}" 2>/dev/null || true

  # 为当前实例构建隔离的 MIES_INSTALL_PATH 工作目录（软链只读文件，隔离 conf/ 与 logs/）
  local inst_dir="${WORK_ROOT}/inst_${tag}"
  mkdir -p "${inst_dir}/conf" "${inst_dir}/logs"
  chmod 750 "${inst_dir}" "${inst_dir}/conf" "${inst_dir}/logs"
  for item in bin lib security include scripts set_env.sh version.info; do
    if [ -e "${MINDIE_ROOT}/${item}" ]; then
      ln -sfn "${MINDIE_ROOT}/${item}" "${inst_dir}/${item}"
    fi
  done

  local conf_path="${inst_dir}/conf/config.json"
  python - "${MINDIE_ROOT}/conf/config.json.bak" "${conf_path}" \
    "${port}" "${mgmt_port}" "${metrics_port}" "${inter_port}" "${mn_port}" \
    "${world_size}" "${npu_ids_json}" "${model_path}" <<'PY'
import json
import sys

src, dst, port, mgmt_p, met_p, inter_p, mn_p, ws, npu_json, mpath = sys.argv[1:11]
with open(src, "r", encoding="utf-8") as f:
    cfg = json.load(f)

# 配置服务端口、管理端口、指标端口、内部通信端口与 OpenAI 兼容协议
srv = cfg["ServerConfig"]
srv["ipAddress"] = "127.0.0.1"
srv["managementIpAddress"] = "127.0.0.1"
srv["port"] = int(port)
srv["managementPort"] = int(mgmt_p)
srv["metricsPort"] = int(met_p)
srv["interCommPort"] = int(inter_p)
srv["httpsEnabled"] = False
srv["interCommTLSEnabled"] = False
srv["openAiSupport"] = "vllm"

# 配置 Qwen3-30B-A3B MoE 模型与前缀缓存插件（32K 上下文完整落在原生 40960 位置编码内）
bk = cfg["BackendConfig"]
bk["npuDeviceIds"] = [json.loads(npu_json)]
bk["tokenizerProcessNumber"] = 4
bk["interNodeTLSEnabled"] = False
bk["multiNodesInferPort"] = int(mn_p)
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

# 开启调度器前缀缓存与高并发批处理参数（MindIE 要求 maxPrefillTokens >= maxInputTokenLen）
sc = bk["ScheduleConfig"]
sc["maxPrefillBatchSize"] = 64
sc["maxPrefillTokens"] = 24576
sc["maxBatchSize"] = 128
sc["maxIterTimes"] = 2048
sc["enablePrefixCache"] = True

with open(dst, "w", encoding="utf-8") as f:
    json.dump(cfg, f, indent=4, ensure_ascii=False)
PY
  # 严格设置 config.json 权限为 640（满足 MindIE 启动门禁）
  chmod 640 "${conf_path}"

  local log_file="${LOG_DIR}/mindie_${tag}_${port}.log"
  echo "正在启动 MindIE [${tag}] | 端口=${port} | worldSize=${world_size} | NPUs=${npu_ids_json} | LCAL=${lcal_comm_id} | 模型=${model_path}"
  # 关键：将 MIES_INSTALL_PATH 指向独立实例目录，并用 LCAL_COMM_ID 隔离同机双活的 LCAL 通信建链端口
  (
    cd "${inst_dir}"
    export MIES_INSTALL_PATH="${inst_dir}"
    export MINDIE_LLM_PYTHON_LOG_PATH="${inst_dir}/logs"
    export LCAL_COMM_ID="${lcal_comm_id}"
    nohup ./bin/mindieservice_daemon >"${log_file}" 2>&1 </dev/null &
    echo $! > "${inst_dir}/daemon.pid"
  )
  LAST_DAEMON_PID="$(cat "${inst_dir}/daemon.pid")"
}

# 轮询 /v1/models 等待 MindIE 就绪，并实时检测守护进程存活（异常退出 2 秒内快败）
wait_mindie() {
  local port="$1"
  local tag="$2"
  local pid="$3"
  local logf="${LOG_DIR}/mindie_${tag}_${port}.log"
  local t0
  t0=$(date +%s)
  # 轮询上限 300×2s=600s，留足容器冷开机后双活同时从云盘冷加载 48 层权重的余量
  for _ in $(seq 1 300); do
    if ! kill -0 "${pid}" 2>/dev/null; then
      echo "  [FAIL] MindIE [${tag}] (PID=${pid}) 提前退出，最后 40 行日志：" >&2
      tail -n 40 "${logf}" >&2
      return 1
    fi
    if curl --noproxy '*' -sf "http://127.0.0.1:${port}/v1/models" >/dev/null 2>&1; then
      echo "  [OK] MindIE [${tag}] (127.0.0.1:${port}) 就绪，冷启动耗时 $(( $(date +%s) - t0 )) 秒（PID=${pid}）"
      return 0
    fi
    sleep 2
  done
  echo "  [FAIL] MindIE [${tag}] 启动超时，最后 40 行日志：" >&2
  tail -n 40 "${logf}" >&2
  return 1
}

# 打印全部昇腾副本健康状态与 4 卡 HBM 显存占用
show_status() {
  echo "=== 昇腾 4×910B1 MindIE 推理副本状态 ==="
  for p in 8101 8102; do
    if curl --noproxy '*' -sf "http://127.0.0.1:${p}/v1/models" >/dev/null 2>&1; then
      echo "  [健康] 127.0.0.1:${p} (Qwen3-30B-A3B)"
    else
      echo "  [离线] 127.0.0.1:${p}"
    fi
  done
  npu-smi info | grep -E "910B|No running|HBM-Usage|mindie" || true
}

case "${MODE}" in
  tp4)
    stop_all
    launch_mindie_instance "tp4" 8101 1126 1127 1121 1120 4 "[0, 1, 2, 3]" "${MODEL_BF16}"
    wait_mindie 8101 "tp4" "${LAST_DAEMON_PID}"
    ;;
  tp4_w8a8)
    stop_all
    launch_mindie_instance "tp4_w8a8" 8101 1126 1127 1121 1120 4 "[0, 1, 2, 3]" "${MODEL_W8A8}"
    wait_mindie 8101 "tp4_w8a8" "${LAST_DAEMON_PID}"
    ;;
  dual_tp2)
    stop_all
    # 双活模式：副本 A 占 NPU 0,1 (:8101, LCAL :10068)，副本 B 占 NPU 2,3 (:8102, LCAL :10069)
    launch_mindie_instance "tp2_a" 8101 1126 1127 1121 1120 2 "[0, 1]" "${MODEL_BF16}" "127.0.0.1:10068"
    PID_A="${LAST_DAEMON_PID}"
    launch_mindie_instance "tp2_b" 8102 1226 1227 1221 1220 2 "[2, 3]" "${MODEL_BF16}" "127.0.0.1:10069"
    PID_B="${LAST_DAEMON_PID}"
    wait_mindie 8101 "tp2_a" "${PID_A}"
    wait_mindie 8102 "tp2_b" "${PID_B}"
    ;;
  dual_tp2_w8a8)
    stop_all
    launch_mindie_instance "tp2_w8a8_a" 8101 1126 1127 1121 1120 2 "[0, 1]" "${MODEL_W8A8}" "127.0.0.1:10068"
    PID_A="${LAST_DAEMON_PID}"
    launch_mindie_instance "tp2_w8a8_b" 8102 1226 1227 1221 1220 2 "[2, 3]" "${MODEL_W8A8}" "127.0.0.1:10069"
    PID_B="${LAST_DAEMON_PID}"
    wait_mindie 8101 "tp2_w8a8_a" "${PID_A}"
    wait_mindie 8102 "tp2_w8a8_b" "${PID_B}"
    ;;
  status)
    show_status
    ;;
  stop)
    stop_all
    show_status
    ;;
  *)
    echo "用法: bash $0 {tp4|tp4_w8a8|dual_tp2|dual_tp2_w8a8|status|stop}" >&2
    exit 1
    ;;
esac
