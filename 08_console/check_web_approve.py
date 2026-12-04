#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""确认网页批准后计划的状态与执行结果"""
import json

P = "/root/aiops2/selfheal/state/plans/20261202_210436_086d.json"
p = json.load(open(P, encoding="utf-8"))
print("  计划    :", p.get("plan_id"))
print("  状态    :", p.get("state"))
ap = p.get("approval") or {}
print("  批准人  :", ap.get("who"), "@", ap.get("at"))
app = (p.get("execution") or {}).get("apply") or {}
print("  执行 ok :", app.get("ok"))
print("  命令    :", (app.get("cmd") or "")[:120])
v = p.get("verification") or {}
for k in ("fast", "steady", "availability"):
    if v.get(k):
        print("  %-12s: %s" % (k, v[k].get("verdict")))
