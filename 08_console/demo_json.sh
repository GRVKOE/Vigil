#!/bin/bash
# 演示 --json 的两种用法：直接看 与 管道加工
set -u
export AIOPS2_KUBECONFIG=/root/aiops2/kubeconfig-healer

echo "=== 1. aiops2 diagnose --json（结构化诊断结果）==="
aiops2 diagnose --json 2>/dev/null | head -28

echo
echo "=== 2. 管道加工：统计各状态计划数 ==="
cat > /tmp/_count.py <<'PY'
import collections, json, sys
d = json.load(sys.stdin)
print("  ", dict(collections.Counter(p["state"] for p in d["plans"])))
PY
aiops2 plans --json --tail 100 | python3 /tmp/_count.py

echo
echo "=== 3. 管道加工：谁在等我批、超时没超时 ==="
cat > /tmp/_pending.py <<'PY'
import json, sys
from datetime import datetime
d = json.load(sys.stdin)
now = datetime.now()
for p in d["plans"]:
    if p["state"] != "pending":
        continue
    left = (datetime.fromisoformat(p["expires_at"]) - now).total_seconds() / 60
    print("   %s  %-12s tier=%s  剩 %.0f 分钟  %s"
          % (p["plan_id"][-8:], p["verdict"], p["tier"], left, p["action"]))
PY
aiops2 plans --json --tail 100 | python3 /tmp/_pending.py
