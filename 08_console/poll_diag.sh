#!/bin/bash
# 轮询自动诊断状态，直到出计划或超时
set -u
T="${PANEL_TOKEN:?请先 export PANEL_TOKEN=<你的面板令牌>}"
B=http://127.0.0.1:8787
for i in $(seq 1 30); do
  S=$(curl -s -m 8 -H "X-AIops-Token: $T" "$B/api/diag_state")
  echo "[$i] $S" | head -c 300
  echo
  if echo "$S" | grep -q '"running": false'; then
    echo "--- 结束 ---"
    break
  fi
  sleep 4
done
echo "--- 待批计划 ---"
T2=$T curl -s -m 8 -H "X-AIops-Token: $T" "$B/api/plans?tail=8" | head -c 400
echo
