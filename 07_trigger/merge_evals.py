#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""合并两批评测结果：E 题（第一批）+ D 题（修复后重跑）"""
import json
import sys
from pathlib import Path

OUT = Path("/root/aiops2/results/evals2/run_combined.jsonl")
a = Path("/root/aiops2/results/evals2/run_20261129_1807.jsonl")
b = Path("/root/aiops2/results/evals2/run_dark.jsonl")

rows = []
for line in a.read_text(encoding="utf-8").splitlines():
    if not line.strip():
        continue
    r = json.loads(line)
    # 第一批里的 D1/D2 作废（还原失败导致环境被污染）
    if r.get("task", "").startswith("D"):
        continue
    rows.append(r)
n_e = len(rows)
for line in b.read_text(encoding="utf-8").splitlines():
    if line.strip():
        rows.append(json.loads(line))

OUT.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n",
               encoding="utf-8")
print("合并：E 题 %d 场 + D 题 %d 场 = %d 场" % (n_e, len(rows) - n_e, len(rows)))
print("输出:", OUT)
