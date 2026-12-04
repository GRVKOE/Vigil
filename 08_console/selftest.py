#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
控制台离线自检：不连集群、不调模型。

验四件事：
  1. 计划 ID 支持简写，且歧义/不存在都明确报错（不猜）
  2. 交互式审批：回答 yes + 署名 → 状态变 approved、写好审计；
     回答 no 或空署名 → 状态不动
  3. 未批准的执行一律被拒
  4. status / plans / show 在数据不完整时也不崩

跑法：python3 selftest.py
"""
from __future__ import annotations

import json
import shutil
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import aiops2 as C       # noqa: E402
import heal              # noqa: E402

FAIL = []
TMP = Path(tempfile.mkdtemp(prefix="console_selftest_"))


def check(name, cond, extra=""):
    print(("  [OK]   " if cond else "  [FAIL] ") + name + (("  " + extra) if extra else ""))
    if not cond:
        FAIL.append(name)


def make_plan(pid, **over):
    p = {
        "plan_id": pid,
        "created_at": "2026-11-17T18:00:00",
        "expires_at": "2099-01-01T00:00:00",
        "state": "pending",
        "rca": {"verdict": "整体变慢", "root_cause_level": "根本原因",
                "root_cause": "注入延迟占 95%", "direct_cause": "P99=740ms"},
        "gate": {"sources_used": ["metrics", "logs", "traces"],
                 "mechanism_verified": True, "overclaim": False},
        "action": {"name": "reset_inject", "target": "ai-infer", "risk": "低",
                   "reversible": "可逆", "precheck_detail": "按观测结果选定目标"},
        "approval": None, "execution": None, "verification": None,
        "audit_log": [],
    }
    p.update(over)
    heal.PLAN_DIR.mkdir(parents=True, exist_ok=True)
    (heal.PLAN_DIR / (pid + ".json")).write_text(
        json.dumps(p, ensure_ascii=False, indent=2), encoding="utf-8")
    return p


answers = []


def setup():
    heal.STATE_DIR = TMP
    heal.PLAN_DIR = TMP / "plans"
    heal.AUDIT_FILE = TMP / "audit.jsonl"
    C.TRIGGER = TMP / "trigger"
    (C.TRIGGER / "state").mkdir(parents=True, exist_ok=True)


def test_resolve():
    print("\n=== 计划 ID 简写 ===")
    make_plan("20261117_180000_aaaa")
    make_plan("20261117_180500_bbbb")
    check("完整 ID 能找到",
          C.resolve("20261117_180000_aaaa") == "20261117_180000_aaaa")
    check("后 4 位能找到", C.resolve("aaaa") == "20261117_180000_aaaa")
    check("中间片段能找到", C.resolve("1805") == "20261117_180500_bbbb")

    try:
        C.resolve("zzzz")
        check("不存在的 ID 应报错", False)
    except SystemExit as e:
        check("不存在的 ID 明确报错", "找不到" in str(e), str(e)[:40])

    make_plan("20261117_180000_aaaa2")     # 与 aaaa 同前缀
    try:
        C.resolve("aaaa")
        check("歧义时应报错", False)
    except SystemExit as e:
        check("歧义时明确报错并列出候选", "匹配到" in str(e), str(e)[:60])


def test_approve_flow():
    print("\n=== 交互式审批 ===")
    # 这一段只验闸门本身，所以一律 --no-follow，避免真的去执行
    def ns(pid):
        return type("A", (), {"plan_id": pid, "no_follow": True})()

    make_plan("20261118_090000_ok01")
    answers[:] = ["yes", "张三"]
    C._ask = lambda prompt="": answers.pop(0) if answers else ""

    rc = C.cmd_approve(ns("ok01"))
    p = heal.load("20261118_090000_ok01")
    check("yes + 署名 -> 批准成功", rc == 0 and p["state"] == "approved", p["state"])
    check("批准人写对了", (p.get("approval") or {}).get("who") == "张三")
    check("审计里有 approved",
          any(e.get("event") == "approved" for e in p.get("audit_log") or []))

    # 回答 no -> 不动
    make_plan("20261118_090500_no01")
    answers[:] = ["no"]
    rc = C.cmd_approve(ns("no01"))
    p = heal.load("20261118_090500_no01")
    check("回答 no -> 状态不变", rc == 0 and p["state"] == "pending", p["state"])

    # 署名空 -> 拒绝
    make_plan("20261118_091000_empty")
    answers[:] = ["yes", "   "]
    rc = C.cmd_approve(ns("empty"))
    p = heal.load("20261118_091000_empty")
    check("不写姓名 -> 拒绝且状态不变", rc == 1 and p["state"] == "pending", p["state"])

    # 已批准的计划不能再批
    answers[:] = ["yes", "李四"]
    rc = C.cmd_approve(ns("ok01"))
    check("已批准不能重复批准", rc == 1, str(rc))

    # 过期计划不能批
    make_plan("20261118_091500_exp", expires_at="2020-01-01T00:00:00")
    answers[:] = ["yes", "王五"]
    rc = C.cmd_approve(ns("exp"))
    check("过期计划不能批准", rc == 1, str(rc))

    # blocked 计划不能批
    make_plan("20261118_092000_blk", state="blocked_needs_evidence",
              blocked_reason="机制未被日志/链路验证")
    answers[:] = ["yes", "赵六"]
    rc = C.cmd_approve(ns("blk"))
    check("blocked 计划不能批准", rc == 1, str(rc))


def test_run_gate():
    print("\n=== 执行闸门与自动跟进 ===")
    make_plan("20261118_093000_pend")
    rc = C.cmd_run(type("A", (), {"plan_id": "pend", "no_follow": True})())
    check("pending 不能执行", rc == 1, str(rc))

    make_plan("20261118_093500_appr", state="approved",
              approval={"who": "张三", "at": "2026-11-18T09:35:00"})
    called = {}
    heal.cmd_run = lambda ns: called.setdefault("hit", ns.plan_id) and 0
    rc = C.cmd_run(type("A", (), {"plan_id": "appr", "no_follow": True})())
    check("approved 才会进入执行",
          rc == 0 and called.get("hit") == "20261118_093500_appr", str(called))
    check("--no-follow 时不自动验证", "verify" not in called, str(called))

    # 自动跟进：执行完自己跑稳态验证，全程不再要人敲命令
    make_plan("20261118_094000_follow", state="approved",
              approval={"who": "张三", "at": "2026-11-18T09:40:00"})

    def fake_run(ns):
        called["run"] = ns.plan_id
        p = heal.load(ns.plan_id)
        p["state"] = "executed"
        p["execution"] = {"at": "2026-11-18T09:40:01",
                          "before": {"metrics": {"p99_ms": 740.0,
                                                 "error_rate_5xx": 0.0}}}
        heal.save(p)
        return 0

    def fake_verify(ns):
        called["verify"] = ns.plan_id
        p = heal.load(ns.plan_id)
        p["state"] = "verified"
        p["verification"] = {"steady": {"verdict": "recovered",
                                        "after": {"p99_ms": 25.0,
                                                  "probe_p50_ms": 12.0}}}
        heal.save(p)
        return 0

    heal.cmd_run = fake_run
    heal.cmd_verify = fake_verify
    heal.STEADY_WAIT_S = 0          # 别真等
    rc = C.cmd_run(type("A", (), {"plan_id": "follow", "no_follow": False})())
    check("批准态执行后自动验证", called.get("verify") == "20261118_094000_follow",
          str(called))
    check("闭环走完状态是 verified", heal.load("20261118_094000_follow")["state"] == "verified")


def test_approve_follows():
    print("\n=== 批准后不再要人操作 ===")
    make_plan("20261118_100000_auto")
    answers[:] = ["yes", "李四"]
    C._ask = lambda prompt="": answers.pop(0) if answers else ""

    called = {}

    def fake_run(ns):
        called["run"] = ns.plan_id
        p = heal.load(ns.plan_id)
        p["state"] = "executed"
        p["execution"] = {"at": "2026-11-18T10:00:01",
                          "before": {"metrics": {"p99_ms": 740.0,
                                                 "error_rate_5xx": 0.0}}}
        heal.save(p)
        return 0

    def fake_verify(ns):
        called["verify"] = ns.plan_id
        p = heal.load(ns.plan_id)
        p["state"] = "verified"
        p["verification"] = {"steady": {"verdict": "recovered",
                                        "after": {"p99_ms": 25.0,
                                                  "probe_p50_ms": 12.0}}}
        heal.save(p)
        return 0

    heal.cmd_run = fake_run
    heal.cmd_verify = fake_verify
    heal.STEADY_WAIT_S = 0

    rc = C.cmd_approve(type("A", (), {"plan_id": "auto", "no_follow": False})())
    check("批准即自动执行并验证",
          called.get("run") == "20261118_100000_auto"
          and called.get("verify") == "20261118_100000_auto", str(called))
    check("批准人已记录",
          (heal.load("20261118_100000_auto").get("approval") or {}).get("who") == "李四")

    # --no-follow 只批准不执行
    make_plan("20261118_100500_manual")
    answers[:] = ["yes", "王五"]
    called.clear()
    rc = C.cmd_approve(type("A", (), {"plan_id": "manual", "no_follow": True})())
    check("--no-follow 只批准不执行", not called, str(called))


def test_rendering():
    print("\n=== 渲染不崩 ===")
    st = {"state": "SUSPECT", "since": "2026-11-17T18:00:00",
          "reason": "p99_high", "ticks": 12, "diagnoses": 1}
    (C.TRIGGER / "state" / "trigger_state.json").write_text(
        json.dumps(st, ensure_ascii=False), encoding="utf-8")
    (C.TRIGGER / "state" / "incidents.jsonl").write_text(
        json.dumps({"ts": "2026-11-17T18:00:00", "kind": "diagnosed",
                    "diagnosis": {"verdict": "整体变慢", "level": "根本原因",
                                  "plan_id": "20261117_180000_aaaa"}},
                   ensure_ascii=False) + "\n", encoding="utf-8")

    inv = {}
    C.A = type("FakeActions", (), {
        "ROLES": ("ai-infer",),
        "injection_active": staticmethod(lambda s: {}),
        "inject_state": staticmethod(lambda a: {}),
        "probe": staticmethod(lambda n=5: {"codes": {"200": n},
                                           "durations_ms": [10.0] * n,
                                           "p50_ms": 10.0, "max_ms": 10.0, "n": n}),
    })()

    for fn, args in ((C.cmd_status, None), (C.cmd_plans, type("A", (), {"tail": 5})()),
                     (C.cmd_incidents, type("A", (), {"n": 3})()),
                     (C.cmd_dirs, None),
                     (C.cmd_probe, type("A", (), {"n": 3})())):
        try:
            fn(args) if args is not None else fn(None)
            ok = True
        except Exception as e:
            ok = False
            print("     ↑ %s: %s" % (type(e).__name__, e))
        check("%s 不崩" % fn.__name__, ok)


def main():
    setup()
    try:
        test_resolve()
        test_approve_flow()
        test_run_gate()
        test_approve_follows()
        test_rendering()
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
