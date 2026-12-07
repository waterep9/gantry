#!/bin/sh
# 容器入口：先按需灌入演示数据，再启动指定角色。
# 生产部署时应删掉 seed 分支，只保留 serve。
set -e

ROLE="${1:-serve}"

case "$ROLE" in
  serve)
    if [ "${GANTRY_SEED_ON_START:-true}" = "true" ]; then
      # 上游可能还没就绪：失败不阻断启动，只在日志里提示
      gantry seed --demo-url "${GANTRY_DEMO_BASE_URL:-http://upstream:8099}" || \
        echo "[gantry] seed 失败（上游未就绪？），跳过预置数据"
    fi
    exec gantry serve --host 0.0.0.0 --port "${GANTRY_PORT:-8080}"
    ;;
  upstream)
    exec gantry upstream --port "${GANTRY_PORT:-8099}"
    ;;
  *)
    exec "$@"
    ;;
esac
