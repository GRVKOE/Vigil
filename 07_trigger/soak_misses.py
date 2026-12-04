#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""看判错那几轮的具体证据（为什么判错）"""
import json
import sys
from pathlib import Path

path = sys.argv[1] if len(sys.argv) > 1 else \
    "/root/aiops2/results/soak_20261127_full.jsonl"
rows = [json.loads(x) for x in Path(path).read_text(encoding="utf-8").splitlines()
        if x.strip()]

for r in rows:
    if r.get("kind") != "inject":
        continue
    if r.get("hit") and r.get("found"):
        continue
    print("=" * 78)
    print("第 %s 轮  %s  期望 %s / 实际 %s   found=%s"
          % (r.get("round"), r.get("case"), r.get("expect"),
             r.get("verdict"), r.get("found")))
    pid = r.get("plan_id")
    if not pid:
        print("  （没有计划 → 漏报，看 watcher 当时有没有报异常）")
        continue
    p = json.loads((Path("/root/aiops2/selfheal/state/plans") /
                    ("%s.json" % pid)).read_text(encoding="utf-8"))
    rca = p.get("rca") or {}
    print("  直接原因:", str(rca.get("direct_cause"))[:180])
    print("  根本原因:", str(rca.get("root_cause"))[:180])
    print("  证据:", json.dumps(rca.get("evidence") or [], ensure_ascii=False)[:300])
