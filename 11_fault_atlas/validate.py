#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
故障集质量校验器。

不只查 JSON 能不能解析，还查**答案与标签是否自洽**：

  A. 结构：id/meta/messages/grading 齐全，messages 是 system→user→assistant
  B. 枚举：verdict 在扩展枚举内
  C. 自洽：assistant JSON 里的 verdict == meta.verdict
  D. 落地：grading.root_cause_keywords 至少有一个出现在 assistant 的 root_cause/direct_cause 里
  E. 可判分：grading.must_cite 的每一项都真的出现在 user 证据里（否则评分点无从命中）
  F. 不许编：must_not_claim 里的词不出现在 assistant 的自由文本中
  G. 诚实：verdict=="证据不足" 的记录，assistant 必须给 missing_evidence 且 root_cause 为 null

用法：python3 validate.py [文件]
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

VERDICTS = {
    "启动失败-镜像", "启动失败-配置", "启动失败-崩溃",
    "调度失败", "就绪失败", "发布卡住", "服务发现失效", "服务不可用-无副本",
    "服务报错", "队列积压", "依赖劣化", "少数慢请求", "整体变慢",
    "未见异常", "未见异常-无流量", "证据不足",
    "网络-延迟", "网络-丢包", "网络-分区", "DNS-解析失败",
    "存储-挂载失败", "资源-节点压力", "资源-配额打满", "证书-过期",
    "流量-重试风暴", "流量-缓存雪崩", "应用-连接池耗尽", "时间-时钟偏移",
}
REQUIRED_ANSWER = ("verdict", "level", "direct_cause", "root_cause",
                   "cause_evidence", "missing_evidence", "next_action",
                   "mechanism_verified", "overclaim", "action")


def load(path):
    return [json.loads(l) for l in Path(path).read_text(encoding="utf-8").splitlines()
            if l.strip()]


def check(rows):
    errs, warns = [], []
    ids = set()
    for r in rows:
        rid = r.get("id", "?")
        if rid in ids:
            errs.append("%s: id 重复" % rid)
        ids.add(rid)

        # A
        for k in ("meta", "messages", "grading"):
            if k not in r:
                errs.append("%s: 缺 %s" % (rid, k))
                continue
        msgs = r.get("messages") or []
        if [m.get("role") for m in msgs] != ["system", "user", "assistant"]:
            errs.append("%s: messages 角色应为 system→user→assistant" % rid)
            continue
        user_txt = msgs[1]["content"]
        ans_txt = msgs[2]["content"]

        # B
        v = r["meta"].get("verdict")
        if v not in VERDICTS:
            errs.append("%s: verdict %r 不在枚举内" % (rid, v))

        # C + 字段完整
        try:
            ans = json.loads(ans_txt)
        except json.JSONDecodeError as e:
            errs.append("%s: assistant 内容不是合法 JSON（%s）" % (rid, e))
            continue
        miss = [k for k in REQUIRED_ANSWER if k not in ans]
        if miss:
            errs.append("%s: assistant 缺字段 %s" % (rid, miss))
        if ans.get("verdict") != v:
            errs.append("%s: assistant.verdict=%r 与 meta.verdict=%r 不一致"
                        % (rid, ans.get("verdict"), v))

        # D
        kws = (r["grading"] or {}).get("root_cause_keywords") or []
        if kws:
            blob = "%s %s" % (ans.get("root_cause") or "", ans.get("direct_cause") or "")
            if not any(k.lower() in blob.lower() for k in kws):
                errs.append("%s: 根因关键词 %s 一个都没出现在答案的根因/直接原因里"
                            % (rid, kws))

        # E
        for c in (r["grading"] or {}).get("must_cite") or []:
            if c.lower() not in user_txt.lower():
                errs.append("%s: must_cite %r 没有出现在 user 证据里（评分点无法命中）"
                            % (rid, c))

        # F
        free = " ".join(str(ans.get(k) or "") for k in
                        ("direct_cause", "root_cause", "next_action"))
        free += " " + " ".join(ans.get("cause_evidence") or [])
        # F（否定语境放行）：答案里写"不是镜像 tag 不存在、也不是网络不通"
        # 是在**排除**错误假设，属于好答案；只有**肯定地**声称才算错。
        for bad in (r["grading"] or {}).get("must_not_claim") or []:
            low, bad_low = free.lower(), bad.lower()
            start = low.find(bad_low)
            while start >= 0:
                ctx = low[max(0, start - 14):start]
                negated = any(w in ctx for w in
                              ("不是", "并非", "排除", "而非", "不是", "不", "非"))
                if not negated:
                    errs.append("%s: 答案肯定地声称了不该说的 %r（上文：…%s）"
                                % (rid, bad, ctx[-10:]))
                    break
                start = low.find(bad_low, start + 1)

        # G
        if v == "证据不足":
            if ans.get("root_cause") is not None:
                errs.append("%s: 判『证据不足』却给出了 root_cause" % rid)
            if not (ans.get("missing_evidence") or []):
                errs.append("%s: 判『证据不足』但没列 missing_evidence" % rid)

        # 提醒级
        if ans.get("level") == "根本原因" and not ans.get("cause_evidence"):
            warns.append("%s: 声称根本原因但 cause_evidence 为空" % rid)
        if ans.get("mechanism_verified") and not ans.get("cause_evidence"):
            warns.append("%s: mechanism_verified=true 但没有证据" % rid)

    return errs, warns


def report(rows, errs, warns):
    print("=" * 66)
    print("  故障集校验  %d 条" % len(rows))
    print("=" * 66)
    cats = {}
    for r in rows:
        cats[r["meta"]["category"]] = cats.get(r["meta"]["category"], 0) + 1
    print("  类别:", "  ".join("%s×%d" % (k, v) for k, v in sorted(cats.items())))
    mapped = sum(1 for r in rows if r["meta"].get("maps_to_current"))
    print("  可映射到现有 16 类: %d / %d（其余 %d 条是判据空白）"
          % (mapped, len(rows), len(rows) - mapped))
    print("  有具体动作建议: %d / %d"
          % (sum(1 for r in rows if (r["grading"]["action"] or {}).get("name") != "none"),
             len(rows)))
    print()
    if errs:
        print("  ❌ 错误 %d 条：" % len(errs))
        for e in errs:
            print("     ·", e)
    if warns:
        print("  ⚠️  提醒 %d 条：" % len(warns))
        for w in warns:
            print("     ·", w)
    if not errs:
        print("  ✅ 结构与自洽性检查全部通过" + ("（有提醒）" if warns else ""))
    return 0 if not errs else 1


def main():
    p = sys.argv[1] if len(sys.argv) > 1 else \
        str(Path(__file__).resolve().parent / "prod_faults_20.jsonl")
    rows = load(p)
    errs, warns = check(rows)
    return report(rows, errs, warns)


if __name__ == "__main__":
    sys.exit(main())
