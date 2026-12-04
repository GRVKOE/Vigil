#!/bin/bash
# 用 API 造一个待批计划（从最近一次 RCA）
set -u
T="${PANEL_TOKEN:?请先 export PANEL_TOKEN=<你的面板令牌>}"
curl -s -m 30 -X POST \
  -H "X-AIops-Token: $T" -H "Content-Type: application/json" \
  -d '{}' http://127.0.0.1:8787/api/plan | head -c 500
echo
