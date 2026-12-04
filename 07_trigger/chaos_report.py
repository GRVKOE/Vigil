#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
混沌评测报表：把 chaos_soak.py 的 JSONL 变成一张能看的表

用法：
    python3 chaos_report.py /root/aiops2/results/soak_20261127_1200.jsonl
"""
from __future__ import annotations

import json
import sys
from pathlib import Path


def pct(part, total):
    return "-" if not total else "%.0f%%" % (100.0 * part / total)


def pctl(vals, p):
    if not vals:
        return None
    v = sorted(vals)
    i = min(len(v) - 1, int(round((len(v) - 1) * p)))
    return v[i]


def main():
    if len(sys.argv) < 2:
        cand = sorted(Path("/root/aiops2/results").glob("soak_*.jsonl"))
        if not cand:
            print("没有结果文件")
            return 1
        path = cand[-1]
    else:
        path = Path(sys.argv[1])
    rows = [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines()
            if x.strip()]

    inj = [r for r in rows if r.get("kind") == "inject"]
    ctl = [r for r in rows if r.get("kind") == "control"]
    found = [r for r in inj if r.get("found")]
    miss = [r for r in inj if not r.get("found")]
    hits = [r for r in found if r.get("hit")]
    wrong = [r for r in found if r.get("found") and not r.get("hit")]
    fp = [r for r in ctl if r.get("found")]

    disc = [r["discover_s"] for r in found if r.get("discover_s")]
    toks = [r["token"] for r in found if r.get("token")]

    # 按故障类型拆开看（可用性 vs 性能）
    AVAIL = {"wrong-image", "bad-probe", "oom", "config-missing", "wrong-selector"}
    by_type = {}
    for r in inj:
        g = "可用性" if r.get("case") in AVAIL else "性能"
        d = by_type.setdefault(g, {"n": 0, "found": 0, "hit": 0})
        d["n"] += 1
        d["found"] += 1 if r.get("found") else 0
        d["hit"] += 1 if r.get("hit") else 0

    print("=" * 78)
    print("  混沌评测报表  %s" % path.name)
    print("=" * 78)
    print("  轮次          : %d（注入 %d / 对照 %d）" % (len(rows), len(inj), len(ctl)))
    print("  记录时间      : %s → %s" % (rows[0].get("t_inject"), rows[-1].get("t_inject")))
    print()
    print("  ── 发现能力 ──")
    print("  发现率        : %s（%d/%d）" % (pct(len(found), len(inj)), len(found), len(inj)))
    print("  漏报          : %d 次" % len(miss))
    print("  结论准确率    : %s（%d/%d）" % (pct(len(hits), len(found)), len(hits), len(found)))
    print("  判错          : %d 次" % len(wrong))
    print()
    print("  ── 误报（对照窗口）──")
    print("  误报          : %s（%d/%d 个对照窗口报了异常）"
          % (pct(len(fp), len(ctl)), len(fp), len(ctl)))
    print()
    print("  ── 时延与成本 ──")
    if disc:
        print("  发现时延      : P50=%.0fs  P90=%.0fs  最大=%.0fs"
              % (pctl(disc, 0.5), pctl(disc, 0.9), max(disc)))
    if toks:
        print("  单次 token    : P50=%d  P90=%d  最大=%d（累计 prompt，含每轮工具结果）"
              % (pctl(toks, 0.5), pctl(toks, 0.9), max(toks)))
        print("  折合费用      : 约 %.3f 元/次（按 0.5 元/百万 input token 估算）"
              % (pctl(toks, 0.5) / 1e6 * 0.5))
    print()
    print("  ── 按故障类型 ──")
    print("  %-8s %6s %10s %10s" % ("类型", "次数", "发现率", "判对率"))
    for g, d in by_type.items():
        print("  %-8s %6d %10s %10s" % (g, d["n"], pct(d["found"], d["n"]),
                                        pct(d["hit"], d["n"])))
    print()

    if miss or wrong or fp:
        print("  ── 问题清单 ──")
        for r in miss:
            print("  漏报  第%-3s轮 %-16s %s" % (r["round"], r.get("case"),
                                             (r.get("note") or "")[:50]))
        for r in wrong:
            print("  判错  第%-3s轮 %-16s 期望 %s / 实际 %s"
                  % (r["round"], r.get("case"), r.get("expect"), r.get("verdict")))
        for r in fp:
            print("  误报  第%-3s轮 对照窗口 却出了计划 %s（%s）"
                  % (r["round"], r.get("plan_id", "")[-4:], r.get("verdict")))
        print()

    # 验收对照
    print("  ── 对照验收标准 ──")
    checks = []
    avail = by_type.get("可用性", {"n": 0, "found": 0})
    perf = by_type.get("性能", {"n": 0, "found": 0})
    if avail["n"]:
        r = 100.0 * avail["found"] / avail["n"]
        checks.append(("可用性发现率 ≥95%", r >= 95, "%.0f%%" % r))
    if perf["n"]:
        r = 100.0 * perf["found"] / perf["n"]
        checks.append(("性能发现率 ≥85%", r >= 85, "%.0f%%" % r))
    if ctl:
        checks.append(("误报 ≤1 次/2 小时",
                       len(fp) <= max(1, len(ctl) * 0.1), "%d/%d" % (len(fp), len(ctl))))
    if disc:
        checks.append(("发现时延 P90 ≤300s", pctl(disc, 0.9) <= 300,
                       "%.0fs" % pctl(disc, 0.9)))
    if toks:
        checks.append(("单次 token ≤120000", pctl(toks, 0.9) <= 120000,
                       "P90=%d" % pctl(toks, 0.9)))
    for name, ok, val in checks:
        print("  %-22s %s  (%s)" % (name, "✅ 通过" if ok else "❌ 未达", val))
    print()
    return 0


if __name__ == "__main__":
    sys.exit(main())
