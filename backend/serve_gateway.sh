#!/usr/bin/env bash
# 誉天开放平台 — 后端网关与预置 Web 控制台常驻启停脚本（默认绑定容器公网映射端口 :9001）
# 保存路径：section_2_finall_project/backend/serve_gateway.sh
# 运行命令：
#   bash serve_gateway.sh start prod_12gpu   # 启动真实 12 卡生产网关（默认，监听 0.0.0.0:9001）
#   bash serve_gateway.sh start lab_small    # 启动轻量课堂模式网关（监听 0.0.0.0:9001）
#   bash serve_gateway.sh start dev_mock     # 同时拉起模拟双集群与网关（零卡演示模式）
#   bash serve_gateway.sh status             # 查看进程状态、监听端口与 /api/v1/health
#   bash serve_gateway.sh stop               # 停止网关（及可能运行的模拟上游）
set -euo pipefail

CMD="${1:-status}"
PROFILE="${2:-prod_12gpu}"

# 定位工程根目录与 backend 目录，确保任意工作目录执行均正常
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
DATA_DIR="${DATA_DIR:-${SCRIPT_DIR}/data}"
LOG_DIR="${LOG_DIR:-${SCRIPT_DIR}/logs}"
mkdir -p "${DATA_DIR}" "${LOG_DIR}"

# 优先使用独立隔离的网关环境（backend/.venv 或 /opt/miniforge/envs/yutian_gw），未创建时回退 python3
if [ -n "${GATEWAY_PYTHON:-}" ] && [ -x "${GATEWAY_PYTHON}" ]; then
  PY_BIN="${GATEWAY_PYTHON}"
elif [ -x "${SCRIPT_DIR}/.venv/bin/python" ]; then
  PY_BIN="${SCRIPT_DIR}/.venv/bin/python"
elif [ -x "/opt/miniforge/envs/yutian_gw/bin/python" ]; then
  PY_BIN="/opt/miniforge/envs/yutian_gw/bin/python"
else
  PY_BIN="$(command -v python3)"
fi

# 容器默认监听 0.0.0.0:9001（对应云平台固定开放端口），支持通过 PORT 覆盖（如备用 :9002）
HOST="${HOST:-0.0.0.0}"
PORT="${PORT:-9001}"
# SQLite 数据文件放在容器本地盘（切勿放 NAS/NFS 避免 WAL 文件锁异常）
DB_PATH="${DB_PATH:-${DATA_DIR}/yutian_platform.db}"
export DATABASE_URL="${DATABASE_URL:-sqlite+aiosqlite:///${DB_PATH}}"
export FRONTEND_DIST_DIR="${FRONTEND_DIST_DIR:-${PROJECT_ROOT}/frontend/dist}"
export no_proxy="127.0.0.1,localhost,${no_proxy:-}"
export NO_PROXY="${no_proxy}"

PID_GW="${DATA_DIR}/gateway_${PORT}.pid"
PID_MOCK="${DATA_DIR}/mock_upstream.pid"
LOG_GW="${LOG_DIR}/gateway_${PORT}.log"
LOG_MOCK="${LOG_DIR}/mock_upstream.log"

# 安全停止指定端口的网关进程及模拟上游
stop_gateway() {
  if [ -f "${PID_GW}" ]; then
    local pid
    pid="$(cat "${PID_GW}" || true)"
    if [ -n "${pid}" ] && kill -0 "${pid}" 2>/dev/null; then
      kill "${pid}" 2>/dev/null || true
    fi
    rm -f "${PID_GW}"
  fi
  pkill -f "[u]vicorn app.main:app.*--port ${PORT}" 2>/dev/null || true
  if [ -f "${PID_MOCK}" ]; then
    local mpid
    mpid="$(cat "${PID_MOCK}" || true)"
    if [ -n "${mpid}" ] && kill -0 "${mpid}" 2>/dev/null; then
      kill "${mpid}" 2>/dev/null || true
    fi
    rm -f "${PID_MOCK}"
  fi
  sleep 2
}

# 检查网关健康状态
show_status() {
  echo "=== 誉天开放平台网关运行状态 (0.0.0.0:${PORT}) ==="
  if curl --noproxy '*' -sf "http://127.0.0.1:${PORT}/api/v1/health"; then
    echo ""
    echo "[正常] 网关服务在线，前端托管目录: ${FRONTEND_DIST_DIR}"
  else
    echo "[离线] 端口 ${PORT} 未响应 /api/v1/health"
  fi
}

case "${CMD}" in
  start)
    stop_gateway
    CFG_FILE="${SCRIPT_DIR}/configs/clusters.${PROFILE}.yaml"
    if [ ! -f "${CFG_FILE}" ]; then
      echo "[错误] 找不到集群配置文件: ${CFG_FILE}（可选: prod_12gpu | lab_small | dev_mock）" >&2
      exit 1
    fi
    if [ ! -f "${FRONTEND_DIST_DIR}/index.html" ]; then
      echo "[警告] 未找到预构建前端 ${FRONTEND_DIST_DIR}/index.html，仅提供 API 服务" >&2
    fi

    # 若指定 dev_mock 模式，先后台启动 8 端口模拟异构双集群
    if [ "${PROFILE}" = "dev_mock" ]; then
      echo "正在启动零卡模拟异构双集群 (mock_upstream.py)..."
      (
        cd "${SCRIPT_DIR}"
        nohup "${PY_BIN}" mock_upstream.py >"${LOG_MOCK}" 2>&1 &
        echo $! >"${PID_MOCK}"
      )
      sleep 2
    fi

    export CLUSTERS_CONFIG="${CFG_FILE}"
    echo "正在启动誉天开放平台网关 (${HOST}:${PORT} | profile=${PROFILE} | db=${DB_PATH})..."
    (
      cd "${SCRIPT_DIR}"
      nohup "${PY_BIN}" -m uvicorn app.main:app \
        --host "${HOST}" \
        --port "${PORT}" \
        --proxy-headers \
        --forwarded-allow-ips='*' \
        >"${LOG_GW}" 2>&1 &
      echo $! >"${PID_GW}"
    )

    for _ in $(seq 1 30); do
      if curl --noproxy '*' -sf "http://127.0.0.1:${PORT}/api/v1/health" >/dev/null 2>&1; then
        echo "[就绪] 誉天开放平台网关已启动 -> http://${HOST}:${PORT}"
        show_status
        exit 0
      fi
      sleep 1
    done

    echo "[失败] 网关启动超时，最后 30 行日志：" >&2
    tail -n 30 "${LOG_GW}" >&2
    exit 1
    ;;

  stop)
    stop_gateway
    echo "[已停止] 誉天开放平台网关 (:${PORT})"
    ;;

  status)
    show_status
    ;;

  logs)
    tail -n 60 "${LOG_GW}"
    ;;

  *)
    echo "用法: bash $0 {start [prod_12gpu|lab_small|dev_mock]|status|stop|logs}" >&2
    exit 1
    ;;
esac
