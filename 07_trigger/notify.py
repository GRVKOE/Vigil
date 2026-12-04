#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
P7 · 通知：出计划了，得让人知道

现在的问题是：所有东西都只在终端里打印。人不在终端前，等于没发生。

设计原则：
  · 不绑定具体 IM。渠道做成两种可插拔：
      1) AIOPS_NOTIFY_CMD  —— 任意命令，消息从 stdin 喂进去（最灵活）
      2) 企业微信群机器人  —— 填 AIOPS_WECOM_WEBHOOK 即可
    两个都配了就都发；都没配就只落日志，不影响主流程。
  · 通知失败绝不能影响自愈流程 —— 所有发送都包 try，失败只记日志。
  · 同一个计划只推一次（按 plan_id 去重），避免刷屏。

配置（二选一或都填）放在 /root/aiops2/notify.env（chmod 600，不进 git）：
    AIOPS_WECOM_WEBHOOK=https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=xxx
    AIOPS_NOTIFY_CMD=curl -s -X POST https://example/hook -d @-

也可以直接用环境变量覆盖。

用法：
    python3 notify.py status        # 看现在配了什么
    python3 notify.py test          # 发一条测试消息
    python3 notify.py plan <plan_id># 手动推一次某个计划
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
STATE_DIR = Path(os.environ.get("AIOPS2_TRIGGER_STATE") or (HERE / "state"))
NOTIFIED_FILE = STATE_DIR / "notified.json"
ENV_FILES = [
    Path(os.environ.get("AIOPS2_NOTIFY_ENV") or "/root/aiops2/notify.env"),
    HERE / "notify.env",
]

MAX_PENDING_KEEP = 500     # 去重表最多记这么多
NAME = "AIOps"
PUSHPLUS_URL = "https://www.pushplus.plus/send"


# ============================ 配置 ============================

def load_config():
    cfg = {}
    for f in ENV_FILES:
        if not f.exists():
            continue
        try:
            for line in f.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                cfg.setdefault(k.strip(), v.strip().strip('"').strip("'"))
        except OSError:
            continue
    for k in ("AIOPS_WECOM_WEBHOOK", "AIOPS_NOTIFY_CMD",
              "AIOPS_PUSHPLUS_TOKEN", "AIOPS_PUSHPLUS_TEMPLATE"):
        if os.environ.get(k):
            cfg[k] = os.environ[k]
    return cfg


def channels(cfg=None):
    cfg = cfg or load_config()
    out = []
    if cfg.get("AIOPS_WECOM_WEBHOOK"):
        out.append("wecom")
    if cfg.get("AIOPS_PUSHPLUS_TOKEN"):
        out.append("pushplus")
    if cfg.get("AIOPS_NOTIFY_CMD"):
        out.append("cmd")
    return out


# ============================ 发送 ============================

def _post_json(url, payload, timeout=10):
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data,
                                 headers={"Content-Type": "application/json"},
                                 method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")
    except Exception as e:
        return 0, "%s: %s" % (type(e).__name__, e)


def _send_wecom(url, title, body):
    """企业微信群机器人：markdown 消息，长度上限 4096 字节"""
    content = "**%s**\n%s" % (title, body)
    if len(content.encode("utf-8")) > 4000:
        content = content.encode("utf-8")[:3900].decode("utf-8", "ignore") + "\n…(截断)"
    st, txt = _post_json(url, {"msgtype": "markdown",
                               "markdown": {"content": content}})
    try:
        j = json.loads(txt)
        ok = (j.get("errcode") == 0)
        return {"channel": "wecom", "ok": ok, "http": st,
                "detail": j.get("errmsg") or txt[:160]}
    except json.JSONDecodeError:
        return {"channel": "wecom", "ok": False, "http": st, "detail": txt[:160]}


def _send_pushplus(token, title, body, template="txt"):
    """
    PushPlus：微信扫码即可用，**不需要建群、不需要第二个账号**。
    接口返回 code=200 只代表服务端收下了，实际发送是异步的。
    """
    st, txt = _post_json(PUSHPLUS_URL, {
        "token": token,
        "title": title,
        "content": body,
        "template": template,
    })
    try:
        j = json.loads(txt)
        return {"channel": "pushplus", "ok": j.get("code") == 200,
                "http": st, "detail": j.get("msg") or txt[:160]}
    except json.JSONDecodeError:
        return {"channel": "pushplus", "ok": False, "http": st, "detail": txt[:160]}


def _send_cmd(cmd, title, body):
    """自定义命令：消息从 stdin 喂进去"""
    text = "%s\n%s" % (title, body)
    try:
        p = subprocess.run(cmd, shell=True, input=text, text=True,
                           capture_output=True, timeout=15)
        return {"channel": "cmd", "ok": p.returncode == 0,
                "http": None,
                "detail": (p.stdout or p.stderr or "")[:160]}
    except Exception as e:
        return {"channel": "cmd", "ok": False, "http": None,
                "detail": "%s: %s" % (type(e).__name__, e)}


def send(title, body, cfg=None):
    """
    发给所有已配置的渠道。**任何异常都不往外抛** —— 通知失败不能影响自愈。
    返回每个渠道的结果列表；一个都没配就只落日志。
    """
    cfg = cfg or load_config()
    results = []
    if cfg.get("AIOPS_WECOM_WEBHOOK"):
        results.append(_send_wecom(cfg["AIOPS_WECOM_WEBHOOK"], title, body))
    if cfg.get("AIOPS_PUSHPLUS_TOKEN"):
        results.append(_send_pushplus(cfg["AIOPS_PUSHPLUS_TOKEN"], title, body,
                                      cfg.get("AIOPS_PUSHPLUS_TEMPLATE") or "txt"))
    if cfg.get("AIOPS_NOTIFY_CMD"):
        results.append(_send_cmd(cfg["AIOPS_NOTIFY_CMD"], title, body))
    if not results:
        results.append({"channel": "log", "ok": True, "http": None,
                        "detail": "未配置通知渠道，仅记录日志"})
    _log_send(title, results)
    return results


# ============================ 去重 ============================

# ============================ 发送台账 ============================
# 为什么记：PushPlus 接口对突发消息会"回 200 但不投递"。
# 没有台账时，用户说"没收到"我们只能猜；有了台账，能对：
#   这条到底发没发、发了几次、接口给的消息 ID 是什么。
SEND_LOG = STATE_DIR / "notify_log.jsonl"


def _log_send(title, results, key=None):
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        rec = {
            "ts": datetime.now().isoformat(timespec="seconds"),
            "title": _clip(title or "", 80),
            "key": key,
            "results": results,
        }
        with SEND_LOG.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        pass


def recent_sends(n=8):
    if not SEND_LOG.exists():
        return []
    lines = SEND_LOG.read_text(encoding="utf-8").splitlines()[-n:]
    out = []
    for ln in lines:
        try:
            out.append(json.loads(ln))
        except Exception:
            continue
    return out


def _load_notified():
    if NOTIFIED_FILE.exists():
        try:
            return json.loads(NOTIFIED_FILE.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            pass
    return {"plans": {}}


def _save_notified(d):
    plans = d.get("plans") or {}
    if len(plans) > MAX_PENDING_KEEP:
        keep = sorted(plans.items(), key=lambda kv: kv[1])[-MAX_PENDING_KEEP:]
        d["plans"] = dict(keep)
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    NOTIFIED_FILE.write_text(json.dumps(d, ensure_ascii=False, indent=2),
                             encoding="utf-8")


def already_notified(key):
    return key in (_load_notified().get("plans") or {})


def mark_notified(key):
    d = _load_notified()
    d.setdefault("plans", {})[key] = datetime.now().isoformat(timespec="seconds")
    _save_notified(d)


# ============================ 消息组装 ============================

def plan_message(plan):
    """把一个计划变成一条适合手机上看的话"""
    a = plan.get("action") or {}
    r = plan.get("rca") or {}
    g = plan.get("gate") or {}
    pid = plan.get("plan_id") or ""
    short = pid[-4:]

    # ⚠️ 不要用 "> " 引用块：PushPlus 的 markdown 渲染支持有限，
    #    实测"计划消息"（引用块）用户收不到，而纯文本的"结果消息"能收到。
    #    手机上看纯文本反而更清楚，所以统一用纯文本行。
    lines = [
        "结论：%s / %s" % (r.get("verdict") or "-", r.get("root_cause_level") or "-"),
        "动作：%s → deployment/%s（风险 %s）"
        % (a.get("name") or "-", a.get("target") or "-", a.get("risk") or "-"),
        "依据：%s" % (a.get("precheck_detail") or "-"),
        "证据：%s（机制%s）"
        % (", ".join(g.get("sources_used") or []) or "-",
           "已验证" if g.get("mechanism_verified") else "未验证"),
    ]
    if r.get("root_cause"):
        lines.append("根因：%s" % _clip(r["root_cause"], 120))
    lines.append("计划：%s" % pid)
    state = plan.get("state")
    if state == "pending":
        lines.append("")
        lines.append("批准：aiops2 approve %s" % short)
    elif state and state.startswith("blocked"):
        lines.append("")
        lines.append("不可批准：%s" % _clip(plan.get("blocked_reason") or "", 100))
    return "\n".join(lines)


def _clip(s, n):
    s = str(s or "").replace("\n", " ")
    return s if len(s) <= n else s[: n - 1] + "…"


def notify_plan(plan, force=False):
    """出计划时调用。返回 (是否发送, 结果列表)"""
    pid = plan.get("plan_id") or "?"
    key = "plan:" + pid
    if not force and already_notified(key):
        return (False, [{"channel": "-", "ok": True, "detail": "已推过，跳过"}])

    state = plan.get("state")
    if state == "pending":
        title = "%s · 发现异常，等你批准" % NAME
    elif state and state.startswith("blocked"):
        title = "%s · 发现异常，但证据不足（未生成可执行计划）" % NAME
    else:
        title = "%s · 计划状态 %s" % (NAME, state)

    results = send(title, plan_message(plan))
    mark_notified(key)
    return (True, results)


def notify_text(title, body, key=None):
    """发一条普通通知（诊断失败、证据源异常等）"""
    if key and already_notified(key):
        return (False, [])
    results = send(title, body)
    if key:
        mark_notified(key)
    return (True, results)


# ============================ CLI ============================

def cmd_status():
    cfg = load_config()
    ch = channels(cfg)
    print("通知渠道：%s" % (", ".join(ch) if ch else "无（只落日志）"))
    if cfg.get("AIOPS_WECOM_WEBHOOK"):
        url = cfg["AIOPS_WECOM_WEBHOOK"]
        print("  企业微信：%s…%s" % (url[:48], url[-6:]))
    if cfg.get("AIOPS_PUSHPLUS_TOKEN"):
        t = cfg["AIOPS_PUSHPLUS_TOKEN"]
        print("  PushPlus：%s…%s（微信扫码即可，无需建群）" % (t[:6], t[-4:]))
    if cfg.get("AIOPS_NOTIFY_CMD"):
        print("  自定义命令：%s" % cfg["AIOPS_NOTIFY_CMD"][:80])
    print("配置文件：")
    for f in ENV_FILES:
        print("  %s %s" % ("✓" if f.exists() else "·", f))
    print("去重表：%s（已记 %d 条）"
          % (NOTIFIED_FILE, len(_load_notified().get("plans") or {})))
    return 0


def cmd_test():
    ch = channels()
    if not ch:
        print("还没配置渠道。先在 /root/aiops2/notify.env 里填 AIOPS_WECOM_WEBHOOK。")
        return 1
    res = send("%s · 通知测试" % NAME,
               "> 如果你在手机上看到这条，说明通知通了。\n> 时间：%s"
               % datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    ok = any(r.get("ok") for r in res)
    for r in res:
        print("  [%s] %s  %s" % ("OK" if r.get("ok") else "FAIL",
                                 r.get("channel"), r.get("detail")))
    return 0 if ok else 1


def cmd_plan(pid):
    # 复用自愈层的计划读取
    sys.path.insert(0, str(Path(os.environ.get("AIOPS2_SELFHEAL_DIR")
                                or (HERE.parent / "06_selfheal"))))
    try:
        import heal
        plan = heal.load(pid)
    except Exception as e:
        print("读计划失败：%s" % e)
        return 1
    sent, res = notify_plan(plan, force=True)
    for r in res:
        print("  [%s] %s  %s" % ("OK" if r.get("ok") else "FAIL",
                                 r.get("channel"), r.get("detail")))
    return 0


def main():
    args = sys.argv[1:]
    cmd = args[0] if args else "status"
    if cmd == "status":
        return cmd_status()
    if cmd == "test":
        return cmd_test()
    if cmd == "plan" and len(args) > 1:
        return cmd_plan(args[1])
    print("用法: python3 notify.py [status|test|plan <plan_id>]")
    return 1


if __name__ == "__main__":
    sys.exit(main())
