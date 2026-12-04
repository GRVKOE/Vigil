#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""生成 wordmark（README 顶部用）

和面板同一套深色，不出渐变、不加图标——克制，像产品不像是海报。
用法：python make_logo.py [输出路径]
"""
import sys
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.font_manager import FontProperties

BG = "#0f141b"
TEXT = "#eef3f8"
MUTED = "#8296aa"
ACCENT = "#6ea8fe"

try:
    ZH = FontProperties(fname=r"C:\Windows\Fonts\msyh.ttc")
    ZH_B = FontProperties(fname=r"C:\Windows\Fonts\msyhbd.ttc")
except Exception:
    ZH = ZH_B = FontProperties()

W, H = 8.0, 2.1
fig = plt.figure(figsize=(W, H), dpi=220)
fig.patch.set_facecolor(BG)
ax = fig.add_axes([0, 0, 1, 1])
ax.set_xlim(0, W)
ax.set_ylim(0, H)
ax.axis("off")

# 主字
ax.text(W / 2, 1.50, "Vigil", color=TEXT, fontproperties=ZH_B,
        fontsize=50, ha="center", va="center")

# 强调短线
ax.plot([W / 2 - 0.5, W / 2 + 0.5], [0.98, 0.98],
        color=ACCENT, linewidth=1.6, solid_capstyle="round")

# 副标题
ax.text(W / 2, 0.64, "基于 LLM Agent 的云原生故障根因分析与自愈",
        color=MUTED, fontproperties=ZH, fontsize=11.5,
        ha="center", va="center")

# 一句话
ax.text(W / 2, 0.32, "集群里的事，交给它盯。",
        color="#5f7183", fontproperties=ZH, fontsize=10,
        ha="center", va="center")

out = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("logo.png")
fig.savefig(out, facecolor=BG, dpi=220)
print("已生成:", out, "|", out.stat().st_size // 1024, "KB")
