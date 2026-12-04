#!/bin/bash
# 模拟两路告警：Alertmanager 格式 / 简单格式
set -u
T="${PANEL_TOKEN:?请先 export PANEL_TOKEN=<你的面板令牌>}"
B=http://127.0.0.1:8787

echo "=== 1. 简单格式（手工） ==="
curl -s -m 15 -X POST -H "X-AIops-Token: $T" -H "Content-Type: application/json" \
  -d '{"reason":"用户投诉 infer 很慢","severity":"critical"}' \
  "$B/api/alert" | head -c 300
echo

echo "=== 2. Alertmanager 格式（resolved，应只记录不诊断） ==="
curl -s -m 15 -X POST -H "X-AIops-Token: $T" -H "Content-Type: application/json" \
  -d '{"version":"4","status":"resolved","alerts":[{"status":"resolved","labels":{"alertname":"HighLatency"}}]}' \
  "$B/api/alert" | head -c 240
echo

echo "=== 3. 不带令牌（应 401） ==="
curl -s -m 10 -X POST -H "Content-Type: application/json" \
  -d '{"reason":"x"}' "$B/api/alert" | head -c 160
echo

echo "=== 4. 等诊断出结果 ==="
for i in $(seq 1 25); do
  S=$(curl -s -m 8 -H "X-AIops-Token: $T" "$B/api/diag_state")
  echo "[$i] $(echo "$S" | head -c 220)"
  if echo "$S" | grep -q '"running": false'; then break; fi
  sleep 5
done
echo

echo "=== 5. 告警台账 ==="
tail -3 /root/aiops2/state/alerts.jsonl 2>/dev/null | cut -c1-200
