#!/bin/bash
# 验证 --json 的 stdout 是纯 JSON（能被 json.load 解析）
set -u
export AIOPS2_KUBECONFIG=/root/aiops2/kubeconfig-healer

check() {
  local name="$1"; shift
  local out
  out=$("$@" 2>/dev/null)
  if printf '%s' "$out" | python3 -c 'import json,sys; json.load(sys.stdin)' 2>/dev/null; then
    echo "  ✅ $name : 纯 JSON"
  else
    echo "  ❌ $name : stdout 混入了非 JSON 内容"
    printf '%s\n' "$out" | head -3
  fi
}

echo "=== 纯净性检查（stdout 必须能被 json.load 解析）==="
check "status"    aiops2 status --json
check "plans"     aiops2 plans --json --tail 3
check "incidents" aiops2 incidents 2 --json
check "probe"     aiops2 probe 2 --json

echo
echo "=== 字段示例：status ==="
aiops2 status --json 2>/dev/null > /tmp/_st.json
python3 /tmp/_st.json 2>/dev/null || cat > /tmp/_show.py <<'PY'
import json, sys
d = json.load(open("/tmp/_st.json", encoding="utf-8"))
print("  顶层字段 :", list(d.keys()))
print("  触发器   :", d["trigger"]["state"], "轮次", d["trigger"]["ticks"])
print("  计划     :", d["plans"]["total"], "个，待批", d["plans"]["pending"])
print("  通知渠道 :", d["notify_channels"])
PY
python3 /tmp/_show.py 2>/dev/null
