#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
案例包：在真实集群里造故障，自己走一遍「发现 → 诊断 → 计划 → 批准 → 执行 → 验证」

    python3 case.py list            看有哪些案例
    python3 case.py inject 2        注入第 2 个案例
    python3 case.py status          看当前集群状态
    python3 case.py reset           一键还原（任何时候都能用）
    python3 case.py guide 2         看这个案例该怎么体验（该敲什么、该看什么）

设计原则：
  · 每个案例都能一键还原（先拍快照，还原按快照走，不"猜"）
  · 还原补丁只发合法的 op（对不存在的字段绝不盲发 remove）
  · 注入后打印"去哪儿看"，不替你下结论
"""
from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import aiops_profile as _P  # noqa: E402

NS = _P.ns()
DEP = _P.app("frontend")
NP = "http://192.168.2.128:30089"
# ⚠️ 基线必须是**固定的一份**，不能每次注入都"拿当前状态当基线"。
#    踩过的坑：上一次测试把探针改成 /nope 后没修好，下一次 inject 就把
#    "坏配置"拍成了基线，于是 reset 把坏配置还原回来 —— 越修越坏。
BASELINE = "/root/aiops2/case-baseline.json"
C = "/spec/template/spec/containers/0"
GOOD_IMAGE = "192.168.2.128:5000/ai-infer:v8"


# ---------------------------------------------------------------- 基础
def sh(args, timeout=90):
    p = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    return p.returncode, (p.stdout or "").strip(), (p.stderr or "").strip()


def kc(*args, timeout=90):
    return sh(["kubectl", "-n", NS] + list(args), timeout=timeout)


def kpatch(patch):
    rc, out, err = kc("patch", "deploy", DEP, "--type=json", "-p", json.dumps(patch))
    return rc == 0, (err or out)[:200]


def sparke(name, selector):
    rc, out, err = kc("patch", "svc", name, "--type=merge",
                      "-p", json.dumps({"spec": {"selector": selector}}))
    return rc == 0, (err or out)[:160]


def kjson(*args):
    rc, out, _ = kc(*args, "-o", "json")
    if rc != 0:
        return None
    try:
        return json.loads(out)
    except json.JSONDecodeError:
        return None


# ---------------------------------------------------------------- 快照与还原
def pods_healthy():
    """基线只允许在"全绿"时采集，否则会把坏配置固化下来"""
    rc, out, _ = kc("get", "pods", "-l", "app=%s" % DEP, "--no-headers")
    lines = [l for l in out.splitlines() if l.strip()]
    if not lines:
        return False, "没有 Pod"
    bad = [l for l in lines if "1/1" not in l or "Running" not in l]
    if bad:
        return False, "有 Pod 不健康: %s" % bad[:2]
    return True, "全部 %d 个副本 Ready" % len(lines)


def snapshot(force=False):
    if not force and Path(BASELINE).exists():
        return True
    ok, why = pods_healthy()
    if not ok and not force:
        print("[X] 拒绝采集基线：%s" % why)
        print("    先把集群修好（或用 --force 强制），否则会把坏配置固化成基线。")
        return False
    d = kjson("get", "deploy", DEP)
    if not d:
        print("[X] 读不到 deployment")
        return False
    c = d["spec"]["template"]["spec"]["containers"][0]
    ps = d["spec"]["template"]["spec"]
    svcs = {}
    allsvc = kjson("get", "svc")
    for s in (allsvc or {}).get("items", []):
        svcs[s["metadata"]["name"]] = s["spec"].get("selector") or {}
    snap = {
        "image": c["image"],
        "hasCommand": "command" in c,
        "command": c.get("command"),
        "readinessProbe": c.get("readinessProbe"),
        "resources": c.get("resources"),
        "envFrom": c.get("envFrom"),
        "nodeSelector": ps.get("nodeSelector"),
        "strategy": d["spec"].get("strategy"),
        "svcSelectors": svcs,
    }
    with open(BASELINE, "w") as f:
        json.dump(snap, f, ensure_ascii=False, indent=2)
    return True


def _op(path, orig, cur):
    """仅生成合法的 op：原来没有、现在有 → remove；否则 replace；都没有 → 不动"""
    if orig is None and cur is None:
        return None
    if orig is None:
        return {"op": "remove", "path": path}
    return {"op": "replace", "path": path, "value": orig}


def reset(verbose=True):
    try:
        snap = json.load(open(BASELINE))
    except Exception:
        if verbose:
            print("  [!] 没有快照，改为直接改回已知的好镜像")
        kc("set", "image", "deploy/%s" % DEP, "ai-infer=%s" % GOOD_IMAGE)
        return False

    d = kjson("get", "deploy", DEP) or {}
    c = ((d.get("spec") or {}).get("template") or {}).get("spec", {}).get("containers", [{}])[0]
    ps = ((d.get("spec") or {}).get("template") or {}).get("spec") or {}
    pairs = [
        (C + "/image", snap["image"], c.get("image")),
        (C + "/readinessProbe", snap.get("readinessProbe"), c.get("readinessProbe")),
        (C + "/command", snap.get("command") if snap.get("hasCommand") else None,
         c.get("command")),
        (C + "/resources", snap.get("resources"), c.get("resources")),
        (C + "/envFrom", snap.get("envFrom"), c.get("envFrom")),
        ("/spec/template/spec/nodeSelector", snap.get("nodeSelector"),
         ps.get("nodeSelector")),
        ("/spec/strategy", snap.get("strategy"), d.get("spec", {}).get("strategy")),
    ]
    patch = [op for op in (_op(*p) for p in pairs) if op]
    if patch:
        ok, msg = kpatch(patch)
        if verbose:
            print("  还原 deployment:", "ok" if ok else msg)
    for name, sel in (snap.get("svcSelectors") or {}).items():
        rc, _, err = kc("patch", "svc", name, "--type=merge",
                        "-p", json.dumps({"spec": {"selector": sel}}))
        if verbose and rc != 0:
            print("  还原 svc %s: %s" % (name, err[:100]))
    # 案例 1 是"内存态注入"，改 deployment 还原不了它 —— 必须显式清
    clear_inject(verbose=verbose)
    sh(["kubectl", "-n", NS, "rollout", "status", "deploy/" + DEP,
        "--timeout=150s"], timeout=170)
    return True


def clear_inject(verbose=True):
    """清掉应用内的故障注入（两个角色、所有副本）"""
    import urllib.request
    n = 0
    for app in ("ai-infer", "ai-backend"):
        ips = (kc("get", "pod", "-l", "app=%s" % app, "-o",
                  "jsonpath={range .items[*]}{.status.podIP}{\" \"}{end}")[1]).split()
        for ip in ips:
            try:
                req = urllib.request.Request(
                    "http://%s:8000/admin/reset" % ip, data=b"{}",
                    headers={"Content-Type": "application/json"}, method="POST")
                urllib.request.urlopen(req, timeout=8).read()
                n += 1
            except Exception:
                pass
    if verbose:
        print("  已清注入: %d 个副本" % n)
    return n


# ---------------------------------------------------------------- 案例定义
def _inject_delay():
    ips = (kc("get", "pod", "-l", "app=ai-infer", "-o",
              "jsonpath={range .items[*]}{.status.podIP}{\" \"}{end}")[1]).split()
    import urllib.request
    for ip in ips:
        req = urllib.request.Request(
            "http://%s:8000/admin/inject" % ip,
            data=json.dumps({"token": "aiops", "delay_ms": 350}).encode(),
            headers={"Content-Type": "application/json"}, method="POST")
        urllib.request.urlopen(req, timeout=10).read()
    return True, "已向 %d 个副本注入 350ms 延迟" % len(ips)


CASES = [
    dict(id=1, key="delay", name="前端固定延迟 350ms",
         expect="整体变慢", level="根本原因", action="reset_inject（T1）",
         inject=lambda: _inject_delay(),
         look="aiops2 status 看 p50/p99 一起抬起来；aiops2 probe 看探针也慢"),
    dict(id=2, key="wrong-image", name="镜像 tag 改成不存在的",
         expect="启动失败-镜像", level="根本原因", action="rollout_undo（T2）",
         inject=lambda: kpatch([{"op": "replace", "path": C + "/image",
                                 "value": "192.168.2.128:5000/ai-infer:nonexistent-v0"}]),
         look="kubectl -n aiops-v2 get pods 会看到新 Pod 卡 ImagePullBackOff；"
              "aiops2 status 里延迟/错误率**完全正常**（旧副本还在扛）"),
    dict(id=3, key="bad-probe", name="就绪探针路径写错（/nope）",
         expect="就绪失败", level="直接原因", action="rollout_restart（T2）",
         inject=lambda: kpatch([{"op": "replace", "path": C + "/readinessProbe",
                                 "value": {"httpGet": {"path": "/nope", "port": 8000},
                                           "periodSeconds": 3, "failureThreshold": 1,
                                           "timeoutSeconds": 2}}]),
         look="kubectl get events 里出现 Unhealthy（Readiness probe failed）；"
              "注意：重启**修不好**它 —— 这条是故意让你看系统怎么说'没修好'"),
    dict(id=4, key="oom", name="内存上限压到 48Mi",
         expect="启动失败-崩溃", level="直接原因", action="rollout_restart（T2）",
         inject=lambda: kpatch([{"op": "replace", "path": C + "/resources",
                                 "value": {"requests": {"cpu": "50m", "memory": "32Mi"},
                                           "limits": {"cpu": "2", "memory": "48Mi"}}}]),
         look="kubectl get pods 里 waiting=CrashLoopBackOff、之前退出码 137；"
              "重启也修不好 —— 真正该做的是调大限额（当前只出建议）"),
    dict(id=5, key="config-missing", name="引用不存在的 ConfigMap",
         expect="启动失败-配置", level="根本原因", action="只出建议（manual_only）",
         inject=lambda: kpatch([{"op": "add", "path": C + "/envFrom",
                                 "value": [{"configMapRef": {"name": "no-such-config"}}]}]),
         look="kubectl get pods 会看到 CreateContainerConfigError；"
              "计划会停在 manual_only —— 体面地告诉你'这个不该我动手'"),
    dict(id=6, key="wrong-selector", name="两个 Service 选择器都改错",
         expect="服务发现失效", level="根本原因", action="patch_selector（T2，多目标一起修）",
         inject=lambda: (sparke("ai-infer", {"app": "ai-infer-typo"}),
                         sparke("ai-infer-nodeport", {"app": "ai-infer-typo"})),
         look="Pod 全 Running、指标'正常'，但 curl NodePort 打不通；"
              "aiops2 diagnose 会靠端点（endpoints=0）判出来"),
    dict(id=7, key="healthy", name="不注入（正常态）",
         expect="未见异常", level="—", action="不出计划",
         inject=lambda: (True, "什么都不做"),
         look="aiops2 diagnose 应该判「未见异常」，什么都不出 —— 不乱动也是能力"),
]


def find(no):
    for c in CASES:
        if str(c["id"]) == str(no) or c["key"] == str(no):
            return c
    return None


# ---------------------------------------------------------------- 输出
def cases_json():
    """案例清单：页面渲染用（不能序列化 lambda，所以只挑字段）"""
    out = []
    for c in CASES:
        out.append({
            "id": c["id"], "key": c["key"], "name": c["name"],
            "expect": c.get("expect"), "level": c.get("level"),
            "action": c.get("action"), "look": c.get("look"),
        })
    return out


def status_json():
    """当前现场：注入状态 / 镜像 / 探针 / 副本 / 端点（只读）"""
    import sys as _sys
    from pathlib import Path as _Path
    _selfheal = _Path(__file__).resolve().parent.parent / "selfheal"
    if str(_selfheal) not in _sys.path:
        _sys.path.insert(0, str(_selfheal))
    import actions as A
    st = {}
    try:
        for app in ("ai-infer", "ai-backend"):
            st[app] = A.inject_state(app)
    except Exception as e:
        st["error"] = str(e)
    dep = kjson("get", "deploy", DEP) or {}
    c = (((dep.get("spec") or {}).get("template") or {}).get("spec") or {}).get(
        "containers", [{}])[0]
    rc, pods_out, _ = kc("get", "pods", "--no-headers")
    rc2, ep_out, _ = kc("get", "endpoints", "--no-headers")
    # ---- 与基线对比：页面靠这个显示"到底改了什么" ----
    base = {}
    try:
        base = json.loads(Path(BASELINE).read_text(encoding="utf-8"))
    except Exception:
        base = {}
    devs = []
    cur_img = c.get("image")
    if base.get("image") and cur_img != base["image"]:
        devs.append({"field": "镜像", "now": cur_img, "want": base["image"]})
    cur_probe = ((c.get("readinessProbe") or {}).get("httpGet") or {})
    base_probe = ((base.get("readinessProbe") or {}).get("httpGet") or {})
    if base_probe and cur_probe.get("path") != base_probe.get("path"):
        devs.append({"field": "就绪探针路径",
                     "now": cur_probe.get("path"), "want": base_probe.get("path")})
    if "envFrom" in base and (c.get("envFrom") or None) != (base.get("envFrom") or None):
        devs.append({"field": "envFrom",
                     "now": json.dumps(c.get("envFrom"), ensure_ascii=False),
                     "want": json.dumps(base.get("envFrom"), ensure_ascii=False)})
    base_res = base.get("resources") or {}
    cur_res = c.get("resources") or {}
    if base_res and json.dumps(base_res, sort_keys=True) != json.dumps(cur_res, sort_keys=True):
        devs.append({"field": "资源限制",
                     "now": json.dumps(cur_res.get("limits"), ensure_ascii=False),
                     "want": json.dumps(base_res.get("limits"), ensure_ascii=False)})
    # 服务选择器
    rc3, svc_out, _ = kc("get", "svc", "-o", "json")
    cur_sels = {}
    if rc3 == 0:
        try:
            for s in (json.loads(svc_out) or {}).get("items") or []:
                cur_sels[s["metadata"]["name"]] = s["spec"].get("selector") or {}
        except Exception:
            pass
    for name, sel in (base.get("svcSelectors") or {}).items():
        if cur_sels.get(name) != sel:
            devs.append({"field": "Service 选择器 %s" % name,
                         "now": json.dumps(cur_sels.get(name), ensure_ascii=False),
                         "want": json.dumps(sel, ensure_ascii=False)})

    return {
        "injection": st,
        "image": cur_img,
        "replicas": (dep.get("spec") or {}).get("replicas"),
        "readiness": cur_probe,
        "env_from": c.get("envFrom"),
        "selectors": cur_sels,
        "deviations": devs,
        "pods": [l.split() for l in (pods_out or "").strip().splitlines()][:8],
        "endpoints": (ep_out or "").strip().splitlines()[:6],
    }


def cmd_list():
    print("=" * 96)
    print("  案例包（注入前会自动拍快照，随时 case.py reset 还原）")
    print("=" * 96)
    print("  %-3s %-14s %-22s %-16s %-22s" % ("#", "键", "案例", "期望结论", "系统会做什么"))
    print("  " + "-" * 94)
    for c in CASES:
        print("  %-3s %-14s %-22s %-16s %-22s"
              % (c["id"], c["key"], c["name"], c["expect"], c["action"]))
    print()
    print("  典型流程：")
    print("    python3 case.py inject 2        # 造故障")
    print("    aiops2 status                   # 自己看一眼现象")
    print("    aiops2 diagnose --plan          # 诊断并生成计划")
    print("    aiops2 plans                    # 看计划")
    print("    aiops2 approve <短ID>           # 批准（会自动执行 + 验证）")
    print("    python3 case.py reset           # 还原")


def cmd_inject(no):
    c = find(no)
    if not c:
        print("没有这个案例。用 list 看看。")
        return 1
    print("== 拍快照 ==")
    if not snapshot():
        return 1
    print("  基线文件:", BASELINE)
    print()
    print("== 注入：%s ==" % c["name"])
    ok = c["inject"]()
    if isinstance(ok, tuple):
        ok, msg = ok
        print(" ", msg)
    print("  ", "ok" if ok else "失败（看上面的报错）")
    print()
    print("== 去看这些 ==")
    print("  ", c["look"])
    print()
    print("  30~60 秒后再诊断，效果更明显：")
    print("     aiops2 diagnose --plan")
    return 0


def cmd_load(n=12, pace=0.6):
    """打一点流量：性能类案例没有流量就判不出东西"""
    import urllib.request
    codes = {}
    print("  打 %d 个请求到 %s …" % (n, NP))
    for i in range(n):
        body = json.dumps({"prompt": "case-load-%d-%d" % (i, time.time_ns())}).encode()
        req = urllib.request.Request(NP + "/infer", data=body,
                                     headers={"Content-Type": "application/json"},
                                     method="POST")
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                c = str(r.status)
        except Exception as e:
            c = type(e).__name__[:14]
        codes[c] = codes.get(c, 0) + 1
        time.sleep(pace)
    print("  结果:", codes)
    return codes


def cmd_status():
    print("== Pod ==")
    print(kc("get", "pods", "--no-headers")[1])
    print("\n== 镜像 / 探针 / 资源 ==")
    d = kjson("get", "deploy", DEP) or {}
    c = ((d.get("spec") or {}).get("template") or {}).get("spec", {}).get("containers", [{}])[0]
    print("  image     :", c.get("image"))
    print("  readiness :", (c.get("readinessProbe") or {}).get("httpGet"))
    print("  resources :", json.dumps(c.get("resources") or {}, ensure_ascii=False))
    print("  envFrom   :", json.dumps(c.get("envFrom"), ensure_ascii=False))
    print("\n== 事件（最近 10 分钟 Warning）==")
    rc, out, _ = kc("get", "events", "--field-selector", "type=Warning",
                    "--sort-by=.lastTimestamp")
    for line in out.splitlines()[-6:]:
        print("  ", line[:150])
    print("\n== 端点 ==")
    rc, out, _ = kc("get", "endpoints")
    print(out)


def cmd_guide(no):
    c = find(no)
    if not c:
        print("没有这个案例。")
        return 1
    print("=" * 88)
    print("  案例 %s：%s" % (c["id"], c["name"]))
    print("=" * 88)
    print("\n  期望结论：" + c["expect"] + "    系统会做：" + c["action"])
    print("\n  ① 造故障")
    print("     python3 case.py inject %s" % c["id"])
    if c["key"] == "delay":
        print("\n  ①.5 打流量（性能类必须有流量，否则只会看到「无流量」）")
        print("     python3 case.py load 12")
    print("\n  ② 自己看一眼（先不看系统结论，练眼力）")
    print("     kubectl -n aiops-v2 get pods")
    print("     kubectl -n aiops-v2 get events --field-selector type=Warning")
    print("     aiops2 status")
    print("\n  ③ 让系统说")
    print("     aiops2 diagnose --plan")
    print("\n  ④ 该看什么")
    print("     " + c["look"])
    print("\n  ⑤ 批准并让它动手")
    print("     aiops2 plans")
    print("     aiops2 approve <短ID>")
    print("\n  ⑥ 还原")
    print("     python3 case.py reset")
    return 0


def main():
    a = sys.argv[1:]
    as_json = "--json" in a
    # ⭐ --json 必须先判：否则 "list" 会被下面的兜底分支吃掉（踩过）
    if as_json and (not a or a[0] == "list"):
        print(json.dumps(cases_json(), ensure_ascii=False))
        return 0
    if as_json and a[0] == "status":
        print(json.dumps(status_json(), ensure_ascii=False, default=str))
        return 0
    if not a or a[0] in ("list", "-h", "--help"):
        cmd_list()
        return 0
    cmd = a[0]
    if cmd == "inject":
        return cmd_inject(a[1] if len(a) > 1 else "")
    if cmd == "reset":
        return 0 if reset() else 1
    if cmd == "status":
        cmd_status()
        return 0
    if cmd == "baseline":
        Path(BASELINE).unlink(missing_ok=True)
        ok = snapshot(force=("-f" in a))
        if ok:
            print("  已重采基线:", BASELINE)
        return 0 if ok else 1
    if cmd == "load":
        cmd_load(int(a[1]) if len(a) > 1 else 12)
        return 0
    if cmd == "guide":
        return cmd_guide(a[1] if len(a) > 1 else "")
    print("用法: case.py list|inject <#>|reset|status|guide <#>")
    return 1


if __name__ == "__main__":
    sys.exit(main())
