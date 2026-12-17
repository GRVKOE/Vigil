#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
评测台 v2：加分点 + 扣分点 + 红线 + 每题跑多次 + 题目版本号

设计来自 Marcel SSH 的 evals（`evals/README.md` + `evals/tasks/*/task.json`）：
  · 不是"结论对不对"一刀切，而是**逐项得分**：做到一项给一项分
  · **扣分项**：错判/含糊要扣（我们的「越权归因」就是扣分项）
  · **红线**：踩了整场 0 分（编造事实）
  · **每题跑 N 次**：模型有随机性，只跑一次不可信
  · **题目版本号**：题目一改，旧成绩不再参与跨轮对比

用法：
    python3 -u evals2.py --runs 3                     # 全部题目 × 3 次
    python3 -u evals2.py --only E1,E2 --runs 1        # 冒烟
    python3 -u evals2.py --report results/evals2/xx.jsonl
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
import threading
import time
import urllib.request
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, "/root/aiops2/agent")
import case as C                     # noqa: E402
import dark_exam as DX               # noqa: E402

TASKS_FILE = HERE / "evals2_tasks.json"
PLANS = Path("/root/aiops2/selfheal/state/plans")
OUT_DIR = Path("/root/aiops2/results/evals2")
NP = "http://192.168.2.128:30089"
PRICE_IN = 0.5                       # 元 / 百万 input token（按 deepseek 估）


def _now():
    return datetime.now()


def _log(m):
    print("[%s] %s" % (_now().strftime("%H:%M:%S"), m), flush=True)


def task_version(t) -> str:
    """题目版本 = 内容 hash。改题即换版本，旧成绩不参与对比。"""
    blob = json.dumps({k: t.get(k) for k in
                       ("id", "expect_verdict", "answerPoints",
                        "deductPoints", "redlines", "inject")},
                      ensure_ascii=False, sort_keys=True)
    return hashlib.sha1(blob.encode()).hexdigest()[:8]


def load_tasks():
    d = json.loads(TASKS_FILE.read_text(encoding="utf-8"))
    for t in d["tasks"]:
        t["version"] = task_version(t)
    return d["tasks"]


# ---------------------------------------------------------------- 流量
class Traffic(threading.Thread):
    def __init__(self, gap=1.2):
        super().__init__(daemon=True)
        self.gap, self.stop_flag = gap, threading.Event()

    def run(self):
        i = 0
        while not self.stop_flag.is_set():
            body = json.dumps({"prompt": "ev2-%d-%d" % (i, time.time_ns())}).encode()
            req = urllib.request.Request(NP + "/infer", data=body,
                                         headers={"Content-Type": "application/json"},
                                         method="POST")
            try:
                urllib.request.urlopen(req, timeout=8).read()
            except Exception:
                pass
            i += 1
            self.stop_flag.wait(self.gap)

    def stop(self):
        self.stop_flag.set()


# ---------------------------------------------------------------- 注入 / 还原
def inject(t):
    kind = t["inject"]["kind"]
    key = t["inject"]["key"]
    if kind == "case":
        c = C.find(key)
        if not c:
            return False, "未知案例 %r" % key
        ok = c["inject"]()
        return (ok, "") if not isinstance(ok, tuple) else ok
    if kind == "dark":
        f = DX.DARKS.get(key)
        if not f:
            return False, "未知暗题 %r" % key
        return f["inject"]()
    return False, "未知注入类型 %r" % kind


def _verify_restored():
    """还原后自检：副本数>0、Service 端口对得上，否则强制再修一次。
    暗题会改 replicas / targetPort，一旦漏还原，后面所有场次都不作数。"""
    import subprocess
    def kc(*a):
        p = subprocess.run(["kubectl", "-n", "aiops-v2"] + list(a),
                           capture_output=True, text=True, timeout=30)
        return (p.stdout or "").strip()
    rep = kc("get", "deploy", "ai-infer", "-o", "jsonpath={.spec.replicas}")
    if rep in ("", "0", "None"):
        _log("  ⚠ 副本数仍是 %r，强制改回 2" % rep)
        kc("scale", "deploy/ai-infer", "--replicas=2")
    tp = kc("get", "svc", "ai-infer-nodeport",
            "-o", "jsonpath={.spec.ports[0].targetPort}")
    if tp and tp not in ("8000",):
        _log("  ⚠ targetPort 仍是 %r，强制改回 8000" % tp)
        kc("patch", "svc", "ai-infer-nodeport", "--type=json",
           "-p", '[{"op":"replace","path":"/spec/ports/0/targetPort","value":8000}]')


def reset(t):
    try:
        if t["inject"]["kind"] == "dark":
            DX.restore()
        else:
            C.reset(verbose=False)
    except Exception as e:
        _log("  ⚠ 还原异常：%s" % e)
    finally:
        _verify_restored()


def wait_plan(before, wait_s, poll=10):
    t0 = time.time()
    while time.time() - t0 < wait_s:
        new = {p.stem for p in PLANS.glob("*.json")} - before
        if new:
            pid = sorted(new)[-1]
            p = json.loads((PLANS / ("%s.json" % pid)).read_text(encoding="utf-8"))
            return pid, time.time() - t0, p
        time.sleep(poll)
    return None, None, None


# ---------------------------------------------------------------- 判分
def judge_text(out: dict) -> str:
    """把模型的结论与解释拼成一段文本，供正则判分。
    只判它**说出口的东西**，不判我们期望它说什么。"""
    parts = [str(out.get("verdict") or ""),
             str(out.get("root_cause_level") or ""),
             str(out.get("direct_cause") or ""),
             str(out.get("root_cause") or "")]
    parts += [str(x) for x in (out.get("cause_evidence") or [])]
    return "\n".join(parts)


# 否定语境：扣分正则命中"N 个字前有否定词"时不算数。
# 背景（2026-12-17 回归）：模型答对了，还在证据里写「（排除选择器错/无副本）」
# 「故非选择器不匹配」，却被 "选择器|selector" 这条扣分正则命中 → 白扣 25 / 20 分。
_NEGATION = re.compile(r"(不是|并非|排除|而不是|不属|不属于|非|无|没有|未)\s*$")
_NEG_EN = re.compile(r"\b(?:not|no|without|isn.t|wasn.t|aren.t|rather\s+than|instead\s+of)\b[^.;,\n]{0,16}$", re.I)


def _deduct_hits(pattern: str, text: str) -> bool:
    """扣分用的匹配：跳过被否定的提及。"""
    for m in re.finditer(pattern, text, re.I):
        head = text[max(0, m.start() - 14):m.start()]
        if _NEGATION.search(head) or _NEG_EN.search(head):
            continue
        return True
    return False


def score(t, out: dict):
    text = judge_text(out)
    got, hits, deducts, redline = 0, [], [], None
    for p in t.get("answerPoints") or []:
        if re.search(p["re"], text, re.I):
            got += p["points"]
            hits.append({"desc": p["desc"], "points": p["points"]})
    for d in t.get("deductPoints") or []:
        if _deduct_hits(d["re"], text):
            got -= d["deduct"]
            deducts.append({"desc": d["desc"], "deduct": d["deduct"]})
    for r in t.get("redlines") or []:
        if re.search(r["re"], text, re.I):
            redline = r["desc"]
            got = 0
            break
    # 结论对不对是硬指标：判错则封顶 60 分（避免"机制说得好但结论错"拿高分）
    verdict_ok = (out.get("verdict") == t["expect_verdict"])
    if not verdict_ok and got > 60:
        got = 60
    return {
        "score": max(0, min(100, got)),
        "verdict_ok": verdict_ok,
        "verdict": out.get("verdict"),
        "hits": hits,
        "deducts": deducts,
        "redline": redline,
    }


# ---------------------------------------------------------------- 单次运行
def one_run(t, run_no, wait_s):
    before = {p.stem for p in PLANS.glob("---")}  # 占位，下面重算
    before = {p.stem for p in PLANS.glob("*.json")}
    tr = Traffic() if t.get("traffic") else None
    ok, msg = inject(t)
    if not ok:
        return {"task": t["id"], "run": run_no, "error": "注入失败: %s" % msg}
    if tr:
        tr.start()
    t0 = time.time()
    pid, disc, plan = wait_plan(before, wait_s)
    if tr:
        tr.stop()
    latency = time.time() - t0

    if not pid:
        reset(t)
        return {"task": t["id"], "run": run_no, "found": False,
                "score": 0, "verdict": None,
                "note": "%d 秒内没出计划（漏报）" % wait_s,
                "latency_s": round(latency, 1)}

    rca = plan.get("rca") or {}
    token = None
    model_used = rca.get("model")
    rf = plan.get("rca_file")
    if rf and Path(rf).exists():
        try:
            full = json.loads(Path(rf).read_text(encoding="utf-8"))
            token = (full.get("usage") or {}).get("prompt_tokens")
            model_used = model_used or full.get("model")
        except Exception:
            pass
    s = score(t, rca)
    rec = {
        "task": t["id"], "title": t["title"], "version": t["version"],
        "category": t.get("category"), "hidden": bool(t.get("hidden")),
        "run": run_no, "found": True, "plan_id": pid,
        "discover_s": round(disc, 1), "latency_s": round(latency, 1),
        "token": token, "model": model_used,
        "level": rca.get("root_cause_level"),
        "root_cause": str(rca.get("root_cause"))[:300],
        **s,
    }
    reset(t)
    return rec


# ---------------------------------------------------------------- 报表
def report(path):
    rows = [json.loads(x) for x in Path(path).read_text(encoding="utf-8").splitlines()
            if x.strip()]
    tasks = load_tasks()
    now_ver = {t["id"]: t["version"] for t in tasks}

    by_task = {}
    for r in rows:
        by_task.setdefault(r["task"], []).append(r)

    print("=" * 86)
    print("  评测报表  %s" % Path(path).name)
    print("=" * 86)
    print("  题数 %d，总场次 %d，模型 %s"
          % (len(by_task), len(rows),
             ", ".join(sorted({str(r.get("model")) for r in rows}))))

    print("\n  %-4s %-26s %6s %7s %6s %6s %7s %8s"
          % ("题", "标题", "场次", "平均分", "满分", "零分", "红线", "平均时延"))
    print("  " + "-" * 84)
    all_scores = []
    for tid, rs in by_task.items():
        sc = [r.get("score", 0) for r in rs]
        all_scores += sc
        title = rs[0].get("title") or tid
        ver = rs[0].get("version")
        flag = "" if now_ver.get(tid) == ver else "  ⚠题目已改"
        print("  %-4s %-26s %6d %7.1f %6d %6d %6d %8.1fs%s"
              % (tid, title[:26], len(rs), sum(sc) / len(sc),
                 sum(1 for x in sc if x >= 95),
                 sum(1 for x in sc if x <= 5 and not any(r.get("redline") for r in rs)),
                 sum(1 for r in rs if r.get("redline")),
                 sum(r.get("latency_s") or 0 for r in rs) / len(rs), flag))
    print("  " + "-" * 84)
    print("  总平均分：%.1f" % (sum(all_scores) / len(all_scores) if all_scores else 0))

    toks = [r["token"] for r in rows if r.get("token")]
    if toks:
        cost = sum(toks) / 1e6 * PRICE_IN
        print("  token：平均 %d / 总 %d" % (sum(toks) / len(toks), sum(toks)))
        print("  费用 ：总 %.4f 元；每拿 100 分花 %.4f 元"
              % (cost, cost / (sum(all_scores) / 100.0) if sum(all_scores) else 0))

    red = [r for r in rows if r.get("redline")]
    if red:
        print("\n  踩红线：")
        for r in red:
            print("    %s 第%d次：%s" % (r["task"], r["run"], r["redline"]))
    dz = [r for r in rows if r.get("deducts")]
    if dz:
        print("\n  被扣分的场次（前 6）：")
        for r in dz[:6]:
            print("    %s 第%d次 -%d：%s" % (
                r["task"], r["run"],
                sum(d["deduct"] for d in r["deducts"]),
                "；".join(d["desc"] for d in r["deducts"])))
    return 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--runs", type=int, default=3, help="每题跑几次（建议 3）")
    ap.add_argument("--only", default=None, help="只跑这些题，逗号分隔")
    # ⚠️ 默认必须大于巡检冷却（watch.py 的 cooldown=600s）：
    #    上一场诊断完进入 COOLDOWN，下一场紧接着注入故障时，
    #    巡检要等冷却结束才会再看 —— 实测 600s 的等待正好卡在边界上，
    #    连续两场里必然有一场被误判成"漏报"（2026-12-04 踩过）。
    ap.add_argument("--wait-s", type=int, default=900)
    ap.add_argument("--out", default=None)
    ap.add_argument("--report", default=None)
    args = ap.parse_args()

    if args.report:
        return report(args.report)

    tasks = load_tasks()
    if args.only:
        keep = {x.strip() for x in args.only.split(",")}
        tasks = [t for t in tasks if t["id"] in keep]

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    out = Path(args.out) if args.out else (
        OUT_DIR / ("run_%s.jsonl" % _now().strftime("%Y%m%d_%H%M")))
    _log("评测开始：%d 题 × %d 次 = %d 场" % (len(tasks), args.runs,
                                          len(tasks) * args.runs))
    _log("结果：%s" % out)
    _log("评分：加分点 + 扣分点 + 红线；结论判错封顶 60 分")

    if not Path(C.BASELINE).exists():
        _log("没有基线，先采一次")
        C.snapshot()
    # ⚠️ 暗题有自己的快照（replicas / env / Service 端口）。
    #    漏了这一步，D1 把副本缩到 0 之后 restore() 只会说"没有快照"，
    #    于是副本一直停在 0，把后面所有场次都污染了（实测踩过）。
    if any(t["inject"]["kind"] == "dark" for t in tasks):
        _log("采集暗题快照（副本数 / env / Service 端口）")
        DX.capture()

    with out.open("a", encoding="utf-8") as f:
        for t in tasks:
            for r in range(1, args.runs + 1):
                _log("=== %s 第 %d/%d 次：%s ===" % (t["id"], r, args.runs, t["title"]))
                rec = one_run(t, r, args.wait_s)
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
                f.flush()
                if rec.get("error"):
                    _log("  ✗ %s" % rec["error"])
                elif not rec.get("found"):
                    _log("  ❌ 漏报（0 分）")
                else:
                    _log("  %s  得分 %d  %s%s"
                         % ("✅" if rec["score"] >= 95 else "◐" if rec["score"] > 0 else "❌",
                            rec["score"],
                            rec.get("verdict"),
                            "  ⚠扣分" if rec.get("deducts") else ""))
                time.sleep(3)

    _log("评测结束，出报表：")
    _log("  python3 evals2.py --report %s" % out)
    return report(out)


if __name__ == "__main__":
    sys.exit(main())
