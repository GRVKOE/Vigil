#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""比对 md5：运行中的代码 vs 仓库里的代码；并列出运行中的工具清单"""
import hashlib
import os
import subprocess

NODE = "192.168.2.128"
FILES = [
    ("agent2.py", r"C:\Code\Harness\论文撰写\05_代码与实验\V2_系统深化\04_agent_v2\agent2.py",
     "/root/aiops2/agent/agent2.py"),
    ("aiops2_tools.py", r"C:\Code\Harness\论文撰写\05_代码与实验\V2_系统深化\04_agent_v2\aiops2_tools.py",
     "/root/aiops2/agent/aiops2_tools.py"),
    ("heal.py", r"C:\Code\Harness\论文撰写\05_代码与实验\V2_系统深化\06_selfheal\heal.py",
     "/root/aiops2/selfheal/heal.py"),
    ("actions.py", r"C:\Code\Harness\论文撰写\05_代码与实验\V2_系统深化\06_selfheal\actions.py",
     "/root/aiops2/selfheal/actions.py"),
    ("mcp_server.py", r"C:\Code\Harness\论文撰写\05_代码与实验\V2_系统深化\10_mcp\mcp_server.py",
     "/root/aiops2/mcp/mcp_server.py"),
    ("watch.py", r"C:\Code\Harness\论文撰写\05_代码与实验\V2_系统深化\07_trigger\watch.py",
     "/root/aiops2/07_trigger/watch.py"),
]


def sh(cmd):
    p = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=20",
                        "root@" + NODE, cmd], capture_output=True, text=True,
                       encoding="utf-8", errors="replace")
    return p.stdout


print("=== md5 比对 ===")
for name, lp, rp in FILES:
    if not os.path.exists(lp):
        print("  %-18s 本地缺失" % name)
        continue
    lm = hashlib.md5(open(lp, "rb").read()).hexdigest()
    rm = sh("md5sum %s 2>/dev/null | cut -d' ' -f1" % rp).strip()
    same = "一致" if lm == rm else "★不一致"
    print("  %-18s %s  本地 %s / 远端 %s" % (name, same, lm[:8], rm[:8] or "缺失"))

print("\n=== 运行中的工具（aiops2_tools.py）===")
out = sh("grep -oP '^def tool_\\K[a-z_]+' /root/aiops2/agent/aiops2_tools.py")
names = [n for n in out.split() if n]
print("  共 %d 个：%s" % (len(names), ", ".join(names)))

print("\n=== MCP 暴露的工具 ===")
out2 = sh("grep -oP '^    \\(\"\\K[a-z_]+' /root/aiops2/mcp/mcp_server.py | sort -u")
print("  ", " ".join(out2.split()))

print("\n=== 新工具的入参（docstring 前几行）===")
for t in ("get_cpu", "get_net", "get_pod_net"):
    sig = sh("grep -A6 '^def tool_%s' /root/aiops2/agent/aiops2_tools.py | head -7" % t)
    print("  --- %s ---" % t)
    for line in sig.splitlines():
        print("   ", line.rstrip())
