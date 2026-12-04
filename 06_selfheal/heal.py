#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
P4 · 自愈编排：把「三证据归因」接成闭环

    观测 → 归因（agent2）→ 出计划 → ⛔硬闸门（人批）→ 执行 → 动作后验证 → 审计

⭐ 硬闸门怎么做到的（和 v1 的 LangGraph interrupt() 等价，但机制不同）：

    v1：图跑到 interrupt() 真的停住，通行权只能由外部 resume 注入。
    v2：**推理层根本没有写集群的代码路径**。agent2.py 不 import actions，
        模型能产出的只有一个 JSON 结论；"计划"由本文件的另一条命令生成，
        "执行"必须再由第三条命令、带上批准人才能走。

    换句话说：模型想动手，没有手。

⭐ v2 比 v1 多的那道准入条件：

    不是"模型说能治"就进闸门，而是**机制必须被日志或链路验证过**
    （checks.mechanism_verified）。只靠指标猜出来的机制，
    计划照样生成、但状态是 blocked_needs_evidence，批不准。

用法：
    python3 heal.py plan  --rca logs2/xxx.json          # 出计划（不执行）
    python3 heal.py list                                 # 看所有计划
    python3 heal.py show   <plan_id>
    python3 heal.py approve <plan_id> --who lee --yes    # ⛔ 人要按 --yes
    python3 heal.py run    <plan_id>                     # 执行 + 快速验证
    python3 heal.py verify <plan_id>                     # 稳态验证（等指标窗口）
    python3 heal.py reject <plan_id> --why "先观察"
"""
from __future__ import annotations

import argparse
import json
import os
import secrets
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(Path(os.environ.get("AIOPS2_AGENT_DIR") or
                            (HERE.parent / "04_agent_v2"))))

import actions as A                      # noqa: E402

STATE_DIR = Path(os.environ.get("AIOPS2_SELFHEAL_STATE") or (HERE / "state"))
PLAN_DIR = STATE_DIR / "plans"
AUDIT_FILE = STATE_DIR / "audit.jsonl"

PLAN_TTL_MIN = 60              # 计划有效期，过期必须重新生成
STEADY_WAIT_S = 145            # 指标窗口 2 分钟，稳态验证要等窗口滚过去

# 最近一次生成的计划 ID。程序化调用（自检/脚本）用它拿结果，
# 不要靠"文件名排序取最后一个"——同一秒生成的两个计划，排序是随机的。
LAST_PLAN_ID = None

ACTIONABLE_VERDICTS = (
    "服务报错", "队列积压", "依赖劣化", "少数慢请求", "整体变慢",
    # 可用性类（v2 新增）。有的能自动修，有的只出建议，见 POLICY 与 MANUAL_REASON。
    "启动失败-镜像", "启动失败-配置", "启动失败-崩溃",
    "调度失败", "就绪失败", "发布卡住", "服务发现失效", "服务不可用-无副本",
    # 网络类（atlas 夜跑 #2 新增的 4 个结论）。
    # 它们的 POLICY 是空列表 → 走 manual_only 分支，即"出建议、不动手"。
    # ⚠️ 不加进这里的话 verdict_class() 判成 unknown，页面显示"未知结论"，
    #    等于系统不认识自己的输出（2026-12-04 契约体检发现）。
    "网络-延迟", "网络-丢包", "网络-分区", "DNS-解析失败",
    # 资源类（v3 新增）：CPU 被自身负载打满 → 处置是"扩容/限流/查谁的活"，
    # 都需要人评估容量，所以只出建议。
    "资源竞争",
)
# 「机制说对了但没有词放它」= atlas 的临时结论（机制正确但归不进现有类别）。
# 按「证据不足」的子类处理：不出计划。长期应合并进「证据不足」或转正为正式枚举。
NO_PLAN_VERDICTS = ("未见异常", "证据不足", "机制说对了但没有词放它")


def verdict_class(v):
    """
    把结论归到「可处置 / 不出计划 / 未知」。

    ⚠️ 必须按**前缀**匹配，不能全等比较：系统提示词里明确要求模型在没流量时
       判「未见异常-无流量」，这是个合法输出，但不在枚举里。
       用全等比较会把它当成"未知结论"，表现成"系统不认识自己的输出"。
    """
    v = (v or "").strip()
    for p in NO_PLAN_VERDICTS:
        if v.startswith(p):
            return "no_plan"
    for p in ACTIONABLE_VERDICTS:
        if v.startswith(p):
            return "actionable"
    return "unknown"

# 结论 → 候选动作（顺序即优先级）。真正能执行哪个，由前置检查按观测结果决定。
POLICY = {
    "服务报错": ["reset_inject", "rollout_restart"],
    "队列积压": ["rollout_restart"],
    "依赖劣化": ["reset_inject"],
    "少数慢请求": ["reset_inject", "rollout_restart"],
    "整体变慢": ["reset_inject", "rollout_restart"],

    # ---- 可用性类（v2 新增的判据分支）----
    # 原则：**能安全自动修的就修，改不了配置的交给人**。
    "启动失败-镜像": ["rollout_undo"],     # 镜像 tag 写错 → 回退上一版
    "启动失败-配置": [],                   # ConfigMap/Secret 缺失 → 人改配置
    # 先删掉卡住的那个 Pod（便宜、只动一个副本）；不行再整体重启
    "启动失败-崩溃": ["delete_pod", "rollout_restart"],
    "调度失败": [],                        # 节点标签/资源不足 → 人处理
    "就绪失败": ["delete_pod", "rollout_restart"],
    "发布卡住": ["rollout_undo"],          # 新版本上不去 → 回退
    "服务发现失效": ["patch_selector"],   # 选择器可从 Pod 标签反推 → 可自动修（T2）
    "服务不可用-无副本": [],               # 副本被缩到 0 → 恢复副本数涉及容量评估，人处理

    # ---- 网络类（v3 新增）----
    # 原则：网络层的东西**没有一个是能安全自动修的**——改链路/改策略/改 DNS 都会牵动
    # 整个命名空间甚至节点，必须人来做。系统只负责"说清楚是网络，不是依赖"。
    "网络-延迟": [],
    "网络-丢包": [],
    "网络-分区": [],
    "DNS-解析失败": [],

    # ---- 资源类（v3 新增）----
    # CPU 打满不是"改一个字段"能解决的：要么扩副本（容量评估）、要么限流（业务决策）、
    # 要么找是谁在吃 CPU（可能是同一节点上的别的负载）。系统只负责指出"是资源竞争"。
    "资源竞争": [],
}

# 这些结论**按设计不自动动手**，只出建议。理由要写清楚，否则会被当成"系统不会修"。
MANUAL_REASON = {
    "启动失败-配置": "改 ConfigMap/Secret 属于配置变更，内容必须人来确认",
    "调度失败": "涉及节点标签/资源配额/污点，需要人评估集群容量",
    "服务不可用-无副本": "恢复副本数涉及容量评估（节点还剩多少内存），必须人确认",
    "网络-延迟": "网络链路异常（延迟/抖动），处置要动 tc/链路/网关，影响面是整个命名空间",
    "网络-丢包": "丢包要查链路质量、MTU、交换机或限速策略，属网络层，必须人处理",
    "网络-分区": "分区意味着策略或链路阻断，先要人确认「谁该能访问谁」，系统不该猜",
    "DNS-解析失败": "涉及 CoreDNS 容量/ndots 配置/域名变更，改错会让整个集群解析瘫痪",
    "资源竞争": "CPU 被自身或同节点负载打满，处置要扩副本/限流/查来源，必须人评估容量",
}

# 可用性类结论用不同的验证方式：不是看延迟，而是看"Pod 是否就绪 + 端点是否有地址"
AVAILABILITY_VERDICTS = (
    "启动失败-镜像", "启动失败-配置", "启动失败-崩溃",
    "调度失败", "就绪失败", "发布卡住", "服务发现失效", "服务不可用-无副本",
)


# ============================ 状态读写 ============================

def _now():
    return datetime.now()


def _new_plan_id():
    return "%s_%s" % (_now().strftime("%Y%m%d_%H%M%S"), secrets.token_hex(2))


def _path(plan_id):
    return PLAN_DIR / ("%s.json" % plan_id)


def load(plan_id):
    p = _path(plan_id)
    if not p.exists():
        raise SystemExit("找不到计划 %s" % plan_id)
    return json.loads(p.read_text(encoding="utf-8"))


def save(plan):
    PLAN_DIR.mkdir(parents=True, exist_ok=True)
    _path(plan["plan_id"]).write_text(
        json.dumps(plan, ensure_ascii=False, indent=2), encoding="utf-8")


def log_event(plan, event, **detail):
    entry = {"ts": _now().isoformat(timespec="seconds"), "event": event}
    entry.update(detail)
    plan.setdefault("audit_log", []).append(entry)
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    with AUDIT_FILE.open("a", encoding="utf-8") as f:
        rec = {"plan_id": plan.get("plan_id")}
        rec.update(entry)
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    return plan


# ============================ plan：出计划 ============================

def cmd_plan(args):
    global LAST_PLAN_ID
    rca_path = Path(args.rca)
    if not rca_path.exists():
        raise SystemExit("找不到 RCA 结果: %s" % rca_path)
    rca = json.loads(rca_path.read_text(encoding="utf-8"))
    checks = rca.get("checks") or {}
    verdict = rca.get("verdict")

    print("=" * 62)
    print("RCA: %s  (归因层级=%s)" % (verdict, rca.get("root_cause_level")))
    print("  直接原因:", (rca.get("direct_cause") or "")[:100])
    print("  根本原因:", (rca.get("root_cause") or "null")[:100])
    print("  证据源  :", ", ".join(checks.get("sources_used") or []))
    print("  机制验证:", "是" if checks.get("mechanism_verified") else "否")
    print("=" * 62)

    if verdict_class(verdict) == "no_plan":
        print("⛔ 结论是「%s」，不出计划。没故障或证据不足时，动手就是添乱。" % verdict)
        return 0
    if verdict_class(verdict) != "actionable":
        print("⛔ 未知结论 %r，不出计划" % verdict)
        return 0

    plan = {
        "plan_id": _new_plan_id(),
        "created_at": _now().isoformat(timespec="seconds"),
        "expires_at": (_now() + timedelta(minutes=PLAN_TTL_MIN)).isoformat(
            timespec="seconds"),
        "state": None,
        "rca_file": str(rca_path),
        "rca": {k: rca.get(k) for k in
                ("verdict", "symptom", "direct_cause", "root_cause",
                 "root_cause_level", "cause_evidence", "evidence",
                 "missing_evidence", "next_action")},
        "gate": {
            "sources_used": checks.get("sources_used") or [],
            "mechanism_verified": bool(checks.get("mechanism_verified")),
            "overclaim": bool(checks.get("overclaim")),
            "tool_call_count": checks.get("tool_call_count"),
        },
        "approval": None,
        "execution": None,
        "verification": None,
        "audit_log": [],
    }

    # ---- 闸门 1：机制必须被日志或链路验证过 ----
    if not checks.get("mechanism_verified") or checks.get("overclaim"):
        plan["state"] = "blocked_needs_evidence"
        plan["blocked_reason"] = (
            "机制未被日志/链路验证（sources_used=%s）；只有指标的证据不足以支撑动作"
            % ",".join(checks.get("sources_used") or []))
        log_event(plan, "blocked_needs_evidence", reason=plan["blocked_reason"])
        save(plan)
        LAST_PLAN_ID = plan["plan_id"]
        print("⛔ 计划已记录但**不可批准**：%s" % plan["blocked_reason"])
        print("   计划 ID: %s" % plan["plan_id"])
        return 0

    # ---- 闸门 2：按观测事实选目标，而不是按模型措辞 ----
    # 有些结论按设计没有可自动化的动作 —— 直接说清楚，别伪装成"前置检查没过"
    if not POLICY.get(verdict):
        plan["state"] = "manual_only"
        plan["blocked_reason"] = ("该结论（%s）按设计不做自动处置：%s"
                                  % (verdict, MANUAL_REASON.get(
                                      verdict, "需要人工判断")))
        plan["suggestion"] = rca.get("next_action") or rca.get("direct_cause")
        log_event(plan, "manual_only", verdict=verdict)
        save(plan)
        LAST_PLAN_ID = plan["plan_id"]
        print("📋 只出建议，不自动动手：%s" % plan["blocked_reason"])
        if plan["suggestion"]:
            print("   建议：%s" % str(plan["suggestion"])[:200])
        print("   计划 ID: %s" % plan["plan_id"])
        return 0

    chosen = None
    tried = []
    for name in POLICY.get(verdict, []):
        try:
            ok, target, detail = A.precheck(name, None)
        except A.BoundaryViolation as e:
            tried.append("%s: 边界拒绝 %s" % (name, e))
            continue
        tried.append("%s: %s -> %s" % (name, target, detail))
        if ok:
            chosen = (name, target, detail)
            break

    if not chosen:
        plan["state"] = "blocked_precheck"
        plan["blocked_reason"] = "所有候选动作前置检查均未通过：" + " | ".join(tried)
        log_event(plan, "blocked_precheck", reason=plan["blocked_reason"])
        save(plan)
        LAST_PLAN_ID = plan["plan_id"]
        print("⛔ 计划已记录但不可执行：%s" % plan["blocked_reason"])
        print("   计划 ID: %s" % plan["plan_id"])
        return 0

    name, target, detail = chosen
    meta = A.EXECUTABLE[name]
    plan["state"] = "pending"
    plan["action"] = {
        "name": name, "target": target,
        "desc": meta["desc"], "risk": meta["risk"],
        "tier": meta.get("tier", 1),
        "reversible": meta["reversible"], "why": meta["why"],
        "precheck_detail": detail,
        "candidates_tried": tried,
    }
    plan["expect"] = {
        "effect": "故障注入被清空，慢请求回到正常量级",
        "verify_rule": ("fast(日志): 错误率<=max(1%%,前值*0.2) 且 注入痕迹=0；"
                        "steady(指标,145s 后): 再加 P99<=max(200ms, 前值*0.7)"),
    }
    log_event(plan, "plan_created", action=name, target=target, detail=detail)
    save(plan)
    LAST_PLAN_ID = plan["plan_id"]

    print("✅ 计划已生成，**尚未执行**")
    print("   计划 ID : %s" % plan["plan_id"])
    print("   动作    : %s -> deployment/%s（风险=%s，%s）"
          % (name, target, meta["risk"], meta["reversible"]))
    print("   依据    : %s" % detail)
    print("   有效期  : %s" % plan["expires_at"])
    print()
    print("   下一步要人批准（这就是硬闸门）：")
    print("     python3 heal.py approve %s --who <你的名字> --yes" % plan["plan_id"])
    return 0


# ============================ approve：硬闸门 ============================

def cmd_approve(args):
    plan = load(args.plan_id)
    st = plan.get("state")

    if st != "pending":
        print("⛔ 拒绝批准：当前状态是 %r，只有 pending 才能批。" % st)
        if st and st.startswith("blocked"):
            print("   原因：%s" % plan.get("blocked_reason"))
        return 1
    if not args.yes:
        print("⛔ 拒绝批准：必须显式加 --yes。让人按一次键就可能误动作，不如多打四个字符。")
        return 1
    if not args.who or not args.who.strip():
        print("⛔ 拒绝批准：必须用 --who 写明批准人（审计要留痕）。")
        return 1
    exp = plan.get("expires_at")
    if exp and _now() > datetime.fromisoformat(exp):
        print("⛔ 拒绝批准：计划已于 %s 过期。现场可能已经变了，请重新生成。" % exp)
        return 1

    plan["state"] = "approved"
    plan["approval"] = {"who": args.who.strip(),
                        "at": _now().isoformat(timespec="seconds")}
    log_event(plan, "approved", who=plan["approval"]["who"])
    save(plan)
    print("✅ 已批准（%s 于 %s）" % (plan["approval"]["who"], plan["approval"]["at"]))
    print("   执行：python3 heal.py run %s" % plan["plan_id"])
    return 0


def cmd_reject(args):
    plan = load(args.plan_id)
    plan["state"] = "rejected"
    plan["approval"] = {"who": args.who or "unknown",
                        "at": _now().isoformat(timespec="seconds"),
                        "why": args.why}
    log_event(plan, "rejected", why=args.why)
    save(plan)
    print("已拒绝并留痕：%s" % args.why)
    return 0


# ============================ cancel：人主动叫停 ============================

CANCELLABLE = ("pending", "approved", "blocked_precheck",
               "blocked_needs_evidence", "manual_only")


def cmd_cancel(args):
    """取消还没执行的计划。执行过的不能取消——那是回退（undo）的事。"""
    if getattr(args, "all", False):
        n = 0
        for fp in sorted(PLAN_DIR.glob("*.json")):
            try:
                p = json.loads(fp.read_text(encoding="utf-8"))
            except Exception:
                continue
            if p.get("state") in CANCELLABLE:
                p["state"] = "cancelled"
                p["cancellation"] = {
                    "who": (args.who or "unknown"),
                    "why": (args.why or "批量取消"),
                    "at": _now().isoformat(timespec="seconds")}
                log_event(p, "cancelled", why=p["cancellation"]["why"])
                save(p)
                n += 1
        print("已取消 %d 个未执行的计划（人主动叫停）" % n)
        return 0

    plan = load(args.plan_id)
    st = plan.get("state")
    if st not in CANCELLABLE:
        print("⛔ 不能取消：当前状态 %r。" % st)
        if st in ("executed", "verified"):
            print("   已经执行过了，要撤销请用：aiops2 undo %s" % plan["plan_id"][-8:])
        return 1
    plan["state"] = "cancelled"
    plan["cancellation"] = {"who": (args.who or "unknown"),
                            "why": (args.why or "未说明"),
                            "at": _now().isoformat(timespec="seconds")}
    log_event(plan, "cancelled", who=plan["cancellation"]["who"],
              why=plan["cancellation"]["why"])
    save(plan)
    print("✅ 已取消 %s（%s：%s）"
          % (plan["plan_id"], plan["cancellation"]["who"],
             plan["cancellation"]["why"]))
    return 0


# ============================ undo：撤销已执行的动作 ============================

def cmd_undo(args):
    """对一个已执行的计划生成"反向动作"计划（仍需人批准，不自动执行）。"""
    src = load(args.plan_id)
    st = src.get("state")
    if st not in ("executed", "verified"):
        print("⛔ 只能撤销已执行的计划（当前 %r）。" % st)
        return 1
    act = src.get("action") or {}
    name = act.get("name")
    ex = src.get("execution") or {}
    # ⭐ 动作的执行结果记在 execution.apply 里（cmd_run 的结构），不是平铺的
    ap = ex.get("apply") or {}

    if name == "patch_selector":
        # 多服务时用 old_selectors；单服务时退回 old_selector（老计划兼容）
        by_svc = ap.get("old_selectors") or {}
        old = ap.get("old_selector") or {}
        if not by_svc and old and act.get("target"):
            by_svc = {act["target"]: old}
        if not by_svc:
            print("⛔ 这个计划没有记录原选择器，无法还原（只能人来定）。")
            return 1
        new_act = {"name": "restore_selector",
                   "target": ",".join(by_svc.keys()),
                   "tier": 2, "risk": "中",
                   "params": {"selectors_by_service": by_svc},
                   "why": "撤销 %s 的 patch_selector，写回原选择器 %s"
                          % (src["plan_id"], json.dumps(by_svc, ensure_ascii=False))}
    else:
        print("⛔ 动作 %r 没有自动撤销方式。" % name)
        if name in ("rollout_undo", "rollout_restart"):
            print("   建议：用 kubectl rollout history/undo 指定具体 revision，"
                  "或在控制台人工确认后再动。")
        elif name == "delete_pod":
            print("   删除 Pod 不可撤销（ReplicaSet 已重建）；如需回退请改 Deployment。")
        elif name == "reset_inject":
            print("   注入已经清掉了，无需撤销。")
        return 1

    # 生成反向计划：沿用原 RCA，但动作换成反向动作
    plan = {
        "plan_id": "%s_undo" % src["plan_id"],
        "created_at": _now().isoformat(timespec="seconds"),
        "expires_at": (_now() + timedelta(minutes=PLAN_TTL_MIN)).isoformat(timespec="seconds"),
        "state": "pending",
        "rca": src.get("rca") or {},
        "rca_file": src.get("rca_file"),
        "action": new_act,
        "undo_of": src["plan_id"],
        "audit_log": [],
    }
    log_event(plan, "undo_planned", source=src["plan_id"])
    save(plan)
    print("已生成撤销计划（还没执行）：")
    print("  计划 ID : %s" % plan["plan_id"])
    print("  动作    : %s -> %s" % (new_act["name"], new_act["target"]))
    print("  参数    : %s" % json.dumps(new_act["params"], ensure_ascii=False))
    print()
    print("  下一步要人批准：python3 heal.py approve %s --who <你的名字> --yes"
          % plan["plan_id"])
    return 0


# ============================ run：执行 + 快速验证 ============================

def cmd_run(args):
    plan = load(args.plan_id)
    if plan.get("state") != "approved":
        print("⛔ 拒绝执行：当前状态是 %r，必须是 approved。" % plan.get("state"))
        print("   未批准就执行 = 硬闸门失效。")
        return 1

    act = plan["action"]
    print("执行 %s -> deployment/%s …" % (act["name"], act["target"]))
    before = A.observe()
    print("  执行前: p99=%s err=%s 日志最大注入=%sms" % (
        before["metrics"].get("p99_ms"), before["metrics"].get("error_rate_5xx"),
        before["logs"].get("max_inject_ms")))

    try:
        res = A.apply(act["name"], act["target"], act.get("params"))
    except A.BoundaryViolation as e:
        plan["state"] = "exec_failed"
        log_event(plan, "boundary_violation", error=str(e))
        save(plan)
        print("⛔ 执行期边界校验拒绝：%s" % e)
        return 1

    plan["state"] = "executed"
    plan["execution"] = {"at": _now().isoformat(timespec="seconds"),
                         "before": before, "apply": res}
    log_event(plan, "executed", ok=res.get("ok"), action=act["name"],
              target=act["target"])
    print("  执行结果: %s" % ("成功" if res.get("ok") else "失败"))

    # ---- 快速验证：打探针拿新样本；不达标会自动退避复测一次 ----
    time.sleep(6)
    v, after = _verify_with_retry(before, act["target"], "fast",
                                  attempts=2, gap=6, n=5)
    for i, b in enumerate(v.get("batches") or [], 1):
        print("  第 %d 批探针: %s ms（中位 %s）→ %s"
              % (i, b.get("probe_ms"), b.get("p50_ms"), b.get("verdict")))
    print("  注入变量归零: %s"
          % ("是" if (v.get("after") or {}).get("inject_cleared") else "否"))
    plan["verification"] = {"fast": v, "after": after}
    log_event(plan, "verified_fast", verdict=v["verdict"], checks=v["checks"])
    save(plan)

    print("  快速验证(fast): %s" % v["verdict"])
    for k, ok in v["checks"].items():
        print("    %-14s %s" % (k, "通过" if ok else "未通过"))
    if v.get("note"):
        print("    ⚠ %s" % v["note"])
    print()
    print("  稳态验证要等指标窗口滚过去（约 %d 秒）：" % STEADY_WAIT_S)
    print("    python3 heal.py verify %s" % plan["plan_id"])
    return 0


# ============================ 验证 ============================

_RANK = {"recovered": 3, "recovered_with_noise": 2, "partial": 1, "failed": 0}


def _verify_with_retry(before, target, phase, attempts=2, gap=8, n=5):
    """
    打一批探针判一次；不达标就退避再判一次，取较好的一次。

    为什么要重试：实测这台机器偶发 DNS/建连抖动，一批探针可能整批都慢
    （见过中位 1345ms、最慢 3372ms），但日志显示 inject=0、时间全在 backend 段。
    那是环境的锅，不该判成"没修好"。两批都不达标，才认定没修好。
    """
    cleared = A.inject_cleared(target)
    best, after, batches = None, {}, []
    for i in range(attempts):
        pinfo = A.probe(n)
        after = A.observe()
        attr = A.attribute_slow() if phase == "steady" else None
        v = A.judge_recovery(before, after, phase=phase, probe_info=pinfo,
                             cleared=cleared, attribution=attr)
        v["attempt"] = i + 1
        batches.append({"probe_ms": pinfo.get("durations_ms"),
                        "p50_ms": pinfo.get("p50_ms"),
                        "max_ms": pinfo.get("max_ms"),
                        "verdict": v["verdict"]})
        if best is None or _RANK.get(v["verdict"], -1) > _RANK.get(best["verdict"], -1):
            best = v
        if _RANK.get(best["verdict"], -1) >= _RANK["recovered_with_noise"]:
            break
        if i + 1 < attempts:
            print("  本批探针中位 %sms 未达标，%d 秒后复测一次 …"
                  % (pinfo.get("p50_ms"), gap))
            time.sleep(gap)
    best["batches"] = batches
    return best, after


# ============================ verify：稳态验证 ============================

def cmd_verify(args):
    plan = load(args.plan_id)
    if plan.get("state") not in ("executed", "verified"):
        print("⛔ 还没执行过（state=%r），没有可验证的动作。" % plan.get("state"))
        return 1
    ex = plan.get("execution") or {}
    target = (plan.get("action") or {}).get("target")
    # ⚠️ 计划的结论存在 plan["rca"]["verdict"]，不是 plan["diagnosis"]。
    #    读错位置会让可用性类故障走性能类验证（打探针），而这类故障指标一直正常，
    #    于是"验证通过"但什么都没验（实测踩过）。
    verdict = ((plan.get("rca") or {}).get("verdict")
               or (plan.get("diagnosis") or {}).get("verdict")
               or plan.get("verdict"))

    # ---- 可用性类：验证方式不同 ----
    # 延迟类看探针分位；可用性类看"Pod 就绪 + 端点非空"。
    # 这类故障指标一直正常，用探针验证永远"通过"，等于没验。
    if verdict in AVAILABILITY_VERDICTS:
        print("可用性验证（不看延迟，看 Pod 就绪与端点）：")
        v = A.verify_availability(target)
        plan["verification"] = plan.get("verification") or {}
        plan["verification"]["availability"] = v
        plan["state"] = "verified" if v["verdict"] == "recovered" else "executed"
        log_event(plan, "verified_availability", verdict=v["verdict"],
                  checks=v["checks"])
        save(plan)
        print("  结论: %s" % v["verdict"])
        for k, ok in v["checks"].items():
            print("    %-14s %s" % (k, "通过" if ok else "未通过"))
        d = v["detail"]
        print("    Pod 就绪 %s/%s，目标端点数 %s"
              % (d["pods_ready"], d["pods_total"], d["endpoints_for_target"]))
        for x in d["not_ready"][:3]:
            print("    未就绪: %s waiting=%s ready=%s"
                  % (x["pod"], x["waiting"], x["ready"]))
        if v["verdict"] != "recovered":
            print("\n  ⚠️ 未完全恢复，闭环到此为止，交给人判断。")
        return 0

    at = ex.get("at")
    if at:
        elapsed = (_now() - datetime.fromisoformat(at)).total_seconds()
        need = max(0, STEADY_WAIT_S - elapsed)
        if need > 0 and not args.no_wait:
            print("等指标窗口滚过去，还需 %d 秒 …" % int(need))
            time.sleep(need)

    before = ex.get("before") or {}
    v, after = _verify_with_retry(
        before, (plan.get("action") or {}).get("target"), "steady",
        attempts=2, gap=8, n=5)
    for i, b in enumerate(v.get("batches") or [], 1):
        print("  第 %d 批探针: %s ms（中位 %s）→ %s"
              % (i, b.get("probe_ms"), b.get("p50_ms"), b.get("verdict")))
    plan["verification"] = plan.get("verification") or {}
    plan["verification"]["steady"] = v
    plan["verification"]["steady_after"] = after
    plan["state"] = "verified" if v["verdict"] == "recovered" else "executed"
    log_event(plan, "verified_steady", verdict=v["verdict"], checks=v["checks"])
    save(plan)

    print("稳态验证(steady): %s" % v["verdict"])
    for k, ok in v["checks"].items():
        print("  %-14s %s" % (k, "通过" if ok else "未通过"))
    b, a = v["before"], v["after"]
    def _v(x):
        return "-" if x is None else x
    print("  前: p99=%sms err=%s" % (_v(b["p99_ms"]), _v(b["error_rate"])))
    print("  后: p99=%sms err=%s 探针中位=%sms 最慢=%sms 状态=%s 注入归零=%s" % (
        _v(a["p99_ms"]), _v(a["error_rate"]), a["probe_p50_ms"], a["probe_max_ms"],
        a["probe_codes"], "是" if a["inject_cleared"] else "否"))
    if v["verdict"] != "recovered":
        print("\n  ⚠️ 未完全恢复。闭环到此为止，不自动重试——")
        print("     自动重试会掩盖真实问题，交给人判断。")
    return 0


# ============================ list / show ============================

def expire_stale(verbose=False):
    """
    把已过期的 pending 计划标成 expired。

    为什么需要：过期计划留在列表里会被误当"待办"，制造"我有事没做"的错觉。
    过期了就是过期了 —— 现场已经变了，重跑一次诊断比批准旧计划安全。
    """
    n = 0
    PLAN_DIR.mkdir(parents=True, exist_ok=True)
    for fp in sorted(PLAN_DIR.glob("*.json")):
        try:
            p = json.loads(fp.read_text(encoding="utf-8"))
        except Exception:
            continue
        if p.get("state") != "pending":
            continue
        exp = p.get("expires_at")
        if not exp:
            continue
        try:
            if _now() > datetime.fromisoformat(exp):
                p["state"] = "expired"
                p["expired_reason"] = "超过有效期 %s，现场可能已变，需重新诊断" % exp
                log_event(p, "expired", expires_at=exp)
                save(p)
                n += 1
                if verbose:
                    print("  已过期: %s（%s）" % (p["plan_id"], exp))
        except ValueError:
            continue
    return n


def cmd_expire(args):
    n = expire_stale(verbose=True)
    print("共标记 %d 个过期计划" % n)
    return 0


def cmd_list(args):
    PLAN_DIR.mkdir(parents=True, exist_ok=True)
    files = sorted(PLAN_DIR.glob("*.json"))
    if not files:
        print("还没有任何计划。")
        return 0
    print("| 计划 ID | 状态 | 动作 | 目标 | 归因 | 机制验证 |")
    print("|---|---|---|---|---|---|")
    for fp in files[-args.tail:]:
        try:
            p = json.loads(fp.read_text(encoding="utf-8"))
        except Exception:
            continue
        a = p.get("action") or {}
        g = p.get("gate") or {}
        print("| %s | %s | %s | %s | %s | %s |" % (
            p["plan_id"], p.get("state"), a.get("name", "-"),
            a.get("target", "-"),
            (p.get("rca") or {}).get("verdict", "-"),
            "Y" if g.get("mechanism_verified") else "n"))
    return 0


def cmd_show(args):
    plan = load(args.plan_id)
    print(json.dumps({k: plan.get(k) for k in
                      ("plan_id", "state", "gate", "action", "approval",
                       "execution", "verification", "blocked_reason")},
                     ensure_ascii=False, indent=2)[:4000])
    print("\n审计轨迹：")
    for e in plan.get("audit_log") or []:
        print("  %s  %s  %s" % (e.get("ts"), e.get("event"),
                                {k: v for k, v in e.items()
                                 if k not in ("ts", "event")}))
    return 0


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("expire", help="把已过期的待批计划标为 expired").set_defaults(func=cmd_expire)

    p1 = sub.add_parser("plan", help="从 RCA 结果生成计划（不执行）")
    p1.add_argument("--rca", required=True)
    p1.set_defaults(func=cmd_plan)

    p2 = sub.add_parser("approve", help="⛔ 硬闸门：人批准")
    p2.add_argument("plan_id")
    p2.add_argument("--who", default="")
    p2.add_argument("--yes", action="store_true")
    p2.set_defaults(func=cmd_approve)

    p3 = sub.add_parser("reject")
    p3.add_argument("plan_id")
    p3.add_argument("--why", required=True)
    p3.add_argument("--who", default="")
    p3.set_defaults(func=cmd_reject)

    p4 = sub.add_parser("run", help="执行已批准的计划 + 快速验证")
    p4.add_argument("plan_id")
    p4.set_defaults(func=cmd_run)

    p5 = sub.add_parser("verify", help="稳态验证（等指标窗口）")
    p5.add_argument("plan_id")
    p5.add_argument("--no-wait", action="store_true")
    p5.set_defaults(func=cmd_verify)

    p6 = sub.add_parser("list")
    p6.add_argument("--tail", type=int, default=10)
    p6.set_defaults(func=cmd_list)

    p8 = sub.add_parser("cancel", help="取消还没执行的计划（人主动叫停）")
    p8.add_argument("plan_id", nargs="?", help="计划 ID（配合 --all 可省略）")
    p8.add_argument("--all", action="store_true", help="取消所有未执行的计划")
    p8.add_argument("--who", default=None)
    p8.add_argument("--why", default=None)
    p8.set_defaults(func=cmd_cancel)

    p9 = sub.add_parser("undo", help="为已执行的计划生成反向动作计划（仍需人批）")
    p9.add_argument("plan_id")
    p9.set_defaults(func=cmd_undo)

    p7 = sub.add_parser("show")
    p7.add_argument("plan_id")
    p7.set_defaults(func=cmd_show)

    args = ap.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
