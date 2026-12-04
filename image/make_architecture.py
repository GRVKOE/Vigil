#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""画架构图（README 用）

为什么不用 ASCII：文本流程图在 GitHub 上像半成品，窄屏还会折行。
这里用 matplotlib 画成图片，改流程只改下面的 box(...) 调用。

用法：python make_architecture.py [输出路径]
"""
import sys
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.patches import FancyBboxPatch, FancyArrowPatch
from matplotlib.font_manager import FontProperties

FONT_PATH = r"C:\Windows\Fonts\msyh.ttc"
FONT_BOLD = r"C:\Windows\Fonts\msyhbd.ttc"
try:
    ZH = FontProperties(fname=FONT_PATH)
    ZH_B = FontProperties(fname=FONT_BOLD)
except Exception:
    ZH = ZH_B = FontProperties()

# 配色：贴近面板的深色，克制
BG = "#0f141b"
BOX = "#181f28"
EDGE = "#2b3a4a"
ACCENT = "#6ea8fe"
MUTED = "#8296aa"
TEXT = "#e6edf3"
WARN = "#d8a657"

W, H = 12.0, 8.8
fig = plt.figure(figsize=(W, H), dpi=190)
fig.patch.set_facecolor(BG)
ax = fig.add_axes([0, 0, 1, 1])
ax.set_xlim(0, W)
ax.set_ylim(0, H)
ax.axis("off")

LX, LW = 0.5, 8.35          # 主列
RX, RW = 9.05, 2.45         # 右栏


def box(x, y, w, h, title, lines, accent=False, dashed=False, edge=EDGE,
        title_size=12.5, line_size=10):
    ax.add_patch(FancyBboxPatch(
        (x, y), w, h, boxstyle="round,pad=0.015,rounding_size=0.1",
        linewidth=1.2, edgecolor=ACCENT if accent else edge, facecolor=BOX,
        linestyle="--" if dashed else "-", zorder=2))
    ax.text(x + 0.24, y + h - 0.24, title, color=TEXT, fontproperties=ZH_B,
            fontsize=title_size, va="top", zorder=3)
    ty = y + h - 0.72
    for ln in lines:
        ax.text(x + 0.24, ty, ln, color=MUTED, fontproperties=ZH,
                fontsize=line_size, va="top", zorder=3)
        ty -= 0.32


def arrow(x, y1, y2, color=ACCENT):
    ax.add_patch(FancyArrowPatch((x, y1), (x, y2), arrowstyle="-|>",
                                 mutation_scale=13, linewidth=1.3,
                                 color=color, zorder=1))


# 标题
ax.text(LX, H - 0.52, "Vigil", color=TEXT, fontproperties=ZH_B, fontsize=19)
ax.text(LX + 1.15, H - 0.60, "一个人值班时，它在盯着", color=MUTED,
        fontproperties=ZH, fontsize=10.5)

# 观测源
box(LX, 7.05, LW, 0.90, "观测源",
    ["Prometheus（指标）· Tempo（链路）· Elasticsearch（日志）· K8s events"],
    accent=True, line_size=10.5)
arrow(LX + LW / 2, 7.02, 6.63)

# ① 巡检
box(LX, 5.35, LW, 1.25, "① 巡检  watch.py",
    ["每 30 秒看 流量 / 延迟 / 队列 —— 这一轮 0 次模型调用",
     "疑似 → 等 150 秒确认（不为一次抖动烧钱）→ 唤醒诊断"])
arrow(LX + LW / 2, 5.32, 4.93)

# ② 诊断
box(LX, 3.30, LW, 1.60, "② 诊断  agent2.py",
    ["跨四类证据取证：指标 · 日志 · 链路 · 事件（15 个工具）",
     "21 个结论，每条必须能引用证据",
     "证据不足就拒答 —— 不编根因"])
arrow(LX + LW / 2, 3.27, 2.88)

# ③ 计划
box(LX, 1.10, LW, 1.75, "③ 计划  heal.py",
    ["pending → approved → executed → verified",
     "T1 低风险（重置应用内注入）· T2 改资源必须打确认词",
     "计划 60 分钟过期；执行前重新校验前置条件"])
arrow(LX + LW / 2, 1.07, 0.80)

# ④ 入口
ax.text(LX + 0.02, 0.58, "④ 入口", color=TEXT, fontproperties=ZH_B, fontsize=11.5)
entries = [("CLI", "status · approve · undo"),
           ("面板", "巡检 · 待批 · 审计"),
           ("MCP", "19 个只读工具")]
ew, gap = 2.62, 0.2
x = LX + 0.02
for name, desc in entries:
    ax.add_patch(FancyBboxPatch((x, 0.08), ew, 0.40,
                                boxstyle="round,pad=0.012,rounding_size=0.07",
                                linewidth=1.0, edgecolor=EDGE,
                                facecolor="#141b23", zorder=2))
    ax.text(x + 0.16, 0.28, name, color=ACCENT, fontproperties=ZH_B,
            fontsize=10, va="center", zorder=3)
    ax.text(x + 0.78, 0.28, desc, color=MUTED, fontproperties=ZH,
            fontsize=8.8, va="center", zorder=3)
    x += ew + gap

# 右栏：人始终在环
ax.add_patch(FancyBboxPatch((RX, 1.10), RW, 6.85,
                            boxstyle="round,pad=0.015,rounding_size=0.1",
                            linewidth=1.0, edgecolor="#3d3527",
                            facecolor="#161a1f", linestyle="--", zorder=1))
ax.text(RX + 0.26, 7.62, "人始终在环", color=WARN, fontproperties=ZH_B, fontsize=12)
items = [("批准", "T2 动作要打确认词"),
         ("叫停", "诊断过程可中断"),
         ("撤销", "执行后可回退"),
         ("复核", "每条结论能点开原文")]
for i, (t, d) in enumerate(items):
    y = 6.95 - i * 1.40
    ax.text(RX + 0.26, y, t, color=TEXT, fontproperties=ZH_B, fontsize=10.5)
    ax.text(RX + 0.26, y - 0.28, d, color=MUTED, fontproperties=ZH, fontsize=8.8)

out = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("architecture.png")
fig.savefig(out, facecolor=BG, dpi=190)
print("已生成:", out, "|", out.stat().st_size // 1024, "KB")
