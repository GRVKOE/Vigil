#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""验证 get_pods 工具在受限身份下仍可用（并确认它带上了 kubeconfig）"""
import os
import sys

sys.path.insert(0, "/root/aiops2/agent")
import aiops2_tools as T

os.environ["AIOPS2_KUBECONFIG"] = "/root/aiops2/kubeconfig-healer"

r = T.call_tool("get_pods")
pods = r.get("pods") or []
print("get_pods ->", len(pods), "个 Pod")
for p in pods[:5]:
    print("   ", p.get("name"), p.get("ready"), p.get("node"), "restarts=%s" % p.get("restarts"))
print("error:", r.get("error"))

# 对照：不经受限身份时应走管理员
os.environ.pop("AIOPS2_KUBECONFIG", None)
r2 = T.call_tool("get_pods")
print("管理员身份 ->", len(r2.get("pods") or []), "个 Pod, error:", r2.get("error"))
