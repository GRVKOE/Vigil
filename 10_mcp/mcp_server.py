#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
AIOps v2 · MCP Server（stdio 传输）

把我们的"发现 + 归因"能力暴露给任意 MCP 客户端（Codex / Marcel / DSH / 自研）。

协议要点（JSON-RPC 2.0，一行一条消息）：
    initialize        → 返回 serverInfo 与 capabilities
    tools/list        → 返回工具清单（每个带 JSON Schema）
    tools/call        → 执行工具，返回 content[]

⭐ 三条设计红线（写在这里，也写进文档）：
  1. **只读优先**：11 个证据工具 + diagnose + propose_plan 默认可用。
  2. **批准与执行不暴露**：MCP 里没有 approve / run / verify。
     如果 approve 是工具，那"人批"这道闸门就形同虚设——任何能连上来的
     agent 都能说"我批准了"。
  3. **stdout 只走协议**：所有日志一律走 stderr，否则客户端解析会崩。

用法：
    python3 mcp_server.py            # stdio 模式（客户端拉起来）
    python3 mcp_server.py --selftest # 自检：跑一遍握手 + 工具调用
"""
from __future__ import annotations

import io
import json
import os
import sys
import time
import traceback
from contextlib import redirect_stdout
from pathlib import Path

HERE = Path(__file__).resolve().parent
AGENT = Path(os.environ.get("AIOPS2_AGENT_DIR") or "/root/aiops2/agent")
SELFHEAL = Path(os.environ.get("AIOPS2_SELFHEAL_DIR") or "/root/aiops2/selfheal")

sys.path.insert(0, str(AGENT))
sys.path.insert(0, str(SELFHEAL))

PROTOCOL = "2024-11-05"
SERVER_INFO = {"name": "aiops2-rca", "version": "2.0.0"}


def log(msg):
    """⭐ 日志一律走 stderr：stdout 是协议通道，混进一行就全崩。"""
    print("[aiops2-mcp] %s" % msg, file=sys.stderr, flush=True)


# ============================ 工具实现 ============================

def _tools_mod():
    import aiops2_tools as T
    return T


def _evidence(name, args):
    T = _tools_mod()
    return T.call_tool(name, args or {})


# 最近一次 diagnose 的 RCA 文件路径（propose_plan 要用它，否则会抓到旧文件）
_LAST_RCA = {"path": None}


def _diagnose(args):
    """跑一次完整诊断。同步返回（10~90 秒），并给出结构化结论。"""
    import agent2
    from datetime import datetime
    agent2._load_env()
    groups = (args or {}).get("groups") or "all"
    res = agent2.run_llm2(groups=groups,
                          max_steps=int((args or {}).get("max_steps") or 10),
                          verbose=False, tag="mcp")
    ck = res.get("checks") or {}
    if res.get("error"):
        return {"error": res["error"]}

    # ⭐ 必须落盘：agent2.run_llm2 只返回不写文件（写文件的是 CLI main），
    #    不落盘的话 propose_plan 会去 logs2 里抓"最新一个"，抓到的是上一次诊断，
    #    于是 plan_id 变成 null（实测踩过：Codex 调用时返回 plan_id: null）。
    LOGS = AGENT / "logs2"
    LOGS.mkdir(parents=True, exist_ok=True)
    path = LOGS / ("%s_mcp_llm2.json" % datetime.now().strftime("%Y%m%d_%H%M%S"))
    try:
        path.write_text(json.dumps(res, ensure_ascii=False, indent=2),
                        encoding="utf-8")
        _LAST_RCA["path"] = str(path)
        log("diagnose 结果已落盘: %s" % path.name)
    except Exception as e:
        log("落盘失败（不影响结论）: %s" % e)
        path = None

    return {
        "verdict": res.get("verdict"),
        "level": res.get("root_cause_level"),
        "direct_cause": res.get("direct_cause"),
        "root_cause": res.get("root_cause"),
        "cause_evidence": res.get("cause_evidence") or [],
        "missing_evidence": res.get("missing_evidence") or [],
        "next_action": res.get("next_action"),
        "sources_used": ck.get("sources_used") or [],
        # ⭐ 把两个"可信度开关"暴露出去，让客户端自己决定信不信
        "mechanism_verified": ck.get("mechanism_verified"),
        "overclaim": ck.get("overclaim"),
        "tool_call_count": ck.get("tool_call_count"),
        "truncation_dropped": ck.get("truncation_dropped"),
        "model": res.get("model"),
        "usage": res.get("usage"),
        "elapsed_s": res.get("elapsed_s"),
        "rca_file": str(path) if path else None,
    }


def _propose_plan(args):
    """从最近一次诊断生成计划（只生成，不执行、不批准）。"""
    import heal
    rca_path = (args or {}).get("rca_file") or _LAST_RCA.get("path")
    if not rca_path:
        files = sorted((AGENT / "logs2").glob("*.json"),
                       key=lambda p: p.stat().st_mtime)
        if not files:
            return {"error": "没有可用的诊断结果，请先调用 diagnose"}
        rca_path = str(files[-1])
        log("⚠ 没有本次 diagnose 的结果，退回到最新 RCA: %s" % rca_path)
    buf = io.StringIO()
    try:
        with redirect_stdout(buf):
            rc = heal.cmd_plan(type("A", (), {"rca": rca_path})())
    except Exception as e:
        return {"error": "%s: %s" % (type(e).__name__, e)}
    pid = heal.LAST_PLAN_ID
    out = {"plan_id": pid, "rc": rc, "rca_file": rca_path}
    if pid:
        try:
            p = heal.load(pid)
            out.update({
                "state": p.get("state"),
                "action": (p.get("action") or {}).get("name"),
                "target": (p.get("action") or {}).get("target"),
                "tier": (p.get("action") or {}).get("tier"),
                "blocked_reason": p.get("blocked_reason"),
                "approve_with": "aiops2 approve %s" % pid[-8:],
            })
        except Exception:
            pass
    out["note"] = "计划已生成；批准与执行只能在控制台由人完成（MCP 不暴露）"
    return out


def _list_plans(args):
    import heal
    heal.expire_stale()
    n = int((args or {}).get("tail") or 10)
    want = (args or {}).get("state")
    plans = sorted(heal.PLAN_DIR.glob("*.json"), key=lambda p: p.stat().st_mtime)
    rows = []
    for fp in plans[-max(n * 3, n):]:
        try:
            p = json.loads(fp.read_text(encoding="utf-8"))
        except Exception:
            continue
        if want and p.get("state") != want:
            continue
        rows.append({
            "plan_id": p.get("plan_id"),
            "state": p.get("state"),
            "verdict": (p.get("rca") or {}).get("verdict"),
            "action": (p.get("action") or {}).get("name"),
            "target": (p.get("action") or {}).get("target"),
            "created_at": p.get("created_at"),
            "expires_at": p.get("expires_at"),
        })
    return {"count": len(rows[-n:]), "plans": rows[-n:]}


def _get_plan(args):
    import heal
    pid = (args or {}).get("plan_id") or ""
    if not pid:
        return {"error": "需要 plan_id"}
    try:
        return heal.load(pid)
    except Exception as e:
        return {"error": "找不到计划 %r: %s" % (pid, e)}


# ============================ 工具清单 ============================
# (name, 描述, JSON Schema properties, 实现)

EVIDENCE = [
    ("get_traffic", "流量与错误率（qps / error_rate_5xx / error_rate_502）", {}, None),
    ("get_latency", "前端延迟分位（p50 / p95 / p99，2 分钟窗口）", {}, None),
    ("get_backend_latency", "后端延迟分位（用于判断慢在自身还是依赖）", {}, None),
    ("get_queue", "排队深度与在飞请求峰值（Gauge 瞬时采样的窗口峰值）", {}, None),
    ("get_memory", "内存工作集与 5 分钟增长（判断泄漏）", {}, None),
    ("get_cpu", "CPU 使用/限额/节流比例与窗口峰值（区分『打满』与『用户无感』）",
     {"minutes": {"type": "integer", "description": "回看分钟数，默认 10"}}, None),
    ("get_cache", "缓存层（Redis）体检：可用性/连接数/阻塞客户端/命中率/淘汰/被拒连接", {}, None),
    ("get_net",
     "网络层直接证据：宿主机 TCP 重传、TIME_WAIT、主动建连、网卡丢包、DNS 指标。"
     "⚠ 覆盖有限，返回里的 scope 字段写明哪些看得见",
     {"minutes": {"type": "integer", "description": "回看分钟数，默认 10"}}, None),
    ("get_pod_net",
     "逐个 Pod 读自己 netns 的 TCP 统计（重传数/重传率）。"
     "没有 pods/exec 权限时会明确返回 available=false 与原因，不会假装『没有重传』",
     {"seconds": {"type": "integer", "description": "两次采样间隔秒数，默认 5"}}, None),
    ("get_pods", "Pod 状态：是否就绪、重启数、卡在什么状态、上次退出码", {}, None),
    ("get_events", "K8s 事件（启动失败/探针失败/挂载失败/调度失败）",
     {"minutes": {"type": "integer", "description": "回看分钟数，默认 15"},
      "pod": {"type": "string", "description": "只看某个 Pod（名字包含即可）"},
      "reason": {"type": "string", "description": "原因过滤，如 BackOff / Unhealthy"},
      "type": {"type": "string", "description": "Normal 或 Warning"}}, None),
    ("get_endpoints",
     "服务发现体检：Service 的选择器、端点地址数、匹配到的 Pod、端口映射是否一致", {}, None),
    ("get_logs", "结构化日志（按 event / level / trace_id 过滤）",
     {"minutes": {"type": "integer", "description": "回看分钟数，默认 10"},
      "event": {"type": "string", "description": "事件名，如 request_end / request_error"},
      "level": {"type": "string", "description": "日志级别"},
      "trace_id": {"type": "string", "description": "按 trace_id 精确查"},
      "limit": {"type": "integer", "description": "返回条数，默认 10"}}, None),
    ("get_slow_traces", "慢请求链路列表",
     {"minutes": {"type": "integer", "description": "回看分钟数，默认 15"},
      "min_duration_ms": {"type": "number", "description": "最短时长，默认 100"},
      "limit": {"type": "integer", "description": "返回条数，默认 5"}}, None),
    ("get_trace_detail", "拆解单条链路（每一段耗时、是否注入、是否排队）",
     {"trace_id": {"type": "string", "description": "链路 ID"}}, None),
]

TOOLS = [
    {"name": n, "description": d, "inputSchema": {"type": "object", "properties": p},
     "impl": (lambda a, _n=n: _evidence(_n, a))}
    for (n, d, p, _) in EVIDENCE
] + [
    {"name": "diagnose",
     "description": "跑一次完整三证据归因（指标+日志+链路+事件+拓扑），返回结论、"
                    "机制、缺失证据、以及 mechanism_verified / overclaim 两个可信度开关。"
                    "耗时 10~90 秒。",
     "inputSchema": {"type": "object", "properties": {
         "groups": {"type": "string", "description": "证据档位，默认 all"},
         "max_steps": {"type": "integer", "description": "最多工具调用轮数，默认 10"}}},
     "impl": _diagnose},
    {"name": "propose_plan",
     "description": "根据最近一次诊断生成处置计划（只生成，不执行、不批准）。"
                    "返回 plan_id 与建议的批准命令。",
     "inputSchema": {"type": "object", "properties": {
         "rca_file": {"type": "string", "description": "指定 RCA 结果文件，省略则用最新一次"}}},
     "impl": _propose_plan},
    {"name": "list_plans", "description": "列出最近的处置计划及其状态",
     "inputSchema": {"type": "object", "properties": {
         "tail": {"type": "integer", "description": "返回最近几个，默认 10"},
         "state": {"type": "string", "description": "只看某个状态，如 pending"}}},
     "impl": _list_plans},
    {"name": "get_plan", "description": "取单个计划的完整内容（含审计轨迹与验证结果）",
     "inputSchema": {"type": "object", "properties": {
         "plan_id": {"type": "string"}}, "required": ["plan_id"]},
     "impl": _get_plan},
]

BY_NAME = {t["name"]: t for t in TOOLS}


# ============================ JSON-RPC 分发 ============================

def _ok(id_, result):
    return {"jsonrpc": "2.0", "id": id_, "result": result}


def _err(id_, code, msg):
    return {"jsonrpc": "2.0", "id": id_, "error": {"code": code, "message": msg}}


def handle(msg):
    """处理一条 JSON-RPC 消息，返回响应（通知返回 None）"""
    method = msg.get("method")
    id_ = msg.get("id")
    params = msg.get("params") or {}

    if method == "initialize":
        return _ok(id_, {
            "protocolVersion": PROTOCOL,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": SERVER_INFO,
        })

    if method in ("notifications/initialized", "initialized"):
        return None                      # 通知，不回

    if method == "ping":
        return _ok(id_, {})

    if method == "tools/list":
        return _ok(id_, {"tools": [
            {"name": t["name"], "description": t["description"],
             "inputSchema": t["inputSchema"]} for t in TOOLS]})

    if method == "tools/call":
        name = params.get("name")
        args = params.get("arguments") or {}
        t = BY_NAME.get(name)
        if not t:
            return _err(id_, -32601, "未知工具: %s" % name)
        t0 = time.time()
        try:
            result = t["impl"](args)
        except Exception as e:
            log("工具 %s 异常: %s" % (name, traceback.format_exc(limit=3)))
            return _err(id_, -32603, "%s: %s" % (type(e).__name__, e))
        log("tools/call %s %.2fs" % (name, time.time() - t0))
        text = json.dumps(result, ensure_ascii=False, indent=2, default=str)
        return _ok(id_, {"content": [{"type": "text", "text": text}],
                         "isError": bool(isinstance(result, dict)
                                         and result.get("error"))})

    return _err(id_, -32601, "未知方法: %s" % method)


def serve():
    log("启动（stdio），协议 %s，工具 %d 个" % (PROTOCOL, len(TOOLS)))
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError as e:
            log("收到非 JSON: %s" % e)
            continue
        try:
            resp = handle(msg)
        except Exception as e:
            log("分发异常: %s" % traceback.format_exc(limit=3))
            resp = _err(msg.get("id"), -32603, str(e))
        if resp is not None:
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()


# ============================ 自检 ============================

def selftest():
    print("=== 自检：模拟一个 MCP 客户端的完整握手 ===")
    seq = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize",
         "params": {"protocolVersion": PROTOCOL, "capabilities": {},
                    "clientInfo": {"name": "selftest", "version": "0"}}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
         "params": {"name": "get_pods", "arguments": {}}},
        {"jsonrpc": "2.0", "id": 4, "method": "tools/call",
         "params": {"name": "list_plans", "arguments": {"tail": 2}}},
        {"jsonrpc": "2.0", "id": 5, "method": "tools/call",
         "params": {"name": "approve", "arguments": {}}},   # 应当被拒
    ]
    for m in seq:
        r = handle(m)
        print("\n  →", json.dumps(m, ensure_ascii=False)[:110])
        if r is None:
            print("  ←（通知，无响应）")
            continue
        txt = json.dumps(r, ensure_ascii=False)
        print("  ←", txt[:300] + ("…" if len(txt) > 300 else ""))
    print("\n（第 5 条应当返回「未知工具: approve」——批准不在 MCP 暴露范围内）")
    return 0


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        sys.exit(selftest())
    try:
        serve()
    except KeyboardInterrupt:
        pass
