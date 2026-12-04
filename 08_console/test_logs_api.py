#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""验证 get_logs 的 q 参数与基础查询"""
import sys

sys.path.insert(0, "/root/aiops2/agent")
import aiops2_tools as T

print("=== 基础查询（30 分钟，2 条）===")
r = T.get_logs(minutes=30, limit=2)
print("  returned:", r.get("returned"), "| filters:", r.get("filters"))
print("  event_counts:", list((r.get("event_counts") or {}).items())[:3])

print("\n=== 带关键字 q=request ===")
r2 = T.get_logs(minutes=120, limit=2, q="request")
print("  returned:", r2.get("returned"), "| filters:", r2.get("filters"))
for e in (r2.get("entries") or [])[:2]:
    print("   ", e.get("ts"), e.get("event"), e.get("level"), (e.get("msg") or "")[:50])

print("\n=== 不可达时的行为（把 ES 指到坏端口）===")
import os
old = T.ES_URL
T.ES_URL = "http://127.0.0.1:9"
try:
    r3 = T.get_logs(minutes=5, limit=1)
    print("  error:", str(r3.get("error"))[:120])
finally:
    T.ES_URL = old
