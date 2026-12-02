#!/usr/bin/env bash
# R056 对账交接包一键复走：重建演示实例 -> 生成两边材料 -> 重算 -> 验收单/补签 -> 全量校验。
# 仅需 Python 3.11+ 标准库与仓库内 mantlecut 包；全程只监听 127.0.0.1 临时端口。
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT"

echo "[run] 语法编译检查"
python3 -m compileall -q handoff

echo "[run] 清理旧产物（handoff_pack/ 与 handoff_work/ 均为可再生物）"
rm -rf handoff_pack handoff_work

echo "[run] 构建交接包"
python3 -m handoff.cli all

echo "[run] 校验与复现比对"
python3 -m handoff.cli verify

echo
echo "=== R056 对账交接包复走完成 ==="
echo "交接包目录 : $ROOT/handoff_pack"
echo "首轮验收单 : $ROOT/handoff_pack/acceptance/验收单_R056_首轮已证实份额.md"
echo "补签附录   : $ROOT/handoff_pack/acceptance/验收单_R056_补签附录_LOT-2.md"
echo "对账报告   : $ROOT/handoff_pack/reconciliation/recompute_report.md"
echo "包内独立复算: $ROOT/handoff_pack/reconcile.sh"
