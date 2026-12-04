#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
atlas 门禁（lint）：防止场景退化成"只在一个集群能跑"的私有脚本。

它检查两类东西：

  【A】结构合法性
      层/子域/原语 id 唯一且命名规范、inject 合法、evidence 前缀已登记、
      角色已登记、provenance 合法、必填字段齐全

  【B】可移植性（这才是重点）
      · 禁止私网 IP / 真实命名空间 / 真实服务名 / 内部仓库地址
      · 禁止绝对延迟值（必须写成 {{baseline.p99_x3}} 这种相对形式）
      · 只有 bindings/example.yaml 可以进仓库，其余绑定必须 gitignore

用法：
    python3 lint_atlas.py            # 全量检查
    python3 lint_atlas.py --stats    # 只打统计（覆盖/证据可得性）

退出码：0 通过；1 有错误。
"""
from __future__ import annotations

import re
import sys
from collections import Counter, defaultdict
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parent
INJECT_KINDS = {"chaos", "manifest", "app", "manual", "composite", "none"}
PROVENANCE = {"injected", "simulated", "synthetic"}

# 扩展后的结论枚举（与 agent2 的 16 类 + v3 扩展保持一致；改了要同步）
VERDICTS = {
    "启动失败-镜像", "启动失败-配置", "启动失败-崩溃", "调度失败", "就绪失败",
    "发布卡住", "服务发现失效", "服务不可用-无副本", "服务报错", "队列积压",
    "依赖劣化", "少数慢请求", "整体变慢", "未见异常", "未见异常-无流量", "证据不足",
    "网络-延迟", "网络-丢包", "网络-分区", "DNS-解析失败", "存储-挂载失败",
    "资源-节点压力", "资源-配额打满", "证书-过期", "流量-重试风暴",
    "流量-缓存雪崩", "应用-连接池耗尽", "时间-时钟偏移",
    "观测面失效",            # 自盲：系统自己看不见了
}

# 禁止出现的字面量（可移植性红线）
FORBIDDEN = [
    (re.compile(r"\b10\.\d{1,3}\.\d{1,3}\.\d{1,3}\b"), "私网 IP (10.x)"),
    (re.compile(r"\b192\.168\.\d{1,3}\.\d{1,3}\b"), "私网 IP (192.168.x)"),
    (re.compile(r"\b172\.(1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3}\b"), "私网 IP (172.16-31)"),
    (re.compile(r"aiops-v2|aiops-lab", re.I), "本集群命名空间"),
    (re.compile(r"\bai-infer\b|\bai-backend\b", re.I), "本集群服务名"),
    (re.compile(r"aiops2_", re.I), "本集群指标前缀"),
    (re.compile(r"\.internal\b|\.local\b|\.svc\.cluster\.local", re.I), "内部域名"),
]
# 绝对延迟：catalog 里只允许相对表达
ABS_LATENCY = re.compile(r"^\s*\d+(\.\d+)?\s*(ms|s|毫秒|秒)\s*$")


def load(p):
    with open(p, encoding="utf-8") as f:
        return yaml.safe_load(f)


def scan_literals(path, text, errs):
    for rx, why in FORBIDDEN:
        for m in rx.finditer(text):
            line = text[:m.start()].count("\n") + 1
            errs.append("%s:%d 出现禁止字面量 %r（%s）"
                        % (path.name, line, m.group(0), why))


def lint_taxonomy(tax, roles, errs, warns):
    srcs = tax.get("evidence_sources") or {}
    for k, v in srcs.items():
        if "available" not in (v or {}):
            errs.append("taxonomy: evidence_sources.%s 缺 available" % k)

    seen_ids, seen_sub = set(), set()
    counts = Counter()
    avail = Counter()
    danger_high = []

    for layer in tax.get("layers") or []:
        lid = layer.get("id")
        if not lid:
            errs.append("taxonomy: 某层缺 id")
            continue
        for sub in layer.get("subdomains") or []:
            sid = sub.get("id")
            key = "%s/%s" % (lid, sid)
            if key in seen_sub:
                errs.append("taxonomy: 子域重复 %s" % key)
            seen_sub.add(key)
            for p in sub.get("primitives") or []:
                pid = p.get("id") or "<无id>"
                if pid in seen_ids:
                    errs.append("taxonomy: 原语 id 重复 %s" % pid)
                seen_ids.add(pid)

                if not re.match(r"^L\d-[A-Z]+-\d{2}$", pid):
                    errs.append("taxonomy: %s 命名不规范（应形如 L2-LINK-01）" % pid)

                inj = p.get("inject")
                if inj not in INJECT_KINDS:
                    errs.append("taxonomy: %s inject=%r 非法" % (pid, inj))
                if inj == "composite" and lid != "L6":
                    errs.append("taxonomy: %s 只有 L6 可以用 composite" % pid)
                if lid == "L6" and inj != "composite":
                    errs.append("taxonomy: %s 在 L6 却不是 composite" % pid)

                prov = p.get("provenance")
                if prov not in PROVENANCE:
                    errs.append("taxonomy: %s provenance=%r 非法" % (pid, prov))
                if inj == "none" and prov != "synthetic":
                    errs.append("taxonomy: %s 无法注入必须是 synthetic" % pid)

                for k in ("available", "danger"):
                    if k not in p:
                        errs.append("taxonomy: %s 缺 %s" % (pid, k))

                for ev in p.get("evidence") or []:
                    if "." not in str(ev):
                        errs.append("taxonomy: %s evidence %r 应形如 app.log" % (pid, ev))
                        continue
                    if ev not in srcs:
                        errs.append("taxonomy: %s evidence %r 未在 evidence_sources 登记"
                                    % (pid, ev))

                for r in p.get("roles") or []:
                    if r not in roles:
                        errs.append("taxonomy: %s 引用未登记角色 %r" % (pid, r))

                counts[lid] += 1
                if p.get("available") in (True, "partial"):
                    avail[lid] += 1
                if p.get("danger") == "high" or inj == "composite":
                    pass
                if p.get("danger") == "high":
                    danger_high.append(pid)

    n = sum(counts.values())
    if not n:
        errs.append("taxonomy: 没有任何原语")
    return counts, avail, danger_high, n


def lint_catalog(tax, roles, errs):
    """catalog/*.yaml：场景定义（当前还没有，写了就检查）"""
    layer_ids = {l["id"] for l in tax.get("layers") or []}
    sub_ids = {"%s/%s" % (l["id"], s["id"])
               for l in tax.get("layers") or [] for s in l.get("subdomains") or []}
    d = HERE / "catalog"
    if not d.exists():
        return 0
    n = 0
    for f in sorted(d.glob("*.yaml")):
        n += 1
        text = f.read_text(encoding="utf-8")
        scan_literals(f, text, errs)
        try:
            sc = yaml.safe_load(text) or {}
        except yaml.YAMLError as e:
            errs.append("%s: YAML 解析失败 %s" % (f.name, e))
            continue
        sid = sc.get("id")
        if sid and sid != f.stem:
            errs.append("%s: 文件名的 id 与内容 id(%s) 不一致" % (f.name, sid))
        lid, sub = sc.get("layer"), sc.get("subdomain")
        if lid not in layer_ids:
            errs.append("%s: layer=%r 未登记" % (f.name, lid))
        elif sub and "%s/%s" % (lid, sub) not in sub_ids:
            errs.append("%s: subdomain=%r 未登记" % (f.name, sub))
        for r in sc.get("roles") or []:
            if r not in roles:
                errs.append("%s: 引用未登记角色 %r" % (f.name, r))
        exp = (sc.get("expected") or {}).get("primary")
        if exp and exp not in VERDICTS:
            errs.append("%s: expected.primary=%r 不在结论枚举内" % (f.name, exp))
        for k in ("acceptable", "must_not"):
            for v in (sc.get("expected") or {}).get(k) or []:
                if v not in VERDICTS:
                    errs.append("%s: expected.%s 含未知结论 %r" % (f.name, k, v))
        # 绝对延迟禁止
        for key in ("latency", "latency_ms", "jitter", "delay"):
            v = (sc.get("params") or {}).get(key)
            if isinstance(v, str) and ABS_LATENCY.match(v):
                errs.append("%s: params.%s=%r 是绝对值，必须写成相对表达"
                            "（如 {{baseline.p99_x3}}）" % (f.name, key, v))
    return n


def lint_paths(tax, roles, errs):
    """paths/*.yaml：演化路径（当前还没有，写了就检查）"""
    d = HERE / "paths"
    if not d.exists():
        return 0
    n = 0
    for f in sorted(d.glob("*.yaml")):
        n += 1
        text = f.read_text(encoding="utf-8")
        scan_literals(f, text, errs)
        try:
            p = yaml.safe_load(text) or {}
        except yaml.YAMLError as e:
            errs.append("%s: YAML 解析失败 %s" % (f.name, e))
            continue
        nodes = p.get("nodes") or []
        if len(nodes) < 2:
            errs.append("%s: 路径至少要 2 个节点（否则不是路径）" % f.name)
        ts = [nd.get("t") for nd in nodes if nd.get("t") is not None]
        if ts != sorted(ts):
            errs.append("%s: nodes 的时间点必须递增" % f.name)
        for nd in nodes:
            ev = (nd.get("state") or "")
            if not ev:
                errs.append("%s: 有节点缺 state" % f.name)
        # 采样点必须落在节点时间范围内
        cap = p.get("capture_at_s") or []
        if cap and ts and (min(cap) < min(ts) or max(cap) > max(ts) + 60):
            errs.append("%s: capture_at_s 超出节点时间范围" % f.name)
        for fork in p.get("forks") or []:
            for k in ("at", "wrong", "discriminator"):
                if not fork.get(k):
                    errs.append("%s: fork 缺字段 %s" % (f.name, k))
    return n


def lint_bindings(errs):
    d = HERE / "bindings"
    if not d.exists():
        return 0
    gi = HERE / ".gitignore"
    gi_text = gi.read_text(encoding="utf-8") if gi.exists() else ""
    n = 0
    for f in sorted(d.glob("*.yaml")):
        n += 1
        text = f.read_text(encoding="utf-8")
        if f.name == "example.yaml":
            continue
        # 真实绑定：必须被 gitignore 覆盖
        if "bindings/*.yaml" not in gi_text and f.name not in gi_text:
            errs.append("bindings/%s 含真实环境信息，但 .gitignore 没排除它" % f.name)
    return n


def stats(tax, counts, avail, danger_high):
    print("=" * 72)
    print("  atlas 统计")
    print("=" * 72)
    total = sum(counts.values())
    print("  原语总数：%d" % total)
    print()
    print("  %-4s %-22s %6s %8s %8s" % ("层", "名称", "原语", "证据可得", "占比"))
    print("  " + "-" * 56)
    for layer in tax.get("layers") or []:
        lid = layer["id"]
        c = counts.get(lid, 0)
        a = avail.get(lid, 0)
        pct = ("%.0f%%" % (100.0 * a / c)) if c else "-"
        print("  %-4s %-22s %6d %8d %8s" % (lid, layer.get("name", "")[:22], c, a, pct))
    print("  " + "-" * 56)
    print("  %-4s %-22s %6d %8d %8s"
          % ("", "合计", total, sum(avail.values()),
             "%.0f%%" % (100.0 * sum(avail.values()) / total) if total else "-"))
    print()
    gap = total - sum(avail.values())
    print("  ⚠ 证据缺口：%d 个原语现在看不见（先补工具，否则训出来是瞎猜）" % gap)
    if danger_high:
        print("  ⚠ 高危原语（必须隔离集群）：%d 个 —— %s"
              % (len(danger_high), ", ".join(danger_high[:8])))
    print()


def main():
    errs, warns = [], []
    tax_p, roles_p = HERE / "taxonomy.yaml", HERE / "roles.yaml"
    if not tax_p.exists():
        print("找不到 taxonomy.yaml"); return 1
    if not roles_p.exists():
        print("找不到 roles.yaml"); return 1

    tax, roles_doc = load(tax_p), load(roles_p)
    roles = roles_doc.get("roles") or {}
    for nm in ("taxonomy.yaml", "roles.yaml"):
        scan_literals(HERE / nm, (HERE / nm).read_text(encoding="utf-8"), errs)

    counts, avail, danger_high, total = lint_taxonomy(tax, roles, errs, warns)
    n_cat = lint_catalog(tax, roles, errs)
    n_path = lint_paths(tax, roles, errs)
    n_bind = lint_bindings(errs)

    if "--stats" not in sys.argv:
        stats(tax, counts, avail, danger_high)
        print("  场景文件：%d，路径文件：%d，绑定文件：%d"
              % (n_cat, n_path, n_bind))
        print()

    if errs:
        print("  ❌ 错误 %d 条：" % len(errs))
        for e in errs:
            print("     ·", e)
        return 1
    print("  ✅ 全部门禁通过（结构 + 可移植性）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
