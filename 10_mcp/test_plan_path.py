#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""直接测 MCP 的两个写路径：diagnose 落盘 → propose_plan 出计划"""
import json
import sys

sys.path.insert(0, "/root/aiops2/mcp")
import mcp_server as M

print("=== diagnose ===")
d = M._diagnose({})
print("  verdict   :", d.get("verdict"))
print("  level     :", d.get("level"))
print("  root_cause:", str(d.get("root_cause"))[:100])
print("  rca_file  :", d.get("rca_file"))
print("  mech_verif:", d.get("mechanism_verified"), "| overclaim:", d.get("overclaim"))

print("\n=== propose_plan ===")
p = M._propose_plan({})
print("  plan_id   :", p.get("plan_id"))
print("  state     :", p.get("state"))
print("  action    :", p.get("action"), "->", p.get("target"), "tier=", p.get("tier"))
print("  approve   :", p.get("approve_with"))
print("  reason    :", p.get("reason") or p.get("blocked_reason"))
print("\n完整返回：")
print(json.dumps(p, ensure_ascii=False, indent=2)[:900])
