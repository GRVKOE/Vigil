#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""验证 delete_pod：挑对 Pod → 删除 → ReplicaSet 重建"""
import json
import subprocess
import sys
import time

sys.path.insert(0, "/root/aiops2/selfheal")
sys.path.insert(0, "/root/aiops2/agent")
import actions as A
import case as C


def pods():
    p = subprocess.run(["kubectl", "-n", "aiops-v2", "get", "pods", "--no-headers"],
                       capture_output=True, text=True, timeout=30)
    return (p.stdout or "").strip().splitlines()


print("=== 注入：就绪探针写错（制造一个未就绪 Pod）===")
c = C.find("bad-probe")
ok = c["inject"]()
print("  注入:", ok if not isinstance(ok, tuple) else ok[0])
time.sleep(35)
for l in pods():
    print("   ", l)

print("\n=== precheck: delete_pod（应挑中那个未就绪的）===")
ok, tgt, detail = A.precheck("delete_pod", None)
print("  ok    :", ok)
print("  target:", tgt)
print("  detail:", detail)

if ok:
    print("\n=== apply: delete_pod ===")
    r = A.apply("delete_pod", tgt)
    print("  执行  :", "ok" if r.get("ok") else "失败")
    print("  输出  :", (r.get("out") or "")[:120])
    time.sleep(12)
    print("\n=== 删除后的 Pod 列表（ReplicaSet 应已重建）===")
    for l in pods():
        print("   ", l)

print("\n=== 说明 ===")
print("  探测配置写在 Deployment 上，删掉单个 Pod 不会修好它（新 Pod 同样不过探针）。")
print("  这条动作适用于：一次性卡住的 Pod（镜像后来能拉了、终止卡住等）。")
print("  验证阶段如果判 partial/failed，那是**诚实**的结果，不是动作失败。")

print("\n=== 还原 ===")
C.reset(verbose=True)
