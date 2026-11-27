#!/bin/sh
# Atlas 命令的统一入口。
#   scripts/atlas.sh run <python 模块> [参数...]    用仓库 .venv 执行 `python -m <模块> [参数...]`，环境取自 ~/.config/atlas/atlas.env
# 环境文件里有数据库口令、令牌，这个脚本不打印它们（不 echo 任何变量，不开 set -x）。
set -eu
ROOT=$(cd "$(dirname "$0")/.." && pwd)
ENV_FILE="$HOME/.config/atlas/atlas.env"

case "${1:-}" in
run)
    [ $# -ge 2 ] || { echo "usage: atlas.sh run <module> [args...]" >&2; exit 2; }
    [ -r "$ENV_FILE" ] || { echo "atlas.sh: cannot read $ENV_FILE" >&2; exit 1; }
    shift
    module=$1
    shift
    cd "$ROOT"
    set -a
    # shellcheck disable=SC1090
    . "$ENV_FILE"
    set +a
    PYTHONPATH="$ROOT${PYTHONPATH:+:$PYTHONPATH}"
    export PYTHONPATH
    exec "$ROOT/.venv/bin/python" -m "$module" "$@"
    ;;
*)
    echo "usage: atlas.sh run <module> [args...]" >&2
    exit 2
    ;;
esac
