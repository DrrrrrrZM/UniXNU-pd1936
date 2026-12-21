#!/bin/bash
# 在 macOS 上一键完成：把 128 MiB 原始 Data 种子长到 GIB GiB（最小 3），并自检。
# 用法： bash grow.sh 3
set -euo pipefail
cd "$(dirname "$0")"
GIB=${1:-3}
mkdir -p out
echo "== seed-data-grow.py --gib $GIB"
python3 scripts/seed-data-grow.py --gib "$GIB" input/base-fixed2.dbr "out/data-${GIB}g.dbr"
echo "== check"
python3 check_grown.py "out/data-${GIB}g.dbr" --gib "$GIB"
echo "== sha256"
shasum -a 256 "out/data-${GIB}g.dbr"
echo "== done: out/data-${GIB}g.dbr"
