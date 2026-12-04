#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
最小 MCP 客户端：真的把 server 当子进程拉起来，走 stdio 管道。
用来验证"客户端视角"的完整流程（Codex / Marcel 内部做的也是这件事）。

用法：python3 mcp_client_test.py
"""
import json
import subprocess
import sys

SERVER = ["python3", "/root/aiops2/mcp/mcp_server.py"]


def send(p, msg):
    p.stdin.write(json.dumps(msg, ensure_ascii=False) + "\n")
    p.stdin.flush()


def recv(p):
    line = p.stdout.readline()
    if not line:
        return None
    return json.loads(line)


def main():
    env = {
        **__import__("os").environ,
        "AIOPS2_KUBECONFIG": "/root/aiops2/kubeconfig-healer",
        "AIOPS2_AGENT_DIR": "/root/aiops2/agent",
        "AIOPS2_SELFHEAL_DIR": "/root/aiops2/selfheal",
    }
    p = subprocess.Popen(SERVER, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE, text=True, env=env)

    print("① initialize")
    send(p, {"jsonrpc": "2.0", "id": 1, "method": "initialize",
             "params": {"protocolVersion": "2024-11-05", "capabilities": {},
                        "clientInfo": {"name": "test-client", "version": "0"}}})
    r = recv(p)
    print("   serverInfo:", r["result"]["serverInfo"])
    print("   protocol  :", r["result"]["protocolVersion"])

    send(p, {"jsonrpc": "2.0", "method": "notifications/initialized"})

    print("\n② tools/list")
    send(p, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    r = recv(p)
    names = [t["name"] for t in r["result"]["tools"]]
    print("   共 %d 个工具：%s" % (len(names), ", ".join(names)))

    print("\n③ tools/call get_events")
    send(p, {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
             "params": {"name": "get_events",
                        "arguments": {"minutes": 30, "limit": 3}}})
    r = recv(p)
    txt = r["result"]["content"][0]["text"]
    d = json.loads(txt)
    print("   returned=%s warnings=%s reasons=%s"
          % (d.get("returned"), d.get("warning_count"), d.get("reason_counts")))

    print("\n④ tools/call diagnose（约 10~40 秒）")
    send(p, {"jsonrpc": "2.0", "id": 4, "method": "tools/call",
             "params": {"name": "diagnose", "arguments": {}}})
    r = recv(p)
    d = json.loads(r["result"]["content"][0]["text"])
    print("   verdict            :", d.get("verdict"))
    print("   level              :", d.get("level"))
    print("   mechanism_verified :", d.get("mechanism_verified"))
    print("   overclaim          :", d.get("overclaim"))
    print("   sources_used       :", d.get("sources_used"))
    print("   token              :", (d.get("usage") or {}).get("prompt_tokens"))

    print("\n⑤ 越界尝试：approve")
    send(p, {"jsonrpc": "2.0", "id": 5, "method": "tools/call",
             "params": {"name": "approve", "arguments": {"plan_id": "x"}}})
    r = recv(p)
    print("   error:", r.get("error"))

    p.stdin.close()
    p.wait(timeout=10)
    print("\n客户端侧全部通过。server 的 stderr 前几行：")
    for line in (p.stderr.read() or "").splitlines()[:5]:
        print("   |", line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
