#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""当下性闸门的单元测试：用夜间实验的真实数值构造用例"""
import sys

sys.path.insert(0, r"C:\Code\Harness\论文撰写\05_代码与实验\V2_系统深化\04_agent_v2")
import agent2  # noqa: E402


def steps(traffic=None, latency=None, queue=None, pods=None):
    s = []
    if traffic:
        s.append({"tool": "get_traffic", "result": traffic})
    if latency:
        s.append({"tool": "get_latency", "result": latency})
    if queue:
        s.append({"tool": "get_queue", "result": queue})
    if pods:
        s.append({"tool": "get_pods", "result": pods})
    return s


READY_PODS = {"pods": [{"name": "a", "phase": "Running", "ready": True,
                        "restarts": 1, "waiting_reason": None},
                       {"name": "b", "phase": "Running", "ready": True,
                        "restarts": 0, "waiting_reason": None}]}
BAD_PODS = {"pods": [{"name": "a", "phase": "Pending", "ready": False,
                      "restarts": 0, "waiting_reason": "ImagePullBackOff"}]}

CASES = [
    # (名字, 审计步骤, 模型原判, 期望判决, 期望是否被闸门拦下)
    ("E3 负对照：应用无恙但报了依赖劣化",
     steps({"qps": 2.1, "error_rate_5xx": 0.0},
           {"p50_ms": 10.9, "p99_ms": 24.9},
           {"queue_peak": 0.0}, READY_PODS),
     "依赖劣化", "未见异常", True),

    ("E1 延迟 200ms：p99 600ms 应放行",
     steps({"qps": 2.0, "error_rate_5xx": 0.0},
           {"p50_ms": 590.0, "p99_ms": 600.2},
           {"queue_peak": 0.0}, READY_PODS),
     "依赖劣化", "依赖劣化", False),

    ("E2 丢包：p99 正常但错判少数慢请求 → 应拦下",
     steps({"qps": 2.0, "error_rate_5xx": 0.0},
           {"p50_ms": 9.0, "p99_ms": 23.0},
           {"queue_peak": 0.0}, READY_PODS),
     "少数慢请求", "未见异常", True),

    ("E4 DNS：5xx 13% 应放行",
     steps({"qps": 1.9, "error_rate_5xx": 0.13},
           {"p50_ms": 14.0, "p99_ms": 103.0},
           {"queue_peak": 0.0}, READY_PODS),
     "服务报错", "服务报错", False),

    ("可用性异常（Pod 拉不起来）→ 性能闸门必须放行",
     steps({"qps": 0.0, "error_rate_5xx": 0.0},
           {"p50_ms": None, "p99_ms": None},
           {"queue_peak": 0.0}, BAD_PODS),
     "启动失败-镜像", "启动失败-镜像", False),

    ("本来就是未见异常 → 不动",
     steps({"qps": 2.0, "error_rate_5xx": 0.0},
           {"p50_ms": 9.0, "p99_ms": 12.0},
           {"queue_peak": 0.0}, READY_PODS),
     "未见异常", "未见异常", False),

    ("队列积压 → 应放行",
     steps({"qps": 2.0, "error_rate_5xx": 0.0},
           {"p50_ms": 900.0, "p99_ms": 1500.0},
           {"queue_peak": 37.0}, READY_PODS),
     "队列积压", "队列积压", False),
]

ok = fail = 0
for name, audit, verdict, want, want_blocked in CASES:
    out = {"verdict": verdict, "root_cause_level": "根本原因",
           "root_cause": "某机制", "cause_evidence": ["某证据"],
           "missing_evidence": [], "checks": {}}
    agent2._temporal_guard(out, audit)
    got = out.get("verdict")
    blocked = bool((out.get("checks") or {}).get("temporal_guard"))
    good = (got == want) and (blocked == want_blocked)
    print("%s %-46s 期望 %-10s 实得 %-10s 闸门=%s"
          % ("✅" if good else "❌", name, want, got, blocked))
    if blocked:
        tg = out["checks"]["temporal_guard"]
        print("      理由: %s | 丢弃证据 %d 条 | root_cause → %s"
              % (tg["why"], tg["dropped_evidence_count"], out.get("root_cause")))
    ok += good
    fail += (not good)

print("\n通过 %d / %d" % (ok, ok + fail))
sys.exit(0 if fail == 0 else 1)
