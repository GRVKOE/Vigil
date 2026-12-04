#!/bin/bash
# 验证第二轮接口（只读优先，写接口只做"拒绝/确认词"这类安全用例）
set -u
T="${PANEL_TOKEN:?请先 export PANEL_TOKEN=<你的面板令牌>}"
B="http://127.0.0.1:8787"
say() { echo; echo "=== $1 ==="; }
H=(-H "X-AIops-Token: $T" -H "Content-Type: application/json")

say "cases"
curl -s -m 10 "${H[@]}" "$B/api/cases" | head -c 300

say "case status"
curl -s -m 20 "${H[@]}" "$B/api/case/status" | head -c 220

say "watch"
curl -s -m 15 "${H[@]}" "$B/api/watch" | head -c 260

say "notify"
curl -s -m 15 "${H[@]}" "$B/api/notify" | head -c 220

say "rbac"
curl -s -m 30 "${H[@]}" "$B/api/rbac" | head -c 260

say "dirs"
curl -s -m 10 "${H[@]}" "$B/api/dirs" | head -c 240

say "write without token (expect 401)"
curl -s -m 10 -X POST "$B/api/reject" -d '{"plan_id":"x"}' | head -c 160

say "inject without confirm (expect 400)"
curl -s -m 10 "${H[@]}" -X POST "$B/api/case/inject" -d '{"key":"delay"}' | head -c 200

say "watch stop without confirm (expect 400)"
curl -s -m 10 "${H[@]}" -X POST "$B/api/watch" -d '{"action":"stop"}' | head -c 200

say "fault invalid action (expect 400)"
curl -s -m 10 "${H[@]}" -X POST "$B/api/fault" -d '{"action":"rm","confirm":"fault"}' | head -c 200
