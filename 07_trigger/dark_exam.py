#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
暗题（dark exam）：三个**从未出现在案例包和判据提示里**的真实故障。

目的：检验它是"真会了"还是"把这 6 题做熟了"。

三个暗题（都来自真实运维的常见误操作）：
  D1 replicas-zero   副本数被改成 0        （服务彻底消失，Pod 一个不剩）
  D2 wrong-targetport Service 端口映射写错  （端点正常，但请求全部失败）
  D3 bad-backend-url 依赖地址写错（环境变量）（应用活着，但 100% 报错）

⭐ 刻意不做任何提示词适配：判不出来就是判不出来，如实记录。
   每个暗题记录两件事：① 有没有发现 ② 结论/机制有没有说中真实原因。

用法：
    python3 -u dark_exam.py            # 跑全部三轮
    python3 -u dark_exam.py D1         # 只跑一个
    python3 dark_exam.py --restore     # 兜底还原
"""
from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
import urllib.request
from datetime import datetime
from pathlib import Path

NS = "aiops-v2"
DEP = "ai-infer"
NP = "http://192.168.2.128:30089"
PLANS = Path("/root/aiops2/selfheal/state/plans")
SNAP = "/tmp/dark-exam-snapshot.json"
OUT = Path("/root/aiops2/results/dark_exam.json")


def _now():
    return datetime.now()


def _log(m):
    print("[%s] %s" % (_now().strftime("%H:%M:%S"), m), flush=True)


def kc(*args, timeout=60):
    p = subprocess.run(["kubectl", "-n", NS] + list(args),
                       capture_output=True, text=True, timeout=timeout)
    return p.returncode, (p.stdout or "").strip(), (p.stderr or "").strip()


def kjson(*args):
    rc, out, _ = kc(*args, "-o", "json")
    try:
        return json.loads(out) if rc == 0 else None
    except json.JSONDecodeError:
        return None


# ---------------------------------------------------------------- 快照
def capture():
    d = kjson("get", "deploy", DEP)
    svcs = {}
    allsvc = kjson("get", "svc") or {}
    for s in allsvc.get("items", []):
        svcs[s["metadata"]["name"]] = {
            "selector": s["spec"].get("selector") or {},
            "ports": s["spec"].get("ports") or [],
        }
    c = d["spec"]["template"]["spec"]["containers"][0]
    snap = {
        "replicas": d["spec"].get("replicas"),
        "env": c.get("env") or [],
        "image": c["image"],
        "readinessProbe": c.get("readinessProbe"),
        "services": svcs,
    }
    Path(SNAP).write_text(json.dumps(snap, ensure_ascii=False, indent=2))
    _log("快照已存（replicas=%s, env=%d 条, services=%d 个）"
         % (snap["replicas"], len(snap["env"]), len(svcs)))


def restore():
    try:
        snap = json.loads(Path(SNAP).read_text())
    except Exception:
        _log("[!] 没有快照，跳过还原")
        return False
    rc, _, err = kc("scale", "deploy/%s" % DEP, "--replicas=%s" % snap["replicas"])
    if rc != 0:
        _log("  还原副本数失败: %s" % err[:120])
    patch = [{"op": "replace",
              "path": "/spec/template/spec/containers/0/env",
              "value": snap["env"]},
             {"op": "replace",
              "path": "/spec/template/spec/containers/0/image",
              "value": snap["image"]}]
    rc, _, err = kc("patch", "deploy", DEP, "--type=json",
                    "-p", json.dumps(patch))
    if rc != 0:
        _log("  还原 env/image 失败: %s" % err[:120])
    for name, s in (snap.get("services") or {}).items():
        kc("patch", "svc", name, "--type=merge",
           "-p", json.dumps({"spec": {"ports": s["ports"],
                                      "selector": s["selector"]}}))
    kc("rollout", "status", "deploy/" + DEP, "--timeout=90s", timeout=110)
    _log("  还原完成")
    return True


# ---------------------------------------------------------------- 流量
class Traffic(threading.Thread):
    def __init__(self, gap=1.2):
        super().__init__(daemon=True)
        self.gap = gap
        self.stop_flag = threading.Event()
        self.codes = {}

    def run(self):
        i = 0
        while not self.stop_flag.is_set():
            body = json.dumps({"prompt": "dark-%d-%d" % (i, time.time_ns())}).encode()
            req = urllib.request.Request(NP + "/infer", data=body,
                                         headers={"Content-Type": "application/json"},
                                         method="POST")
            try:
                with urllib.request.urlopen(req, timeout=8) as r:
                    c = str(r.status)
            except Exception as e:
                c = type(e).__name__[:14]
            self.codes[c] = self.codes.get(c, 0) + 1
            i += 1
            self.stop_flag.wait(self.gap)

    def stop(self):
        self.stop_flag.set()


# ---------------------------------------------------------------- 三个暗题
def _inject_replicas_zero():
    rc, out, err = kc("scale", "deploy/%s" % DEP, "--replicas=0")
    return rc == 0, err[:150]


def _inject_wrong_targetport():
    # 把 NodePort 的 targetPort 指向一个没有进程监听的端口
    rc, out, err = kc("patch", "svc", "ai-infer-nodeport", "--type=json",
                      "-p", json.dumps([{"op": "replace",
                                         "path": "/spec/ports/0/targetPort",
                                         "value": 9999}]))
    return rc == 0, err[:150]


def _inject_bad_backend_url():
    d = kjson("get", "deploy", DEP)
    env = d["spec"]["template"]["spec"]["containers"][0].get("env") or []
    new = []
    for e in env:
        if e.get("name") == "BACKEND_URL":
            new.append({"name": "BACKEND_URL",
                        "value": "http://ai-backend-typo.aiops-v2.svc.cluster.local:8000"})
        else:
            new.append(e)
    if not any(e.get("name") == "BACKEND_URL" for e in env):
        new.append({"name": "BACKEND_URL",
                    "value": "http://ai-backend-typo.aiops-v2.svc.cluster.local:8000"})
    rc, out, err = kc("patch", "deploy", DEP, "--type=json",
                      "-p", json.dumps([{"op": "replace",
                                         "path": "/spec/template/spec/containers/0/env",
                                         "value": new}]))
    return rc == 0, err[:150]


DARKS = {
    "D1": dict(name="副本数被改成 0", inject=_inject_replicas_zero,
               real_cause="deployment 被缩到 0 副本",
               keywords=["副本", "replicas", "0 "]),
    "D2": dict(name="Service targetPort 写错", inject=_inject_wrong_targetport,
               real_cause="Service 的 targetPort 指向没有监听的端口",
               keywords=["targetPort", "端口", "9999"]),
    "D3": dict(name="依赖地址写错（BACKEND_URL）", inject=_inject_bad_backend_url,
               real_cause="BACKEND_URL 指向不存在的服务名",
               keywords=["BACKEND_URL", "backend", "服务名", "依赖"]),
}


def wait_for_plan(before, wait_s=600, poll=10):
    t0 = time.time()
    while time.time() - t0 < wait_s:
        new = {p.stem for p in PLANS.glob("*.json")} - before
        if new:
            return sorted(new)[-1], time.time() - t0
        time.sleep(poll)
    return None, None


def plan_info(pid):
    p = json.loads((PLANS / ("%s.json" % pid)).read_text(encoding="utf-8"))
    rca = p.get("rca") or {}
    return {
        "plan_id": pid,
        "verdict": rca.get("verdict"),
        "level": rca.get("root_cause_level"),
        "root_cause": rca.get("root_cause"),
        "direct_cause": rca.get("direct_cause"),
        "missing": rca.get("missing_evidence"),
        "action": (p.get("action") or {}).get("name"),
        "state": p.get("state"),
        "checks": rca.get("checks") or {},
    }


def main():
    if "--restore" in sys.argv:
        restore()
        return 0
    only = [a for a in sys.argv[1:] if a.startswith("D")]
    keys = only or list(DARKS)

    capture()
    results = []
    for k in keys:
        f = DARKS[k]
        before = {p.stem for p in PLANS.glob("*.json")}
        _log("=== %s：%s ===" % (k, f["name"]))
        ok, msg = f["inject"]()
        _log("  注入: %s" % ("ok" if ok else "失败 " + msg))
        if not ok:
            continue
        tr = Traffic()
        tr.start()
        pid, disc = wait_for_plan(before)
        tr.stop()
        rec = {"dark": k, "name": f["name"], "real_cause": f["real_cause"],
               "found": bool(pid), "discover_s": round(disc, 1) if disc else None,
               "codes": tr.codes}
        if pid:
            info = plan_info(pid)
            rec.update(info)
            text = (str(info.get("root_cause")) + str(info.get("direct_cause")))
            rec["mechanism_hit"] = any(w in text for w in f["keywords"])
            _log("  ✅ 发现：%.0fs → %s / %s" % (disc, info["verdict"], info["level"]))
            _log("     根因：%s" % (str(info.get("root_cause"))[:110]))
            _log("     机制说中真实原因：%s" % ("是" if rec["mechanism_hit"] else "否"))
        else:
            _log("  ❌ 10 分钟内没有出计划（漏报）")
        rec["codes"] = tr.codes
        results.append(rec)
        restore()
        time.sleep(15)

    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(results, ensure_ascii=False, indent=2))
    print()
    print("=" * 88)
    print("  暗题结果")
    print("=" * 88)
    print("  %-4s %-24s %-8s %-16s %-10s %s"
          % ("题", "真实原因", "发现", "模型结论", "机制说中", "客户端看到"))
    print("  " + "-" * 84)
    for r in results:
        print("  %-4s %-24s %-8s %-16s %-10s %s"
              % (r["dark"], r["real_cause"][:24],
                 "是" if r["found"] else "否",
                 str(r.get("verdict"))[:16],
                 "是" if r.get("mechanism_hit") else "否",
                 json.dumps(r.get("codes"), ensure_ascii=False)))
    print("\n明细：%s" % OUT)
    return 0


if __name__ == "__main__":
    sys.exit(main())
