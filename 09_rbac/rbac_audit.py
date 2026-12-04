#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
RBAC 漂移审计：动作声明了要什么权限，集群里实际给了什么，两边对不上就报出来

为什么要有这个工具：
  以后肯定会"逐步开放权限"——加一个动作、扩一条 verb。
  手工改 Role 必出两类事故：

    · 加了动作忘了开权限  → 运行时 Forbidden，看着像"权限墙拦错了"
    · 只加不改回收       → 权限悄悄放大，墙越来越虚

  所以让动作**自己声明**需要什么，Role 由这份声明推导出来。

用法：
    python3 rbac_audit.py            # 只审计，不改
    python3 rbac_audit.py --role     # 打印应该长什么样的 Role（YAML）
    python3 rbac_audit.py --json     # 机器可读

退出码：0 = 一致；1 = 有缺口（缺权限）；2 = 有过宽（多给的）
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
SELFHEAL = Path(os.environ.get("AIOPS2_SELFHEAL_DIR")
                or (HERE.parent / "06_selfheal"))
sys.path.insert(0, str(SELFHEAL))

import actions as A          # noqa: E402

NS = A.NS
SA = "aiops-healer"

# 工具层（只读）需要的权限：读 Pod 状态/信息
READONLY = [
    ("", "pods", ["get", "list", "watch"]),
    # get_events 工具要读 K8s 事件（启动失败/探针失败/挂载失败都靠它）
    ("", "events", ["get", "list"]),
    # get_endpoints 工具要读 Service 与 Endpoints（"请求没进来"那一格）
    ("", "services", ["get", "list"]),
    ("", "endpoints", ["get", "list"]),
]
# 这些算"允许的只读"，审计时不算作过宽
ALLOWED_EXTRA = [
    ("", "pods/log", ["get"]),
]


def declared():
    """把所有动作声明的权限合并起来（去重）"""
    need = {}
    for name, meta in A.EXECUTABLE.items():
        for group, res, verbs in meta.get("rbac") or []:
            key = (group, res)
            need.setdefault(key, set()).update(verbs)
    for group, res, verbs in READONLY:
        need.setdefault((group, res), set()).update(verbs)
    return need


def _kubectl(args, timeout=20):
    kcfg = (os.environ.get("AIOPS2_KUBECONFIG") or "").strip()
    cmd = list(args)
    if kcfg and cmd and cmd[0] == "kubectl":
        cmd = ["kubectl", "--kubeconfig", kcfg] + cmd[1:]
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    return p.returncode, p.stdout, p.stderr


def live_rules():
    rc, out, err = _kubectl(["kubectl", "-n", NS, "get", "role", SA, "-o", "json"])
    if rc != 0:
        print("[X] 读不到 Role %s/%s: %s" % (NS, SA, err.strip()[:160]))
        return None
    rules = {}
    for r in json.loads(out).get("rules") or []:
        for res in r.get("resources") or []:
            for g in r.get("apiGroups") or [""]:
                rules.setdefault((g, res), set()).update(r.get("verbs") or [])
    return rules


def diff(need, have):
    missing, extra = [], []
    for (g, res), verbs in sorted(need.items()):
        got = have.get((g, res), set())
        lack = verbs - got
        if lack:
            missing.append({"group": g or "core", "resource": res,
                            "verbs": sorted(lack)})
    allowed = {(g, r): set(v) for g, r, v in ALLOWED_EXTRA}
    for key, verbs in sorted(have.items()):
        if "*" in verbs:
            extra.append({"group": key[0] or "core", "resource": key[1],
                          "verbs": ["*"], "note": "通配符权限，过宽"})
            continue
        wanted = need.get(key)
        ok_extra = allowed.get(key, set())
        if wanted is None:
            over = verbs - ok_extra
            if over:
                extra.append({"group": key[0] or "core", "resource": key[1],
                              "verbs": sorted(over), "note": "没有任何动作声明需要"})
        else:
            over = verbs - wanted - ok_extra
            if over:
                extra.append({"group": key[0] or "core", "resource": key[1],
                              "verbs": sorted(over), "note": "比声明多给了"})
    return missing, extra


def role_yaml(need):
    lines = [
        "apiVersion: rbac.authorization.k8s.io/v1",
        "kind: Role",
        "metadata:",
        "  name: %s" % SA,
        "  namespace: %s" % NS,
        "rules:",
    ]
    for (g, res), verbs in sorted(need.items()):
        lines += [
            "  - apiGroups: [%s]" % ('"%s"' % g if g else '""'),
            "    resources: [%s]" % ('"%s"' % res),
            "    verbs: [%s]" % ", ".join('"%s"' % v for v in sorted(verbs)),
        ]
    return "\n".join(lines)


def main():
    as_json = "--json" in sys.argv
    want_yaml = "--role" in sys.argv

    need = declared()
    if want_yaml:
        print(role_yaml(need))
        return 0

    have = live_rules()
    if have is None:
        return 1
    missing, extra = diff(need, have)

    if as_json:
        print(json.dumps({
            "namespace": NS, "serviceaccount": SA,
            "declared": {("%s/%s" % (g or "core", r)): sorted(v)
                         for (g, r), v in need.items()},
            "missing": missing, "extra": extra,
            "ok": not missing and not extra,
        }, ensure_ascii=False, indent=2))
        return 0 if not missing else 1

    print("== RBAC 漂移审计 ==")
    print("  命名空间: %s   身份: %s" % (NS, SA))
    print("  动作声明需要的权限：")
    for (g, res), verbs in sorted(need.items()):
        print("    %-6s %-14s %s" % (g or "core", res, ",".join(sorted(verbs))))

    if not missing and not extra:
        print("\n  ✅ 一致：集群里的 Role 与动作声明完全对得上")
        return 0

    if missing:
        print("\n  ⛔ 缺权限（会导致运行时 Forbidden）：")
        for m in missing:
            print("    %-6s %-14s 缺 %s" % (m["group"], m["resource"],
                                          ",".join(m["verbs"])))
    if extra:
        print("\n  ⚠ 权限过宽（没有动作需要，建议收回）：")
        for e in extra:
            print("    %-6s %-14s 多给 %s  (%s)"
                  % (e["group"], e["resource"], ",".join(e["verbs"]), e["note"]))

    print("\n  修法：python3 rbac_audit.py --role > /tmp/role.yaml && kubectl apply -f /tmp/role.yaml")
    return 1 if missing else 2


if __name__ == "__main__":
    sys.exit(main())
