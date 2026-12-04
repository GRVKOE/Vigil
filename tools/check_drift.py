#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""检查"运行中的代码"和"仓库里的代码"有没有分叉"""
import os
import re
import subprocess
import sys

NODE = "192.168.2.128"
PAIRS = [
    ("agent2.py", "/root/aiops2/agent/agent2.py"),
    ("aiops2_tools.py", "/root/aiops2/agent/aiops2_tools.py"),
    ("heal.py", "/root/aiops2/selfheal/heal.py"),
    ("actions.py", "/root/aiops2/selfheal/actions.py"),
    ("mcp_server.py", "/root/aiops2/mcp/mcp_server.py"),
]
LOCAL = {
    "agent2.py": r"C:\Code\Harness\论文撰写\05_代码与实验\V2_系统深化\04_agent_v2\agent2.py",
    "aiops2_tools.py": r"C:\Code\Harness\论文撰写\05_代码与实验\V2_系统深化\04_agent_v2\aiops2_tools.py",
    "heal.py": r"C:\Code\Harness\论文撰写\05_代码与实验\V2_系统深化\06_selfheal\heal.py",
    "actions.py": r"C:\Code\Harness\论文撰写\05_代码与实验\V2_系统深化\06_selfheal\actions.py",
    "mcp_server.py": r"C:\Code\Harness\论文撰写\05_代码与实验\V2_系统深化\10_mcp\mcp_server.py",
}


def sh(cmd):
    p = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=20",
                        "root@" + NODE, cmd], capture_output=True, text=True,
                        encoding="utf-8", errors="replace")
    return p.stdout


print("=== 夜跑锁 ===")
print(sh("cat /root/aiops2/.cluster-lock 2>/dev/null || echo '  无锁文件'").strip())

print("\n=== 运行中代码的特征 ===")
for name, path in PAIRS:
    remote = sh("test -f %s && echo yes || echo no" % path).strip()
    if remote != "yes":
        print("  %-18s 远端不存在" % name)
        continue
    md5 = sh("md5sum %s 2>/dev/null | cut -d' ' -f1" % path).strip()
    mt = sh("date -r %s '+%%m-%%d %%H:%%M' 2>/dev/null" % path).strip()
    marks = []
    body = sh("cat %s" % path)
    if name == "agent2.py":
        m = re.search(r"_VERDICTS\s*=\s*\[(.*?)\]", body, re.S)
        if m:
            marks.append("verdict=%d" % len(re.findall(r'"[^"]+"', m.group(1))))
        marks.append("temporal_guard=%s" % ("_temporal_guard" in body))
        marks.append("truncation_drops=%s" % ("truncation_drops" in body))
    if name == "aiops2_tools.py":
        marks.append("工具=%d" % len(re.findall(r'^def tool_', body, re.M)))
        for t in ("get_cpu", "get_net", "get_pod_net"):
            marks.append("%s=%s" % (t, t in body))
    if name == "heal.py":
        marks.append("patch_selector=%s" % ("patch_selector" in body))
        marks.append("delete_pod=%s" % ("delete_pod" in body))
        marks.append("网络结论=%s" % bool(re.search(r"网络", body)))
    if name == "actions.py":
        marks.append("patch_selector=%s" % ("patch_selector" in body))
        marks.append("delete_pod=%s" % ("delete_pod" in body))
    if name == "mcp_server.py":
        marks.append("_LAST_RCA=%s" % ("_LAST_RCA" in body))
        marks.append("工具数=%d" % len(re.findall(r'"(get_[a-z_]+)"', body)))
    print("  %-18s %s  %s" % (name, mt, "  ".join(marks)))

print("\n=== 仓库里的版本 ===")
for name, path in PAIRS:
    lp = LOCAL[name]
    if not os.path.exists(lp):
        print("  %-18s 本地不存在" % name)
        continue
    body = open(lp, encoding="utf-8").read()
    import hashlib
    md5 = hashlib.md5(body.encode("utf-8")).hexdigest()
    mt = __import__("datetime").datetime.fromtimestamp(
        os.path.getmtime(lp)).strftime("%m-%d %H:%M")
    marks = []
    if name == "agent2.py":
        m = re.search(r"_VERDICTS\s*=\s*\[(.*?)\]", body, re.S)
        if m:
            marks.append("verdict=%d" % len(re.findall(r'"[^"]+"', m.group(1))))
        marks.append("temporal_guard=%s" % ("_temporal_guard" in body))
        marks.append("truncation_drops=%s" % ("truncation_drops" in body))
    if name == "aiops2_tools.py":
        marks.append("工具=%d" % len(re.findall(r'^def tool_', body, re.M)))
        for t in ("get_cpu", "get_net", "get_pod_net"):
            marks.append("%s=%s" % (t, t in body))
    if name in ("heal.py", "actions.py"):
        marks.append("patch_selector=%s" % ("patch_selector" in body))
        marks.append("delete_pod=%s" % ("delete_pod" in body))
    if name == "mcp_server.py":
        marks.append("_LAST_RCA=%s" % ("_LAST_RCA" in body))
    print("  %-18s %s  %s" % (name, mt, "  ".join(marks)))
