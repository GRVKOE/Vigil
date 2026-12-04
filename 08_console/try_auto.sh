#!/bin/bash
# 造一个待批计划：注入故障 -> 短确认期轮询 -> 诊断出计划
set -u
export AIOPS2_AGENT_DIR=/root/aiops2/agent
export AIOPS2_SELFHEAL_DIR=/root/aiops2/selfheal

cd /root/aiops2/07_trigger || exit 1
bash fault.sh on
python3 watch.py --interval 3 --wait 8 --max-ticks 5 --cooldown 30 2>&1 | tail -12

echo
echo "=== 最近一条诊断事件里的计划 ==="
python3 - <<'PY'
import json, pathlib
p = pathlib.Path("/root/aiops2/07_trigger/state/incidents.jsonl")
rows = [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines() if x.strip()]
for r in reversed(rows):
    d = r.get("diagnosis") or {}
    if d.get("plan_id"):
        print("PLAN_ID=%s" % d["plan_id"])
        print("状态=%s 动作=%s->%s" % (d.get("plan_state"), d.get("plan_action"), d.get("plan_target")))
        break
PY
