#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""A/B 测试：markdown 引用块 vs 纯文本，看哪条能收到"""
import json
import sys
import time

sys.path.insert(0, "/root/aiops2/07_trigger")
import notify as N

cfg = N.load_config()
tok = cfg.get("AIOPS_PUSHPLUS_TOKEN") or ""

# A：和之前"收不到"的计划消息一模一样的格式（markdown 引用块）
st1, t1 = N._post_json(N.PUSHPLUS_URL, {
    "token": tok,
    "title": "A · markdown 引用块",
    "content": "> 结论：整体变慢 / 根本原因\n> 动作：reset_inject → deployment/ai-infer\n> 根因：注入延迟",
    "template": "markdown"})
print("A markdown:", st1, t1[:120])

time.sleep(3)

# B：纯文本（现在的默认）
st2, t2 = N._post_json(N.PUSHPLUS_URL, {
    "token": tok,
    "title": "B · 纯文本",
    "content": "结论：整体变慢 / 根本原因\n动作：reset_inject → deployment/ai-infer\n根因：注入延迟",
    "template": "txt"})
print("B txt     :", st2, t2[:120])

time.sleep(3)

# C：走统一入口（线上实际路径）
res = N.send("C · Aiops2 计划通知（纯文本）",
             "结论：服务发现失效 / 根本原因\n动作：只出建议\n计划：demo-c")
print("C send()  :", json.dumps(res, ensure_ascii=False)[:200])
