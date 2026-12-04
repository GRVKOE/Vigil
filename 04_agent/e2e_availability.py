#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
可用性自愈闭环端到端：造 wrong-image → 诊断 → 出计划 → 批准 → 回退 → 可用性验证

全流程走真实 CLI（agent2 / heal / aiops2），不绕过任何闸门。
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
import time

AGENT = "/root/aiops2/agent"
SELFHEAL = "/root/aiops2/selfheal"
NS = "aiops-v2"
DEP = "ai-infer"
GOOD_IMAGE = "192.168.2.128:5000/ai-infer:v8"


def sh(cmd, timeout=180, stdin=None):
    p = subprocess.run(cmd, shell=isinstance(cmd, str), capture_output=True,
                       text=True, timeout=timeout, input=stdin, cwd=AGENT)
    return p.returncode, (p.stdout or ""), (p.stderr or "")


def step(t):
    print("\n" + "=" * 72)
    print("  " + t)
    print("=" * 72)


def kc(*args, timeout=60):
    return sh(["kubectl", "-n", NS] + list(args), timeout=timeout)


# ---------------------------------------------------------------- 1. 造故障
step("1. 停掉值班服务（手动驱动闭环），造 wrong-image 故障")
print(sh("systemctl stop aiops-watch")[1].strip() or "  watcher 已停")

rc, orig, _ = kc("get", "deploy", DEP, "-o",
                 "jsonpath={.spec.template.spec.containers[0].image}")
orig = orig.strip()
print("  当前镜像:", orig)
rc, out, err = kc("set", "image", "deploy/%s" % DEP,
                  "ai-infer=192.168.2.128:5000/ai-infer:nonexistent-v0")
print("  注入镜像 tag 错误:", "ok" if rc == 0 else err[:150])
time.sleep(50)

rc, pods, _ = kc("get", "pods", "--no-headers")
print("  当前 Pod：")
for line in pods.strip().splitlines():
    print("    ", line)

# ---------------------------------------------------------------- 2. 诊断
step("2. 诊断（11 个工具，含事件与端点）")
rc, out, err = sh([sys.executable, "agent2.py", "--groups", "all",
                   "--tag", "e2e-avail", "--quiet"], timeout=300)
print(out.strip()[-1400:] if out else err[:600])
m = re.search(r"已记录:\s*(\S+)", out)
if not m:
    print("[X] 没找到 RCA 文件路径")
    sys.exit(1)
rca_path = m.group(1)
rca = json.loads(open(rca_path, encoding="utf-8").read())
print("\n  结论:", rca.get("verdict"), "| 层级:", rca.get("root_cause_level"))
print("  机制已验证:", (rca.get("checks") or {}).get("mechanism_verified"),
      "| 越权:", (rca.get("checks") or {}).get("overclaim"))
print("  根本原因:", str(rca.get("root_cause"))[:200])

# ---------------------------------------------------------------- 3. 出计划
step("3. 生成处置计划")
rc, out, err = sh([sys.executable, "%s/heal.py" % SELFHEAL, "plan", "--rca", rca_path],
                  timeout=120)
print(out.strip()[-900:] or err[:400])
m = re.search(r"计划 ID:\s*(\d{8}_\d{6}_[0-9a-f]{4})", out)
if not m:
    print("[X] 没拿到计划 ID（可能被闸门拦住了）")
    sys.exit(1)
pid = m.group(1)
print("\n  计划:", pid)

# ---------------------------------------------------------------- 4. 批准 + 执行 + 验证
step("4. 批准（键入 yes + 批准人 + 中风险打字确认），随后自动执行并验证")
ans = "yes\nlee\n%s\n" % pid[-4:]
rc, out, err = sh([sys.executable, "/root/aiops2/console/aiops2.py",
                   "approve", pid[-8:]], timeout=400, stdin=ans)
print(out.strip()[-2200:] if out else err[:800])

# ---------------------------------------------------------------- 5. 结果
step("5. 最终状态")
rc, out, _ = sh([sys.executable, "%s/heal.py" % SELFHEAL, "show", pid], timeout=60)
print(out.strip()[-1600:])

plan = json.loads(open("/root/aiops2/state/plans/%s.json" % pid,
                       encoding="utf-8").read())
print("\n  state        :", plan.get("state"))
print("  action       :", (plan.get("action") or {}).get("name"),
      "-> target:", (plan.get("action") or {}).get("target"))
v = (plan.get("verification") or {})
for k in ("fast", "availability", "steady"):
    if v.get(k):
        print("  %-12s: %s %s" % (k, v[k].get("verdict"),
                                  json.dumps(v[k].get("checks") or {},
                                             ensure_ascii=False)))

# ---------------------------------------------------------------- 6. 兜底还原
step("6. 兜底：确认镜像已回到 v8")
rc, cur, _ = kc("get", "deploy", DEP, "-o",
                "jsonpath={.spec.template.spec.containers[0].image}")
cur = cur.strip()
print("  当前镜像:", cur)
if cur != GOOD_IMAGE:
    print("  ⚠️ 未回到 v8，手动改回")
    kc("set", "image", "deploy/%s" % DEP, "ai-infer=%s" % GOOD_IMAGE)
    time.sleep(20)
rc, pods, _ = kc("get", "pods", "--no-headers")
print("  最终 Pod：")
for line in pods.strip().splitlines():
    print("    ", line)

print("\n完成。")
