#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
AIOps 值班台（只读面板 + 人批动作）

    python3 serve.py --port 8787                 # 只绑本机
    python3 serve.py --bind 0.0.0.0 --token xxx  # 局域网/手机访问（强制令牌）

设计原则：
  · 零第三方依赖（标准库 http.server），客户内网不需要 pip install
  · 只读接口默认开放；**能改变集群的接口必须带令牌**
  · 批准必须打"计划 ID 后 4 位"——网页不能比 CLI 更容易越过闸门
"""
from __future__ import annotations

import argparse
import csv
import io
import json
import os
import re
import secrets
import subprocess
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
SELFHEAL = Path(os.environ.get("AIOPS2_SELFHEAL_DIR") or "/root/aiops2/selfheal")
AGENT = Path(os.environ.get("AIOPS2_AGENT_DIR") or "/root/aiops2/agent")
STREAM = Path("/root/aiops2/state/stream")
TRIGGER = Path(os.environ.get("AIOPS2_TRIGGER_DIR") or "/root/aiops2/07_trigger")
PANEL = HERE / "panel.html"

sys.path.insert(0, str(SELFHEAL))
sys.path.insert(0, str(HERE))
import heal  # noqa: E402
try:
    # ⭐ 直接复用控制台的取数逻辑：面板和 CLI 看到的必须是同一份状态，
    #    否则会出现"网页显示未启动、命令行显示 IDLE"这种自相矛盾。
    import aiops2 as CONSOLE  # noqa: E402
except Exception:                 # 控制台不可用时退化为最小实现
    CONSOLE = None

TOKEN = ""


# ---------------------------------------------------------------- 数据
STATE_FILE = Path("/root/aiops2/07_trigger/state/trigger_state.json")


def status_data():
    d = None
    if CONSOLE is not None:
        try:
            d = CONSOLE._status_data()
        except Exception:
            d = None
    if d is None:
        d = _fallback_status()
    # 巡检状态文件每轮都会被重写 → 它的 mtime 就是"最近一轮巡检发生在几秒前"
    age = None
    try:
        if STATE_FILE.exists():
            age = int(time.time() - STATE_FILE.stat().st_mtime)
    except Exception:
        age = None
    return {"trigger": d.get("trigger") or {},
            "injection": d.get("injection") or {},
            "plans": d.get("plans") or {},
            "notify_channels": d.get("notify_channels") or [],
            "state_age_s": age,
            "server_now": time.strftime("%H:%M:%S")}
def _fallback_status():
    plans = []
    for fp in sorted(heal.PLAN_DIR.glob("*.json"), key=lambda p: p.stat().st_mtime):
        try:
            plans.append(json.loads(fp.read_text(encoding="utf-8")))
        except Exception:
            continue
    by_state = {}
    for p in plans:
        s = p.get("state") or "?"
        by_state[s] = by_state.get(s, 0) + 1
    st = {}
    sf = Path("/root/aiops2/state/trigger_state.json")
    if sf.exists():
        try:
            st = json.loads(sf.read_text(encoding="utf-8"))
        except Exception:
            st = {}
    inj = {}
    try:
        cf = Path("/root/aiops2/agent/inject_state.json")
        if cf.exists():
            raw = json.loads(cf.read_text(encoding="utf-8"))
            for k, v in (raw.items() if isinstance(raw, dict) else []):
                if isinstance(v, dict) and v.get("active"):
                    inj[k] = v
    except Exception:
        pass
    return {
        "trigger": {"state": st.get("state", "未启动"),
                    "ticks": st.get("ticks", 0),
                    "diagnoses": st.get("diagnoses", 0),
                    "since": st.get("since"),
                    "reason": st.get("reason")},
        "injection": inj,
        "plans": {"total": len(plans),
                  "pending": by_state.get("pending", 0),
                  "by_state": by_state},
    }


def plans_data(tail=8, state=None):
    rows = []
    for fp in sorted(heal.PLAN_DIR.glob("*.json"), key=lambda p: p.stat().st_mtime):
        try:
            p = json.loads(fp.read_text(encoding="utf-8"))
        except Exception:
            continue
        if state and p.get("state") != state:
            continue
        a = p.get("action") or {}
        rows.append({
            "plan_id": p.get("plan_id"),
            "state": p.get("state"),
            "verdict": (p.get("rca") or {}).get("verdict"),
            "action": a.get("name"),
            "target": a.get("target"),
            "tier": a.get("tier"),
            "blocked_reason": p.get("blocked_reason"),
            "created_at": p.get("created_at"),
            "expires_at": p.get("expires_at"),
        })
    # ⭐ 只显示"需要你动手的"和"刚有结果的"：
    #    历史 cancelled/expired 一堆堆在上面，等于把待办淹掉（实测第一版就是这样）。
    pending = [r for r in rows if r["state"] == "pending"]
    recent = [r for r in rows
              if r["state"] in ("verified", "executed", "exec_failed",
                                "blocked_precheck", "manual_only")][-3:]
    out = pending + recent
    return {"plans": out, "pending": len(pending), "shown": len(out)}


def stream_data(limit=80):
    if not STREAM.exists():
        return {"file": None, "events": []}
    files = sorted(STREAM.glob("*.jsonl"), key=lambda p: p.stat().st_mtime)
    if not files:
        return {"file": None, "events": []}
    f = files[-1]
    ev = []
    for line in f.read_text(encoding="utf-8").splitlines()[-limit:]:
        try:
            ev.append(json.loads(line))
        except Exception:
            pass
    return {"file": f.name, "events": ev}


def running_state():
    """判断"此刻有没有在诊断"。
    依据是 stream 最后一条事件：done / cancelled 表示结束；
    再配合文件新鲜度，避免昨天跑完的文件被当成"正在跑"。"""
    if not STREAM.exists():
        return {"running": False, "file": None}
    files = sorted(STREAM.glob("*.jsonl"), key=lambda p: p.stat().st_mtime)
    if not files:
        return {"running": False, "file": None}
    f = files[-1]
    age = time.time() - f.stat().st_mtime
    last = {}
    try:
        lines = [l for l in f.read_text(encoding="utf-8").splitlines() if l.strip()]
        if lines:
            last = json.loads(lines[-1])
    except Exception:
        pass
    ev = last.get("event")
    running = age < 120 and ev in ("start", "tool")
    return {"running": running, "file": f.name, "age_s": int(age),
            "last_event": ev}


def incidents_data(n=12):
    f = Path("/root/aiops2/07_trigger/state/incidents.jsonl")
    if not f.exists():
        return {"incidents": []}
    out = []
    for line in f.read_text(encoding="utf-8").splitlines()[-max(n * 2, n):]:
        try:
            out.append(json.loads(line))
        except Exception:
            pass
    return {"incidents": out[-n:]}


AUDIT_FILE = SELFHEAL / "state" / "audit.jsonl"
SYSLOG_SERVICES = ("aiops-watch", "aiops-panel", "aiops-sentinel")
TRACE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def _tools():
    """日志/链路要复用 agent 的工具（同一份 ES 查询逻辑，不另写一套）"""
    sys.path.insert(0, str(AGENT))
    import aiops2_tools  # noqa: E402
    return aiops2_tools


def logs_data(args):
    minutes = max(1, min(int(args.get("minutes") or 30), 1440))
    limit = max(1, min(int(args.get("limit") or 50), 200))
    q = (args.get("q") or "").strip()[:120] or None
    try:
        r = _tools().get_logs(minutes=minutes,
                              event=(args.get("event") or None),
                              level=(args.get("level") or None),
                              trace_id=(args.get("trace_id") or None),
                              limit=limit, q=q)
    except Exception as e:
        return {"error": "%s: %s" % (type(e).__name__, e), "reachable": False}
    if isinstance(r, dict) and r.get("error"):
        return {"error": r["error"], "reachable": False,
                "hint": "ES 可能不可达（cicd01 是否关机？）"}
    r["reachable"] = True
    r["minutes"] = minutes
    return r


def trace_data(tid):
    if not TRACE_ID_RE.match(tid or ""):
        return {"error": "trace_id 不合法（只允许字母数字下划线短横，1-64 位）"}
    try:
        r = _tools().get_trace_detail(tid)
    except Exception as e:
        return {"error": "%s: %s" % (type(e).__name__, e)}
    return r


def audit_data(args):
    """全局审计流水：读 audit.jsonl 尾部，按条件过滤后倒序返回。
    真相源就是 heal.log_event 双写的那个文件（计划内 audit_log + 全局文件）。"""
    limit = max(1, min(int(args.get("limit") or 300), 2000))
    offset = max(0, int(args.get("offset") or 0))
    ev = (args.get("event") or "").strip() or None
    who = (args.get("who") or "").strip() or None
    pid = (args.get("plan_id") or "").strip() or None
    since = (args.get("since") or "").strip() or None
    until = (args.get("until") or "").strip() or None

    if not AUDIT_FILE.exists():
        return {"records": [], "total": 0, "scanned": 0, "truncated": False}
    lines = AUDIT_FILE.read_text(encoding="utf-8", errors="replace").splitlines()
    scanned = min(len(lines), 20000)          # 只读尾部，避免文件很大时拖死
    rows = []
    for line in lines[-scanned:]:
        try:
            r = json.loads(line)
        except Exception:
            continue
        if ev and r.get("event") != ev:
            continue
        if who and (r.get("who") or "") != who:
            continue
        if pid and pid not in str(r.get("plan_id") or ""):
            continue
        ts = str(r.get("ts") or "")
        if since and ts < since:
            continue
        if until and ts > until:
            continue
        rows.append(r)
    rows = list(reversed(rows))                # 新的在上
    page = rows[offset:offset + limit]
    return {"records": page, "matched": len(rows), "scanned": scanned,
            "truncated": len(lines) > scanned,
            "filters": {k: v for k, v in (("event", ev), ("who", who),
                                          ("plan_id", pid), ("since", since),
                                          ("until", until)) if v}}


def audit_csv(args):
    d = audit_data(args)
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["ts", "plan_id", "event", "who", "action", "target",
                "ok", "verdict", "detail"])
    for r in d.get("records", []):
        detail = {k: v for k, v in r.items()
                  if k not in ("ts", "plan_id", "event", "who", "action",
                               "target", "ok", "verdict")}
        w.writerow([r.get("ts"), r.get("plan_id"), r.get("event"),
                    r.get("who", ""), r.get("action", ""), r.get("target", ""),
                    r.get("ok", ""), r.get("verdict", ""),
                    json.dumps(detail, ensure_ascii=False) if detail else ""])
    return buf.getvalue()


def syslog_data(args):
    svc = (args.get("service") or "aiops-watch").strip()
    if svc not in SYSLOG_SERVICES:
        return {"error": "不支持的服务名：%s（只允许 %s）"
                         % (svc, "/".join(SYSLOG_SERVICES))}
    n = max(1, min(int(args.get("lines") or 100), 1000))
    try:
        p = subprocess.run(["journalctl", "-u", svc, "-n", str(n),
                            "--no-pager", "-o", "short-iso"],
                           capture_output=True, text=True, timeout=20)
    except Exception as e:
        return {"error": "%s: %s" % (type(e).__name__, e)}
    if p.returncode != 0 and not (p.stdout or "").strip():
        return {"error": (p.stderr or "journalctl 读取失败").strip()[:300]}
    return {"service": svc, "lines": n,
            "text": (p.stdout or "").strip()}


def meta_data():
    """页头横幅用：ES 是否可达、服务列表、审计条数"""
    es_ok, es_err = None, None
    try:
        import urllib.request

        with urllib.request.urlopen(
                os.environ.get("ES_URL", "http://192.168.2.136:9200")
                + "/_cluster/health", timeout=2) as r:
            es_ok = json.loads(r.read().decode("utf-8")).get("status")
    except Exception as e:
        es_ok, es_err = None, "%s: %s" % (type(e).__name__, e)
    n_audit = 0
    if AUDIT_FILE.exists():
        try:
            with AUDIT_FILE.open("rb") as f:
                n_audit = sum(1 for _ in f)
        except Exception:
            pass
    return {"es": {"reachable": bool(es_ok), "status": es_ok, "error": es_err},
            "audit_records": n_audit,
            "syslog_services": list(SYSLOG_SERVICES),
            "alert_endpoint": "/api/alert（POST，需 X-AIops-Token；兼容 Alertmanager webhook）"}


LOCK_FILE = Path("/root/aiops2/.cluster-lock")
RBAC_DIR = Path("/root/aiops2/09_rbac")
CONFIRM = {
    "inject": "inject", "reset": "reset",
    "fault": "fault", "watch": None,          # watch 的确认词按动作区分
    "test-notify": "test-notify",
}


def _cli(args, timeout=180):
    """跑现有 CLI，返回 {rc, out, err}。页面不另写业务逻辑，一律薄封装。"""
    env = dict(os.environ, AIOPS2_AGENT_DIR=str(AGENT),
               AIOPS2_SELFHEAL_DIR=str(SELFHEAL),
               AIOPS2_KUBECONFIG=os.environ.get(
                   "AIOPS2_KUBECONFIG", "/root/aiops2/kubeconfig-healer"))
    try:
        p = subprocess.run([sys.executable] + [str(a) for a in args],
                           capture_output=True, text=True, timeout=timeout, env=env)
    except subprocess.TimeoutExpired:
        return {"rc": 124, "out": "", "err": "超时（%ss）" % timeout}
    return {"rc": p.returncode, "out": (p.stdout or "").strip(),
            "err": (p.stderr or "").strip()}


def _locked():
    return LOCK_FILE.exists()


def _lock_owner():
    try:
        return LOCK_FILE.read_text(encoding="utf-8").strip()[:200]
    except Exception:
        return ""


def _need(body, word):
    """危险操作确认词：错一个字就拒绝（和后端一样，不靠前端自觉）"""
    if (body or {}).get("confirm", "").strip() != word:
        raise ValueError("这个操作需要输入确认词 %r" % word)


def case_list():
    r = _cli([AGENT / "case.py", "list", "--json"], timeout=60)
    if r["rc"] != 0:
        return {"error": r["err"] or r["out"] or "读取案例失败"}
    try:
        return {"cases": json.loads(r["out"]), "locked": _locked(),
                "lock": _lock_owner()}
    except Exception as e:
        return {"error": "案例清单不是合法 JSON：%s" % e}


def case_status():
    r = _cli([AGENT / "case.py", "status", "--json"], timeout=90)
    if r["rc"] != 0:
        return {"error": r["err"] or r["out"] or "读取现场失败"}
    try:
        d = json.loads(r["out"])
        d["locked"] = _locked()
        return d
    except Exception as e:
        return {"error": "现场数据不是合法 JSON：%s" % e}


def _watch_cfg():
    """从 watch.py 里读巡检参数（不硬编码，避免和实际跑的配置漂移）"""
    f = TRIGGER / "watch.py"
    cfg = {}
    try:
        body = f.read_text(encoding="utf-8")
        for k in ("interval", "wait_before_diag", "cooldown"):
            m = re.search(r'"%s":\s*(\d+)' % k, body)
            if m:
                cfg[k] = int(m.group(1))
    except Exception:
        pass
    return cfg


def watch_state():
    def sh(*a):
        try:
            p = subprocess.run(list(a), capture_output=True, text=True, timeout=15)
            return (p.stdout or "").strip()
        except Exception:
            return ""
    active = sh("systemctl", "is-active", "aiops-watch") or "unknown"
    since = sh("systemctl", "show", "aiops-watch", "--property=ActiveEnterTimestamp",
               "--value")
    tail = sh("journalctl", "-u", "aiops-watch", "-n", "6", "--no-pager",
              "-o", "short-iso")
    return {"active": active, "since": since,
            "tail": tail.splitlines()[-6:], "locked": _locked(),
            "cfg": _watch_cfg()}


def notify_state():
    try:
        sys.path.insert(0, str(TRIGGER))
        import notify as NF
        ch = NF.channels()
        sends = NF.recent_sends(5)
    except Exception as e:
        return {"error": "%s: %s" % (type(e).__name__, e)}
    return {"channels": ch, "recent": sends}


def rbac_state():
    script = RBAC_DIR / "rbac_audit.py"
    if not script.exists():
        return {"error": "找不到 %s" % script}
    env = dict(os.environ)
    env.pop("AIOPS2_KUBECONFIG", None)
    env.pop("KUBECONFIG", None)
    try:
        p = subprocess.run([sys.executable, str(script)], capture_output=True,
                           text=True, timeout=60, env=env)
    except Exception as e:
        return {"error": "%s: %s" % (type(e).__name__, e)}
    return {"ok": p.returncode == 0, "rc": p.returncode,
            "text": ((p.stdout or "") + (p.stderr or "")).strip()[-3000:]}


def dirs_state():
    return {"items": [
        ["控制台", str(HERE)], ["自愈层", str(SELFHEAL)],
        ["触发层", str(TRIGGER)], ["工具层", str(AGENT)],
        ["计划目录", str(heal.PLAN_DIR)], ["审计文件", str(AUDIT_FILE)],
        ["诊断流水", str(STREAM)], ["集群锁", str(LOCK_FILE) + ("（存在）" if _locked() else "（无）")],
    ]}


def plan_detail(pid):
    try:
        return heal.load(pid)
    except Exception as e:
        return {"error": str(e)}


# ---------------------------------------------------------------- 动作
def _run(args, timeout=180):
    p = subprocess.run([sys.executable] + args, capture_output=True, text=True,
                       timeout=timeout,
                       env=dict(os.environ, AIOPS2_SELFHEAL_DIR=str(SELFHEAL)))
    return {"rc": p.returncode, "out": (p.stdout or "").strip(),
            "err": (p.stderr or "").strip()}


def do_approve(pid, code, who, execute=True):
    plan = heal.load(pid)
    st = plan.get("state")
    if st != "pending":
        raise ValueError("只有待批计划能批准（当前 %s）" % st)
    if (code or "").strip()[-4:] != pid[-4:]:
        # ⭐ 与 CLI 同一条闸门：必须打对后 4 位，网页不能更宽松
        raise ValueError("确认码不对：要输入计划 ID 的最后 4 位")
    r = _run([str(SELFHEAL / "heal.py"), "approve", pid, "--who", who or "web", "--yes"])
    if r["rc"] != 0:
        raise ValueError(r["out"] or r["err"] or "批准失败")
    if not execute:
        # 只批准不执行：计划停在 approved，由页面"执行"按钮再跑（与 CLI 两步一致）
        return {"ok": True, "note": "已批准（未执行），可在计划详情里点执行"}
    t = threading.Thread(
        target=lambda: _run([str(SELFHEAL / "heal.py"), "run", pid], timeout=600),
        daemon=True)
    t.start()
    return {"ok": True, "note": "已批准，正在执行并验证"}


def do_cancel(pid, who, why):
    r = _run([str(SELFHEAL / "heal.py"), "cancel", pid, "--who", who or "web",
              "--why", why or "页面操作"])
    if r["rc"] != 0:
        raise ValueError(r["out"] or r["err"] or "取消失败")
    return {"ok": True, "out": r["out"]}


def do_undo(pid):
    r = _run([str(SELFHEAL / "heal.py"), "undo", pid])
    if r["rc"] != 0:
        raise ValueError(r["out"] or r["err"] or "撤销失败")
    new_id = None
    for line in r["out"].splitlines():
        if "计划 ID" in line:
            new_id = line.split(":", 1)[-1].strip()
    return {"ok": True, "plan_id": new_id, "out": r["out"]}


def do_reject(pid, why, who):
    plan = heal.load(pid)
    if plan.get("state") not in ("pending", "approved"):
        raise ValueError("只有待批/已批准的计划能拒绝（当前 %s）" % plan.get("state"))
    r = _cli([SELFHEAL / "heal.py", "reject", pid,
              "--who", who or "web", "--why", why or "人工拒绝"])
    if r["rc"] != 0:
        raise ValueError(r["out"] or r["err"] or "拒绝失败")
    return {"ok": True, "out": r["out"][-400:]}


def do_run(pid):
    plan = heal.load(pid)
    if plan.get("state") != "approved":
        raise ValueError("只有已批准的计划能执行（当前 %s）" % plan.get("state"))
    t = threading.Thread(target=lambda: _cli([SELFHEAL / "heal.py", "run", pid], timeout=900),
                         daemon=True)
    t.start()
    return {"ok": True, "started": True, "note": "已开始执行，页面会自动刷新状态"}


def do_verify(pid):
    plan = heal.load(pid)
    if plan.get("state") not in ("executed", "verified"):
        raise ValueError("只有已执行的计划能验证（当前 %s）" % plan.get("state"))
    t = threading.Thread(target=lambda: _cli([SELFHEAL / "heal.py", "verify", pid],
                                             timeout=600), daemon=True)
    t.start()
    return {"ok": True, "started": True, "note": "稳态验证要等指标窗口（约 145 秒）"}


def do_plan(rca_file):
    if not rca_file:
        files = sorted((AGENT / "logs2").glob("*.json"), key=lambda p: p.stat().st_mtime)
        if not files:
            raise ValueError("没有可用的 RCA 结果，请先诊断")
        rca_file = str(files[-1])
    t0 = time.time()
    r = _cli([SELFHEAL / "heal.py", "plan", "--rca", rca_file], timeout=300)
    # ⭐ heal.cmd_plan 是在子进程里跑的，父进程的 heal.LAST_PLAN_ID 不会更新；
    #    改成扫"这次调用之后新建的计划文件"（踩过：直接读全局拿到 None）。
    pid = heal.LAST_PLAN_ID
    if not pid:
        cand = [p for p in heal.PLAN_DIR.glob("*.json")
                if p.stat().st_mtime >= t0 - 2]
        if cand:
            pid = sorted(cand, key=lambda p: p.stat().st_mtime)[-1].stem
    return {"ok": r["rc"] == 0, "plan_id": pid, "rca_file": rca_file,
            "out": (r["out"] or r["err"])[-600:]}


def do_case_inject(key, body):
    _need(body, "inject")
    if _locked():
        raise ValueError("集群正被别的实验占用（.cluster-lock：%s），先等它结束"
                         % _lock_owner()[:80])
    r = _cli([AGENT / "case.py", "inject", str(key)], timeout=300)
    out = {"ok": r["rc"] == 0, "out": (r["out"] or r["err"])[-500:]}
    if out["ok"] and (body or {}).get("auto_plan", True):
        # ⭐ 注入完立刻诊断并出计划，否则用户要等巡检（30s+150s 确认）才看到待办
        out["diag"] = start_diag_plan(plan=True)
    return out


def do_case_reset(body):
    _need(body, "reset")
    r = _cli([AGENT / "case.py", "reset"], timeout=300)
    return {"ok": r["rc"] == 0, "out": (r["out"] or r["err"])[-500:]}


def do_case_load(n):
    n = max(1, min(int(n or 12), 100))
    r = _cli([AGENT / "case.py", "load", str(n)], timeout=300)
    return {"ok": r["rc"] == 0, "out": (r["out"] or r["err"])[-400:]}


def do_fault(action, body):
    _need(body, "fault")
    if action not in ("on", "off", "load", "state"):
        raise ValueError("fault 只支持 on/off/load/state")
    if action == "on" and _locked():
        raise ValueError("集群正被别的实验占用，先等它结束")
    args = [TRIGGER / "fault.sh", action]
    r = _cli(["bash"] + args, timeout=300)
    return {"ok": r["rc"] == 0, "out": (r["out"] or r["err"])[-500:]}


def do_watch(action, body):
    if action not in ("start", "stop", "restart"):
        raise ValueError("watch 只支持 start/stop/restart")
    word = "%s-watch" % action
    if (body or {}).get("confirm", "").strip() != word:
        raise ValueError("这个操作需要输入确认词 %r" % word)
    try:
        p = subprocess.run(["systemctl", action, "aiops-watch"],
                           capture_output=True, text=True, timeout=30)
    except Exception as e:
        raise ValueError("%s: %s" % (type(e).__name__, e))
    if p.returncode != 0:
        raise ValueError((p.stderr or p.stdout or "systemctl 失败").strip()[:300])
    return {"ok": True, "state": watch_state()}


ALERT_FILE = Path("/root/aiops2/state/alerts.jsonl")


def _norm_alert(body):
    """把两种格式归一：Alertmanager webhook / 手工 {"reason": ...}"""
    body = body or {}
    if isinstance(body.get("alerts"), list) and body["alerts"]:
        firing = [a for a in body["alerts"] if (a.get("status") or "firing") == "firing"]
        if not firing:
            return None                       # 全是 resolved：只记录，不诊断
        a = firing[0]
        labels = a.get("labels") or {}
        ann = a.get("annotations") or {}
        name = labels.get("alertname") or "alert"
        summary = ann.get("summary") or ann.get("description") or ""
        return {"source": "alertmanager",
                "reason": ("%s: %s" % (name, summary)).strip(": "),
                "severity": labels.get("severity") or body.get("status") or "firing",
                "labels": labels, "count": len(firing),
                "starts_at": a.get("startsAt")}
    reason = (body.get("reason") or body.get("summary") or "").strip()
    if not reason:
        return None
    return {"source": body.get("source") or "manual",
            "reason": reason[:300],
            "severity": body.get("severity") or "warning",
            "labels": body.get("labels") or {}, "count": 1,
            "starts_at": body.get("startsAt")}


def do_alert(body):
    """收到告警 → 立刻进诊断（跳过确认期）→ 出计划。
    ⭐ 告警和"巡检看到的疑似"不一样：告警说明已经越过阈值了，
       不需要再等 150 秒确认，直接诊断。"""
    a = _norm_alert(body)
    try:
        ALERT_FILE.parent.mkdir(parents=True, exist_ok=True)
        with ALERT_FILE.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
                                "alert": a,
                                "raw_keys": list((body or {}).keys())},
                               ensure_ascii=False) + "\n")
    except Exception:
        pass
    if a is None:
        return {"ok": True, "accepted": False,
                "note": "没有 firing 的告警（可能都是 resolved），只记录不诊断"}
    return {"ok": True, "accepted": True, "alert": a,
            "diag": start_diag_plan(plan=True)}


def do_probe(n):
    import actions as A
    n = max(1, min(int(n or 5), 30))
    p = A.probe(n)
    return {"ok": True, "probe": p}


# 诊断→出计划的后台状态（页面轮询这个）
_DIAG = {"running": False, "started": 0, "plan_id": None,
         "verdict": None, "state": None, "error": None, "note": None}
_DIAG_LOCK = threading.Lock()


def diag_state():
    with _DIAG_LOCK:
        d = dict(_DIAG)
    if d["running"] and d.get("started"):
        d["elapsed_s"] = int(time.time() - d["started"])
    return d


def _diag_worker(plan=True):
    """跑一次诊断；plan=True 时立刻用结果出计划（这就是"待办"的来源）。
    ⭐ 为什么要有这个：只注入不诊断，用户看不到任何待办；
       巡检那条路径要 30s + 150s 确认，等不起。"""
    with _DIAG_LOCK:
        _DIAG.update(running=True, started=time.time(), plan_id=None,
                     verdict=None, state=None, error=None, note=None)
    try:
        STREAM.mkdir(parents=True, exist_ok=True)
        sp = STREAM / ("%s_autoplan.jsonl" % time.strftime("%Y%m%d_%H%M%S"))
        r = _cli([AGENT / "agent2.py", "--groups", "all", "--stream", str(sp),
                  "--quiet"], timeout=900)
        out = (r.get("out") or "") + "\n" + (r.get("err") or "")
        m = re.search(r"已记录:\s*(\S+)", out)
        if not m:
            with _DIAG_LOCK:
                _DIAG.update(running=False, error="诊断没有产出结果")
            return
        rca_file = m.group(1)
        try:
            verdict = json.loads(Path(rca_file).read_text(encoding="utf-8")).get("verdict")
        except Exception:
            verdict = None
        with _DIAG_LOCK:
            _DIAG["verdict"] = verdict
        if not plan:
            with _DIAG_LOCK:
                _DIAG.update(running=False)
            return
        t0 = time.time()
        pr = _cli([SELFHEAL / "heal.py", "plan", "--rca", rca_file], timeout=600)
        pid = heal.LAST_PLAN_ID
        if not pid:
            cand = [p for p in heal.PLAN_DIR.glob("*.json")
                    if p.stat().st_mtime >= t0 - 2]
            if cand:
                pid = sorted(cand, key=lambda p: p.stat().st_mtime)[-1].stem
        state, note, err = None, None, None
        if pid:
            try:
                state = heal.load(pid).get("state")
            except Exception:
                pass
            if state and state != "pending":
                note = ("这个结论按设计不生成待办（状态 %s）" % state)
        else:
            # 没计划分两种：结论本身不该出计划（未见异常/证据不足），还是真出错
            if verdict in ("未见异常", "未见异常-无流量", "证据不足"):
                note = "结论：%s（按设计不出计划）" % verdict
            else:
                err = (pr.get("out") or pr.get("err") or "没有生成计划")[-200:]
        with _DIAG_LOCK:
            _DIAG.update(running=False, plan_id=pid, state=state, note=note, error=err)
    except Exception as e:
        with _DIAG_LOCK:
            _DIAG.update(running=False, error="%s: %s" % (type(e).__name__, e))


def start_diag_plan(plan=True):
    with _DIAG_LOCK:
        if _DIAG["running"]:
            return {"ok": True, "started": False, "note": "已经有一次诊断在跑"}
    t = threading.Thread(target=_diag_worker, kwargs={"plan": plan}, daemon=True)
    t.start()
    return {"ok": True, "started": True,
            "note": "已开始诊断，约 30~60 秒后出待办"}


def do_diagnose():
    STREAM.mkdir(parents=True, exist_ok=True)
    sp = STREAM / ("%s_web.jsonl" % time.strftime("%Y%m%d_%H%M%S"))
    env = dict(os.environ, AIOPS2_AGENT_DIR=str(AGENT))
    subprocess.Popen([sys.executable, str(AGENT / "agent2.py"), "--groups", "all",
                      "--stream", str(sp), "--cancel-file",
                      str(STREAM / "CANCEL_DIAGNOSIS"), "--quiet"],
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env)
    return {"ok": True, "stream": sp.name}


def do_stop():
    STREAM.mkdir(parents=True, exist_ok=True)
    (STREAM / "CANCEL_DIAGNOSIS").write_text("stop from web\n", encoding="utf-8")
    return {"ok": True}


# ---------------------------------------------------------------- HTTP
WRITE_PATHS = {"/api/approve", "/api/cancel", "/api/undo",
               "/api/diagnose", "/api/stop-diagnosis",
               "/api/reject", "/api/run", "/api/verify", "/api/plan",
               "/api/case/inject", "/api/case/reset", "/api/case/load",
               "/api/fault", "/api/watch", "/api/notify/test", "/api/probe",
               "/api/alert"}


class H(BaseHTTPRequestHandler):
    server_version = "aiops2-panel/2.0"

    def log_message(self, fmt, *a):
        sys.stderr.write("[panel] %s\n" % (fmt % a))

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        raw = body if isinstance(body, bytes) else str(body).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj, ensure_ascii=False, default=str))

    def _authorized(self):
        if not TOKEN:
            return True
        got = (self.headers.get("X-AIops-Token") or "").strip()
        if not got:
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            got = (q.get("t") or [""])[0]
        return got == TOKEN

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        path = u.path
        q = urllib.parse.parse_qs(u.query)
        try:
            if path in ("/", "/index.html"):
                if not PANEL.exists():
                    return self._send(500, "panel.html 缺失", "text/plain; charset=utf-8")
                return self._send(200, PANEL.read_bytes(), "text/html; charset=utf-8")
            if path == "/api/status":
                return self._json(status_data())
            if path == "/api/plans":
                return self._json(plans_data(int((q.get("tail") or ["8"])[0]),
                                             (q.get("state") or [None])[0]))
            if path == "/api/stream":
                return self._json(stream_data())
            if path == "/api/running":
                return self._json(running_state())
            if path == "/api/incidents":
                return self._json(incidents_data(int((q.get("n") or ["12"])[0])))
            if path == "/api/logs":
                return self._json(logs_data({k: (v or [None])[0]
                                             for k, v in q.items()}))
            if path.startswith("/api/trace/"):
                return self._json(trace_data(path.rsplit("/", 1)[-1]))
            if path == "/api/audit":
                return self._json(audit_data({k: (v or [None])[0]
                                              for k, v in q.items()}))
            if path == "/api/audit.csv":
                txt = audit_csv({k: (v or [None])[0] for k, v in q.items()})
                return self._send(
                    200, "\ufeff" + txt, "text/csv; charset=utf-8")
            if path == "/api/syslog":
                return self._json(syslog_data({k: (v or [None])[0]
                                               for k, v in q.items()}))
            if path == "/api/meta":
                m = meta_data()
                m["locked"] = _locked()
                m["lock"] = _lock_owner()
                return self._json(m)
            if path == "/api/cases":
                return self._json(case_list())
            if path == "/api/case/status":
                return self._json(case_status())
            if path == "/api/watch":
                return self._json(watch_state())
            if path == "/api/notify":
                return self._json(notify_state())
            if path == "/api/rbac":
                return self._json(rbac_state())
            if path == "/api/dirs":
                return self._json(dirs_state())
            if path == "/api/diag_state":
                return self._json(diag_state())
            if path.startswith("/api/plan/"):
                return self._json(plan_detail(path.rsplit("/", 1)[-1]))
            if path == "/healthz":
                return self._json({"ok": True})
            return self._send(404, "not found", "text/plain; charset=utf-8")
        except Exception as e:
            return self._json({"error": "%s: %s" % (type(e).__name__, e)}, 500)

    def do_POST(self):
        u = urllib.parse.urlparse(self.path)
        if u.path not in WRITE_PATHS:
            return self._send(404, "not found", "text/plain; charset=utf-8")
        if not self._authorized():
            # 改变集群的接口必须有令牌：默认只绑 127.0.0.1 就是为了这条
            return self._json({"error": "401 需要令牌：请用 ?t=<token> 打开本页"}, 401)
        try:
            n = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(n) or b"{}")
        except Exception:
            body = {}
        try:
            if u.path == "/api/approve":
                return self._json(do_approve(body.get("plan_id"), body.get("code"),
                                             body.get("who"),
                                             body.get("execute", True)))
            if u.path == "/api/cancel":
                return self._json(do_cancel(body.get("plan_id"), body.get("who"),
                                            body.get("why")))
            if u.path == "/api/undo":
                return self._json(do_undo(body.get("plan_id")))
            if u.path == "/api/diagnose":
                # plan=true（默认）→ 诊断完直接出计划，用户立刻能看到待办
                if body.get("plan", True):
                    return self._json(start_diag_plan(plan=True))
                return self._json(do_diagnose())
            if u.path == "/api/stop-diagnosis":
                return self._json(do_stop())
            if u.path == "/api/reject":
                return self._json(do_reject(body.get("plan_id"), body.get("why"),
                                            body.get("who")))
            if u.path == "/api/run":
                return self._json(do_run(body.get("plan_id")))
            if u.path == "/api/verify":
                return self._json(do_verify(body.get("plan_id")))
            if u.path == "/api/plan":
                return self._json(do_plan(body.get("rca_file")))
            if u.path == "/api/case/inject":
                return self._json(do_case_inject(body.get("key"), body))
            if u.path == "/api/case/reset":
                return self._json(do_case_reset(body))
            if u.path == "/api/case/load":
                return self._json(do_case_load(body.get("n")))
            if u.path == "/api/fault":
                return self._json(do_fault(body.get("action"), body))
            if u.path == "/api/watch":
                return self._json(do_watch(body.get("action"), body))
            if u.path == "/api/notify/test":
                if (body.get("confirm") or "").strip() != "test-notify":
                    return self._json({"error": "需要输入确认词 'test-notify'"}, 400)
                try:
                    sys.path.insert(0, str(TRIGGER))
                    import notify as NF
                    rc = NF.cmd_test()
                    return self._json({"ok": True, "rc": rc})
                except Exception as e:
                    return self._json({"error": "%s: %s" % (type(e).__name__, e)}, 500)
            if u.path == "/api/probe":
                return self._json(do_probe(body.get("n")))
            if u.path == "/api/alert":
                return self._json(do_alert(body))
        except ValueError as e:
            return self._json({"error": str(e)}, 400)
        except Exception as e:
            return self._json({"error": "%s: %s" % (type(e).__name__, e)}, 500)


def main():
    global TOKEN
    ap = argparse.ArgumentParser(description="AIOps 值班台")
    ap.add_argument("--port", type=int, default=8787)
    ap.add_argument("--bind", default="127.0.0.1")
    ap.add_argument("--token", default="")
    args = ap.parse_args()

    TOKEN = args.token
    if args.bind not in ("127.0.0.1", "localhost") and not TOKEN:
        TOKEN = secrets.token_hex(16)
        print("⚠ 绑定到 %s，已自动生成访问令牌（重启会换）：\n\n    %s\n\n"
              "  打开：http://<本机IP>:%d/?t=%s\n"
              % (args.bind, TOKEN, args.port, TOKEN))
    srv = ThreadingHTTPServer((args.bind, args.port), H)
    print("值班台已启动：http://%s:%d%s"
          % (args.bind, args.port, ("/?t=" + TOKEN) if TOKEN else ""))
    print("  只读接口：/api/status /api/plans /api/stream")
    print("  动作接口：/api/approve（需后4位确认）/api/cancel /api/undo")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止")


if __name__ == "__main__":
    main()
