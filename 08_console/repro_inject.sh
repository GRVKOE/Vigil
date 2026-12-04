#!/bin/bash
# 复现：通过 API 注入 wrong-image，看镜像是否变化、返回什么
set -u
T="${PANEL_TOKEN:?请先 export PANEL_TOKEN=<你的面板令牌>}"
B=http://127.0.0.1:8787

echo "=== 注入前 ==="
timeout 15 kubectl -n aiops-v2 get deploy ai-infer -o jsonpath='{.spec.template.spec.containers[0].image}'; echo

echo "=== 调用 /api/case/inject ==="
curl -s -m 120 -X POST -H "X-AIops-Token: $T" -H "Content-Type: application/json" \
  -d '{"key":"wrong-image","confirm":"inject"}' "$B/api/case/inject"
echo

echo "=== 注入后镜像 ==="
timeout 15 kubectl -n aiops-v2 get deploy ai-infer -o jsonpath='{.spec.template.spec.containers[0].image}'; echo

echo "=== 页面看到的现场（/api/case/status）==="
curl -s -m 60 -H "X-AIops-Token: $T" "$B/api/case/status" | head -c 400
echo
