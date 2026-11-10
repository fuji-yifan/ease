#!/usr/bin/env bash
# 一键启动 EASE：后端 FastAPI（WSL）+ 前端 Vite（Windows 新窗口）
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT"

API_HOST="${API_HOST:-127.0.0.1}"
API_PORT="${API_PORT:-8787}"
FRONTEND_PORT="${FRONTEND_PORT:-5173}"
LOG_DIR="$ROOT/.local"
BACKEND_LOG="$LOG_DIR/backend.log"
BACKEND_PID=""

mkdir -p "$LOG_DIR"

cleanup() {
  if [[ -n "$BACKEND_PID" ]] && kill -0 "$BACKEND_PID" 2>/dev/null; then
    echo ""
    echo "停止后端 (pid $BACKEND_PID) ..."
    kill "$BACKEND_PID" 2>/dev/null || true
    wait "$BACKEND_PID" 2>/dev/null || true
  fi
}
trap cleanup EXIT INT TERM

health_ok() {
  curl -fsS "http://$API_HOST:$API_PORT/api/health" >/dev/null 2>&1
}

if health_ok; then
  echo "后端已在运行：http://$API_HOST:$API_PORT"
  OWNS_BACKEND=0
else
  if [[ ! -x "$ROOT/.venv/bin/python" ]]; then
    echo "未找到 $ROOT/.venv/bin/python，请先创建虚拟环境并安装依赖。" >&2
    exit 1
  fi
  echo "启动后端：http://$API_HOST:$API_PORT"
  PYTHONPATH="$ROOT" "$ROOT/.venv/bin/python" -m evolva.cli serve \
    --host "$API_HOST" --port "$API_PORT" >"$BACKEND_LOG" 2>&1 &
  BACKEND_PID=$!
  OWNS_BACKEND=1
  for _ in $(seq 1 60); do
    if health_ok; then
      break
    fi
    if ! kill -0 "$BACKEND_PID" 2>/dev/null; then
      echo "后端启动失败，最后日志：" >&2
      tail -n 40 "$BACKEND_LOG" >&2 || true
      exit 1
    fi
    sleep 0.5
  done
  if ! health_ok; then
    echo "后端 30 秒内未就绪，最后日志：" >&2
    tail -n 40 "$BACKEND_LOG" >&2 || true
    exit 1
  fi
  echo "后端就绪 (pid $BACKEND_PID)，日志：$BACKEND_LOG"
fi

if [[ "${SKIP_FRONTEND:-0}" == "1" ]]; then
  echo "SKIP_FRONTEND=1：跳过前端。"
  echo "  API : http://$API_HOST:$API_PORT/api"
  if [[ "$OWNS_BACKEND" -eq 1 ]]; then
    echo "按 Ctrl+C 停止后端。"
    wait "$BACKEND_PID"
  fi
  exit 0
fi

FRONTEND_DIR="$ROOT/frontend"
if [[ ! -d "$FRONTEND_DIR/node_modules" ]]; then
  echo "" >&2
  echo "缺少 frontend/node_modules。请先在 Windows PowerShell 执行：" >&2
  echo "  cd $(wslpath -w "$FRONTEND_DIR")" >&2
  echo "  npm install" >&2
  exit 1
fi

WIN_FRONTEND="$(wslpath -w "$FRONTEND_DIR")"
WIN_CMD="cd '$WIN_FRONTEND'; npm run dev -- --host 127.0.0.1 --port $FRONTEND_PORT --strictPort"

echo "在 Windows 新窗口启动前端 ..."
if ! powershell.exe -NoProfile -Command "Start-Process powershell -ArgumentList '-NoExit','-Command','$WIN_CMD'" >/dev/null 2>&1; then
  echo "无法通过 PowerShell 启动前端。请手动在 Windows PowerShell 执行：" >&2
  echo "  cd $WIN_FRONTEND" >&2
  echo "  npm run dev" >&2
  exit 1
fi

echo ""
echo "  前端: http://127.0.0.1:$FRONTEND_PORT"
echo "  API : http://$API_HOST:$API_PORT/api"
echo ""

if [[ "$OWNS_BACKEND" -eq 0 ]]; then
  echo "后端原本就在运行，本次脚本退出；前端窗口可单独关闭。"
  exit 0
fi

echo "按 Ctrl+C 停止后端（前端请在它自己的 Windows 窗口关闭）。"
wait "$BACKEND_PID"
