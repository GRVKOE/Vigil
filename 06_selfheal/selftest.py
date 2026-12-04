#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
P4 离线自检：不连集群、不调 API，验证硬闸门与验证判定。

重点验的是"闸门拦得住"，因为这是整套自愈唯一不能出错的地方：
  1. 没批准就执行       → 必须拒绝
  2. 批准没打 --yes     → 必须拒绝
  3. 批准没写批准人     → 必须拒绝
  4. 计划过期           → 必须拒绝
  5. 机制没被验证的计划 → 不能批准
  6. 白名单外的动作     → 连执行入口都没有
  7. 未见异常/证据不足  → 不出计划

跑法：python3 selftest.py
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "04_agent_v2"))

import actions as A          # noqa: E402
import heal                  # noqa: E402
import heal as H             # 别名，便于按"框架"语义读代码

FAIL = []
TMP = Path(tempfile.mkdtemp(prefix="selfheal_selftest_"))

# 在 setup() 打桩之前先存下真函数，写边界测试时要用它验"真的会抛异常"
_REAL_APPLY = A.apply


def check(name, cond, extra=""):
    print(("  [OK]   " if cond else "  [FAIL] ") + name + (("  " + extra) if extra else ""))
    if not cond:
        FAIL.append(name)


def setup():
    heal.STATE_DIR = TMP
    heal.PLAN_DIR = TMP / "plans"
    heal.AUDIT_FILE = TMP / "audit.jsonl"
    heal.PLAN_DIR.mkdir(parents=True, exist_ok=True)
    heal.time.sleep = lambda s: None          # 自检不真等

    # 假装集群里 ai-infer 有注入，且前置检查通过
    A.precheck = lambda action, target=None: (True, "ai-infer", "自检：假定有注入")
    A.apply = lambda action, target, params=None: {"action": action, "target": target, "ok": True}
    A.probe = lambda n=5: {"codes": {"200": n}, "durations_ms": [80.0] * n,
                           "p50_ms": 80.0, "max_ms": 80.0, "min_ms": 80.0, "n": n}
    A.inject_cleared = lambda app: True
    A.observe = lambda: {
        "metrics": {"qps": 0.2, "error_rate_5xx": 0.0, "p50_ms": 20.0, "p99_ms": 60.0},
        "logs": {"max_inject_ms": 0, "max_total_ms": 80, "n_entries": 5,
                 "event_counts": {"request_end": 5}, "error_reasons": {}},
        "traces": {"matched": 0, "top_durations": []},
    }


def write_rca(**over):
    rca = {
        "verdict": "整体变慢",
        "symptom": "所有请求变慢",
        "direct_cause": "P99=730ms P50=436ms 比值 1.68",
        "root_cause": "注入延迟占 95%",
        "root_cause_level": "根本原因",
        "cause_evidence": ["get_trace_detail=inject.delay 356ms"],
        "evidence": ["get_latency=p99=730"],
        "missing_evidence": [],
        "next_action": "清空注入后复测",
        "checks": {
            "groups": "metrics+logs+traces",
            "sources_used": ["metrics", "logs", "traces"],
            "mechanism_verified": True,
            "overclaim": False,
            "tool_call_count": 8,
        },
    }
    rca.update(over)
    p = TMP / ("rca_%d.json" % abs(hash(json.dumps(over, sort_keys=True))))
    p.write_text(json.dumps(rca, ensure_ascii=False), encoding="utf-8")
    return p


def ns(**kw):
    return argparse.Namespace(**kw)


def test_gate():
    print("\n=== 硬闸门 ===")
    rca = write_rca()
    heal.cmd_plan(ns(rca=str(rca)))
    plans = sorted(heal.PLAN_DIR.glob("*.json"))
    check("规划阶段生成了 1 个计划", len(plans) == 1, str(len(plans)))
    pid = heal.LAST_PLAN_ID
    p = heal.load(pid)
    check("新计划状态是 pending", p.get("state") == "pending", p.get("state"))
    check("动作取自白名单", p["action"]["name"] in A.EXECUTABLE, p["action"]["name"])

    # 1. 没批准就执行
    rc = heal.cmd_run(ns(plan_id=pid))
    check("未批准执行 -> 拒绝", rc == 1)
    check("状态没被改动", heal.load(pid).get("state") == "pending")

    # 2. 批准没打 --yes
    rc = heal.cmd_approve(ns(plan_id=pid, who="lee", yes=False))
    check("批准未加 --yes -> 拒绝", rc == 1)

    # 3. 批准没写批准人
    rc = heal.cmd_approve(ns(plan_id=pid, who="", yes=True))
    check("批准未写 --who -> 拒绝", rc == 1)

    # 4. 正常批准
    rc = heal.cmd_approve(ns(plan_id=pid, who="lee", yes=True))
    check("正常批准 -> 通过", rc == 0, str(rc))
    check("记录了批准人", (heal.load(pid).get("approval") or {}).get("who") == "lee")

    # 5. 执行 + 快速验证
    rc = heal.cmd_run(ns(plan_id=pid))
    p = heal.load(pid)
    check("批准后可执行", rc == 0 and p.get("state") == "executed", p.get("state"))
    fast = (p.get("verification") or {}).get("fast") or {}
    check("快速验证给出判定", fast.get("verdict") in ("recovered", "partial", "failed"),
          str(fast.get("verdict")))

    # 6. 稳态验证
    rc = heal.cmd_verify(ns(plan_id=pid, no_wait=True))
    p = heal.load(pid)
    steady = (p.get("verification") or {}).get("steady") or {}
    check("稳态验证给出判定", steady.get("verdict") in ("recovered", "partial", "failed"),
          str(steady.get("verdict")))
    check("稳态验证有 A/B/C 三条", len(steady.get("checks") or {}) == 3,
          str(list((steady.get("checks") or {}).keys())))

    # 7. 审计留痕
    check("审计轨迹有 4+ 条", len(p.get("audit_log") or []) >= 4,
          str(len(p.get("audit_log") or [])))
    check("审计文件已写", heal.AUDIT_FILE.exists())


def test_blocked_paths():
    print("\n=== 该拦住的分支 ===")
    # 机制未被验证
    rca = write_rca(checks={"groups": "metrics", "sources_used": ["metrics"],
                            "mechanism_verified": False, "overclaim": True,
                            "tool_call_count": 4})
    before = len(list(heal.PLAN_DIR.glob("*.json")))
    heal.cmd_plan(ns(rca=str(rca)))
    plans = sorted(heal.PLAN_DIR.glob("*.json"))
    check("机制未验证也留了计划记录", len(plans) == before + 1)
    pid = heal.LAST_PLAN_ID
    p = heal.load(pid)
    check("状态是 blocked_needs_evidence",
          p.get("state") == "blocked_needs_evidence", p.get("state"))
    rc = heal.cmd_approve(ns(plan_id=pid, who="lee", yes=True))
    check("blocked 计划不能批准", rc == 1)

    # 未见异常 / 证据不足
    for v in ("未见异常", "证据不足"):
        n0 = len(list(heal.PLAN_DIR.glob("*.json")))
        heal.cmd_plan(ns(rca=str(write_rca(verdict=v))))
        n1 = len(list(heal.PLAN_DIR.glob("*.json")))
        check("结论「%s」不出计划" % v, n1 == n0, "%d -> %d" % (n0, n1))

    # 过期计划
    rca = write_rca()
    heal.cmd_plan(ns(rca=str(rca)))
    pid = heal.LAST_PLAN_ID
    p = heal.load(pid)
    p["expires_at"] = "2020-01-01T00:00:00"
    heal.save(p)
    rc = heal.cmd_approve(ns(plan_id=pid, who="lee", yes=True))
    check("过期计划不能批准", rc == 1)


def test_boundaries():
    print("\n=== 写入边界 ===")
    A.apply = _REAL_APPLY                     # 用真函数，验证它自己会拦
    for bad in ("scale_replicas", "set_concurrency", "patch_configmap", ""):
        try:
            A.apply(bad, "ai-infer")
            check("白名单外动作 %r 应抛异常" % bad, False)
        except A.BoundaryViolation:
            check("白名单外动作 %r 被拦" % bad, True)


def test_judge():
    print("\n=== 恢复判定 ===")
    bad = {"metrics": {"error_rate_5xx": 0.4, "p99_ms": 730.0},
           "logs": {"max_inject_ms": 350}}
    healthy = {"metrics": {"error_rate_5xx": 0.0, "p99_ms": 60.0},
               "logs": {"max_inject_ms": 0}}
    # 前值 p99=730 → 门槛 max(200, 730*0.7)=511ms
    ok_probe = {"codes": {"200": 5}, "durations_ms": [80.0] * 5,
                "p50_ms": 80.0, "max_ms": 80.0}
    slow_probe = {"codes": {"200": 5}, "durations_ms": [700.0] * 5,
                  "p50_ms": 700.0, "max_ms": 700.0}
    err_probe = {"codes": {"500": 5}, "durations_ms": [90.0] * 5,
                 "p50_ms": 90.0, "max_ms": 90.0}

    v = A.judge_recovery(bad, healthy, phase="fast",
                         probe_info=ok_probe, cleared=True)
    check("fast 全好 -> recovered", v["verdict"] == "recovered", v["verdict"])
    check("fast 有三条检查", len(v["checks"]) == 3, str(list(v["checks"])))

    v = A.judge_recovery(bad, healthy, phase="fast",
                         probe_info=slow_probe, cleared=True)
    check("fast 探针仍慢 -> partial", v["verdict"] == "partial", v["verdict"])

    v = A.judge_recovery(bad, healthy, phase="fast",
                         probe_info=err_probe, cleared=True)
    check("fast 探针报错 -> partial", v["verdict"] == "partial", v["verdict"])

    v = A.judge_recovery(bad, healthy, phase="fast",
                         probe_info=ok_probe, cleared=False)
    check("fast 注入未清 -> partial", v["verdict"] == "partial", v["verdict"])

    v = A.judge_recovery(bad, healthy, phase="steady",
                         probe_info=ok_probe, cleared=True)
    check("steady 彻底恢复 -> recovered", v["verdict"] == "recovered", v["verdict"])

    v = A.judge_recovery(bad, bad, phase="steady",
                         probe_info=slow_probe, cleared=False)
    check("steady 毫无变化 -> failed", v["verdict"] == "failed", v["verdict"])

    half = {"metrics": {"error_rate_5xx": 0.0, "p99_ms": 700.0},
            "logs": {"max_inject_ms": 0}}
    v = A.judge_recovery(bad, half, phase="steady",
                         probe_info=slow_probe, cleared=True)
    check("steady 只有错误率好转 -> partial", v["verdict"] == "partial", v["verdict"])

    # 环境抖动：探针慢、但日志显示慢在后端且注入已是 0 -> 算恢复，但要标注噪声
    attr = {"dominant": "backend", "max_inject_ms": 0.0,
            "max_backend_ms": 3105.0, "max_queue_wait_ms": 0.08, "n": 6}
    v = A.judge_recovery(bad, half, phase="steady", probe_info=slow_probe,
                         cleared=True, attribution=attr)
    check("注入已清零 + 慢在 backend -> recovered_with_noise",
          v["verdict"] == "recovered_with_noise", v["verdict"])
    check("带上了说明", bool(v.get("note")), str(v.get("note"))[:40])

    # 注入还在就不能算恢复，哪怕慢在 backend
    attr2 = dict(attr, max_inject_ms=350.0)
    v = A.judge_recovery(bad, half, phase="steady", probe_info=slow_probe,
                         cleared=True, attribution=attr2)
    check("注入仍在 -> 不许判恢复", v["verdict"] == "partial", v["verdict"])


def test_verify_retry():
    print("\n=== 验证失败会复测一次 ===")
    A.inject_cleared = lambda app: True
    A.observe = lambda: {"metrics": {"error_rate_5xx": 0.0, "p99_ms": 60.0},
                         "logs": {"max_inject_ms": 0}}
    heal.time.sleep = lambda s: None

    before = {"metrics": {"error_rate_5xx": 0.0, "p99_ms": 730.0},
              "logs": {"max_inject_ms": 350}}

    # 第一批判慢（中位 900ms > 门槛 511ms），第二批判快
    seq = [[900.0] * 5, [12.0] * 5]
    A.probe = lambda n=5: {"codes": {"200": n}, "durations_ms": seq[0],
                           "p50_ms": sorted(seq.pop(0))[2] if False else None,
                           "max_ms": None, "n": n}
    # 上面的 p50 需要按批次算，改用一个带状态的桩
    batches = [[900.0] * 5, [12.0] * 5]

    def probe_stub(n=5):
        d = batches.pop(0) if batches else [12.0] * n
        ordered = sorted(d)
        return {"codes": {"200": n}, "durations_ms": d,
                "p50_ms": ordered[len(ordered) // 2],
                "max_ms": max(d), "min_ms": min(d), "n": n}

    A.probe = probe_stub
    v, _after = heal._verify_with_retry(before, "ai-infer", "fast",
                                        attempts=2, gap=0, n=5)
    check("第一批不达标会自动复测", len(v.get("batches") or []) == 2,
          str(len(v.get("batches") or [])))
    check("取较好的一次作为结论", v["verdict"] == "recovered", v["verdict"])
    check("两批数据都留档",
          [b["verdict"] for b in v["batches"]] == ["partial", "recovered"],
          str([b["verdict"] for b in v["batches"]]))

    # 两批都慢 -> 就是没修好
    batches[:] = [[900.0] * 5, [880.0] * 5]
    v2, _ = heal._verify_with_retry(before, "ai-infer", "fast",
                                    attempts=2, gap=0, n=5)
    check("两批都不达标 -> partial", v2["verdict"] == "partial", v2["verdict"])


def test_availability_taxonomy():
    """可用性类判据：结论分类、动作、只出建议、验证方式"""
    print("\n=== 可用性类判据（v2 新增）===")

    for v in ("启动失败-镜像", "启动失败-配置", "启动失败-崩溃",
              "调度失败", "就绪失败", "发布卡住", "服务发现失效",
              "服务不可用-无副本"):
        check("结论 %s 归为可处置" % v, H.verdict_class(v) == "actionable",
              H.verdict_class(v))

    # 有动作的：镜像/发布卡住 → 回退；崩溃/就绪失败 → 重启
    check("启动失败-镜像 用 rollout_undo",
          H.POLICY.get("启动失败-镜像") == ["rollout_undo"], str(H.POLICY.get("启动失败-镜像")))
    check("发布卡住 用 rollout_undo",
          H.POLICY.get("发布卡住") == ["rollout_undo"], str(H.POLICY.get("发布卡住")))
    # 这两条现在都是 "先删单个卡住的 Pod，不行再整体重启"
    check("启动失败-崩溃 首选 delete_pod",
          (H.POLICY.get("启动失败-崩溃") or [None])[0] == "delete_pod",
          str(H.POLICY.get("启动失败-崩溃")))
    check("启动失败-崩溃 备选 rollout_restart",
          "rollout_restart" in (H.POLICY.get("启动失败-崩溃") or []))

    # 只出建议的：必须有理由（否则会被当成"系统不会修"）
    for v in ("启动失败-配置", "调度失败", "服务不可用-无副本"):
        check("%s 无自动动作" % v, not H.POLICY.get(v), str(H.POLICY.get(v)))
        check("%s 有不出手理由" % v, bool(H.MANUAL_REASON.get(v)))

    # 动作本身：声明了 tier 与权限
    meta = A.EXECUTABLE.get("rollout_undo") or {}
    check("rollout_undo 已注册", bool(meta))
    check("rollout_undo 是 T2", meta.get("tier") == 2, str(meta.get("tier")))
    check("rollout_undo 声明了 deployments patch",
          ("apps", "deployments", ["get", "list", "patch"]) in (meta.get("rbac") or []))

    # ---- 新增动作（目标值可推断的那两个）----
    for nm, tier in (("patch_selector", 2), ("delete_pod", 2)):
        meta = A.EXECUTABLE.get(nm) or {}
        check("%s 已注册" % nm, bool(meta))
        check("%s 是 T2" % nm, meta.get("tier") == tier, str(meta.get("tier")))
        check("%s 声明了权限" % nm, bool(meta.get("rbac")))
    check("服务发现失效 → patch_selector",
          H.POLICY.get("服务发现失效") == ["patch_selector"],
          str(H.POLICY.get("服务发现失效")))
    check("就绪失败 首选 delete_pod",
          (H.POLICY.get("就绪失败") or [None])[0] == "delete_pod",
          str(H.POLICY.get("就绪失败")))

    # 验证方式：可用性类必须走 verify_availability
    check("有 verify_availability", callable(getattr(A, "verify_availability", None)))
    check("可用性结论集合完整", len(H.AVAILABILITY_VERDICTS) == 8,
          str(len(H.AVAILABILITY_VERDICTS)))


def main():
    setup()
    try:
        test_gate()
        test_blocked_paths()
        test_boundaries()
        test_judge()
        test_verify_retry()
        test_availability_taxonomy()
    finally:
        shutil.rmtree(TMP, ignore_errors=True)
    print()
    if FAIL:
        print("失败 %d 项: %s" % (len(FAIL), ", ".join(FAIL)))
        return 1
    print("全部通过。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
