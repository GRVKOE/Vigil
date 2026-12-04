#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""get_events 的验收脚本：查最近事件、看 reason 分布、验证过滤参数"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import aiops2_tools as T

print("=== 1. 最近 120 分钟（默认参数）===")
r = T.call_tool("get_events", {"minutes": 120, "limit": 8})
print("  window=%s scanned=%s returned=%s warnings=%s"
      % (r.get("window"), r.get("scanned"), r.get("returned"),
         r.get("warning_count")))
print("  reason 分布:", json.dumps(r.get("reason_counts"), ensure_ascii=False))
print("  type   分布:", json.dumps(r.get("type_counts"), ensure_ascii=False))
for e in (r.get("entries") or [])[:8]:
    print("  [%-7s] %-24s %-30s x%-3s %s"
          % (e.get("type"), e.get("reason"), (e.get("object") or "")[:30],
             e.get("count"), (e.get("message") or "")[:70]))
if r.get("error"):
    print("  !! error:", r["error"])

print("\n=== 2. 只看 Warning ===")
r2 = T.call_tool("get_events", {"minutes": 120, "type": "Warning", "limit": 5})
print("  returned=%s  reasons=%s"
      % (r2.get("returned"), json.dumps(r2.get("reason_counts"), ensure_ascii=False)))

print("\n=== 3. 按 reason 过滤（Unhealthy）===")
r3 = T.call_tool("get_events", {"minutes": 120, "reason": "Unhealthy", "limit": 3})
print("  returned=%s" % r3.get("returned"))
for e in (r3.get("entries") or []):
    print("   ", e.get("reason"), (e.get("message") or "")[:80])

print("\n=== 4. 时间窗过滤是否生效（只看 1 分钟）===")
r4 = T.call_tool("get_events", {"minutes": 1, "limit": 5})
print("  returned=%s skipped_too_old=%s"
      % (r4.get("returned"), r4.get("skipped_too_old")))

print("\n=== 5. 工具分组 ===")
for g in ("metrics", "metrics+logs", "metrics+logs+traces", "all", "events"):
    names = T.tool_names(g)
    print("  %-24s %2d 个  含事件=%s" % (g, len(names), "get_events" in names))
