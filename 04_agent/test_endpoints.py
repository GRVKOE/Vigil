#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""get_endpoints 验收：正常态 + 故意改错 selector 态"""
import json
import subprocess
import sys
import time

sys.path.insert(0, "/root/aiops2/agent")
import aiops2_tools as T


def show(tag):
    r = T.call_tool("get_endpoints")
    print("\n== %s ==" % tag)
    print("  Pod 数:", r.get("namespace_pod_count"), "| 可疑服务:", r.get("suspicious"))
    for s in r.get("services") or []:
        print("  %-12s endpoints=%-2s status=%s" % (
            s["service"], s["endpoints"], s["status"]))
        print("      selector=%s" % json.dumps(s["selector"], ensure_ascii=False))
        print("      matched =%s" % (s["matched_pods"],))
    if r.get("error"):
        print("  !! error:", r["error"])
    return r


def sh(args):
    p = subprocess.run(args, capture_output=True, text=True, timeout=40)
    return p.returncode, (p.stdout or "") + (p.stderr or "")


show("正常态")

print("\n== 故意把 ai-infer 的 selector 改错 ==")
rc, out = sh(["kubectl", "-n", "aiops-v2", "patch", "svc", "ai-infer",
              "--type=merge", "-p", '{"spec":{"selector":{"app":"ai-infer-typo"}}}'])
print("  patch:", "ok" if rc == 0 else out[:120])
time.sleep(6)
show("选择器写错后")

print("\n== 还原 ==")
rc, out = sh(["kubectl", "-n", "aiops-v2", "patch", "svc", "ai-infer",
              "--type=merge", "-p", '{"spec":{"selector":{"app":"ai-infer"}}}'])
print("  还原:", "ok" if rc == 0 else out[:120])
time.sleep(6)
show("还原后")
