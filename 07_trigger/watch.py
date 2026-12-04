#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
P5 · 轮询式触发：便宜地盯着，出事才叫模型

设计来自「轮询式触发设计」那份笔记，核心就一句：**宽进严出**。

    每一轮只问 Prometheus 三个数（流量/延迟分位/队列）→ 判定"疑似"
    疑似之后不立刻花钱，先等 150 秒确认（指标窗口 120 秒 + 30 秒余量）
    确认仍异常 → 才唤醒模型做完整诊断 → 生成计划 → **停下来等人批准**

成本结构：
    · 正常时：每 30 秒 3 次 Prometheus 查询，**0 次模型调用、0 元**
    · 出故障时：一次完整诊断（约 20–30 秒、3 万 token）+ 一个待批准的计划

状态机（与笔记一致）：

    IDLE ──预检异常──► SUSPECT(记 T0) ──150s 仍异常──► DIAGNOSING ──► COOLDOWN(10min) ──► IDLE
                          │
                          └──150s 内恢复──► 记为瞬时故障（不唤醒模型，留档）──► IDLE

⛔ 这个脚本**永远不会**调用 approve / run。
   它只负责"发现 + 诊断 + 出计划"，剩下的必须人来。
   自检里有一条专门验证这一点。

用法：
    python3 watch.py --once            # 只跑一轮（适合 cron / systemd timer）
    python3 watch.py                   # 持续轮询（默认 30 秒）
    python3 watch.py --dry-run         # 只判疑似，不唤醒模型
    python3 watch.py --interval 30 --wait 150 --cooldown 600
"""
from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

# 自愈层与工具层的实际位置：仓库里它们是同级目录，部署到机器上可能改名，
# 所以两个都可以用环境变量覆盖（不覆盖就按仓库布局找）。
_SELFHEAL_DIR = Path(os.environ.get("AIOPS2_SELFHEAL_DIR")
                     or (HERE.parent / "06_selfheal"))
_AGENT_DIR = Path(os.environ.get("AIOPS2_AGENT_DIR")
                  or (HERE.parent / "04_agent_v2"))
sys.path.insert(0, str(_SELFHEAL_DIR))
sys.path.insert(0, str(_AGENT_DIR))

import aiops2_tools as T          # noqa: E402
import heal                       # noqa: E402

# 通知层是可选的：文件不在、或渠道没配，都不该影响自愈主流程
try:
    import notify as N            # noqa: E402
except Exception:                 # pragma: no cover
    N = None


def _notify_plan_safe(plan):
    if N is None:
        return None
    try:
        sent, res = N.notify_plan(plan)
        if not sent:
            return None
        _log("    📨 已推送：" + ", ".join(
            "%s=%s" % (r.get("channel"), "ok" if r.get("ok") else "失败")
            for r in res))
        return res
    except Exception as e:
        _log("    ⚠ 通知发送异常（不影响主流程）：%s: %s" % (type(e).__name__, e))
        return None


def _notify_text_safe(title, body, key=None):
    if N is None:
        return
    try:
        N.notify_text(title, body, key=key)
        _log("    📨 已推送：%s" % title)
    except Exception as e:
        _log("    ⚠ 通知发送异常（不影响主流程）：%s" % e)

STATE_DIR = Path(os.environ.get("AIOPS2_TRIGGER_STATE")
                 or (HERE / "state"))
STATE_FILE = STATE_DIR / "trigger_state.json"
INCIDENT_FILE = STATE_DIR / "incidents.jsonl"
RCA_DIR = STATE_DIR / "rca"

# 触发阈值：**宽于**诊断阈值（宽进严出）
# 诊断侧是：错误率 1%、P99>200ms 结合跨层对齐、P50>100ms
CFG = {
    "interval": 30,          # 轮询间隔（Prometheus 15s 抓一次，30s 保证每轮都有新样本）
    "wait_before_diag": 150, # 疑似后等多久确认（窗口 120s + 30s 余量）
    "cooldown": 600,         # 诊断完冷却 10 分钟
    "escalation": 2.0,       # 严重度翻倍则突破冷却
    "p99_ms": 400.0,         # 触发阈值（基线约 20-60ms，取一个宽松上限）
    "p50_ms": 100.0,
    "error_rate": 0.005,     # 注意：触发 0.5% < 诊断 1%，提前怀疑
    "queue_peak": 0,         # 排队 > 0 即疑似
}


def _now():
    return datetime.now()


def _iso(dt):
    return dt.isoformat(timespec="seconds")


def _log(msg):
    print("[%s] %s" % (_now().strftime("%H:%M:%S"), msg), flush=True)


# ============================ 状态 ============================

def load_state():
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            pass
    return {"state": "IDLE", "since": None, "reason": None,
            "last_diagnosis": None, "cooldown_until": None,
            "last_severity": 0.0, "ticks": 0, "diagnoses": 0}


def save_state(st):
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(st, ensure_ascii=False, indent=2),
                          encoding="utf-8")


def record_incident(rec):
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    with INCIDENT_FILE.open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


# ============================ 便宜的那一半：预检 ============================

def _check_availability():
    """
    可用性巡检：**指标看不见的那一类故障**。

    为什么必须有：ImagePullBackOff / CrashLoopBackOff / 探针失败 / 配置缺失 /
    选择器错 —— 这些故障在指标上和"没流量/一切正常"长得一模一样
    （8 个真实故障实测：7 个指标完全正常）。只看指标的 watcher 永远发现不了。

    代价：2 次 kubectl 读（Pod + 事件），实测 30~60ms，不唤醒模型。

    返回 {anomaly, problems, sig}
      sig 用于去重：同一个故障不要每 10 分钟重复诊断、重复推送。
    """
    problems = []
    try:
        pods = T.call_tool("get_pods") or {}
        for p in (pods.get("pods") or []):
            w = p.get("waiting_reason")
            if w:                      # 容器卡住：镜像拉不到 / 崩溃 / 配置缺失
                problems.append("%s waiting=%s" % (p.get("name"), w))
            elif not p.get("ready") and (p.get("phase") or "") not in ("Succeeded",):
                problems.append("%s not-ready" % p.get("name"))
            elif (p.get("last_terminated_reason") or "") == "OOMKilled":
                problems.append("%s OOMKilled" % p.get("name"))
    except Exception as e:
        return {"anomaly": False, "problems": ["巡检出错: %s" % e], "sig": None}

    # 服务发现：Pod 就绪但端点为空 = 选择器写错。
    # ⭐ 这是唯一能看见它的证据——指标/日志/链路/事件全都看不出来。
    #   实测：32 轮评测里 wrong-selector 漏报 4 次，全是因为巡检没查端点。
    if not problems:
        try:
            ep = T.call_tool("get_endpoints") or {}
            if ep.get("suspicious"):
                problems.append("端点异常: %s" % ",".join(ep["suspicious"]))
        except Exception:
            pass

    # 事件只作补充：单看事件太吵（重启时本来就有 Unhealthy）
    if not problems:
        try:
            ev = T.call_tool("get_events", {"minutes": 10, "type": "Warning",
                                            "limit": 10}) or {}
            reasons = (ev.get("reason_counts") or {})
            hard = ("FailedScheduling", "FailedMount", "ErrImagePull",
                    "ImagePullBackOff", "CreateContainerConfigError", "OOMKilling")
            hit = [r for r in reasons if r in hard]
            if hit:
                problems.append("事件: %s" % ",".join(hit))
        except Exception:
            pass

    sig = None
    if problems:
        # 签名只取"哪个 Pod + 什么原因"，避免把每次的计数变化当成新故障
        sig = "|".join(sorted(p.split(" ")[0] + ":" + p.split(" ")[-1]
                              for p in problems))[:300]
    return {"anomaly": bool(problems), "problems": problems, "sig": sig}


def precheck(cfg=CFG):
    """
    宽进：任一条件满足就算"疑似"。**只查三个指标**，不碰日志和链路。

    返回 {anomaly, reason, severity, snap}
      severity 用于冷却期的"升级例外"：故障显著加重时立刻突破冷却。
    """
    snap = {}
    t0 = time.time()

    # ⭐ 可用性优先：这类故障常常"没有流量"，不能等到后面才判
    av = _check_availability()
    snap["availability"] = av.get("problems") or []
    if av["anomaly"]:
        return {"anomaly": True,
                "reason": "availability:" + "; ".join(av["problems"])[:160],
                "severity": 2.0,            # 比性能类高，能突破冷却
                "av_sig": av.get("sig"),
                "snap": snap,
                "cost_s": round(time.time() - t0, 3), "queries": 0}

    tr = T.call_tool("get_traffic") or {}
    qps = tr.get("qps")
    err = tr.get("error_rate_5xx")
    snap.update(qps=qps, error_rate=err)

    if not qps:                       # 没流量就不判，避免把"空窗口"当故障
        return {"anomaly": False, "reason": "no_traffic", "severity": 0.0,
                "snap": snap, "cost_s": round(time.time() - t0, 3), "queries": 1}

    lat = T.call_tool("get_latency") or {}
    q = T.call_tool("get_queue") or {}
    p50 = lat.get("p50_ms") or 0
    p99 = lat.get("p99_ms") or 0
    qp = q.get("queue_peak") or 0
    snap.update(p50_ms=p50, p99_ms=p99, queue_peak=qp)

    reasons, sev = [], 0.0
    if (err or 0) > cfg["error_rate"]:
        reasons.append("error")
        sev = max(sev, (err or 0) / cfg["error_rate"])
    if qp > cfg["queue_peak"]:
        reasons.append("queue")
        sev = max(sev, 1.0 + min(qp, 10) / 10.0)
    if p99 > cfg["p99_ms"]:
        reasons.append("p99_high")
        sev = max(sev, p99 / cfg["p99_ms"])
    if p50 > cfg["p50_ms"]:
        reasons.append("p50_high")
        sev = max(sev, p50 / cfg["p50_ms"])

    return {"anomaly": bool(reasons), "reason": "+".join(reasons) or None,
            "severity": round(sev, 2), "snap": snap,
            "cost_s": round(time.time() - t0, 3), "queries": 3}


# ============================ 贵的那一半：诊断 + 出计划 ============================

def diagnose(pre, tag="watch"):
    """
    唤醒模型做完整诊断，然后**只出计划**。

    注意：这里既不会 approve 也不会 run。计划停在 pending，等人。

    ⭐ 一个补强（实测出来的）：模型有时只用指标就收工，机制没被验证，
       结果计划被闸门拦成 blocked_needs_evidence。这不该让人重跑一遍，
       所以这里会**带着提醒再问一次**：要么拿出日志/链路证据，要么老实说没有。
    """
    t0 = time.time()
    res = heal_agent_run(tag)
    if res.get("error"):
        return {"ok": False, "error": res["error"], "elapsed_s": round(time.time() - t0, 1)}

    out = _plan_from_rca(res, tag)

    # 准入没过 -> 补一次证据
    if out.get("plan_state") == "blocked_needs_evidence" and not out.get("mechanism_verified"):
        nudge = (
            "你上一轮的结论是「%s」，但没有任何日志或链路证据支撑根本原因，"
            "所以这个结论不能驱动任何动作。\n"
            "请调用 get_logs 和 get_slow_traces / get_trace_detail 各至少一次，"
            "找一条能直接指认机制的证据（例如某条请求的 inject_ms、某个 span 的耗时占比）。\n"
            "如果确实拿不到这样的证据，就保持 root_cause 为 null，"
            "在 missing_evidence 里写清还缺什么——这比编一个机制好得多。"
            % (res.get("verdict") or "未知"))
        _log("    ↻ 机制未验证，带提醒补一次证据 …")
        res2 = heal_agent_run(tag + "-retry", user_message=nudge)
        if res2 and not res2.get("error"):
            out2 = _plan_from_rca(res2, tag + "-retry")
            out2["retried"] = True
            out2["first_attempt"] = {k: out.get(k) for k in
                                     ("verdict", "plan_id", "plan_state")}
            out2["elapsed_s"] = round(time.time() - t0, 1)
            out2["tokens"] = ((out.get("tokens") or 0)
                              + (out2.get("tokens") or 0)) or None
            return out2
    out["retried"] = False
    out["elapsed_s"] = round(time.time() - t0, 1)
    return out


def _plan_from_rca(res, tag):
    """把一次 RCA 结果落盘并尝试出计划"""
    RCA_DIR.mkdir(parents=True, exist_ok=True)
    rca_path = RCA_DIR / ("%s_%s.json" % (_now().strftime("%Y%m%d_%H%M%S"), tag))
    rca_path.write_text(json.dumps(res, ensure_ascii=False, indent=2),
                        encoding="utf-8")

    heal.LAST_PLAN_ID = None
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            heal.cmd_plan(argparse.Namespace(rca=str(rca_path)))
    except SystemExit as e:
        return {"ok": False, "error": "heal.cmd_plan 退出: %s" % e,
                "rca": str(rca_path)}
    pid = heal.LAST_PLAN_ID
    plan = heal.load(pid) if pid else None

    return {
        "ok": True,
        "rca_file": str(rca_path),
        "verdict": res.get("verdict"),
        "level": res.get("root_cause_level"),
        "root_cause": res.get("root_cause"),
        "mechanism_verified": (res.get("checks") or {}).get("mechanism_verified"),
        "sources_used": (res.get("checks") or {}).get("sources_used"),
        "tokens": (res.get("usage") or {}).get("prompt_tokens"),
        "plan_id": pid,
        "plan_state": (plan or {}).get("state"),
        "plan_action": ((plan or {}).get("action") or {}).get("name"),
        "plan_target": ((plan or {}).get("action") or {}).get("target"),
        "plan_reason": (plan or {}).get("blocked_reason"),
    }


def heal_agent_run(tag, user_message=None):
    """单独包一层，方便自检时替换掉模型调用"""
    import agent2
    agent2._load_env()
    return agent2.run_llm2(groups="all", max_steps=10, verbose=False,
                           tag=tag, user_message=user_message)


# ============================ 状态机 ============================

def decide(st, pre, cfg=CFG):
    """
    返回 (新状态, 要执行的动作)。
    动作：none / wait / diagnose / transient
    """
    now = _now()
    state = st.get("state", "IDLE")

    # ---- COOLDOWN：冷却期内什么都不做，除非故障显著加重 ----
    if state == "COOLDOWN":
        until = st.get("cooldown_until")
        if until and now < datetime.fromisoformat(until):
            # 同一个可用性故障（签名相同）已经诊断过，冷却期内不再重复——
            # 否则一个卡住的 Pod 会每 10 分钟推一次，变成骚扰。
            if pre.get("av_sig") and pre.get("av_sig") == st.get("av_sig_handled"):
                return ("COOLDOWN", "none")
            if pre["anomaly"] and pre["severity"] >= cfg["escalation"] * max(
                    st.get("last_severity") or 1.0, 1.0):
                return ("SUSPECT", "diagnose")      # 升级例外
            return ("COOLDOWN", "none")
        return ("IDLE", "none")

    # ---- SUSPECT：等确认 ----
    if state == "SUSPECT":
        if not pre["anomaly"]:
            return ("IDLE", "transient")
        since = datetime.fromisoformat(st["since"])
        if (now - since).total_seconds() >= cfg["wait_before_diag"]:
            return ("SUSPECT", "diagnose")
        return ("SUSPECT", "wait")

    # ---- IDLE ----
    if pre["anomaly"]:
        return ("SUSPECT", "wait")
    return ("IDLE", "none")


def run_tick(st, cfg=CFG, dry_run=False):
    pre = precheck(cfg)
    new_state, action = decide(st, pre, cfg)
    st["ticks"] = st.get("ticks", 0) + 1
    # 每 20 轮清一次过期计划（约 10 分钟）：
    # 过期判断不能只靠"人去看 status 时才清理"，否则没人看就一直挂着"待批"。
    if st["ticks"] % 20 == 0:
        try:
            n = heal.expire_stale()
            if n:
                _log("  已清理 %d 个过期计划" % n)
        except Exception as e:
            _log("  ⚠ 清理过期计划失败：%s" % e)

    snap = pre["snap"]
    tail = "qps=%s p50=%s p99=%s queue=%s err=%s" % (
        snap.get("qps"), snap.get("p50_ms"), snap.get("p99_ms"),
        snap.get("queue_peak"), snap.get("error_rate"))

    if pre["reason"] == "no_traffic":
        _log("#%d 无流量，跳过  (%s)" % (st["ticks"], tail))
    elif not pre["anomaly"]:
        _log("#%d 正常  %s  (%.0fms, %d 次查询)" % (
            st["ticks"], tail, pre["cost_s"] * 1000, pre["queries"]))
    else:
        _log("#%d ⚠ 疑似 %s 严重度=%.2f  %s" % (
            st["ticks"], pre["reason"], pre["severity"], tail))

    # 进入 SUSPECT 时记下起点
    if new_state == "SUSPECT" and st.get("state") != "SUSPECT":
        st.update(state="SUSPECT", since=_iso(_now()),
                  reason=pre["reason"], severity_at_suspect=pre["severity"])
        _log("    → 进入 SUSPECT，等 %d 秒确认" % cfg["wait_before_diag"])

    if action == "wait":
        left = cfg["wait_before_diag"] - (
            _now() - datetime.fromisoformat(st["since"])).total_seconds()
        if left > 0:
            _log("    → 确认期还剩 %d 秒" % int(left))
        save_state(st)
        return st

    if action == "transient":
        rec = {"ts": _iso(_now()), "kind": "transient",
               "reason": st.get("reason"), "since": st.get("since"),
               "severity_at_suspect": st.get("severity_at_suspect"),
               "recovered_snap": snap}
        record_incident(rec)
        _log("    → 确认期内已恢复：记为瞬时故障（不唤醒模型，留档备查）")
        st.update(state="IDLE", since=None, reason=None)
        save_state(st)
        return st

    if action == "diagnose":
        if dry_run:
            _log("    → [dry-run] 本应唤醒模型诊断，已跳过")
            st.update(state="IDLE", since=None, reason=None)
            save_state(st)
            return st

        _log("    → 唤醒模型做完整诊断（三证据）…")
        out = diagnose(pre)
        st["diagnoses"] = st.get("diagnoses", 0) + 1
        st.update(state="COOLDOWN", since=None, reason=None,
                  last_diagnosis=_iso(_now()),
                  cooldown_until=_iso(_now() + timedelta(seconds=cfg["cooldown"])),
                  last_severity=pre["severity"],
                  # 记住这次处理的是"哪一个可用性故障"，冷却期内不再重复诊断
                  av_sig_handled=pre.get("av_sig") or st.get("av_sig_handled"))
        rec = {"ts": _iso(_now()), "kind": "diagnosed",
               "trigger_reason": pre["reason"], "severity": pre["severity"],
               "snap": snap, "diagnosis": out}
        record_incident(rec)

        if not out.get("ok"):
            _log("    ✗ 诊断失败：%s" % out.get("error"))
            _notify_text_safe("AIOps · 诊断失败",
                              "> 触发原因：%s\n> 错误：%s"
                              % (pre.get("reason"), str(out.get("error"))[:200]),
                              key="fail:%s" % _now().strftime("%Y%m%d%H%M"))
        else:
            _log("    🔎 %s / %s / 机制验证=%s / %s token / %.1fs" % (
                out.get("verdict"), out.get("level"),
                "真" if out.get("mechanism_verified") else "假",
                out.get("tokens"), out.get("elapsed_s")))
            if out.get("plan_id"):
                _log("    📋 计划 %s 状态=%s 动作=%s→%s" % (
                    out["plan_id"], out.get("plan_state"),
                    out.get("plan_action"), out.get("plan_target")))
                # ⭐ 推一条到手机：人不在终端前也得知道有事要批
                try:
                    _notify_plan_safe(heal.load(out["plan_id"]))
                except Exception:
                    pass
                if out.get("plan_state") == "pending":
                    _log("    ⛔ 等你批准（脚本不会自己动手）：")
                    _log("       aiops2 approve %s" % out["plan_id"][-4:])
                    _log("       详情：aiops2 show %s" % out["plan_id"][-4:])
                else:
                    _log("    ⛔ 计划不可批准：%s" % (out.get("plan_reason") or "见计划详情"))
            else:
                _log("    → 未生成计划（结论不可处置或闸门未过，详见 RCA 文件）")
        _log("    → 进入冷却 %d 秒" % cfg["cooldown"])
        save_state(st)
        return st

    st["state"] = new_state
    save_state(st)
    return st


# ============================ CLI ============================

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true", help="只跑一轮后退出")
    ap.add_argument("--dry-run", action="store_true", help="只判疑似，不唤醒模型")
    ap.add_argument("--interval", type=int, default=CFG["interval"])
    ap.add_argument("--wait", type=int, default=CFG["wait_before_diag"])
    ap.add_argument("--cooldown", type=int, default=CFG["cooldown"])
    ap.add_argument("--max-ticks", type=int, default=0)
    ap.add_argument("--no-wake-env", action="store_true",
                    help="跳过读取 .env（调试用）")
    args = ap.parse_args()

    cfg = dict(CFG)
    cfg.update(interval=args.interval, wait_before_diag=args.wait,
               cooldown=args.cooldown)

    st = load_state()
    _log("启动：state=%s 间隔=%ds 确认期=%ds 冷却=%ds%s" % (
        st.get("state"), cfg["interval"], cfg["wait_before_diag"],
        cfg["cooldown"], "  [dry-run]" if args.dry_run else ""))
    _log("成本说明：正常时每轮 = 可用性巡检(2 次 kubectl 读) + 3 个指标查询，0 次模型调用")

    n = 0
    while True:
        n += 1
        try:
            st = run_tick(st, cfg, dry_run=args.dry_run)
        except KeyboardInterrupt:
            raise
        except Exception as e:
            _log("✗ 本轮异常（继续）：%s: %s" % (type(e).__name__, e))
        if args.once or (args.max_ticks and n >= args.max_ticks):
            break
        time.sleep(cfg["interval"])

    _log("退出：累计 %d 轮，诊断 %d 次" % (st.get("ticks", 0), st.get("diagnoses", 0)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
