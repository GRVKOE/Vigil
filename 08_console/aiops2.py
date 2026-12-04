#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
AIOps 控制台 —— 一个入口，把所有东西收进来

解决的问题（都是实际用起来才发现的）：
  1. 以前要记三条路：触发器在 07_trigger、自愈在 06_selfheal、工具在 04_agent_v2，
     干点什么都要先 cd 过去。现在在任何目录敲 `aiops2 ...` 就行。
  2. 以前审批要背 --yes --who 两个参数。现在逐个问：
        是否批准执行？ [yes/no]: yes
        批准人姓名: 张三
  3. 以前看不到进度：verify 要等 145 秒，屏幕就那么静着。现在有倒计时和分步进度。
  4. 计划 ID 太长不好敲：支持只输后几位（唯一即可）。

子命令：
    aiops2                    进入交互模式（推荐，敲完还能接着敲）
    aiops2 status             一眼看全：触发器状态 / 注入 / 待批计划 / 最近事件
    aiops2 watch              常驻轮询（前台，实时输出）
    aiops2 incidents          最近事件
    aiops2 plans              计划列表
    aiops2 show <ID>          计划详情 + 审计轨迹
    aiops2 approve <ID>       ⛔ 交互式审批（yes/no + 姓名）
    aiops2 reject <ID>        交互式拒绝
    aiops2 run <ID>           执行 + 快速验证（带进度）
    aiops2 verify <ID>        稳态验证（带倒计时）
    aiops2 probe [n]          打几个探针看当前耗时
    aiops2 fault on|off|load  故障开关
    aiops2 dirs               打印各目录/文件位置

⛔ 这个控制台自己不会绕过闸门：approve 必须由人当场回答 yes 并署名。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

# ============================ 路径解析 ============================
# 仓库里是 V2_系统深化/{04_agent_v2,06_selfheal,07_trigger}；
# 部署到机器上可能是 /root/aiops2/{agent,selfheal,07_trigger}。
# 都可以用环境变量覆盖，不覆盖就按仓库布局猜。

HERE = Path(__file__).resolve().parent
ROOT = Path(os.environ.get("AIOPS2_ROOT") or HERE.parent)


def _pick(env_key, candidates):
    v = os.environ.get(env_key)
    if v:
        return Path(v)
    for c in candidates:
        if c.exists():
            return c
    return candidates[0]


SELFHEAL = _pick("AIOPS2_SELFHEAL_DIR",
                 [ROOT / "06_selfheal", ROOT / "selfheal"])
TRIGGER = _pick("AIOPS2_TRIGGER_DIR",
                [ROOT / "07_trigger", ROOT / "trigger"])
AGENT = _pick("AIOPS2_AGENT_DIR",
              [ROOT / "04_agent_v2", ROOT / "agent"])

# 默认走受限身份：应用侧的动作不该拿管理员权限跑（真要看集群时用 AIOPS2_ADMIN=1）
if not os.environ.get("AIOPS2_ADMIN") and not os.environ.get("AIOPS2_KUBECONFIG"):
    _k = Path("/root/aiops2/kubeconfig-healer")
    if _k.exists():
        os.environ["AIOPS2_KUBECONFIG"] = str(_k)

for p in (str(SELFHEAL), str(TRIGGER), str(AGENT)):
    if p not in sys.path:
        sys.path.insert(0, p)

import actions as A          # noqa: E402
import heal                  # noqa: E402

# ============================ 小工具 ============================

C_DIM = "\033[2m"
C_OK = "\033[32m"
C_WARN = "\033[33m"
C_ERR = "\033[31m"
C_HEAD = "\033[36m"
C_OFF = "\033[0m"


def _c(text, color):
    if not sys.stdout.isatty():
        return text
    return color + text + C_OFF


# ============================ 命令行体验（readline） ============================
# ⚠️ 必须显式 import readline，否则 input() 退化成"整行读"：
#    左右键不能移光标、上下键没有历史、Ctrl-A/Ctrl-K 全部失效。
#    CPython 只有在 readline 模块被导入后才会启用行编辑。
HISTORY_FILE = Path.home() / ".aiops2_history"
_COMMANDS = [
    "status", "diagnose", "watch", "plans", "show", "approve", "reject",
    "run", "verify", "probe", "incidents", "fault", "notify", "dirs",
    "help", "exit", "quit",
    "diagnose --plan", "approve --no-follow", "notify log", "notify test",
    "fault state", "plans --tail 20",
]


def _setup_readline():
    """行编辑 + 历史 + Tab 补全（失败就安静降级）"""
    try:
        import readline
    except ImportError:
        return False

    try:
        readline.set_history_length(800)
        if HISTORY_FILE.exists():
            readline.read_history_file(str(HISTORY_FILE))
    except Exception:
        pass

    def _completer(text, state):
        pool = list(_COMMANDS)
        # 计划 ID 也能补全（approve/run/show/verify 之后）
        try:
            pool += [p.get("plan_id", "")[-8:] for p in all_plans()[-30:]]
        except Exception:
            pass
        hits = [x for x in pool if x and x.startswith(text)]
        return hits[state] if state < len(hits) else None

    try:
        readline.set_completer(_completer)
        readline.set_completer_delims(" \t\n")
        readline.parse_and_bind("tab: complete")
        # 一些终端默认没有绑定的常用键
        readline.parse_and_bind("set editing-mode emacs")
    except Exception:
        pass

    import atexit

    def _save():
        try:
            readline.write_history_file(str(HISTORY_FILE))
        except Exception:
            pass

    atexit.register(_save)
    return True


def _ask(prompt):
    """单独抽出来，自检时可以替换掉输入来源"""
    try:
        return input(prompt)
    except EOFError:
        return ""


def _hr(char="─", n=66):
    print(_c(char * n, C_DIM))


def _title(text):
    print()
    print(_c("== " + text + " ==", C_HEAD))


def now_str():
    return datetime.now().strftime("%H:%M:%S")


def trigger_state():
    f = TRIGGER / "state" / "trigger_state.json"
    if not f.exists():
        return {}
    try:
        return json.loads(f.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {}


def incidents(n=5):
    f = TRIGGER / "state" / "incidents.jsonl"
    if not f.exists():
        return []
    lines = f.read_text(encoding="utf-8").splitlines()[-n:]
    out = []
    for ln in lines:
        try:
            out.append(json.loads(ln))
        except json.JSONDecodeError:
            continue
    return out


def all_plans():
    d = heal.PLAN_DIR
    if not d.exists():
        return []
    plans = []
    for fp in sorted(d.glob("*.json")):
        try:
            plans.append(json.loads(fp.read_text(encoding="utf-8")))
        except json.JSONDecodeError:
            continue
    return plans


def resolve(pid, plans=None):
    """
    ID 支持简写：给后 4 位、前 4 位或中间任意一段，只要能唯一匹配。
    匹配不到或匹配到多个都报出来，不猜。
    """
    plans = plans if plans is not None else all_plans()
    exact = [p for p in plans if p.get("plan_id") == pid]
    if exact:
        return exact[0]["plan_id"]
    key = pid.strip().lower()
    hits = [p for p in plans if key in (p.get("plan_id") or "").lower()]
    if len(hits) == 1:
        return hits[0]["plan_id"]
    if not hits:
        raise SystemExit("找不到计划 %r。用 aiops2 plans 看看有哪些。" % pid)
    raise SystemExit("%r 匹配到 %d 个计划，请多给几位：%s"
                     % (pid, len(hits), ", ".join(p["plan_id"] for p in hits[:5])))


def step(msg):
    print("  %s %s" % (_c("▶", C_HEAD), msg), flush=True)


def done(msg):
    print("  %s %s" % (_c("✓", C_OK), msg), flush=True)


def bad(msg):
    print("  %s %s" % (_c("✗", C_ERR), msg), flush=True)


def plan_card(p, full_id=True):
    a = p.get("action") or {}
    g = p.get("gate") or {}
    r = p.get("rca") or {}
    print("  计划 ID   : %s" % (p.get("plan_id") if full_id
                             else (p.get("plan_id") or "")[-8:]))
    print("  状态      : %s" % _state_color(p.get("state")))
    print("  结论      : %s / %s" % (r.get("verdict"), r.get("root_cause_level")))
    if a:
        print("  动作      : %s → deployment/%s（风险 %s，%s）" % (
            a.get("name"), a.get("target"), a.get("risk"), a.get("reversible")))
        print("  动作依据  : %s" % a.get("precheck_detail"))
    print("  证据源    : %s（机制%s）" % (
        ", ".join(g.get("sources_used") or []) or "-",
        "已验证" if g.get("mechanism_verified") else "未验证"))
    if r.get("root_cause"):
        print("  根本原因  : %s" % r["root_cause"])
    if p.get("blocked_reason"):
        print("  不可批准  : %s" % p["blocked_reason"])
    ap = p.get("approval") or {}
    if ap.get("who"):
        print("  批准人    : %s 于 %s%s" % (
            ap["who"], ap.get("at"),
            "（拒绝）" if p.get("state") == "rejected" else ""))
    print("  有效期    : %s" % p.get("expires_at"))


def _state_color(s):
    if s == "pending":
        return _c(s, C_WARN)
    if s in ("approved",):
        return _c(s, C_HEAD)
    if s in ("verified",):
        return _c(s, C_OK)
    if s in ("rejected", "exec_failed"):
        return _c(s, C_ERR)
    return s or "-"


# ============================ 各子命令 ============================

def _status_data():
    """status 的结构化数据 —— JSON 输出与文字输出共用这一份"""
    heal.expire_stale()
    st = trigger_state()
    inj = {}
    try:
        for app in A.ROLES:
            act = A.injection_active(A.inject_state(app))
            if act:
                inj[app] = act
    except Exception:
        pass
    plans = all_plans()
    by_state = {}
    for p in plans:
        s = p.get("state") or "?"
        by_state[s] = by_state.get(s, 0) + 1
    ch = []
    try:
        import notify as _NF
        ch = _NF.channels()
    except Exception:
        pass
    return {
        "trigger": {
            "state": st.get("state", "未启动"),
            "since": st.get("since"),
            "reason": st.get("reason"),
            "cooldown_until": st.get("cooldown_until"),
            "ticks": st.get("ticks", 0),
            "diagnoses": st.get("diagnoses", 0),
        },
        "injection": inj,
        "notify_channels": ch,
        "plans": {
            "total": len(plans),
            "pending": by_state.get("pending", 0),
            "by_state": by_state,
        },
        "pending_plans": [
            {
                "plan_id": p.get("plan_id"),
                "verdict": (p.get("rca") or {}).get("verdict"),
                "action": (p.get("action") or {}).get("name"),
                "target": (p.get("action") or {}).get("target"),
                "tier": (p.get("action") or {}).get("tier"),
                "expires_at": p.get("expires_at"),
            }
            for p in plans if p.get("state") == "pending"
        ],
        "recent_incidents": incidents(3),
    }


def cmd_status(args):
    if getattr(args, "json", False):
        print(json.dumps(_status_data(), ensure_ascii=False, indent=2))
        return 0
    # 先清过期：status 是"我该干什么"的入口，不能把过期计划算成待办
    heal.expire_stale()
    st = trigger_state()
    _title("运行状态")
    s = st.get("state", "未启动")
    line = "  触发器    : %s" % _state_color(s)
    if s == "SUSPECT" and st.get("since"):
        left = 150 - (datetime.now() - datetime.fromisoformat(st["since"])).total_seconds()
        line += "（确认期还剩 %d 秒，原因 %s）" % (max(0, int(left)), st.get("reason"))
    if s == "COOLDOWN" and st.get("cooldown_until"):
        left = (datetime.fromisoformat(st["cooldown_until"]) - datetime.now()).total_seconds()
        line += "（冷却还剩 %d 秒）" % max(0, int(left))
    print(line)
    print("  累计轮次  : %s 轮，诊断 %s 次" % (st.get("ticks", 0), st.get("diagnoses", 0)))

    try:
        inj = {}
        for app in A.ROLES:
            act = A.injection_active(A.inject_state(app))
            if act:
                inj[app] = act
        print("  当前注入  : %s" % (
            json.dumps(inj, ensure_ascii=False) if inj else _c("无（环境干净）", C_OK)))
    except Exception as e:
        print("  当前注入  : 查询失败 %s" % e)

    plans = all_plans()
    pending = [p for p in plans if p.get("state") == "pending"]
    try:
        import notify as _NF
        _ch = _NF.channels()
        print("  通知渠道  : %s" % (", ".join(_ch) if _ch
                                 else _c("未配置（只落日志）", C_WARN)))
    except Exception:
        pass
    print("  计划总数  : %d 个，其中待批 %s" % (
        len(plans),
        _c(str(len(pending)), C_WARN) if pending else "0"))

    if pending:
        _title("⛔ 有 %d 个计划等你批准" % len(pending))
        for p in pending:
            plan_card(p, full_id=False)
            print("  %s" % _c("   批准：aiops2 approve %s" % p["plan_id"][-8:], C_WARN))
            _hr()

    incs = incidents(3)
    if incs:
        _title("最近事件")
        for r in incs:
            d = r.get("diagnosis") or {}
            if r.get("kind") == "transient":
                print("  %s 瞬时故障  %s（确认期内自行恢复，未唤醒模型）"
                      % (r.get("ts"), r.get("reason")))
            else:
                print("  %s 已诊断    %s / %s  计划=%s" % (
                    r.get("ts"), d.get("verdict"), d.get("level"),
                    (d.get("plan_id") or "-")[-8:]))
    print()


def cmd_watch(args):
    py = sys.executable
    cmd = [py, str(TRIGGER / "watch.py")]
    if args.once:
        cmd.append("--once")
    if args.interval:
        cmd += ["--interval", str(args.interval)]
    print(_c("常驻轮询启动（Ctrl-C 退出）。正常时只查 3 个指标，0 token。", C_DIM))
    return subprocess.call(cmd, env=dict(os.environ,
                                         AIOPS2_AGENT_DIR=str(AGENT),
                                         AIOPS2_SELFHEAL_DIR=str(SELFHEAL)))


def _notify():
    """通知层是可选依赖：不在、或渠道没配，都不该影响控制台主流程"""
    try:
        sys.path.insert(0, str(TRIGGER))
        import notify as N
        return N
    except Exception:
        return None


def _show_recent_sends(n=8):
    """最近推送台账：发没发、渠道结果、消息 ID"""
    N = _notify()
    if N is None or not hasattr(N, "recent_sends"):
        return
    rows = N.recent_sends(n)
    if not rows:
        print("  还没有推送记录。")
        return
    print("  %-19s %-34s %s" % ("时间", "标题", "结果"))
    _hr()
    for r in rows:
        res = ", ".join(
            "%s=%s%s" % (x.get("channel"),
                         "ok" if x.get("ok") else "失败",
                         ("(%s)" % x.get("detail"))[:36] if not x.get("ok") else "")
            for x in (r.get("results") or []))
        print("  %-19s %-34s %s" % (r.get("ts"), (r.get("title") or "")[:34], res))


def _push_plan(plan_id, force=False):
    """把某个计划推给已配置的渠道（微信）。失败只提示，不中断"""
    N = _notify()
    if N is None:
        return
    try:
        plan = heal.load(plan_id)
        sent, res = N.notify_plan(plan, force=force)
        if not sent:
            return
        txt = ", ".join("%s=%s" % (r.get("channel"),
                                   "ok" if r.get("ok") else (r.get("detail") or "失败"))
                        for r in res)
        print(_c("  📨 已推送：%s" % txt, C_DIM))
    except Exception as e:
        print(_c("  ⚠ 推送失败（不影响流程）：%s: %s" % (type(e).__name__, e), C_DIM))


def _push_text(title, body, key=None):
    """key 用于去重：同一计划同一结论只推一次（否则批准流程会推两遍）"""
    N = _notify()
    if N is None:
        return
    try:
        if key:
            sent, res = N.notify_text(title, body, key=key)
            if not sent:
                return
        else:
            res = N.send(title, body)
        txt = ", ".join("%s=%s" % (r.get("channel"),
                                   "ok" if r.get("ok") else (r.get("detail") or "失败"))
                        for r in res)
        print(_c("  📨 已推送：%s" % txt, C_DIM))
    except Exception as e:
        print(_c("  ⚠ 推送失败（不影响流程）：%s: %s" % (type(e).__name__, e), C_DIM))


def cmd_diagnose(args):
    """立刻诊断一次（不用等巡检），可选顺手出计划"""
    as_json = getattr(args, "json", False)
    # ⭐ --json 时 stdout 只能有 JSON：进度提示会污染管道，一律不打
    if not as_json:
        _title("现场诊断（11 个工具：指标 / 日志 / 链路 / 事件 / 拓扑）")
        step("诊断中（约 15~40 秒）…")
    cmd = [sys.executable, str(AGENT / "agent2.py"),
           "--groups", "all", "--tag", "console"]
    if as_json:
        cmd.append("--quiet")
    # ⭐ 中间态可见：agent2 会把每一步写进 stream 文件，这里边跑边读
    STREAM.mkdir(parents=True, exist_ok=True)
    stream_path = STREAM / ("%s_diag.jsonl" % datetime.now().strftime("%Y%m%d_%H%M%S"))
    cancel_path = STREAM / "CANCEL_DIAGNOSIS"
    if cancel_path.exists():
        cancel_path.unlink()          # 上一轮的残留不能影响这一轮
    cmd += ["--stream", str(stream_path), "--cancel-file", str(cancel_path)]

    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, bufsize=1,
                            env=dict(os.environ, AIOPS2_AGENT_DIR=str(AGENT)))
    seen = 0
    interrupted = False
    try:
        while proc.poll() is None:
            if stream_path.exists():
                rows = stream_path.read_text(encoding="utf-8").splitlines()
                for row in rows[seen:]:
                    seen += 1
                    try:
                        ev = json.loads(row)
                    except Exception:
                        continue
                    if as_json:
                        continue
                    if ev.get("event") == "tool":
                        mark = "✓" if ev.get("ok") else "✗"
                        print("    %s %-18s %s" % (
                            mark, ev.get("tool"), str(ev.get("brief") or "")[:70]),
                            flush=True)
            time.sleep(0.4)
    except KeyboardInterrupt:
        interrupted = True
        cancel_path.write_text("cancelled by user\n", encoding="utf-8")
        print("\n  ⏹ 已请求中断，正在等它收尾…", flush=True)
        try:
            proc.wait(timeout=20)
        except subprocess.TimeoutExpired:
            proc.kill()
    out = (proc.stdout.read() if proc.stdout else "") or ""
    if cancel_path.exists():
        cancel_path.unlink()
    out = out or ""
    if interrupted:
        # 人主动叫停：这不是"诊断失败"，要如实说清
        if as_json:
            print(json.dumps({"cancelled": True,
                              "reason": "诊断被人主动中断"}, ensure_ascii=False))
        else:
            print("  ⏹ 诊断已中断（未产出结论）")
        return 130
    m = re.search(r"已记录:\s*(\S+)", out)
    if not m:
        bad("诊断没有产出结果：")
        print(out[-1200:])
        return 1
    rca_path = m.group(1)
    with open(rca_path, encoding="utf-8") as f:
        rca = json.load(f)
    ck = rca.get("checks") or {}

    if ck.get("cancelled") or rca.get("cancelled"):
        # ⭐ 人主动叫停 ≠ 诊断失败 ≠ 有结论：三种结果必须分开说
        if as_json:
            print(json.dumps({"cancelled": True,
                              "reason": rca.get("direct_cause"),
                              "tools_done": ck.get("tool_call_count"),
                              "rca_file": rca_path}, ensure_ascii=False))
        else:
            print("  ⏹ 诊断被人主动中断：%s" % rca.get("direct_cause"))
            print("     已完成的工具调用：%s 次（过程见 aiops2 stream）"
                  % ck.get("tool_call_count"))
        return 130

    if as_json:
        # 结构化输出：给程序 / agent 用。stdout 只有这一份 JSON。
        payload = {
            "verdict": rca.get("verdict"),
            "level": rca.get("root_cause_level"),
            "direct_cause": rca.get("direct_cause"),
            "root_cause": rca.get("root_cause"),
            "cause_evidence": rca.get("cause_evidence") or [],
            "missing_evidence": rca.get("missing_evidence") or [],
            "next_action": rca.get("next_action"),
            "sources_used": ck.get("sources_used") or [],
            "mechanism_verified": ck.get("mechanism_verified"),
            "overclaim": ck.get("overclaim"),
            "tool_call_count": ck.get("tool_call_count"),
            "truncation_dropped": ck.get("truncation_dropped"),
            "model": rca.get("model"),
            "usage": rca.get("usage"),
            "elapsed_s": rca.get("elapsed_s"),
            "rca_file": rca_path,
        }
        if getattr(args, "plan", False):
            # 出计划的打印也要收起来，不然又污染 stdout
            import contextlib
            import io
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = heal.cmd_plan(argparse.Namespace(rca=rca_path))
            payload["plan_id"] = heal.LAST_PLAN_ID
            payload["plan_rc"] = rc
            tail = [l for l in buf.getvalue().splitlines() if l.strip()][-4:]
            payload["plan_output_tail"] = tail
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    print()
    done("诊断完成")
    print("  结论      : %s（%s）" % (rca.get("verdict"),
                                rca.get("root_cause_level") or "-"))
    print("  直接原因  : %s" % (rca.get("direct_cause") or "-"))
    print("  根本原因  : %s" % (rca.get("root_cause") or "null（证据不足就不编）"))
    used = ", ".join(ck.get("sources_used") or []) or "-"
    print("  证据源    : %s   %s" % (used,
          "机制已验证" if ck.get("mechanism_verified") else "机制未验证"))
    print("  工具调用  : %s 次" % ck.get("tool_call_count"))
    for e in (rca.get("cause_evidence") or [])[:5]:
        print("    · %s" % str(e)[:130])
    if rca.get("missing_evidence"):
        print("  缺证据    :")
        for x in (rca.get("missing_evidence") or [])[:4]:
            print("    - %s" % str(x)[:130])
    if rca.get("next_action"):
        print("  建议动作  : %s" % str(rca["next_action"])[:160])
    print("  记录      : %s" % rca_path)

    if getattr(args, "plan", False):
        print()
        rc = heal.cmd_plan(argparse.Namespace(rca=rca_path))
        # 手动出的计划也要推送 —— 否则人不在终端前就不知道有东西要批
        if rc == 0 and heal.LAST_PLAN_ID:
            _push_plan(heal.LAST_PLAN_ID)
        return rc
    return 0


def plan_time(p):
    """计划的时间戳：优先 created_at，退而求其次从 plan_id 里解出来"""
    v = p.get("created_at")
    if v:
        try:
            return datetime.fromisoformat(v).strftime("%m-%d %H:%M")
        except ValueError:
            pass
    m = re.match(r"(\d{4})(\d{2})(\d{2})_(\d{2})(\d{2})", p.get("plan_id") or "")
    if m:
        return "%s-%s %s:%s" % (m.group(2), m.group(3), m.group(4), m.group(5))
    return "-"


def cmd_plans(args):
    heal.expire_stale()
    plans = all_plans()
    if getattr(args, "json", False):
        want = getattr(args, "state", None)
        rows = [p for p in plans if (not want or p.get("state") == want)]
        rows = rows[-args.tail:]
        print(json.dumps({
            "count": len(rows),
            "filter_state": want,
            "plans": [{
                "plan_id": p.get("plan_id"),
                "created_at": p.get("created_at"),
                "state": p.get("state"),
                "verdict": (p.get("rca") or {}).get("verdict"),
                "level": (p.get("rca") or {}).get("root_cause_level"),
                "action": (p.get("action") or {}).get("name"),
                "target": (p.get("action") or {}).get("target"),
                "tier": (p.get("action") or {}).get("tier"),
                "approver": (p.get("approval") or {}).get("who"),
                "expires_at": p.get("expires_at"),
                "blocked_reason": p.get("blocked_reason"),
            } for p in rows],
        }, ensure_ascii=False, indent=2))
        return 0
    want = getattr(args, "state", None)
    if want:
        plans = [p for p in plans if p.get("state") == want]
    if not plans:
        print("没有%s计划。" % ("（状态=%s 的）" % want if want else ""))
        return 0
    _title("计划（共 %d 个，显示最近 %d）" % (len(plans), args.tail))
    print("  %-12s %-9s %-23s %-13s %-9s %s" % (
        "时间", "短 ID", "状态", "动作", "结论", "目标"))
    _hr()
    for p in plans[-args.tail:]:
        a = p.get("action") or {}
        ap = p.get("approval") or {}
        tail = ""
        if ap.get("who"):
            tail = "  ← %s" % ap["who"]
        print("  %-12s %-9s %-23s %-13s %-9s %s%s" % (
            plan_time(p),
            (p.get("plan_id") or "")[-8:],
            p.get("state"),
            a.get("name") or "-",
            (p.get("rca") or {}).get("verdict") or "-",
            a.get("target") or "-",
            tail))
    print()
    return 0


def cmd_show(args):
    pid = resolve(args.plan_id)
    p = heal.load(pid)
    if getattr(args, "json", False):
        print(json.dumps(p, ensure_ascii=False, indent=2, default=str))
        return 0
    _title("计划详情")
    plan_card(p)
    _title("审计轨迹")
    for e in p.get("audit_log") or []:
        extra = {k: v for k, v in e.items() if k not in ("ts", "event")}
        print("  %s  %-18s %s" % (e.get("ts"), e.get("event"),
                                  json.dumps(extra, ensure_ascii=False)[:110]
                                  if extra else ""))
    v = p.get("verification") or {}
    for phase in ("fast", "steady"):
        if v.get(phase):
            print("  %s 验证(%s) %s  %s" % (
                _c("·", C_DIM), phase, v[phase].get("verdict"),
                json.dumps(v[phase].get("checks"), ensure_ascii=False)))
    print()
    return 0


def cmd_approve(args):
    pid = resolve(args.plan_id)
    p = heal.load(pid)
    _title("⛔ 待批计划")
    plan_card(p)

    if p.get("state") != "pending":
        bad("当前状态是 %r，只有 pending 才能批。" % p.get("state"))
        if p.get("blocked_reason"):
            print("     原因：%s" % p["blocked_reason"])
        return 1

    exp = p.get("expires_at")
    if exp and datetime.now() > datetime.fromisoformat(exp):
        bad("计划已于 %s 过期。现场可能已经变了，请重新诊断。" % exp)
        return 1

    print()
    ans = _ask("  是否批准执行？ [yes/no]: ").strip().lower()
    if ans not in ("yes", "y", "是"):
        print("  已取消（未改动任何状态）。要正式拒绝请用：aiops2 reject %s"
              % pid[-8:])
        return 0
    who = _ask("  批准人姓名: ").strip()
    if not who:
        bad("必须写批准人（审计要留痕）。已取消。")
        return 1

    # 中风险动作要"打字确认"，防止手滑：不能只回一个 yes
    tier = (p.get("action") or {}).get("tier") or 1
    if tier >= 2:
        need = pid[-4:]
        got = _ask("  ⚠ 这是中风险动作（tier %d），请输入计划后 4 位 %s 确认: "
                   % (tier, need)).strip()
        if got != need:
            bad("确认串不对（需要原样输入 %s）。已取消，未改动任何状态。" % need)
            return 1

    step("写入批准记录 …")
    rc = heal.cmd_approve(argparse.Namespace(plan_id=pid, who=who, yes=True))
    if rc != 0:
        return rc
    done("已批准")

    if getattr(args, "no_follow", False):
        print()
        print("  已停止（--no-follow）。要继续执行：aiops2 run %s" % pid[-8:])
        return 0

    # ⭐ 批准之后不再要人敲任何东西：自动执行 → 等窗口 → 验证 → 出结果卡
    print()
    print(_c("已批准，接下来全自动，你只需要看过程。", C_HEAD))
    t0 = time.time()
    rc = _do_run(pid)
    if rc == 0:
        rc = _do_verify(pid)
    _result_card(pid, time.time() - t0)
    return rc


def cmd_reject(args):
    pid = resolve(args.plan_id)
    p = heal.load(pid)
    _title("拒绝计划")
    plan_card(p)
    why = _ask("  拒绝原因（会记进审计）: ").strip() or "人工拒绝"
    who = _ask("  你的名字: ").strip() or "unknown"
    heal.cmd_reject(argparse.Namespace(plan_id=pid, why=why, who=who))
    done("已拒绝并留痕")
    return 0


def _do_run(pid):
    p = heal.load(pid)
    if p.get("state") != "approved":
        bad("当前状态是 %r，必须是 approved 才能执行。" % p.get("state"))
        print("     %s" % _c("未批准就执行 = 硬闸门失效。先 aiops2 approve %s"
                            % pid[-8:], C_DIM))
        return 1
    _title("执行")
    plan_card(p)
    print()
    step("开始执行，预计 15 秒 …")
    t0 = time.time()
    rc = heal.cmd_run(argparse.Namespace(plan_id=pid))
    print()
    if rc == 0:
        done("执行流程结束（用时 %.1f 秒）" % (time.time() - t0))
    else:
        bad("执行失败，详见上面的输出。")
    print()
    return rc


def cmd_run(args):
    pid = resolve(args.plan_id)
    t0 = time.time()
    rc = _do_run(pid)
    if rc == 0 and not getattr(args, "no_follow", False):
        rc = _do_verify(pid)
    _result_card(pid, time.time() - t0)
    return rc


def _do_verify(pid):
    p = heal.load(pid)
    if p.get("state") not in ("executed", "verified"):
        bad("还没执行过（state=%r），没有可验证的动作。" % p.get("state"))
        return 1

    _title("稳态验证")
    ex = (p.get("execution") or {}).get("at")
    wait = 0
    if ex:
        elapsed = (datetime.now() - datetime.fromisoformat(ex)).total_seconds()
        # 夹到 [0, STEADY_WAIT_S]：万一 execution.at 落在未来（时钟漂移/手改文件），
        # 倒计时不能被算成几小时
        wait = max(0, min(int(heal.STEADY_WAIT_S - elapsed),
                          int(heal.STEADY_WAIT_S)))
    if wait > 0:
        print("  指标窗口是 2 分钟，需要等它滚过去。")
        for left in range(wait, 0, -1):
            bar_len = 30
            filled = int(bar_len * (wait - left) / max(wait, 1))
            bar = "█" * filled + "░" * (bar_len - filled)
            sys.stdout.write("\r  等待中 %s %3d 秒 " % (bar, left))
            sys.stdout.flush()
            time.sleep(1)
        sys.stdout.write("\r" + " " * 60 + "\r")
        done("窗口已滚过")
    else:
        done("窗口早已滚过，直接验证")

    step("重打探针 + 采指标 …")
    rc = heal.cmd_verify(argparse.Namespace(plan_id=pid, no_wait=True))
    p2 = heal.load(pid)
    v = ((p2.get("verification") or {}).get("steady") or {})
    print()
    if v.get("verdict") == "recovered":
        done("整体结论：已恢复（recovered）")
    elif v.get("verdict"):
        bad("整体结论：%s —— 不自动重试，交人判断" % v["verdict"])
    # 结果也推一条：人批准完就离开终端了，结果得能到手机上
    act = (p2.get("action") or {}).get("name")
    _push_text("Aiops2 · 处置结果：%s" % (v.get("verdict") or "未知"),
               "动作：%s → %s\n计划：%s\n结论：%s" % (
                   act, (p2.get("action") or {}).get("target"), pid,
                   v.get("verdict")),
               key="verify:%s:%s" % (pid, v.get("verdict")))
    print("  %s" % _c("审计：aiops2 show %s" % pid[-8:], C_DIM))
    print()
    return rc


def cmd_verify(args):
    pid = resolve(args.plan_id)
    t0 = time.time()
    rc = _do_verify(pid)
    _result_card(pid, time.time() - t0)
    return rc


def _verdict_color(v):
    if v == "recovered":
        return _c("recovered", C_OK)
    if v == "recovered_with_noise":
        return _c("recovered_with_noise", C_WARN)
    if v == "partial":
        return _c("partial", C_WARN)
    if v == "failed":
        return _c("failed", C_ERR)
    return v or "-"


def _result_card(pid, elapsed):
    """一次闭环结束后的结果卡：过程已经滚过去了，这里只给结论和数字"""
    p = heal.load(pid)
    v = p.get("verification") or {}
    fast, steady = v.get("fast") or {}, v.get("steady") or {}
    ex = p.get("execution") or {}
    before = (ex.get("before") or {}).get("metrics") or {}
    after = steady.get("after") or {}
    a = p.get("action") or {}

    def _v(x):
        return "-" if x is None else x

    _title("结果")
    print("  计划      %s" % pid)
    print("  动作      %s → deployment/%s" % (a.get("name"), a.get("target")))
    print("  修复前    p99=%sms  err=%s" % (
        _v(before.get("p99_ms")), _v(before.get("error_rate_5xx"))))
    print("  修复后    p99=%sms  探针中位=%sms" % (
        _v(after.get("p99_ms")), _v(after.get("probe_p50_ms"))))
    print("  快速验证  %s" % _verdict_color(fast.get("verdict")))
    print("  稳态验证  %s" % _verdict_color(steady.get("verdict")))
    print("  总用时    %.0f 秒" % elapsed)
    print("  审计      aiops2 show %s" % pid[-8:])
    print()
    _push_text("Aiops2 · 验证结果：%s" % (steady.get("verdict") or "未知"),
               "计划：%s\n快速：%s\n稳态：%s" % (
                   pid, fast.get("verdict"), steady.get("verdict")),
               key="verify:%s:%s" % (pid, steady.get("verdict")))
    if steady.get("verdict") == "recovered":
        done("闭环完成：注入已清除、指标回落、机制验证通过")
    elif steady.get("verdict") == "recovered_with_noise":
        done("注入已清除、机制验证通过")
        print("  %s" % _c("但端到端仍有环境噪声：%s" % (steady.get("note") or "见详情"),
                          C_WARN))
    elif steady.get("verdict"):
        bad("未完全恢复（%s）。已停止，不自动重试，交人判断。" % steady["verdict"])
    return 0


def cmd_probe(args):
    p = A.probe(args.n)
    if getattr(args, "json", False):
        print(json.dumps(p, ensure_ascii=False, indent=2, default=str))
        return 0
    _title("探针（%d 个）" % p["n"])
    print("  逐条耗时: %s ms" % p["durations_ms"])
    print("  中位数  : %s ms" % p["p50_ms"])
    print("  最慢    : %s ms" % p["max_ms"])
    print("  状态码  : %s" % p["codes"])
    print()
    return 0


def cmd_incidents(args):
    incs = incidents(args.n)
    if getattr(args, "json", False):
        print(json.dumps({"count": len(incs), "incidents": incs},
                         ensure_ascii=False, indent=2, default=str))
        return 0
    if not incs:
        print("还没有事件记录。")
        return 0
    _title("最近 %d 条事件" % len(incs))
    for r in incs:
        if r.get("kind") == "transient":
            print("  %s  瞬时故障  %s" % (r.get("ts"), r.get("reason")))
        else:
            d = r.get("diagnosis") or {}
            print("  %s  已诊断    %s / %s / %s token / %ss" % (
                r.get("ts"), d.get("verdict"), d.get("level"),
                d.get("tokens"), d.get("elapsed_s")))
            if d.get("plan_id"):
                print("            计划 %s 状态=%s" % (
                    d["plan_id"][-8:], d.get("plan_state")))
    print()
    return 0


def cmd_fault(args):
    script = TRIGGER / "fault.sh"
    return subprocess.call(["bash", str(script)] + args.rest)


def cmd_notify(args):
    try:
        import notify as NF
    except Exception as e:
        bad("通知层不可用：%s" % e)
        return 1
    rest = list(getattr(args, "rest", None) or [])
    sub = rest[0] if rest else "status"
    if sub == "status":
        return NF.cmd_status()
    if sub == "test":
        return NF.cmd_test()
    if sub == "log":
        _title("最近推送台账（含接口返回）")
        _show_recent_sends(10)
        return 0
    if sub == "plan" and len(rest) > 1:
        pid = resolve(rest[1])
        plan = heal.load(pid)
        sent, res = NF.notify_plan(plan, force=True)
        for r in res:
            print("  [%s] %-6s %s" % ("OK" if r.get("ok") else "FAIL",
                                      r.get("channel"), r.get("detail")))
        return 0
    print("用法: aiops2 notify [status|test|log|plan <ID>]")
    return 1


def cmd_dirs(_args):
    _title("目录与文件")
    items = [
        ("控制台", HERE),
        ("自愈层", SELFHEAL),
        ("触发层", TRIGGER),
        ("工具层", AGENT),
        ("计划目录", heal.PLAN_DIR),
        ("审计文件", heal.AUDIT_FILE),
        ("触发器状态", TRIGGER / "state" / "trigger_state.json"),
        ("事件记录", TRIGGER / "state" / "incidents.jsonl"),
        ("诊断结果", TRIGGER / "state" / "rca"),
    ]
    for name, p in items:
        print("  %-10s %s" % (name, p))
    print()
    return 0


# ============================ 交互模式 ============================

MENU = """
可用命令
  status                 一眼看全（触发器/注入/待批计划/最近事件）
  plans                  计划列表
  show <ID>              计划详情 + 审计
  approve <ID>           ⛔ 审批（yes/no + 姓名），批准后全自动跑完
  reject <ID>            拒绝
  run <ID>               执行（已是批准状态时用），跑完自动验证
  verify <ID>            只做稳态验证
  probe [n]              看当前耗时
  fault on|off|load N    故障开关
  notify [test]          通知渠道；test 发一条测试消息
  incidents              最近事件
  watch                  常驻轮询（Ctrl-C 回到这里）
  dirs                   各目录位置
  help / exit
"""


def _dw(s):
    """显示宽度：中日韩全角字符占两列，len() 只算 1，直接用会歪"""
    import unicodedata
    return sum(2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
               for ch in s)


def _banner():
    """启动横幅：一眼知道自己在哪、能干什么"""
    lines = [
        ("AIOps 控制台", "现场诊断 · 自愈处置 · 审计留痕"),
        ("状态目录", str(ROOT)),
        ("交互", "Tab 补全 · ↑↓ 翻历史 · Ctrl-A/E 行首行尾 · Ctrl-C 退出"),
    ]
    w = max(_dw("  " + a) + _dw(b) + 2 for a, b in lines)
    print(_c("╭" + "─" * w + "╮", C_HEAD))
    for a, b in lines:
        left = "  %s" % a
        pad = w - _dw(left) - _dw(b) - 1      # 右边留一列，别贴着边框
        print(_c("│", C_HEAD) + _c(left, C_HEAD)
              + " " * max(pad, 1) + _c(b, C_DIM)
              + " " + _c("│", C_HEAD))
    print(_c("╰" + "─" * w + "╯", C_HEAD))
    print(_c("  输入 help 看命令，exit 退出。", C_DIM))
    print()


def _prompt():
    """提示符里带上"有几个计划等你批"——不用敲命令就知道有事没做"""
    try:
        n = len([p for p in all_plans() if p.get("state") == "pending"])
    except Exception:
        n = 0
    if n:
        return _c("aiops2 ", C_HEAD) + _c("[%d 待批] " % n, C_WARN) + _c("❯ ", C_HEAD)
    return _c("aiops2 ❯ ", C_HEAD)


def shell():
    _setup_readline()
    _banner()
    while True:
        try:
            raw = input(_prompt()).strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return 0
        if not raw:
            continue
        if raw in ("exit", "quit", "q"):
            return 0
        if raw in ("help", "?", "h"):
            print(MENU)
            continue
        argv = raw.split()
        try:
            rc = main(argv, from_shell=True)
            if rc not in (0, None):
                print(_c("  (退出码 %s)" % rc, C_DIM))
        except SystemExit as e:
            if e.code not in (0, None):
                print(_c("  %s" % e, C_ERR))
        except Exception as e:
            print(_c("  ✗ %s: %s" % (type(e).__name__, e), C_ERR))


# ============================ 入口 ============================

def build_parser():
    ap = argparse.ArgumentParser(prog="aiops2", add_help=True,
                                description="AIOps 控制台（统一入口）")
    sub = ap.add_subparsers(dest="cmd")

    sub.add_parser("status", help="一眼看全").set_defaults(func=cmd_status)

    dg = sub.add_parser("diagnose", help="立刻诊断一次（--plan 顺手出计划）")
    dg.add_argument("--plan", action="store_true", help="诊断完直接生成计划")
    dg.set_defaults(func=cmd_diagnose)

    w = sub.add_parser("watch", help="常驻轮询")
    w.add_argument("--once", action="store_true")
    w.add_argument("--interval", type=int, default=0)
    w.set_defaults(func=cmd_watch)

    pl = sub.add_parser("plans", help="计划列表")
    pl.add_argument("--tail", type=int, default=10)
    pl.add_argument("--state", default=None,
                    help="只看某个状态，如 pending / expired / verified")
    pl.set_defaults(func=cmd_plans)

    sh = sub.add_parser("show", help="计划详情")
    sh.add_argument("plan_id")
    sh.set_defaults(func=cmd_show)

    ap_ = sub.add_parser("approve", help="审批计划（批准后自动执行并验证）")
    ap_.add_argument("plan_id")
    ap_.add_argument("--no-follow", action="store_true",
                     help="只批准，不自动执行")
    ap_.set_defaults(func=cmd_approve)

    rj = sub.add_parser("reject", help="拒绝计划")
    rj.add_argument("plan_id")
    rj.set_defaults(func=cmd_reject)

    rn = sub.add_parser("run", help="执行计划（默认执行完自动验证）")
    rn.add_argument("plan_id")
    rn.add_argument("--no-follow", action="store_true",
                    help="只执行，不自动接着做稳态验证")
    rn.set_defaults(func=cmd_run)

    vf = sub.add_parser("verify", help="稳态验证")
    vf.add_argument("plan_id")
    vf.set_defaults(func=cmd_verify)

    st = sub.add_parser("stream", help="看最近一次诊断的过程（--follow 实时跟）")
    st.add_argument("--file", default=None)
    st.add_argument("--follow", action="store_true")
    st.set_defaults(func=cmd_stream)

    cn = sub.add_parser("cancel", help="取消还没执行的计划（人主动叫停）")
    cn.add_argument("plan_id", nargs="?", default=None)
    cn.add_argument("--all", action="store_true")
    cn.add_argument("--who", default=None)
    cn.add_argument("--why", default=None)
    cn.set_defaults(func=cmd_cancel)

    un = sub.add_parser("undo", help="为已执行的计划生成反向动作计划")
    un.add_argument("plan_id")
    un.set_defaults(func=cmd_undo)

    cdg = sub.add_parser("cancel-diagnosis", help="叫停正在跑的诊断（可在另一终端执行）")
    cdg.set_defaults(func=cmd_cancel_diagnosis)

    pb = sub.add_parser("probe", help="打探针")
    pb.add_argument("n", nargs="?", type=int, default=5)
    pb.set_defaults(func=cmd_probe)

    ic = sub.add_parser("incidents", help="最近事件")
    ic.add_argument("n", nargs="?", type=int, default=5)
    ic.set_defaults(func=cmd_incidents)

    ft = sub.add_parser("fault", help="故障开关")
    ft.add_argument("rest", nargs=argparse.REMAINDER)
    ft.set_defaults(func=cmd_fault)

    sub.add_parser("dirs", help="各目录位置").set_defaults(func=cmd_dirs)

    nt = sub.add_parser("notify", help="通知（企业微信 / 命令钩子）")
    nt.add_argument("rest", nargs=argparse.REMAINDER)
    nt.set_defaults(func=cmd_notify)

    # 每个子命令都支持 --json：数据与展示分离，
    # 这样 MCP / Web / 脚本都能复用同一份结构化输出。
    for _name, _p in sub.choices.items():
        _p.add_argument("--json", action="store_true",
                        help="输出结构化 JSON（给程序 / agent 用）")
    return ap


# ============================ 控制力：中间态 / 中断 / 撤销 ============================

STREAM = Path("/root/aiops2/state/stream")


def _latest_stream():
    if not STREAM.exists():
        return None
    files = sorted(STREAM.glob("*.jsonl"), key=lambda p: p.stat().st_mtime)
    return files[-1] if files else None


def cmd_stream(args):
    """看最近一次诊断的过程（--follow 可实时跟）"""
    f = Path(args.file) if getattr(args, "file", None) else _latest_stream()
    if not f or not f.exists():
        print("还没有诊断过程记录。跑一次 aiops2 diagnose 就会生成。")
        return 0
    _title("诊断过程 %s" % f.name)
    shown = 0
    try:
        while True:
            rows = f.read_text(encoding="utf-8").splitlines()
            for row in rows[shown:]:
                shown += 1
                try:
                    ev = json.loads(row)
                except Exception:
                    continue
                if getattr(args, "json", False):
                    print(json.dumps(ev, ensure_ascii=False))
                    continue
                t = ev.get("ts", "")[-8:]
                e = ev.get("event")
                if e == "start":
                    print("  %s  开始诊断（%s 个工具，模型 %s）"
                          % (t, ev.get("tools"), ev.get("model")))
                elif e == "tool":
                    print("  %s  %s %-18s %s" % (
                        t, "✓" if ev.get("ok") else "✗", ev.get("tool"),
                        str(ev.get("brief") or "")[:80]))
                elif e == "cancelled":
                    print("  %s  ⏹ 诊断被中断（第 %s 步）" % (t, ev.get("at_step")))
            if not getattr(args, "follow", False):
                break
            time.sleep(1.0)
    except KeyboardInterrupt:
        pass
    return 0


def cmd_cancel(args):
    """取消还没执行的计划"""
    if getattr(args, "all", False):
        return heal.cmd_cancel(argparse.Namespace(all=True, plan_id=None,
                                                  who=args.who, why=args.why))
    if not getattr(args, "plan_id", None):
        bad("要取消哪个计划？用 --all 可以全部取消。")
        return 1
    pid = resolve(args.plan_id)
    return heal.cmd_cancel(argparse.Namespace(all=False, plan_id=pid,
                                              who=args.who, why=args.why))


def cmd_undo(args):
    """为已执行的计划生成反向动作计划（仍需人批）"""
    pid = resolve(args.plan_id)
    return heal.cmd_undo(argparse.Namespace(plan_id=pid))


def cmd_cancel_diagnosis(_args):
    """在另一个终端叫停正在跑的诊断（写一个标记文件即可）"""
    STREAM.mkdir(parents=True, exist_ok=True)
    p = STREAM / "CANCEL_DIAGNOSIS"
    p.write_text("cancelled at %s\n" % datetime.now().isoformat(timespec="seconds"),
                 encoding="utf-8")
    print("已发出中断请求：%s" % p)
    print("  诊断会在**下一步之前**停下（当前这一步的工具调用会做完）。")
    return 0


def main(argv=None, from_shell=False):
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv and not from_shell:
        return shell()
    ap = build_parser()
    args = ap.parse_args(argv)
    if not getattr(args, "func", None):
        ap.print_help()
        return 0
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())