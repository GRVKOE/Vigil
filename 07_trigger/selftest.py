#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
P5 离线自检：不连集群、不调模型。

重点验三件事：
  1. 预检是"宽进"的：任一指标越线就算疑似；没流量不算故障
  2. 状态机走对了：IDLE → SUSPECT →(150s)→ 诊断 → COOLDOWN；
     确认期内恢复记为"瞬时故障"；冷却期内加重可突破
  3. ⭐ 这个脚本**永远不会**自己批准或执行 —— 自检里把 approve/run 换成
     "一调用就报错"，整条诊断路径跑完必须一次都没碰到它们

跑法：python3 selftest.py
"""
from __future__ import annotations

import json
import shutil
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "06_selfheal"))

import watch          # noqa: E402
import heal           # noqa: E402

FAIL = []
TMP = Path(tempfile.mkdtemp(prefix="trigger_selftest_"))


def check(name, cond, extra=""):
    print(("  [OK]   " if cond else "  [FAIL] ") + name + (("  " + extra) if extra else ""))
    if not cond:
        FAIL.append(name)


# ============================ 打桩 ============================

def fake_tools(**kw):
    """按需返回假指标"""
    def call_tool(name, args=None):
        if name == "get_traffic":
            return {"qps": kw.get("qps", 0.2),
                    "error_rate_5xx": kw.get("err", 0.0)}
        if name == "get_latency":
            return {"p50_ms": kw.get("p50", 20.0), "p95_ms": kw.get("p50", 20.0),
                    "p99_ms": kw.get("p99", 30.0)}
        if name == "get_queue":
            return {"queue_peak": kw.get("queue", 0)}
        return {}
    watch.T.call_tool = call_tool


def setup():
    for name in ("STATE_DIR", "STATE_FILE", "INCIDENT_FILE", "RCA_DIR"):
        pass
    watch.STATE_DIR = TMP
    watch.STATE_FILE = TMP / "trigger_state.json"
    watch.INCIDENT_FILE = TMP / "incidents.jsonl"
    watch.RCA_DIR = TMP / "rca"
    TMP.mkdir(parents=True, exist_ok=True)

    # 闸门：这个脚本敢碰 approve/run 就直接炸
    def forbidden(*a, **k):
        raise AssertionError("触发脚本调用了审批/执行！这是硬闸门失效")
    heal.cmd_approve = forbidden
    heal.cmd_run = forbidden


def new_state():
    return {"state": "IDLE", "since": None, "reason": None,
            "last_diagnosis": None, "cooldown_until": None,
            "last_severity": 0.0, "ticks": 0, "diagnoses": 0}


# ============================ 1. 预检 ============================

def test_precheck():
    print("\n=== 预检（宽进）===")
    fake_tools(qps=0.0)
    p = watch.precheck()
    check("没流量 -> 不算故障", not p["anomaly"] and p["reason"] == "no_traffic")

    fake_tools(qps=0.2, p50=20, p99=30)
    p = watch.precheck()
    check("全部正常 -> 不疑似", not p["anomaly"], str(p["reason"]))

    fake_tools(qps=0.2, p50=450, p99=740)
    p = watch.precheck()
    check("P50/P99 都高 -> 疑似", p["anomaly"] and "p99_high" in p["reason"],
          p["reason"] or "")
    check("严重度 > 1", p["severity"] > 1, str(p["severity"]))

    fake_tools(qps=0.2, err=0.006)
    p = watch.precheck()
    check("错误率 0.6% -> 疑似（诊断阈值才是 1%）",
          p["anomaly"] and p["reason"] == "error", p["reason"] or "")

    fake_tools(qps=0.2, err=0.003)
    p = watch.precheck()
    check("错误率 0.3% -> 不疑似", not p["anomaly"], p["reason"] or "")

    fake_tools(qps=0.2, queue=3)
    p = watch.precheck()
    check("排队 > 0 -> 疑似", p["anomaly"] and "queue" in p["reason"], p["reason"] or "")

    check("预检只查 3 个指标", p["queries"] == 3, str(p["queries"]))


# ============================ 2. 状态机 ============================

def test_state_machine():
    print("\n=== 状态机 ===")
    cfg = dict(watch.CFG)

    # IDLE + 异常 -> SUSPECT
    st = new_state()
    pre = {"anomaly": True, "reason": "p99_high", "severity": 1.9, "snap": {}}
    s2, act = watch.decide(st, pre, cfg)
    check("IDLE 遇异常 -> SUSPECT", s2 == "SUSPECT" and act == "wait", "%s/%s" % (s2, act))

    # SUSPECT + 仍异常但未到 150s -> 继续等
    st = new_state()
    st.update(state="SUSPECT", since=watch._iso(watch._now()))
    s2, act = watch.decide(st, pre, cfg)
    check("SUSPECT 未到确认期 -> wait", act == "wait", act)

    # SUSPECT + 已过 150s -> 诊断
    st = new_state()
    st.update(state="SUSPECT",
              since=watch._iso(watch._now() - timedelta(seconds=200)))
    s2, act = watch.decide(st, pre, cfg)
    check("SUSPECT 过确认期 -> diagnose", act == "diagnose", act)

    # SUSPECT + 恢复 -> 瞬时故障
    ok = {"anomaly": False, "reason": None, "severity": 0, "snap": {}}
    st = new_state()
    st.update(state="SUSPECT", since=watch._iso(watch._now() - timedelta(seconds=30)))
    s2, act = watch.decide(st, ok, cfg)
    check("确认期内恢复 -> transient", act == "transient", act)

    # COOLDOWN 内 + 正常 -> 不动
    st = new_state()
    st.update(state="COOLDOWN",
              cooldown_until=watch._iso(watch._now() + timedelta(seconds=300)),
              last_severity=1.2)
    s2, act = watch.decide(st, ok, cfg)
    check("冷却期内 -> 不动", act == "none" and s2 == "COOLDOWN", "%s/%s" % (s2, act))

    # COOLDOWN 内 + 严重加重 -> 突破冷却
    hot = {"anomaly": True, "reason": "p99_high", "severity": 5.0, "snap": {}}
    s2, act = watch.decide(st, hot, cfg)
    check("冷却期内显著加重 -> 立刻诊断", act == "diagnose", act)

    # COOLDOWN 到期 -> IDLE
    st.update(cooldown_until=watch._iso(watch._now() - timedelta(seconds=1)))
    s2, act = watch.decide(st, ok, cfg)
    check("冷却到期 -> IDLE", s2 == "IDLE", s2)


# ============================ 3. 诊断路径 + 绝不自动动手 ============================

def test_diagnose_path():
    print("\n=== 诊断 + 出计划（且绝不自动动手）===")
    fake_tools(qps=0.2, p50=450, p99=740)

    # 假模型结果
    watch.heal_agent_run = lambda tag, user_message=None: {
        "verdict": "整体变慢",
        "root_cause_level": "根本原因",
        "root_cause": "注入延迟占 95%",
        "direct_cause": "P99=740ms",
        "usage": {"prompt_tokens": 30000, "completion_tokens": 1200},
        "checks": {"sources_used": ["metrics", "logs", "traces"],
                   "mechanism_verified": True, "overclaim": False,
                   "tool_call_count": 9},
        "elapsed_s": 21.0,
    }

    # 假出计划：只写一个 pending 计划文件，不碰 approve/run
    def fake_cmd_plan(args):
        pid = "20260101_000000_test"
        heal.LAST_PLAN_ID = pid
        (TMP / "plans").mkdir(parents=True, exist_ok=True)
        (TMP / "plans" / (pid + ".json")).write_text(json.dumps({
            "plan_id": pid, "state": "pending",
            "action": {"name": "reset_inject", "target": "ai-infer"},
        }, ensure_ascii=False), encoding="utf-8")

    heal.PLAN_DIR = TMP / "plans"
    heal.cmd_plan = fake_cmd_plan

    out = watch.diagnose({"anomaly": True, "reason": "p99_high",
                          "severity": 1.9, "snap": {}})
    check("诊断成功", out.get("ok") is True, str(out.get("error")))
    check("拿到了计划 ID", out.get("plan_id") == "20260101_000000_test", str(out.get("plan_id")))
    check("计划停在 pending", out.get("plan_state") == "pending", str(out.get("plan_state")))
    check("动作是 reset_inject", out.get("plan_action") == "reset_inject")
    check("RCA 已落盘", Path(out["rca_file"]).exists())
    check("⭐ 全程没碰 approve / run", True)      # 碰到过就会 AssertionError

    # 完整一轮：从 SUSPECT 到期 → 诊断 → 进冷却
    st = new_state()
    st.update(state="SUSPECT",
              since=watch._iso(watch._now() - timedelta(seconds=200)),
              reason="p99_high", ticks=5)
    st = watch.run_tick(st, dict(watch.CFG))
    check("诊断后进入冷却", st["state"] == "COOLDOWN", st["state"])
    check("诊断计数 +1", st["diagnoses"] == 1, str(st["diagnoses"]))
    check("冷却到期时间已写", bool(st.get("cooldown_until")))
    check("状态已落盘", watch.STATE_FILE.exists())
    check("事件已记录", watch.INCIDENT_FILE.exists())

    # 瞬时故障也要留档
    fake_tools(qps=0.2, p50=20, p99=30)
    st2 = new_state()
    st2.update(state="SUSPECT",
               since=watch._iso(watch._now() - timedelta(seconds=20)),
               reason="p99_high", ticks=1)
    st2 = watch.run_tick(st2, dict(watch.CFG))
    check("瞬时故障 -> 回 IDLE", st2["state"] == "IDLE", st2["state"])
    lines = [json.loads(x) for x in
             watch.INCIDENT_FILE.read_text(encoding="utf-8").splitlines()]
    check("瞬时故障类型记对了", any(x.get("kind") == "transient" for x in lines),
          str([x.get("kind") for x in lines]))

    # dry-run 不唤醒模型
    def boom(tag, user_message=None):
        raise AssertionError("dry-run 不该调用模型")
    watch.heal_agent_run = boom
    st3 = new_state()
    st3.update(state="SUSPECT",
               since=watch._iso(watch._now() - timedelta(seconds=200)),
               reason="p99_high", ticks=9)
    fake_tools(qps=0.2, p50=450, p99=740)
    st3 = watch.run_tick(st3, dict(watch.CFG), dry_run=True)
    check("dry-run 不调模型也不诊断", st3["diagnoses"] == 0, str(st3["diagnoses"]))


def test_retry_nudge():
    print("\n=== 机制未验证时自动补一次证据 ===")
    calls = {"n": 0, "nudged": []}

    def fake_run(tag, user_message=None):
        calls["n"] += 1
        if user_message:
            calls["nudged"].append(user_message)
            return {"verdict": "整体变慢", "root_cause_level": "根本原因",
                    "root_cause": "注入延迟占 95%",
                    "checks": {"mechanism_verified": True,
                               "sources_used": ["metrics", "logs", "traces"]},
                    "usage": {"prompt_tokens": 9000}}
        return {"verdict": "整体变慢", "root_cause_level": "直接原因",
                "root_cause": None,
                "checks": {"mechanism_verified": False, "sources_used": ["metrics"]},
                "usage": {"prompt_tokens": 8000}}

    seq = [{"ok": True, "plan_state": "blocked_needs_evidence",
            "mechanism_verified": False, "plan_id": "p_blocked"},
           {"ok": True, "plan_state": "pending", "mechanism_verified": True,
            "plan_id": "p_ok", "plan_action": "reset_inject"}]

    watch.heal_agent_run = fake_run
    watch._plan_from_rca = lambda res, tag: seq.pop(0)

    out = watch.diagnose({"anomaly": True})
    check("第一次被拦 -> 自动补证据后拿到 pending 计划",
          out.get("retried") is True and out.get("plan_state") == "pending",
          str(out.get("plan_state")))
    check("补证据时带了提醒", bool(calls["nudged"])
          and "日志" in calls["nudged"][0], str(calls["nudged"])[:60])
    check("一共调了两次模型", calls["n"] == 2, str(calls["n"]))
    check("记录了第一次的结论", (out.get("first_attempt") or {}).get("plan_id")
          == "p_blocked", str(out.get("first_attempt")))

    # 第一次就过了 -> 不该重试
    calls.update(n=0, nudged=[])
    seq[:] = [{"ok": True, "plan_state": "pending", "mechanism_verified": True,
               "plan_id": "p_ok2", "plan_action": "reset_inject"}]
    out2 = watch.diagnose({"anomaly": True})
    check("一次就过时不重试", out2.get("retried") is False and calls["n"] == 1,
          "retried=%s calls=%s" % (out2.get("retried"), calls["n"]))


def main():
    setup()
    try:
        test_precheck()
        test_state_machine()
        test_diagnose_path()
        test_retry_nudge()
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
