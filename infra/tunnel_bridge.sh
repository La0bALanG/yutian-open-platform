#!/usr/bin/env bash
# 誉天开放平台（阶段一/二跨集群互联）：SSH 本地端口转发加密隧道守护脚本
# 解决云端昇腾容器（及无公网 HTTP 端口的 N 卡容器）跨机打通网关问题，并避免推理引擎无鉴权暴露公网。
# 保存路径：section_2_finall_project/infra/tunnel_bridge.sh
# 运行命令：
#   cp infra/tunnel.env.example infra/tunnel.env && vim infra/tunnel.env
#   bash infra/tunnel_bridge.sh start    # 启动加密隧道守护（后台自动断线重连）
#   bash infra/tunnel_bridge.sh status   # 查看隧道进程与本地映射端口状态
#   bash infra/tunnel_bridge.sh stop     # 优雅停止全部隧道进程
set -euo pipefail

# 定位脚本所在目录与默认环境变量文件
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ENV_FILE="${TUNNEL_ENV_FILE:-${SCRIPT_DIR}/tunnel.env}"
RUN_DIR="${SCRIPT_DIR}/.tunnel_run"
mkdir -p "${RUN_DIR}"

# 若存在配置文件则加载连接参数（SSH 密钥、主机、端口及要转发的端口列表）
if [ -f "${ENV_FILE}" ]; then
  # shellcheck disable=SC1090
  source "${ENV_FILE}"
fi

# 昇腾 4×910B1 集群默认连接配置（实际使用时请在 tunnel.env 中覆盖，切勿将真实密钥写死进版本库）
ASCEND_SSH_KEY="${ASCEND_SSH_KEY:-}"
ASCEND_SSH_USER="${ASCEND_SSH_USER:-ma-user}"
ASCEND_SSH_HOST="${ASCEND_SSH_HOST:-}"
ASCEND_SSH_PORT="${ASCEND_SSH_PORT:-22}"
# 默认转发昇腾 2 组 TP=2 MindIE 副本端口（8101/8102）
ASCEND_FORWARD_PORTS="${ASCEND_FORWARD_PORTS:-8101 8102}"

# 可选：若网关与 L40S 算力机分离部署，同样可用加密隧道映射 N 卡端口（8001~8006）
NVIDIA_SSH_KEY="${NVIDIA_SSH_KEY:-}"
NVIDIA_SSH_USER="${NVIDIA_SSH_USER:-root}"
NVIDIA_SSH_HOST="${NVIDIA_SSH_HOST:-}"
NVIDIA_SSH_PORT="${NVIDIA_SSH_PORT:-22}"
NVIDIA_FORWARD_PORTS="${NVIDIA_FORWARD_PORTS:-8001 8002 8003 8004 8005 8006}"

# 封装单个集群的自动重连 SSH 隧道守护启动函数
start_cluster_tunnel() {
  local name="$1"
  local key="$2"
  local user="$3"
  local host="$4"
  local ssh_port="$5"
  local ports_str="$6"

  # 未配置主机地址时跳过该集群
  if [ -z "${host}" ]; then
    echo "[跳过] 未配置 ${name} 的 SSH 主机地址（${ENV_FILE}）"
    return 0
  fi

  local pid_file="${RUN_DIR}/${name}.pid"
  local log_file="${RUN_DIR}/${name}.log"
  if [ -f "${pid_file}" ] && kill -0 "$(cat "${pid_file}")" 2>/dev/null; then
    echo "[已运行] ${name} 隧道守护正在运行（PID=$(cat "${pid_file}")）"
    return 0
  fi

  # 拼装多端口本地转发参数（127.0.0.1:<port>:127.0.0.1:<port>）
  local forward_args=()
  for p in ${ports_str}; do
    forward_args+=(-L "127.0.0.1:${p}:127.0.0.1:${p}")
  done

  # 若提供了私钥文件则附加 -i 参数
  local key_args=()
  if [ -n "${key}" ]; then
    key_args=(-i "${key}" -o IdentitiesOnly=yes)
  fi

  # 在独立后台子进程中启动自动保活与断线重连循环
  (
    while true; do
      echo "[$(date '+%F %T')] 正在建立 ${name} SSH 加密隧道 -> ${user}@${host}:${ssh_port} (${ports_str})"
      ssh -N \
        "${key_args[@]}" \
        -o StrictHostKeyChecking=no \
        -o UserKnownHostsFile=/dev/null \
        -o BatchMode=yes \
        -o ServerAliveInterval=30 \
        -o ServerAliveCountMax=3 \
        -o ExitOnForwardFailure=yes \
        -o ConnectTimeout=15 \
        "${forward_args[@]}" \
        -p "${ssh_port}" "${user}@${host}" || true
      echo "[$(date '+%F %T')] ${name} 隧道断开，3 秒后自动重连..."
      sleep 3
    done
  ) >"${log_file}" 2>&1 </dev/null &

  local guard_pid=$!
  echo "${guard_pid}" >"${pid_file}"
  echo "[已启动] ${name} 隧道守护 PID=${guard_pid} | 映射本地端口: ${ports_str} | 日志: ${log_file}"
}

# 封装优雅停止单个集群隧道守护及其子 ssh 进程的函数
stop_cluster_tunnel() {
  local name="$1"
  local pid_file="${RUN_DIR}/${name}.pid"
  if [ -f "${pid_file}" ]; then
    local gpid
    gpid="$(cat "${pid_file}")"
    # 先停止子 ssh 进程再停止守护循环，避免残留孤儿进程
    pkill -P "${gpid}" 2>/dev/null || true
    kill "${gpid}" 2>/dev/null || true
    rm -f "${pid_file}"
    echo "[已停止] ${name} 隧道守护（原 PID=${gpid}）"
  else
    echo "[未运行] ${name} 无活跃隧道记录"
  fi
}

# 打印各集群守护状态及已转发端口的本地监听检测结果
show_status() {
  for name in ascend nvidia; do
    local pid_file="${RUN_DIR}/${name}.pid"
    if [ -f "${pid_file}" ] && kill -0 "$(cat "${pid_file}")" 2>/dev/null; then
      echo "  [在线] ${name} 隧道守护 PID=$(cat "${pid_file}")"
    else
      echo "  [离线] ${name} 隧道守护未运行"
    fi
  done
  echo "--- 本地映射端口探活（127.0.0.1） ---"
  for p in ${ASCEND_FORWARD_PORTS} ${NVIDIA_FORWARD_PORTS}; do
    # 使用 Bash 内置 /dev/tcp 探测监听状态，不依赖容器是否预装 nc/netcat
    if (echo >/dev/tcp/127.0.0.1/"${p}") 2>/dev/null; then
      echo "  127.0.0.1:${p} -> LISTENING"
    fi
  done
}

CMD="${1:-status}"
case "${CMD}" in
  start)
    start_cluster_tunnel "ascend" "${ASCEND_SSH_KEY}" "${ASCEND_SSH_USER}" "${ASCEND_SSH_HOST}" "${ASCEND_SSH_PORT}" "${ASCEND_FORWARD_PORTS}"
    start_cluster_tunnel "nvidia" "${NVIDIA_SSH_KEY}" "${NVIDIA_SSH_USER}" "${NVIDIA_SSH_HOST}" "${NVIDIA_SSH_PORT}" "${NVIDIA_FORWARD_PORTS}"
    sleep 2
    show_status
    ;;
  stop)
    stop_cluster_tunnel "ascend"
    stop_cluster_tunnel "nvidia"
    ;;
  status)
    show_status
    ;;
  *)
    echo "用法: bash $0 {start|stop|status}" >&2
    exit 1
    ;;
esac
