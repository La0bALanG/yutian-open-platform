#!/usr/bin/env bash
# 誉天开放平台 — 12 卡异构双集群（8×NVIDIA L40S + 4×华为昇腾 910B1）课堂一键并行启停总控脚本
# 在 8×L40S 主机上单条命令即可同时编排两台集群：
#   1. 前置双集群体检：校验本机 8×L40S + 4 个 NAS 模型目录，以及 SSH 免密连通远端 4×昇腾 910B1；
#   2. 真并行拉起 12 卡：后台通过 SSH 远程拉起 4×910B1 MindIE 2.3 双活 W8A8（:8101/:8102），
#      同时前台拉起本机 8×L40S 全 4 池 6 实例（:8001~:8006）并自动通过 6/6 语义自检；
#   3. 自动拉起跨集群 SSH 加密隧道（infra/tunnel_bridge.sh）与 :9001 公网生产网关（prod_12gpu）；
#   4. 等待远端 4×910B1 就绪并执行双轮主动探活，强校验 8/8 物理副本全绿，打印 12 张卡实时显存与演示看板；
#   5. stop 子命令可同步清零 8×L40S + 4×910B1 全部 12 张卡与隧道/网关，一键止费。
# 保存路径：section_2_finall_project/start_class_demo.sh
# 运行命令：
#   bash start_class_demo.sh start          # 一键并行启动 8+4 全套 12 卡服务、隧道与网关（默认）
#   bash start_class_demo.sh status         # 同时巡检 8×L40S、4×910B1、隧道与网关实时状态
#   bash start_class_demo.sh quick-gateway  # 仅秒级重启 :9001 网关（不重拉 12 张卡模型）
#   bash start_class_demo.sh stop           # 下课一键同时停止 8+4 两台集群全部服务并清零 12 卡显存
# 临时覆盖昇腾端口示例（容器重建端口变更时免改配置文件）：
#   ASCEND_SSH_PORT=<新端口> bash start_class_demo.sh start
set -euo pipefail

# 读取子命令（默认执行 start）
CMD="${1:-start}"

# 自动定位工程根目录（优先脚本所在目录，单独拷贝时回落至持久化容器默认路径）
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if [ -f "${SCRIPT_DIR}/infra/nvidia_l40s/serve_8gpu_prod.sh" ] && [ -f "${SCRIPT_DIR}/backend/serve_gateway.sh" ]; then
  PROJECT_ROOT="${PROJECT_ROOT:-${SCRIPT_DIR}}"
else
  PROJECT_ROOT="${PROJECT_ROOT:-/root/work/yutian_platform}"
fi

# 放行本机回环绕过代理，防止本地探活和隧道检测被代理拦截
export no_proxy="127.0.0.1,localhost,${no_proxy:-}"
export NO_PROXY="${no_proxy}"

# 先暂存命令行显式传入的环境变量覆盖值（避免加载 tunnel.env 时被文件里的旧值冲掉）
CLI_ASC_KEY="${ASCEND_SSH_KEY:-}"
CLI_ASC_USER="${ASCEND_SSH_USER:-}"
CLI_ASC_HOST="${ASCEND_SSH_HOST:-}"
CLI_ASC_PORT="${ASCEND_SSH_PORT:-}"
CLI_ASC_MODE="${ASCEND_MODE:-}"

# 加载跨集群连接配置（优先 infra/tunnel.env，切勿将真实密钥与地址提交至 Git 仓库）
ENV_FILE="${TUNNEL_ENV_FILE:-${PROJECT_ROOT}/infra/tunnel.env}"
if [ -f "${ENV_FILE}" ]; then
  # shellcheck disable=SC1090
  source "${ENV_FILE}"
fi

# 合并最终生效的昇腾 4×910B1 连接与启动参数（命令行环境变量优先级高于 tunnel.env）
ASCEND_SSH_KEY="${CLI_ASC_KEY:-${ASCEND_SSH_KEY:-/root/.ssh/ascend_yutian.pem}}"
ASCEND_SSH_USER="${CLI_ASC_USER:-${ASCEND_SSH_USER:-ma-user}}"
ASCEND_SSH_HOST="${CLI_ASC_HOST:-${ASCEND_SSH_HOST:-}}"
ASCEND_SSH_PORT="${CLI_ASC_PORT:-${ASCEND_SSH_PORT:-22}}"
# 昇腾生产上线模式默认 dual_tp2_w8a8（2×TP=2 W8A8 双活，1.33M KV，23/24 精度）；可覆盖为 dual_tp2
ASCEND_MODE="${CLI_ASC_MODE:-${ASCEND_MODE:-dual_tp2_w8a8}}"
# 远端昇腾容器上的 MindIE 编排脚本路径（若不存在会自动从本机同步过去）
ASCEND_REMOTE_DIR="${ASCEND_REMOTE_DIR:-/home/ma-user/Project/yutian_stage2}"
ASCEND_REMOTE_SCRIPT="${ASCEND_REMOTE_DIR}/serve_4npu_moe_mindie.sh"

# 网关监听端口与默认运行档位（对应云平台固定开放端口 :9001）
PORT="${PORT:-9001}"
PROFILE="${PROFILE:-prod_12gpu}"
LOG_DIR="${LOG_DIR:-/root/work/yutian_infra/logs}"
mkdir -p "${LOG_DIR}"
ASCEND_START_LOG="${LOG_DIR}/class_ascend_start.log"

# 定位探活解析用 Python 解释器
if [ -x "${PROJECT_ROOT}/backend/.venv/bin/python" ]; then
  CHECK_PY="${PROJECT_ROOT}/backend/.venv/bin/python"
elif [ -x "/opt/miniforge/envs/vllm031/bin/python" ]; then
  CHECK_PY="/opt/miniforge/envs/vllm031/bin/python"
else
  CHECK_PY="$(command -v python3)"
fi

# 统一构造访问 4×昇腾 910B1 的免交互 SSH 参数数组
build_ascend_ssh_opts() {
  ASC_SSH_OPTS=(
    -o StrictHostKeyChecking=no
    -o UserKnownHostsFile=/dev/null
    -o BatchMode=yes
    -o ConnectTimeout=15
    -o ServerAliveInterval=30
    -o ServerAliveCountMax=3
  )
  if [ -n "${ASCEND_SSH_KEY}" ] && [ -f "${ASCEND_SSH_KEY}" ]; then
    ASC_SSH_OPTS+=(-i "${ASCEND_SSH_KEY}" -o IdentitiesOnly=yes)
  fi
}

# 封装在 4×昇腾 910B1 上执行远程命令的辅助函数
run_ascend_ssh() {
  build_ascend_ssh_opts
  ssh "${ASC_SSH_OPTS[@]}" -p "${ASCEND_SSH_PORT}" "${ASCEND_SSH_USER}@${ASCEND_SSH_HOST}" "$@"
}

# 校验昇腾连接参数完整且 SSH 免密可连通，若远端缺少启动脚本则自动同步
check_ascend_connection() {
  if [ -z "${ASCEND_SSH_HOST}" ] || [[ "${ASCEND_SSH_HOST}" == *"<"* ]]; then
    echo "[错误] 未配置昇腾主机地址 ASCEND_SSH_HOST。" >&2
    echo "       请先配置 ${ENV_FILE}（可参考 infra/tunnel.env.example），或通过环境变量传入：" >&2
    echo "       ASCEND_SSH_HOST=<主机> ASCEND_SSH_PORT=<端口> ASCEND_SSH_KEY=<私钥> bash $0 start" >&2
    exit 1
  fi
  if [ -n "${ASCEND_SSH_KEY}" ] && [ ! -f "${ASCEND_SSH_KEY}" ]; then
    echo "[错误] 找不到昇腾 SSH 私钥文件：${ASCEND_SSH_KEY}" >&2
    exit 1
  fi
  if [ -f "${ASCEND_SSH_KEY}" ]; then
    chmod 600 "${ASCEND_SSH_KEY}" 2>/dev/null || true
  fi

  # 测试 SSH 免密连通并验证 4 张 910B1 在线
  local npu_cnt
  npu_cnt="$(run_ascend_ssh 'source /opt/hcie/hcie-env.sh && npu-smi info -l | grep -c "NPU ID"' 2>/dev/null || echo "0")"
  if [ "${npu_cnt}" -lt 4 ]; then
    echo "[错误] 无法连上 4×昇腾 910B1（${ASCEND_SSH_USER}@${ASCEND_SSH_HOST}:${ASCEND_SSH_PORT}）或检测到 NPU 数量异常（${npu_cnt}）。" >&2
    echo "       请确认昇腾容器已开机、SSH 端口与私钥正确。" >&2
    exit 1
  fi
  echo "  [OK] SSH 免密连通 4×昇腾 910B1（检测到 ${npu_cnt} 张 NPU）"

  # 同步最新版 serve_4npu_moe_mindie.sh 至远端昇腾容器，确保脚本版本一致
  build_ascend_ssh_opts
  run_ascend_ssh "mkdir -p '${ASCEND_REMOTE_DIR}'"
  scp "${ASC_SSH_OPTS[@]}" -P "${ASCEND_SSH_PORT}" \
    "${PROJECT_ROOT}/infra/ascend_910b1/serve_4npu_moe_mindie.sh" \
    "${ASCEND_SSH_USER}@${ASCEND_SSH_HOST}:${ASCEND_REMOTE_SCRIPT}" >/dev/null
  run_ascend_ssh "chmod +x '${ASCEND_REMOTE_SCRIPT}'"
  echo "  [OK] 昇腾编排脚本已同步至 ${ASCEND_REMOTE_SCRIPT}"
}

# 步骤 1：双集群前置体检（8×L40S + 4×910B1 + 模型权重 + 前端产物）
preflight_check() {
  echo "============================================================"
  echo "  誉天开放平台 — 12 卡异构双集群（8×L40S + 4×910B1）前置体检"
  echo "============================================================"

  # 校验本地核心脚本齐全
  if [ ! -f "${PROJECT_ROOT}/infra/nvidia_l40s/serve_8gpu_prod.sh" ] || [ ! -f "${PROJECT_ROOT}/backend/serve_gateway.sh" ]; then
    echo "[错误] 未在 ${PROJECT_ROOT} 找到完整工程目录，请检查 PROJECT_ROOT。" >&2
    exit 1
  fi

  # 校验 8 张 NVIDIA L40S 可见
  local gpu_cnt
  gpu_cnt="$(nvidia-smi --query-gpu=index --format=csv,noheader 2>/dev/null | wc -l | tr -d ' ')"
  if [ "${gpu_cnt}" -lt 8 ]; then
    echo "[错误] 本机仅检测到 ${gpu_cnt} 张 GPU，需 8×L40S 实例。" >&2
    exit 1
  fi
  echo "  [OK] 本机检测到 ${gpu_cnt} 张 NVIDIA L40S"

  # 校验 4 个 NAS 模型目录存在
  for mdir in \
    "${MODEL_27B:-/root/nas/test01/Qwen3.8-27B-FP8}" \
    "${MODEL_FLASH:-/root/nas/stage2_quant/Qwen3-8B-FP8}" \
    "${MODEL_EMBED:-/root/nas/model/Qwen/Qwen3-Embedding-8B}" \
    "${MODEL_RERANK:-/root/nas/model/Qwen/Qwen3-Reranker-8B}"; do
    if [ ! -d "${mdir}" ]; then
      echo "[错误] 缺少 NAS 模型目录：${mdir}" >&2
      exit 1
    fi
  done
  echo "  [OK] 本机 4 个 NAS 模型目录就绪"

  # 校验远端 4×昇腾 910B1 连通性与模型目录
  check_ascend_connection

  # 校验前端预编译静态文件存在
  if [ -f "${PROJECT_ROOT}/frontend/dist/index.html" ]; then
    echo "  [OK] 预编译前端控制台 dist/ 就绪"
  else
    echo "  [警告] 未发现 frontend/dist/index.html，仅提供 API 服务"
  fi
}

# 等待后台远端昇腾 4×910B1 双活启动完成，并每隔 20 秒输出一次当前层加载进度
wait_ascend_task() {
  local asc_pid="$1"
  local t0
  t0="$(date +%s)"
  echo ""
  echo ">>> 8×L40S 与公网网关已先行就绪，正在等待远端 4×昇腾 910B1（${ASCEND_MODE}）加载完成..."
  echo "    实时日志：${ASCEND_START_LOG}"

  while kill -0 "${asc_pid}" 2>/dev/null; do
    local elapsed=$(( $(date +%s) - t0 ))
    # 从远端最新 8101 日志提取层加载进度（自动兼容 W8A8 与 BF16 两种模式），方便老师掌握启动倒计时
    local prog
    prog="$(run_ascend_ssh 'f=$(ls -t /home/ma-user/Project/work/yutian_ascend/logs/mindie_*_8101.log 2>/dev/null | head -n 1); [ -n "$f" ] && tail -c 180 "$f" | tr "\r" "\n" | grep "Loading selected layers" | tail -n 1' 2>/dev/null || true)"
    if [ -n "${prog}" ]; then
      echo "    [昇腾加载中 | 已等待 ${elapsed}s] ${prog}"
    else
      echo "    [昇腾加载中 | 已等待 ${elapsed}s] 正在初始化 MindIE 引擎与 HCCS 通信域..."
    fi
    sleep 20
  done

  # 收集后台远端任务退出码，异常时打印最后 40 行日志立即定位
  if ! wait "${asc_pid}"; then
    echo "[错误] 远端 4×昇腾 910B1 启动失败，日志末尾如下：" >&2
    tail -n 40 "${ASCEND_START_LOG}" >&2
    exit 1
  fi
  echo "  [OK] 远端 4×昇腾 910B1 双活实例（:8101/:8102）已全部就绪！"
  tail -n 6 "${ASCEND_START_LOG}"
}

# 触发双轮主动探活强校验 8/8 物理副本全绿，并打印 12 卡显存与课堂演示速查看板
probe_and_print_summary() {
  echo ""
  echo ">>> 正在执行全 12 卡 8/8 物理副本双轮主动探活核验..."
  "${CHECK_PY}" - "${PORT}" <<'PYEOF'
import json
import sys
import time
import urllib.request

port = sys.argv[1]
base = f"http://127.0.0.1:{port}"
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

def call(method: str, path: str, body=None, token=None):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(f"{base}{path}", data=data, headers=headers, method=method)
    with opener.open(req, timeout=20) as resp:
        return json.loads(resp.read().decode("utf-8"))

tok = call("POST", "/api/v1/auth/login", {"email": "demo@yutian.ai", "password": "Demo123456"})["access_token"]
st = {}
for _ in range(2):
    st = call("POST", "/api/v1/clusters/probe", token=tok)
    time.sleep(0.5)
h = call("GET", "/api/v1/health")
healthy = h.get("healthy_endpoints", 0)
total = h.get("total_endpoints", 0)
print(f"  网关模式: {h.get('env_mode')} | 物理副本健康: {healthy}/{total}")
for pool in st.get("pools", []):
    for ep in pool.get("endpoints", []):
        tag = "[绿灯]" if ep["healthy"] else "[离线]"
        rtt = f"{ep['last_latency_ms']} ms" if ep["healthy"] else (ep.get("last_error") or "unreachable")
        print(f"    {tag} [{pool['cluster']:12s}] {ep['id']:16s} ({ep['engine']:6s} | {ep['devices']:16s}) -> {rtt}")
if healthy != total or total != 8:
    print(f"  [警告] 尚有副本未就绪（{healthy}/{total}），请检查隧道与引擎日志！", file=sys.stderr)
    sys.exit(1)
print("  [PASS] 12 张异构卡 6 推理池 8/8 物理副本全部绿灯在线！")
PYEOF

  echo ""
  echo "=== [集群 A] 8×NVIDIA L40S 实时显存 ==="
  nvidia-smi --query-gpu=index,name,memory.used,memory.total,temperature.gpu --format=csv

  echo ""
  echo "=== [集群 B] 4×华为昇腾 910B1 实时显存 ==="
  run_ascend_ssh 'source /opt/hcie/hcie-env.sh && npu-smi info | grep -E "910B|HBM-Usage|python|No running"' || true

  echo ""
  echo "============================================================"
  echo "  誉天开放平台 12 卡双集群全套服务已就绪！课堂演示速查卡"
  echo "============================================================"
  echo "  1. 平台统一入口 : 浏览器访问云平台映射给 :${PORT} 的公网地址（本机 http://127.0.0.1:${PORT}）"
  echo "  2. Swagger 文档 : http://<公网映射地址>/docs"
  echo "  3. 课堂演示账号 :"
  echo "     - 干净开发者号（已实名 / 预充 ¥50）  : demo@yutian.ai / Demo123456"
  echo "     - 管理员演示号（已实名 / 预充 ¥1000）: admin@yutian.ai / Admin123456"
  echo "     - 压测满屏大盘号（360+ 次跨集群记录）: s2_164d1894@yutian.ai / Password123!"
  echo "  4. 课堂拔网线演示:"
  echo "     - 切断昇腾隧道: bash ${PROJECT_ROOT}/infra/tunnel_bridge.sh stop"
  echo "     - 一键恢复自愈: bash ${PROJECT_ROOT}/infra/tunnel_bridge.sh start"
  echo "  5. 下课一键清零 : bash ${PROJECT_ROOT}/start_class_demo.sh stop"
  echo "============================================================"
}

case "${CMD}" in
  start)
    preflight_check

    # 1. 先停掉可能残留的旧网关与旧隧道，避免占用端口
    echo ""
    echo ">>> [1/5] 清理本机旧残留网关与隧道..."
    PORT="${PORT}" bash "${PROJECT_ROOT}/backend/serve_gateway.sh" stop >/dev/null 2>&1 || true
    bash "${PROJECT_ROOT}/infra/tunnel_bridge.sh" stop >/dev/null 2>&1 || true

    # 2. 后台发车：通过 SSH 远程并行拉起 4×昇腾 910B1 双活实例（冷盘加载约 6~7 分钟，与本机 8×L40S 并行省时）
    echo ">>> [2/5] 后台并行拉起远端 4×昇腾 910B1（${ASCEND_MODE}，:8101/:8102）..."
    run_ascend_ssh "bash '${ASCEND_REMOTE_SCRIPT}' '${ASCEND_MODE}' </dev/null" >"${ASCEND_START_LOG}" 2>&1 </dev/null &
    ASCEND_BG_PID=$!

    # 3. 前台并行拉起本机 8×L40S 全 4 池 6 实例并自动通过 6/6 自检（约 2~3 分钟）
    echo ">>> [3/5] 前台并行拉起本机 8×L40S 全 4 池 6 实例（:8001~:8006）..."
    bash "${PROJECT_ROOT}/infra/nvidia_l40s/serve_8gpu_prod.sh" start </dev/null

    # 4. 建立跨集群 SSH 加密隧道守护（传入 TUNNEL_ENV_FILE=/dev/null 确保命令行覆盖端口生效，不被旧 tunnel.env 覆写）
    echo ">>> [4/5] 建立跨集群 SSH 加密隧道并启动 :${PORT} 生产网关（profile=${PROFILE}）..."
    TUNNEL_ENV_FILE=/dev/null \
      ASCEND_SSH_KEY="${ASCEND_SSH_KEY}" \
      ASCEND_SSH_USER="${ASCEND_SSH_USER}" \
      ASCEND_SSH_HOST="${ASCEND_SSH_HOST}" \
      ASCEND_SSH_PORT="${ASCEND_SSH_PORT}" \
      bash "${PROJECT_ROOT}/infra/tunnel_bridge.sh" start </dev/null
    PORT="${PORT}" bash "${PROJECT_ROOT}/backend/serve_gateway.sh" start "${PROFILE}" </dev/null

    # 5. 等待远端 4×昇腾 910B1 就绪并强校验全 12 卡 8/8 物理副本绿灯
    echo ">>> [5/5] 等待昇腾双活就绪并执行 8/8 全绿终检..."
    wait_ascend_task "${ASCEND_BG_PID}"
    probe_and_print_summary
    ;;

  quick-gateway)
    echo ">>> 仅秒级重启 :${PORT} 生产网关（保留已运行的 12 张卡与隧道）..."
    PORT="${PORT}" bash "${PROJECT_ROOT}/backend/serve_gateway.sh" start "${PROFILE}" </dev/null
    probe_and_print_summary
    ;;

  status)
    echo "=== 1. 本机 8×L40S 推理实例 ==="
    bash "${PROJECT_ROOT}/infra/nvidia_l40s/serve_8gpu_prod.sh" status
    echo ""
    echo "=== 2. 跨集群 SSH 加密隧道 ==="
    bash "${PROJECT_ROOT}/infra/tunnel_bridge.sh" status
    echo ""
    echo "=== 3. 公网生产网关 (:${PORT}) ==="
    PORT="${PORT}" bash "${PROJECT_ROOT}/backend/serve_gateway.sh" status
    echo ""
    echo "=== 4. 远端 4×昇腾 910B1 推理实例 ==="
    if [ -n "${ASCEND_SSH_HOST}" ]; then
      run_ascend_ssh "bash '${ASCEND_REMOTE_SCRIPT}' status" || true
    else
      echo "  [提示] 未配置 ASCEND_SSH_HOST，跳过远端昇腾巡检"
    fi
    ;;

  stop)
    echo ">>> 正在下课一键收尾：同时停止公网网关、跨集群隧道、8×L40S（6 实例）与 4×昇腾 910B1（2 实例）..."
    PORT="${PORT}" bash "${PROJECT_ROOT}/backend/serve_gateway.sh" stop || true
    bash "${PROJECT_ROOT}/infra/tunnel_bridge.sh" stop || true
    bash "${PROJECT_ROOT}/infra/nvidia_l40s/serve_8gpu_prod.sh" stop
    if [ -n "${ASCEND_SSH_HOST}" ]; then
      echo ">>> 正在通过 SSH 停止远端 4×昇腾 910B1 MindIE 实例并核验 NPU 清零..."
      run_ascend_ssh "bash '${ASCEND_REMOTE_SCRIPT}' stop" || true
    fi
    echo "=== 全部 12 张异构卡服务已停止，确认 GPU 全 0 MiB 且 NPU 无运行进程后即可关机止费 ==="
    ;;

  *)
    echo "用法: bash $0 {start|status|quick-gateway|stop}" >&2
    exit 1
    ;;
esac
