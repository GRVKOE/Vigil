#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""泛化实测：同一个代码，只换 profile，看它能不能盯另一个 namespace"""
import json
import os
import subprocess
import sys

CODE = r'''
import sys, json
sys.path.insert(0, "/root/aiops2/agent")
import aiops2_tools as T
print("NS      :", T.NS, "| prefix:", T.P, "| 前端选择器:", T._ROLE_FRONT_SEL)
for name, fn in (("get_traffic", T.get_traffic), ("get_latency", T.get_latency),
                 ("get_queue", T.get_queue), ("get_backend_latency", T.get_backend_latency),
                 ("get_cache", T.get_cache), ("get_pods", T.get_pods),
                 ("get_endpoints", T.get_endpoints)):
    try:
        r = fn()
    except Exception as e:
        print("  %-20s 异常 %s" % (name, e))
        continue
    if name == "get_traffic":
        print("  %-20s qps=%s err5xx=%s" % (name, r.get("qps"), r.get("error_rate_5xx")))
    elif name in ("get_latency", "get_backend_latency"):
        print("  %-20s p50=%s p99=%s" % (name, r.get("p50_ms"), r.get("p99_ms")))
    elif name == "get_queue":
        print("  %-20s depth=%s peak=%s" % (name, r.get("queue_depth"), r.get("queue_peak")))
    elif name == "get_cache":
        print("  %-20s available=%s up=%s" % (name, r.get("available"), r.get("up")))
    elif name == "get_pods":
        print("  %-20s %s 个 Pod" % (name, len(r.get("pods") or [])))
    elif name == "get_endpoints":
        print("  %-20s endpoints=%s suspicious=%s" % (
            name, r.get("endpoints"), r.get("suspicious")))
'''


def run(profile, title):
    env = dict(os.environ, AIOPS2_KUBECONFIG="/root/aiops2/kubeconfig-healer")
    if profile:
        env["AIOPS2_PROFILE"] = profile
    p = subprocess.run([sys.executable, "-c", CODE], capture_output=True, text=True, env=env)
    print("=" * 70)
    print(title)
    print("=" * 70)
    print((p.stdout or "") + (p.stderr or "")[:500])


run(None, "① 默认 profile（aiops-v2 / v2 应用）")
run("/root/aiops2/profile-lab.yaml", "② 换成 profile-lab.yaml（aiops-lab / v1 应用）")
