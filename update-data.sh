#!/usr/bin/env bash
# 2026-12-03 起：index-signals.json / sector-trends.json 已停止生成。
# 本脚本只刷新原始数据线（指数 / ETF / 板块 / 机构 / 龙虎榜 / ETF 份额 / 宽基净流入），
# 再重建 etf-volume-events.json（ETF 放量页 L3 标记）。
set -e
cd "$(dirname "$0")"

pick_python() {
  for candidate in ".venv/bin/python" "python3" "python"; do
    if command -v "$candidate" >/dev/null 2>&1 || [ -x "$candidate" ]; then
      if "$candidate" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' >/dev/null 2>&1; then
        echo "$candidate"
        return 0
      fi
    fi
  done
  return 1
}

PY="$(pick_python)" || {
  echo "[ERROR] Python 3.10+ not found."
  exit 1
}

# 用法：./update-data.sh                  仅用磁盘现有 CSV 重建 etf-volume-events.json
#       ./update-data.sh fetch [--force]  先补落后的数据线（--force 忽略"今日已补齐"标记）再重建
MODE="${1:-fetch}"
case "$MODE" in
  fetch|--fetch|-f)
    shift
    echo "============================================================"
    echo "  SignalHub 更新数据（先补齐再重建）"
    echo "  （2026-12-03 起：指数顶底信号 / 板块趋势产物已停止生成）"
    echo "============================================================"
    echo
    exec "$PY" pipeline/refresh_and_rebuild.py "$@"
    ;;
  rebuild|--rebuild-only)
    echo "============================================================"
    echo "  SignalHub 仅重建 etf-volume-events.json"
    echo "  （2026-12-03 起：指数顶底信号 / 板块趋势产物已停止生成）"
    echo "============================================================"
    echo
    ;;
  *)
    echo "[ERROR] unknown mode: $MODE (expected 'fetch' or 'rebuild')"
    exit 1
    ;;
esac

echo "Building..."
echo
exec "$PY" pipeline/build_dashboard.py
