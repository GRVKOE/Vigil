#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""验证 MCP 工具清单：新增 4 个证据工具是否暴露、能否真调用"""
import sys

sys.path.insert(0, "/root/aiops2/mcp")
import mcp_server as M

ev = [t["name"] for t in M.TOOLS if t["name"].startswith("get_")]
mg = [t["name"] for t in M.TOOLS if not t["name"].startswith("get_")]
print("证据工具 %d 个: %s" % (len(ev), ", ".join(ev)))
print("管理工具 %d 个: %s" % (len(mg), ", ".join(mg)))
print("合计 %d" % len(M.TOOLS))

print("\n=== 真调四个新工具（只读）===")
for name, args in (("get_cpu", {"minutes": 5}), ("get_net", {"minutes": 5}),
                   ("get_pod_net", {"seconds": 3}), ("get_cache", {})):
    try:
        r = M.BY_NAME[name]["impl"](args)
        keys = list(r.keys())[:6]
        print("  %-12s ok  字段=%s" % (name, keys))
        if name == "get_cpu":
            print("      usage=%s limit=%s throttle=%s"
                  % (r.get("usage_cores"), r.get("limit_cores"),
                     r.get("throttled_ratio")))
        if name == "get_net":
            print("      retrans/s=%s scope=%s"
                  % (r.get("retrans_per_s"), str(r.get("scope"))[:60]))
        if name == "get_pod_net":
            print("      available=%s reason=%s"
                  % (r.get("available"), str(r.get("reason"))[:60]))
        if name == "get_cache":
            print("      available=%s up=%s" % (r.get("available"), r.get("up")))
    except Exception as e:
        print("  %-12s 异常: %s: %s" % (name, type(e).__name__, e))
