#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""真机验证两个新动作：patch_selector / delete_pod"""
import json
import sys

sys.path.insert(0, "/root/aiops2/selfheal")
sys.path.insert(0, "/root/aiops2/agent")
import actions as A
import case as C


def show(title):
    print("\n=== %s ===" % title)


show("基线自检：健康态下两个动作都应该'不适用'")
for act in ("patch_selector", "delete_pod"):
    ok, tgt, detail = A.precheck(act, None)
    print("  %-14s ok=%-5s %s" % (act, ok, detail[:80]))

# ---------------- patch_selector ----------------
show("注入：把两个 Service 的选择器都改错")
c = C.find("wrong-selector")
if not c:
    sys.exit("找不到案例")
ok = c["inject"]()
print("  注入:", ok if not isinstance(ok, tuple) else ok[0])

import time
time.sleep(8)

show("precheck: patch_selector")
ok, tgt, detail = A.precheck("patch_selector", "ai-infer")
print("  ok    :", ok)
print("  target:", tgt)
print("  detail:", detail)

if ok:
    show("apply: patch_selector")
    r = A.apply("patch_selector", tgt)
    print("  执行  :", "ok" if r.get("ok") else "失败")
    print("  选择器:", json.dumps(r.get("old_selector"), ensure_ascii=False),
          "→", json.dumps(r.get("new_selector"), ensure_ascii=False))
    time.sleep(6)
    show("验证：端点是否恢复")
    v = A.verify_availability(tgt)
    print("  结论:", v["verdict"])
    for k, vv in v["checks"].items():
        print("    %-16s %s" % (k, "通过" if vv else "未通过"))
    print("  明细:", json.dumps(v["detail"], ensure_ascii=False)[:200])
else:
    print("  ⚠ precheck 未通过，跳过 apply")

show("还原")
C.reset(verbose=True)
