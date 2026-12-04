#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
把 logs2/ 里的实验记录汇总成表格。

每行一次运行，列就是消融实验要看的量：
  证据源 / 结论 / 归因层级 / 机制是否被验证 / 是否越权归因 / 工具调用次数

用法：
  python3 summarize_runs.py                 # 汇总最近 20 条
  python3 summarize_runs.py --tail 50
  python3 summarize_runs.py --tag p3c       # 只看某个标签
  python3 summarize_runs.py --detail        # 额外打印每条的直接原因/根本原因原文
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

HERE = Path(__file__).resolve().parent
LOG_DIR = HERE / "logs2"


def short(s, n=26):
    if not s:
        return "-"
    s = str(s).replace("\n", " ")
    return s if len(s) <= n else s[: n - 1] + "…"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--tail", type=int, default=20)
    ap.add_argument("--tag", default=None)
    ap.add_argument("--detail", action="store_true")
    args = ap.parse_args()

    files = sorted(LOG_DIR.glob("*.json"))[-args.tail:]
    if not files:
        print("logs2/ 里没有记录")
        return 1

    rows = []
    for fp in files:
        try:
            r = json.loads(fp.read_text(encoding="utf-8"))
        except Exception as e:
            rows.append({"file": fp.name, "error": str(e)})
            continue
        c = r.get("checks") or {}
        rows.append({
            "file": fp.name,
            "groups": "→".join({"metrics": "M", "logs": "M+L", "traces": "M+L+T"}
                               .get(s, s) for s in
                               (["metrics"] + [s for s in ("logs", "traces")
                                               if s in (c.get("sources_used") or [])])),
            "avail": len(c.get("tools_available") or []),
            "used": c.get("tool_call_count", 0),
            "verdict": r.get("verdict"),
            "level": r.get("root_cause_level"),
            "verified": "Y" if c.get("mechanism_verified") else "n",
            "overclaim": "**Y**" if c.get("overclaim") else "n",
            "usage": (r.get("usage") or {}).get("total_tokens")
                     or sum((r.get("usage") or {}).values()) or 0,
            "elapsed": r.get("elapsed_s"),
            "direct": r.get("direct_cause"),
            "root": r.get("root_cause"),
            "cause_ev": r.get("cause_evidence") or [],
            "tag": (r.get("checks") or {}).get("groups"),
        })

    if args.tag:
        rows = [x for x in rows if args.tag in x["file"]]

    hdr = ["记录", "可用", "调用", "结论", "归因层级", "机制验证", "越权", "token", "耗时s"]
    print("| " + " | ".join(hdr) + " |")
    print("|" + "|".join(["---"] * len(hdr)) + "|")
    for x in rows:
        if x.get("error"):
            print("| %s | 读取失败 | | | | | | | |" % x["file"])
            continue
        print("| %s | %d | %d | %s | %s | %s | %s | %d | %s |" % (
            x["file"].replace(".json", ""), x["avail"], x["used"],
            x["verdict"], x["level"] or "-", x["verified"], x["overclaim"],
            x["usage"], x["elapsed"]))

    if args.detail:
        print()
        for x in rows:
            if x.get("error"):
                continue
            print("=" * 70)
            print(x["file"])
            print("  直接原因:", x["direct"])
            print("  根本原因:", x["root"])
            for e in (x["cause_ev"] or [])[:3]:
                print("  机制证据:", short(e, 100))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
