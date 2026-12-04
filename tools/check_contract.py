#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""跨会话契约体检：结论枚举 / 工具 / 动作 / 评测题 四处是否还对得上"""
import json
import re
from pathlib import Path

ROOT = Path("/root/aiops2")
AGENT = ROOT / "agent"
SELF = ROOT / "selfheal"
TRIG = ROOT / "07_trigger"
CONSOLE = ROOT / "console"


def text(p):
    try:
        return p.read_text(encoding="utf-8")
    except Exception:
        return ""


# ---------- 1. 判据枚举（atlas 的地盘，会扩） ----------
src = text(AGENT / "agent2.py")
m = re.search(r"_VERDICTS\s*=\s*\[(.*?)\]", src, re.S)
_raw = m.group(1) if m else ""
# ⚠️ 必须去掉注释行再取引号：注释里出现过「机制说对了但没有词放它」这种带引号的描述，
#    直接正则会把它当成一个枚举项（2026-12-04 踩过，虚报一个不存在的结论）。
_code = "\n".join(l for l in _raw.split("\n") if not l.strip().startswith("#"))
verdicts = re.findall(r'"([^"]+)"', _code)
print("=== ① 结论枚举 ===")
print("  agent2._VERDICTS: %d 个" % len(verdicts))
print("  ", "、".join(verdicts))

# ---------- 2. heal.POLICY 覆盖 ----------
hs = text(SELF / "heal.py")
m2 = re.search(r"POLICY\s*=\s*\{(.*?)\n\}", hs, re.S)
policy_keys = re.findall(r'"([^"]+)"\s*:\s*\[', m2.group(1)) if m2 else []
print("\n=== ② heal.POLICY 覆盖 ===")
print("  POLICY 键: %d 个" % len(policy_keys))
# "按设计不出计划"的结论本来就没有 POLICY，不能算错位
no_plan = re.findall(r'NO_PLAN_VERDICTS\s*=\s*\((.*?)\)', hs, re.S)
no_plan = re.findall(r'"([^"]+)"', no_plan[0]) if no_plan else []
missing = [v for v in verdicts
           if v not in policy_keys
           and not any(v.startswith(p) for p in no_plan)]
if missing:
    print("  ⚠ 没有 POLICY 的结论：", "、".join(missing))
else:
    print("  ✅ 所有结论都有落点（POLICY 或 no_plan）")
print("  no_plan 集合：", "、".join(no_plan) or "未识别")

# 有 POLICY 但动作全空（只出建议）的
only_advice = []
for v in policy_keys:
    mm = re.search(r'"%s"\s*:\s*\[(.*?)\]' % re.escape(v), m2.group(1), re.S)
    if mm and not mm.group(1).strip():
        only_advice.append(v)
print("  只出建议（动作列表为空）：", "、".join(only_advice) or "无")

# ---------- 3. 动作 ----------
as_ = text(SELF / "actions.py")
execs = re.findall(r'^\s{4}"([a-z_]+)":\s*\{', as_, re.M)
print("\n=== ③ 动作库 ===")
print("  EXECUTABLE: %d 个 → %s" % (len(execs), "、".join(execs)))

# ---------- 4. 工具 ----------
ts = text(AGENT / "aiops2_tools.py")
tools = re.findall(r'^\s+"(get_[a-z_]+)":\s*\(', ts, re.M)
print("\n=== ④ 工具 ===")
print("  aiops2_tools: %d 个 → %s" % (len(tools), "、".join(tools)))

mcp = text(ROOT / "mcp" / "mcp_server.py")
mcp_tools = re.findall(r'\("(get_[a-z_]+)"', mcp)
print("  MCP 暴露   : %d 个" % len(set(mcp_tools)))
gap = [t for t in tools if t not in set(mcp_tools)]
print("  MCP 缺的工具：", "、".join(gap) or "无（一致）")

# ---------- 5. 评测题 ----------
ev = ROOT / "07_trigger" / "evals2_tasks.json"
if ev.exists():
    d = json.loads(ev.read_text(encoding="utf-8"))
    expects = {t["id"]: t.get("expect_verdict") for t in d.get("tasks", [])}
    print("\n=== ⑤ 评测题 ===")
    print("  evals2 题数: %d" % len(expects))
    bad = {k: v for k, v in expects.items() if v and v not in verdicts}
    if bad:
        print("  ⚠ 期望结论不在枚举里：", bad)
    else:
        print("  ✅ 所有期望结论都在枚举里")

# ---------- 6. 案例包动作描述 vs 动作库 ----------
cs = text(AGENT / "case.py")
acts = re.findall(r'action="([^"（]+)', cs)
print("\n=== ⑥ 案例包（case.py）声明的动作 ===")
print("  ", " | ".join(sorted(set(acts))))

# ---------- 7. 集群锁与夜跑标记 ----------
lock = ROOT / ".cluster-lock"
print("\n=== ⑦ 夜跑状态 ===")
print("  .cluster-lock:", ("存在 → " + lock.read_text(encoding="utf-8").strip()[:80]) if lock.exists() else "无（集群空闲）")
