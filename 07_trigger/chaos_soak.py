#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
无人值守混沌评测（chaos soak）

回答三个产品问题：**会不会漏、会不会误报、一次花多少钱**。

用法：
    python3 -u chaos_soak.py --rounds 32 --interval-min 45
    python3 -u chaos_soak.py --rounds 2 --interval-min 0.4 --cases wrong-image,delay  # 冒烟

每轮：
    1. 选案例（注入轮 / 对照轮，比例默认 7:3）
    2. 注入（对照轮不注入），同时开始打流量（性能类没有流量就判不出来）
    3. 轮询计划目录，等 watcher 自己出计划（最多 wait_s 秒）
    4. 记录：发现时延、结论、是否判对、token、动作
    5. reset（无论成败），等下一轮

设计原则：
  · **不自动批准**：只测"发现 + 判断"，修复始终由人批（硬闸门不能自己绕过）。
  · **对照轮必须有**：没有对照窗口就测不出误报率，而误报比漏报更伤信任。
  · **每轮都 reset**：用 case.py 的固定基线还原，失败也继续，不把集群跑坏。
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import threading
import time
import urllib.request
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, "/root/aiops2/agent")            # case.py 在 agent 目录
import case as C                                    # noqa: E402

PLANS = Path("/root/aiops2/selfheal/state/plans")
NP = "http://192.168.2.128:30089"
OUT_DIR = Path("/root/aiops2/results")


def _now():
    return datetime.now()


def _log(msg):
    print("[%s] %s" % (_now().strftime("%H:%M:%S"), msg), flush=True)


def plan_ids():
    try:
        return {p.stem for p in PLANS.glob("*.json")}
    except Exception:
        return set()


def plan_info(pid):
    try:
        p = json.loads((PLANS / ("%s.json" % pid)).read_text(encoding="utf-8"))
    except Exception:
        return None
    rca = p.get("rca") or {}
    tok = None
    rf = p.get("rca_file")
    if rf and Path(rf).exists():
        try:
            r = json.loads(Path(rf).read_text(encoding="utf-8"))
            tok = (r.get("usage") or {}).get("prompt_tokens")
        except Exception:
            pass
    return {
        "plan_id": pid,
        "created_at": p.get("created_at"),
        "verdict": rca.get("verdict"),
        "level": rca.get("root_cause_level"),
        "action": (p.get("action") or {}).get("name"),
        "state": p.get("state"),
        "token": tok,
        "reason": p.get("blocked_reason"),
    }


class Traffic(threading.Thread):
    """评测期间持续打流量：没有流量，性能类故障和"没故障"分不开"""

    def __init__(self, gap=1.5):
        super().__init__(daemon=True)
        self.gap = gap
        self.stop_flag = threading.Event()
        self.codes = {}

    def run(self):
        i = 0
        while not self.stop_flag.is_set():
            body = json.dumps({"prompt": "soak-%d-%d" % (i, time.time_ns())}).encode()
            req = urllib.request.Request(NP + "/infer", data=body,
                                         headers={"Content-Type": "application/json"},
                                         method="POST")
            try:
                with urllib.request.urlopen(req, timeout=10) as r:
                    c = str(r.status)
            except Exception as e:
                c = type(e).__name__[:14]
            self.codes[c] = self.codes.get(c, 0) + 1
            i += 1
            self.stop_flag.wait(self.gap)

    def stop(self):
        self.stop_flag.set()


def wait_for_plan(before, wait_s, poll=10):
    """等 watcher 出新计划，返回 (pid, 发现时延) 或 (None, None)"""
    t0 = time.time()
    while time.time() - t0 < wait_s:
        new = plan_ids() - before
        if new:
            pid = sorted(new)[-1]
            return pid, time.time() - t0
        time.sleep(poll)
    return None, None


def one_round(rnd, args, pick):
    kind = "inject" if pick else "control"
    c = pick
    before = plan_ids()
    rec = {
        "round": rnd, "kind": kind,
        "case": c["key"] if c else None,
        "expect": c["expect"] if c else None,
        "t_inject": _now().isoformat(timespec="seconds"),
    }
    _log("第 %d 轮 · %s" % (rnd, ("注入 %s（期望 %s）" % (c["name"], c["expect"]))
                            if c else "对照窗口（不注入，测误报）"))

    traffic = Traffic()
    if c:
        try:
            ok = c["inject"]()
            if isinstance(ok, tuple):
                ok, msg = ok
                if not ok:
                    rec["note"] = "注入失败: %s" % msg
        except Exception as e:
            rec["note"] = "注入异常: %s: %s" % (type(e).__name__, e)
        traffic.start()                       # 故障期间一直有流量
    t0 = time.time()

    pid, disc = wait_for_plan(before, args.wait_s)
    traffic.stop()

    if pid:
        info = plan_info(pid) or {}
        rec.update(plan_id=pid, found=True, discover_s=round(disc, 1), **{
            k: info.get(k) for k in ("verdict", "level", "action", "state",
                                     "token", "reason")})
        if c:
            rec["hit"] = (info.get("verdict") == c["expect"])
        _log("  ✅ 发现：%.0fs 后出计划 %s → %s / %s（token=%s）"
             % (disc, pid[-4:], info.get("verdict"), info.get("level"),
                info.get("token")))
        if c and not rec.get("hit"):
            _log("  ⚠️ 判错：期望 %s，实际 %s" % (c["expect"], info.get("verdict")))
    else:
        rec.update(found=False, discover_s=None)
        if c:
            rec["miss"] = True
            _log("  ❌ 漏报：%d 秒内没有出计划" % args.wait_s)
        else:
            _log("  ✅ 对照窗口安静（无计划生成）")

    # 无论成败都还原
    try:
        C.reset(verbose=False)
    except Exception as e:
        rec["reset_error"] = "%s: %s" % (type(e).__name__, e)
        _log("  ⚠️ 还原异常：%s" % e)

    rec["round_s"] = round(time.time() - t0, 1)
    return rec


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--rounds", type=int, default=32)
    ap.add_argument("--start-round", type=int, default=1,
                    help="从第几轮开始（续跑用，配合同一个 --out 追加）")
    ap.add_argument("--interval-min", type=float, default=45,
                    help="两轮之间的间隔（分钟）")
    ap.add_argument("--wait-s", type=int, default=600,
                    help="单轮最多等多久（秒），默认 600")
    ap.add_argument("--inject-ratio", type=float, default=0.7,
                    help="注入轮占比，其余为对照轮")
    ap.add_argument("--cases", default="delay,wrong-image,bad-probe,oom,config-missing,wrong-selector",
                    help="参与轮换的案例键，逗号分隔")
    ap.add_argument("--out", default=None, help="结果文件（默认 results/soak_<日期>.jsonl）")
    ap.add_argument("--keep-going", action="store_true", default=True)
    args = ap.parse_args()

    pool = []
    for k in args.cases.split(","):
        c = C.find(k.strip())
        if c:
            pool.append(c)
        else:
            _log("跳过未知案例: %r" % k)
    if not pool:
        _log("没有可用案例")
        return 1

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    out = Path(args.out) if args.out else (
        OUT_DIR / ("soak_%s.jsonl" % _now().strftime("%Y%m%d_%H%M")))
    _log("评测开始：第 %d~%d 轮，间隔 %.1f 分钟，注入占比 %.0f%%，等待上限 %ds"
         % (args.start_round, args.rounds, args.interval_min,
            args.inject_ratio * 100, args.wait_s))
    _log("案例池：%s" % ", ".join(c["key"] for c in pool))
    _log("结果：%s" % out)
    _log("⚠️ 只测「发现+判断」，不会批准任何计划（人批是硬闸门）")

    # 采一次基线（集群必须是健康的）
    if not Path(C.BASELINE).exists():
        _log("没有基线，先采一次")
        C.snapshot()

    records = []
    for rnd in range(args.start_round, args.rounds + 1):
        # 对照轮按比例插入：每 10 轮里约 3 轮对照
        is_control = (rnd % 10) in (3, 6, 9)
        if args.inject_ratio >= 0.999:
            is_control = False
        pick = None if is_control else pool[(rnd - 1) % len(pool)]
        rec = one_round(rnd, args, pick)
        records.append(rec)
        with out.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")

        if rnd < args.rounds:
            # 冷却期：留给 watcher 的 cooldown（默认 600s），别把间隔吃掉
            rest = args.interval_min * 60 - rec["round_s"]
            if rest > 0:
                _log("  冷却 %.0f 秒后进入下一轮" % rest)
                time.sleep(rest)

    _log("评测结束。共 %d 轮，结果：%s" % (len(records), out))
    _log("出报表：python3 chaos_report.py %s" % out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
