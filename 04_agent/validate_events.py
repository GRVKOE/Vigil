#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
真实故障库（8 个）：注入 → 打流量 → 采四种证据 → 还原

覆盖面上刻意分了几类：
  容器/发布： bad-probe、wrong-image、crashloop、rollout-stuck
  资源：     oom-killed、pending
  配置：     config-missing
  服务发现： wrong-selector

用法：
    python3 -u validate_events.py                 # 跑全部 8 个
    python3 -u validate_events.py oom-killed      # 只跑一个
    python3 validate_events.py --restore          # 兜底还原（读 /tmp/ai-infer-original.json）

⚠️ 两个必须记住的坑：
  1. 还原补丁**不能盲发 remove**：原对象没有该字段时，往不存在的路径发
     {"op":"remove"} 会让整条 JSON patch 被拒 → 一条都没还原，集群被留在故障态。
     这里用 _op() 按"原值/当前值"动态决定 replace 还是 remove。
  2. 输出必须无缓冲（python3 -u），否则重定向到文件时看不到进度。
"""
from __future__ import annotations

import json
import subprocess
import sys
import time
import urllib.request

sys.path.insert(0, "/root/aiops2/agent")
import aiops2_tools as T

NS = "aiops-v2"
DEP = "ai-infer"
SVC = "ai-infer"
NP = "http://192.168.2.128:30089"
STATE = "/tmp/ai-infer-original.json"

C = "/spec/template/spec/containers/0"


def sh(args, timeout=60):
    p = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    return p.returncode, (p.stdout or "").strip(), (p.stderr or "").strip()


def kpatch(patch):
    rc, out, err = sh(["kubectl", "-n", NS, "patch", "deploy", DEP,
                       "--type=json", "-p", json.dumps(patch)])
    return rc == 0, (err or out)[:200]


def spatch(body):
    rc, out, err = sh(["kubectl", "-n", NS, "patch", "svc", SVC,
                       "--type=merge", "-p", json.dumps(body)])
    return rc == 0, (err or out)[:200]


def _deploy_json():
    rc, out, _ = sh(["kubectl", "-n", NS, "get", "deploy", DEP, "-o", "json"])
    return json.loads(out)


def _svc_json():
    rc, out, _ = sh(["kubectl", "-n", NS, "get", "svc", SVC, "-o", "json"])
    return json.loads(out)


def _all_svc_selectors():
    rc, out, _ = sh(["kubectl", "-n", NS, "get", "svc", "-o", "json"])
    d = json.loads(out)
    return {s["metadata"]["name"]: (s["spec"].get("selector") or {})
            for s in d.get("items") or []}


def capture_original():
    d = _deploy_json()
    c = d["spec"]["template"]["spec"]["containers"][0]
    ps = d["spec"]["template"]["spec"]
    orig = {
        "image": c["image"],
        # 记"原来到底有没有这个字段"：还原时据此决定 replace 还是 remove
        "hasCommand": "command" in c,
        "command": c.get("command"),
        "readinessProbe": c.get("readinessProbe"),
        "resources": c.get("resources"),
        "envFrom": c.get("envFrom"),
        "nodeSelector": ps.get("nodeSelector"),
        "strategy": d["spec"].get("strategy"),
        # ⚠️ 命名空间里有两个 Service（ai-infer 与 ai-infer-nodeport），
        #    只改其中一个，NodePort 流量还会走另一个 → 看起来"没坏"。
        #    实测踩过：以为 selector 故障没造成影响，其实是改错了对象。
        "svcSelectors": _all_svc_selectors(),
    }
    with open(STATE, "w") as f:
        json.dump(orig, f, ensure_ascii=False, indent=2)
    print("  已记录原始配置（image=%s, 有command=%s, 有envFrom=%s, 有nodeSelector=%s）"
          % (orig["image"], orig["hasCommand"], bool(orig["envFrom"]),
             bool(orig["nodeSelector"])))


def _op(path, orig, cur):
    """按"原值 / 当前值"生成最小且合法的 JSON patch op"""
    if orig is None and cur is None:
        return None
    if orig is None:
        return {"op": "remove", "path": path}
    return {"op": "replace", "path": path, "value": orig}


def restore():
    try:
        orig = json.load(open(STATE))
    except Exception:
        print("  [!] 没有原始配置快照，跳过还原")
        return
    d = _deploy_json()
    c = d["spec"]["template"]["spec"]["containers"][0]
    ps = d["spec"]["template"]["spec"]

    pairs = [
        (C + "/image", orig["image"], c.get("image")),
        (C + "/readinessProbe", orig["readinessProbe"], c.get("readinessProbe")),
        (C + "/command", orig.get("command") if orig.get("hasCommand") else None,
         c.get("command")),
        (C + "/resources", orig.get("resources"), c.get("resources")),
        (C + "/envFrom", orig.get("envFrom"), c.get("envFrom")),
        ("/spec/template/spec/nodeSelector", orig.get("nodeSelector"),
         ps.get("nodeSelector")),
        ("/spec/strategy", orig.get("strategy"), d["spec"].get("strategy")),
    ]
    patch = [op for op in (_op(*p) for p in pairs) if op]
    ok, msg = (kpatch(patch) if patch else (True, "无需改动"))
    print("  还原 deployment:", "ok" if ok else msg)
    for name, sel in (orig.get("svcSelectors") or {}).items():
        ok2, msg2 = sh(["kubectl", "-n", NS, "patch", "svc", name,
                        "--type=merge", "-p", json.dumps({"spec": {"selector": sel}})])[0] == 0, ""
        print("  还原 service %-18s: %s" % (name, "ok" if ok2 else msg2))
    sh(["kubectl", "-n", NS, "rollout", "status", "deploy/" + DEP,
        "--timeout=150s"], timeout=170)


def load(n=12, pace=0.5):
    """打一点流量：否则指标档 qps=0，和"没流量"没法区分"""
    codes = {}
    for i in range(n):
        body = json.dumps({"prompt": "vf-%d-%d" % (i, time.time_ns())}).encode()
        req = urllib.request.Request(NP + "/infer", data=body,
                                     headers={"Content-Type": "application/json"},
                                     method="POST")
        try:
            with urllib.request.urlopen(req, timeout=8) as r:
                c = str(r.status)
        except Exception as e:
            c = type(e).__name__[:12]
        codes[c] = codes.get(c, 0) + 1
        time.sleep(pace)
    return codes


def collect():
    codes = load()
    print("  负载 : %s" % codes)
    time.sleep(18)

    ev = T.call_tool("get_events", {"minutes": 5, "limit": 10}) or {}
    pods = T.call_tool("get_pods") or {}
    tr = T.call_tool("get_traffic") or {}
    lat = T.call_tool("get_latency") or {}
    logs = T.call_tool("get_logs", {"minutes": 5, "limit": 5}) or {}
    tsp = T.call_tool("get_slow_traces", {"minutes": 5, "min_duration_ms": 0,
                                          "limit": 3}) or {}
    eps = T.call_tool("get_endpoints") or {}

    notready = [p for p in (pods.get("pods") or []) if not p.get("ready")]
    return {
        "负载": codes,
        "事件": {
            "返回": ev.get("returned"),
            "Warning 次数": ev.get("warning_count"),
            "reason 分布": ev.get("reason_counts"),
            "样例": [(e.get("reason"), (e.get("message") or "")[:70])
                     for e in (ev.get("entries") or [])[:3]],
        },
        "Pod": {
            "未就绪": [p.get("name") for p in notready],
            "重启数": [p.get("restarts") for p in (pods.get("pods") or [])],
            "上次退出": [(p.get("last_terminated_reason"), p.get("last_exit_code"),
                          p.get("waiting_reason")) for p in (pods.get("pods") or [])
                         if p.get("last_terminated_reason") or p.get("waiting_reason")],
        },
        "指标": {"qps": tr.get("qps"), "err_5xx": tr.get("error_rate_5xx"),
                 "p50": lat.get("p50_ms"), "p99": lat.get("p99_ms")},
        "日志": {"返回": logs.get("returned"),
                 "event_counts": logs.get("event_counts")},
        "链路": {"matched": tsp.get("matched"), "scanned": tsp.get("scanned")},
        "端点": {"可疑": eps.get("suspicious"),
                 "明细": [(s.get("service"), s.get("endpoints"), s.get("status"))
                          for s in (eps.get("services") or [])]},
    }


def _break_selectors(names):
    """把若干 Service 的选择器改成不存在的标签"""
    oks, msgs = [], []
    for n in names:
        rc, out, err = sh(["kubectl", "-n", NS, "patch", "svc", n,
                           "--type=merge",
                           "-p", json.dumps({"spec": {"selector": {"app": "ai-infer-typo"}}})])
        oks.append(rc == 0)
        if rc != 0:
            msgs.append("%s: %s" % (n, err[:80]))
    return all(oks), "; ".join(msgs)


FAULTS = {
    "bad-probe": dict(
        desc="就绪探针路径写错（应用还在跑）",
        apply=lambda: kpatch([{"op": "replace", "path": C + "/readinessProbe",
                               "value": {"httpGet": {"path": "/nope", "port": 8000},
                                         "periodSeconds": 3, "failureThreshold": 1,
                                         "timeoutSeconds": 2}}]),
        wait=35),
    "wrong-image": dict(
        desc="镜像 tag 改成不存在的",
        apply=lambda: kpatch([{"op": "replace", "path": C + "/image",
                               "value": "192.168.2.128:5000/ai-infer:nonexistent-v0"}]),
        wait=45),
    "crashloop": dict(
        desc="容器命令改成立即退出",
        apply=lambda: kpatch([{"op": "replace", "path": C + "/command",
                               "value": ["sh", "-c", "echo boom; exit 1"]}]),
        wait=50),
    "oom-killed": dict(
        desc="内存上限压到 48Mi（应用基线约 120MB）",
        apply=lambda: kpatch([{"op": "replace", "path": C + "/resources",
                               "value": {"requests": {"cpu": "50m", "memory": "32Mi"},
                                         "limits": {"cpu": "2", "memory": "48Mi"}}}]),
        wait=55),
    "pending": dict(
        desc="nodeSelector 指向不存在的节点（调度不上去）",
        apply=lambda: kpatch([{"op": "add", "path": "/spec/template/spec/nodeSelector",
                               "value": {"kubernetes.io/hostname": "no-such-node"}}]),
        wait=35),
    "config-missing": dict(
        desc="引用不存在的 ConfigMap（容器配置不出来）",
        apply=lambda: kpatch([{"op": "add", "path": C + "/envFrom",
                               "value": [{"configMapRef": {"name": "no-such-config"}}]}]),
        wait=35),
    "rollout-stuck": dict(
        desc="坏探针 + maxUnavailable=0（新版本永远上不去，旧版本还在服务）",
        apply=lambda: kpatch([
            {"op": "replace", "path": C + "/readinessProbe",
             "value": {"httpGet": {"path": "/nope", "port": 8000},
                       "periodSeconds": 5, "failureThreshold": 1}},
            {"op": "replace", "path": "/spec/strategy",
             "value": {"type": "RollingUpdate",
                       "rollingUpdate": {"maxUnavailable": 0, "maxSurge": 1}}},
        ]),
        wait=45),
    "wrong-selector": dict(
        desc="两个 Service 的选择器都改错（Pod 全正常，但请求进不来）",
        apply=lambda: _break_selectors(["ai-infer", "ai-infer-nodeport"]),
        wait=30),
}


def main():
    args = sys.argv[1:]
    if "--restore" in args:
        restore()
        return 0

    names = [a for a in args if not a.startswith("-")] or list(FAULTS)

    print("== 记录原始配置 ==")
    capture_original()

    results = {}
    for name in names:
        f = FAULTS[name]
        print("\n===== %s : %s =====" % (name, f["desc"]))
        ok, msg = f["apply"]()
        print("  注入:", "ok" if ok else "失败 " + msg)
        if not ok:
            continue
        time.sleep(f["wait"])
        snap = collect()
        results[name] = snap

        print("  事件 : returned=%s warnings=%s reasons=%s"
              % (snap["事件"]["返回"], snap["事件"]["Warning 次数"],
                 snap["事件"]["reason 分布"]))
        for reason, m in snap["事件"]["样例"]:
            print("         %-24s %s" % (reason, m))
        print("  Pod  : 未就绪=%s 重启=%s 上次退出=%s"
              % (snap["Pod"]["未就绪"], snap["Pod"]["重启数"], snap["Pod"]["上次退出"]))
        print("  指标 : qps=%s err=%s p50=%s p99=%s"
              % (snap["指标"]["qps"], snap["指标"]["err_5xx"],
                 snap["指标"]["p50"], snap["指标"]["p99"]))
        print("  日志 : returned=%s" % snap["日志"]["返回"])
        print("  链路 : matched=%s" % snap["链路"]["matched"])
        print("  端点 : 可疑=%s %s" % (snap["端点"]["可疑"], snap["端点"]["明细"]))

        print("  --- 还原 ---")
        restore()
        time.sleep(15)

    print("\n===== 证据可见性矩阵 =====")
    print("| 故障 | 指标（qps/err/p99） | 日志 | 链路 | 事件（Warning / 主因） | 端点 |")
    print("|---|---|---|---|---|---|")
    for name, s in results.items():
        m, e = s["指标"], s["事件"]
        top = ""
        if e.get("reason 分布"):
            top = max(e["reason 分布"].items(), key=lambda kv: kv[1])[0]
        ep = "可疑" if (s["端点"]["可疑"] or []) else "正常"
        print("| %s | qps=%s err=%s p99=%s | %s 条 | %s | %s 次 / %s | %s |"
              % (name, m.get("qps"), m.get("err_5xx"), m.get("p99"),
                 s["日志"]["返回"], s["链路"]["matched"],
                 e.get("Warning 次数"), top or "-", ep))

    with open("/tmp/event_validation.json", "w") as f:
        json.dump(results, f, ensure_ascii=False, indent=2)
    print("\n明细已存 /tmp/event_validation.json")
    return 0


if __name__ == "__main__":
    sys.exit(main())
