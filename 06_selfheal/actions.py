#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
P4 · 自愈动作层：整个 v2 里**唯一会写集群**的模块

设计上守三条，和 v1 的 actuator.py 一致，但加了 v2 的东西：

  边界 1 空间：只动 aiops-v2，别的命名空间连命令模板都没有
  边界 2 对象：只动能查到标签/存在性的 deployment，目标不存在直接失败
  边界 3 动作：只有白名单里的动作有实现；不在表里的动作在代码里根本不存在

v2 新增（相对 v1）：
  · observe()  执行前后各采一次三证据快照，用来做**动作后验证**
  · probe()    验证需要新样本，否则看到的是旧样本（会打少量探针请求，审计里留痕）
  · 动作选择不靠模型措辞，靠**观测到的事实**（哪个 deployment 真的有注入）

⚠️ 这个模块**不允许被推理层 import**。
   agent2.py 里没有、也不能有 `import actions`——模型能产出的只有"计划"，
   执行必须由人从另一个进程发起。这是比"提示模型别乱来"强得多的硬约束。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

# 单独运行 actions.py（自检/排障）时也要能 import 工具层
_AGENT_DIR = Path(os.environ.get("AIOPS2_AGENT_DIR")
                  or (Path(__file__).resolve().parent.parent / "04_agent_v2"))
if str(_AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(_AGENT_DIR))

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import aiops_profile as _P  # noqa: E402

NS = _P.ns()
ADMIN_TOKEN = "aiops"
ROLES = _P.apps()


# ============================ 1. 动作白名单 ============================

# ============================ 风险分级 ============================
#
# T0 只读            —— 不写集群
# T1 低风险可逆      —— 人工批准后自动执行
# T2 中风险          —— 人工批准 + 二次确认（输入计划短 ID），防止手滑
# T3 高危            —— 不实现自动化，只出建议
#
# ⭐ 权限只按"声明"开：每个动作声明自己需要哪些 RBAC 资源/动作，
#    Role 由 09_rbac/rbac_audit.py 对照声明生成/校验。
#    这样"加了动作忘了开权限"和"权限悄悄放大"都能被查出来。

EXECUTABLE = {
    "reset_inject": {
        "desc": "清空故障注入（模拟环境专用）",
        "risk": "低",
        "tier": 1,
        "reversible": "可逆：重新下发同样的注入参数即可复现",
        "why": "只清应用内存里的注入变量，不动部署、不动流量、不重启进程",
        "impl": "admin_reset",
        # 需要列出 Pod 才能拿到副本 IP 去调 /admin/reset
        "rbac": [("", "pods", ["get", "list"])],
    },
    "rollout_restart": {
        "desc": "滚动重启 deployment",
        "risk": "中",
        "tier": 2,
        "reversible": "可逆：滚动重启，期间副本逐个替换",
        "why": "v1 唯一保留的动作；对注入类是绕路（重启会顺带清掉内存状态）",
        "impl": "kubectl_rollout",
        # 滚动重启 = 读 deployment + patch
        "rbac": [("apps", "deployments", ["get", "list", "patch"]),
                 ("", "pods", ["get", "list"])],
    },
    "patch_selector": {
        "desc": "把 Service 选择器改回与 Pod 标签匹配的值",
        "risk": "中",
        "tier": 2,
        "reversible": "可逆：原选择器会记进执行结果，随时可改回",
        "why": ("选择器与 Pod 标签不匹配时端点为空、请求进不来；"
                "正确的值可以从 Pod 实际标签反推出来（目标值可推断）"),
        "impl": "patch_selector",
        "rbac": [("", "services", ["get", "list", "patch"]),
                 ("", "endpoints", ["get", "list"]),
                 ("", "pods", ["get", "list"])],
    },
    "restore_selector": {
        "desc": "把 Service 选择器改回一个**指定值**（用于撤销 patch_selector）",
        "risk": "中",
        "tier": 2,
        "reversible": "可逆：同样是改选择器",
        "why": ("撤销 patch_selector 时必须把原选择器原样写回；"
                "不能靠'再推断一次'——反推只会再次得到当前正确值"),
        "impl": "restore_selector",
        "rbac": [("", "services", ["get", "list", "patch"]),
                 ("", "endpoints", ["get", "list"])],
    },
    "delete_pod": {
        "desc": "删除一个卡住的 Pod，让它由 ReplicaSet 重建",
        "risk": "中",
        "tier": 2,
        "reversible": "可逆：ReplicaSet 会立即重建新 Pod（名字可能不同）",
        "why": ("Pod 卡在 ImagePullBackOff / CrashLoopBackOff / 探针失败时，"
                "重建一个新 Pod 常能恢复（前提是根因已消除）；"
                "目标就是观测到的那个坏 Pod，不需要人给参数"),
        "impl": "delete_pod",
        "rbac": [("", "pods", ["get", "list", "delete"])],
    },
    "rollout_undo": {
        "desc": "回退到上一个版本（rollout undo）",
        "risk": "中",
        "tier": 2,
        "reversible": "可逆：再回退一次就回到当前版本（revision 会继续前进）",
        "why": "发布类故障（镜像 tag 写错、新版本起不来）的标准处置；只换镜像版本，不动配置",
        "impl": "kubectl_rollout_undo",
        # ⚠️ rollout undo 要先读 ReplicaSet 才能定位"上一版"，
        #    少了 replicasets 的读权限会在执行期被墙拦下（实测踩过）。
        "rbac": [("apps", "deployments", ["get", "list", "patch"]),
                 ("apps", "replicasets", ["get", "list"]),
                 ("", "pods", ["get", "list"])],
    },
}

# 明确不做自动化的动作，附理由。这张表本身就是设计结论。
NOT_EXECUTABLE = {
    "扩容副本数": "节点内存余量不足（web01/web02 都是 2-3G 级），扩容有 OOM 风险",
    "提高并发度上限": "改的是应用业务参数，不应由自动化直接改",
    "提高容器资源 limit": "影响同节点其他负载，需人评估",
    "回滚镜像版本": "需要版本与业务视角判断，不适合自动化",
}


class BoundaryViolation(Exception):
    """越过写入边界。不捕获、不降级，直接失败。"""


# ============================ 2. 基础设施 ============================

# 受限身份：设了 AIOPS2_KUBECONFIG 就一律走这个 kubeconfig（ServiceAccount 权限墙）
KUBECONFIG = os.environ.get("AIOPS2_KUBECONFIG", "").strip()


def _kubectl(args, timeout=30):
    """
    所有 kubectl 调用统一走这里。

    ⭐ 设了 AIOPS2_KUBECONFIG 时，一律带 --kubeconfig ——
       这样"能做什么"由集群的 RBAC 决定，而不是靠代码里的 NS 常量。
       代码写错、或者有人改了常量，权限墙仍然拦得住。
    """
    args = list(args)
    if KUBECONFIG:
        if not Path(KUBECONFIG).exists():
            raise BoundaryViolation("AIOPS2_KUBECONFIG 指向的文件不存在: %s" % KUBECONFIG)
        args[1:1] = ["--kubeconfig", KUBECONFIG]
    p = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    err = p.stderr.strip()
    if "Forbidden" in err or "forbidden" in err:
        # ⭐ 不只说"被拒"，还要告诉调用方**接下来该怎么办**。
        #    否则模型（或人）会原样重试同一个动作，白烧一轮。
        raise BoundaryViolation(
            "权限墙拒绝: %s\n"
            "（被拒说明：当前身份没有该权限，或动作越过了允许的边界。"
            "不要原样重试——改用只读诊断、换一个权限范围内的动作，或交给人处理。）"
            % err[:200])
    return {"rc": p.returncode, "out": p.stdout.strip(), "err": err}


def _http(url, payload=None, timeout=8.0):
    data = None
    headers = {}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers,
                                 method="POST" if data else "GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")
    except Exception as e:
        return 0, "%s: %s" % (type(e).__name__, e)


def pod_ips(app):
    r = _kubectl(["kubectl", "-n", NS, "get", "pod", "-l", "app=%s" % app,
                  "-o", "json"])
    if r["rc"] != 0:
        raise BoundaryViolation("取 pod 失败: %s" % r["err"][:200])
    d = json.loads(r["out"])
    return [it["status"]["podIP"] for it in d.get("items") or []
            if it.get("status", {}).get("podIP")]


def inject_state(app):
    """读某个角色的当前注入参数（只读）"""
    out = {}
    for ip in pod_ips(app):
        st, txt = _http("http://%s:8000/admin/inject" % ip)
        if st == 200:
            try:
                out[ip] = json.loads(txt)
            except json.JSONDecodeError:
                out[ip] = {"raw": txt[:200]}
        else:
            out[ip] = {"error": "HTTP %s" % st}
    return out


def injection_active(state):
    """从 /admin/inject 的返回里判断有没有真的在注入"""
    keys = ("delay_ms", "tail_delay_ms", "tail_ratio", "error_rate",
            "leak_kb")
    active = {}
    for ip, v in (state or {}).items():
        if not isinstance(v, dict) or "error" in v:
            continue
        inj = v.get("inject") if isinstance(v.get("inject"), dict) else v
        hot = {k: inj.get(k) for k in keys if inj.get(k)}
        if hot:
            active[ip] = hot
    return active


# ============================ 3. 前置检查 / 执行 ============================

def _observed_broken_deploys():
    """
    从观测里找"有问题的" deployment：就绪数不足，或有 Pod 卡在 waiting。

    ⭐ 目标不由模型指定，由观测决定 —— 和 reset_inject 是同一个原则。
       否则模型说"动 ai-infer"就动 ai-infer，说错了也照做。
    """
    bad = {}
    r = _kubectl(["kubectl", "-n", NS, "get", "deploy", "-o", "json"])
    if r["rc"] == 0:
        try:
            for d in json.loads(r["out"]).get("items", []):
                name = d["metadata"]["name"]
                want = d["spec"].get("replicas") or 0
                st = d.get("status") or {}
                ready = st.get("readyReplicas") or 0
                if ready < want:
                    bad[name] = "就绪 %s/%s" % (ready, want)
        except Exception:
            pass
    p = _kubectl(["kubectl", "-n", NS, "get", "pod", "-o", "json"])
    if p["rc"] == 0:
        try:
            for it in json.loads(p["out"]).get("items", []):
                labels = it["metadata"].get("labels") or {}
                app = labels.get("app")
                cs = it["status"].get("containerStatuses") or [{}]
                w = ((cs[0].get("state") or {}).get("waiting") or {}).get("reason")
                if app and w:
                    bad.setdefault(app, "Pod 卡在 %s" % w)
        except Exception:
            pass
    return bad



def _infer_selector(svc_name, svcs, pods_items):
    """从一个 Service 现选择器的 key 出发，按 Pod 标签反推该填什么。

    返回 (ok, new_selector, detail)。ok=False 时 detail 说明为什么不能推。
    判据（三条都要满足）：
      1. 每个 key 在 Pod 上都有值（没有就说明这不是选择器写错，别猜）
      2. 反推值与现值不同（相同说明不是选择器问题）
      3. 反推值至少命中一个**就绪** Pod（否则改了也是空端点）
    """
    svc = next((s for s in svcs if s["metadata"]["name"] == svc_name), None)
    if not svc:
        return (False, None, "找不到 Service %s" % svc_name)
    cur = svc["spec"].get("selector") or {}
    if not cur:
        return (False, None, "Service %s 没有选择器（ExternalName?）" % svc_name)
    cand, why = {}, []
    for k in cur:
        vals = {}
        for it in pods_items:
            v = (it["metadata"].get("labels") or {}).get(k)
            if v:
                cs = it["status"].get("containerStatuses") or [{}]
                vals[v] = vals.get(v, 0) + (2 if cs[0].get("ready") else 1)
        if not vals:
            return (False, None, "Pod 上没有标签 %r，无法反推" % k)
        best = max(vals.items(), key=lambda kv: kv[1])
        cand[k] = best[0]
        why.append("%s=%s(票数%d)" % (k, best[0], best[1]))
    if cand == cur:
        return (False, None, "反推值 %s 与现值相同，不是选择器问题"
                % json.dumps(cand, ensure_ascii=False))
    hit = 0
    for it in pods_items:
        lb = it["metadata"].get("labels") or {}
        cs = it["status"].get("containerStatuses") or [{}]
        if all(lb.get(k) == v for k, v in cand.items()) and cs[0].get("ready"):
            hit += 1
    if hit == 0:
        return (False, None, "反推值 %s 命中 0 个就绪 Pod，拒绝"
                % json.dumps(cand, ensure_ascii=False))
    return (True, cand, "%s: %s → %s（%s，命中 %d 个就绪 Pod）"
            % (svc_name, json.dumps(cur, ensure_ascii=False),
               json.dumps(cand, ensure_ascii=False), "、".join(why), hit))

def precheck(action, target=None):
    """
    执行前的前置条件。返回 (ok, target, detail)。

    ⭐ 这里做的事很关键：**目标不是模型说的，是观测到的**。
       哪个 deployment 身上真有注入，就动哪个；观测不到就不许动。
    """
    if action not in EXECUTABLE:
        raise BoundaryViolation(
            "动作 %r 不在白名单内；不做自动化的理由参考 NOT_EXECUTABLE: %s"
            % (action, NOT_EXECUTABLE.get(action, "未知动作")))

    if action == "reset_inject":
        found = {}
        for app in ROLES:
            act = injection_active(inject_state(app))
            if act:
                found[app] = act
        if not found:
            return (False, target,
                    "未观测到任何注入痕迹（两个角色 /admin/inject 均为空），"
                    "reset_inject 不适用")
        if target in found:
            return (True, target, "目标有注入: %s" % json.dumps(
                found[target], ensure_ascii=False)[:200])
        # 模型没指定或指错了：按观测结果选唯一有注入的那个
        if len(found) == 1:
            only = list(found)[0]
            return (True, only, "按观测结果选定目标 %s（有注入）" % only)
        return (False, target, "多个角色都有注入 %s，需人指定目标"
                % list(found))

    if action in ("rollout_restart", "rollout_undo") and target not in ROLES:
        # 模型没指定目标 → 用观测推断（哪个 deployment 真的有问题）
        bad = _observed_broken_deploys()
        if len(bad) == 1:
            target = list(bad)[0]
            print("  · 按观测结果选定目标 %s（%s）" % (target, bad[target]))
        elif len(bad) > 1:
            return (False, target, "观测到多个异常 deployment %s，需人指定目标"
                    % json.dumps(bad, ensure_ascii=False))
        else:
            return (False, target, "未观测到异常的 deployment，%s 不适用" % action)

    if action == "rollout_restart":
        if target not in ROLES:
            return (False, target, "目标必须是 %s 之一，收到 %r" % (list(ROLES), target))
        r = _kubectl(["kubectl", "-n", NS, "get", "deploy", target, "-o", "json"])
        if r["rc"] != 0:
            return (False, target, "目标不存在: %s" % r["err"][:200])
        return (True, target, "deployment/%s 存在" % target)

    if action == "patch_selector":
        # 目标 = Service 名（可用逗号给多个）。不给就自动挑"端点为空且选择器写错"的。
        d = _kubectl(["kubectl", "-n", NS, "get", "svc", "-o", "json"])
        if d["rc"] != 0:
            return (False, target, "读不到 Service: %s" % d["err"][:150])
        svcs = json.loads(d["out"]).get("items") or []
        eps = _kubectl(["kubectl", "-n", NS, "get", "endpoints", "-o", "json"])
        ep_count = {}
        if eps["rc"] == 0:
            for ep in json.loads(eps["out"]).get("items") or []:
                ep_count[ep["metadata"]["name"]] = sum(
                    len(x.get("addresses") or []) for x in (ep.get("subsets") or []))
        pods = _kubectl(["kubectl", "-n", NS, "get", "pod", "-o", "json"])
        if pods["rc"] != 0:
            return (False, target, "读不到 Pod: %s" % pods["err"][:150])
        pods_items = json.loads(pods["out"]).get("items") or []

        if target:
            wanted = [x.strip() for x in str(target).split(",") if x.strip()]
        else:
            wanted = [s["metadata"]["name"] for s in svcs
                      if ep_count.get(s["metadata"]["name"], 0) == 0
                      and (s["spec"].get("selector") or {})]
            if not wanted:
                return (False, target, "没有端点为空且带选择器的 Service，patch_selector 不适用")

        oks, details, inferred = [], [], {}
        for name in wanted:
            ok, sel, detail = _infer_selector(name, svcs, pods_items)
            oks.append(ok)
            details.append(("✓ " if ok else "✗ ") + detail)
            if ok:
                inferred[name] = sel
        if all(oks) and inferred:
            # ⭐ 多个 Service 一起坏（ClusterIP + NodePort 很常见）时全部修，
            #    它们的反推值各自独立验证过，不是"顺手多改一个"。
            return (True, ",".join(inferred.keys()), "；".join(details))
        return (False, target, "；".join(details))

    if action == "delete_pod":
        # 目标 = Pod 名；不给就挑"未就绪且有 waiting_reason"的那个
        pods = _kubectl(["kubectl", "-n", NS, "get", "pod", "-o", "json"])
        if pods["rc"] != 0:
            return (False, target, "读不到 Pod: %s" % pods["err"][:150])
        items = json.loads(pods["out"]).get("items") or []
        bad = []
        for it in items:
            cs = it["status"].get("containerStatuses") or [{}]
            w = ((cs[0].get("state") or {}).get("waiting") or {}).get("reason")
            if w or not cs[0].get("ready"):
                bad.append((it["metadata"]["name"], w, bool(cs[0].get("ready"))))
        if not bad:
            return (False, target, "没有未就绪的 Pod，delete_pod 不适用")
        names = [b[0] for b in bad]
        if target and target in names:
            pick = next(b for b in bad if b[0] == target)
        elif len(bad) == 1:
            pick = bad[0]
        else:
            return (False, target, "有多个未就绪 Pod %s，需人指定" % names)
        return (True, pick[0],
                "Pod %s 未就绪（waiting=%s, ready=%s），删除后会由 ReplicaSet 重建"
                % (pick[0], pick[1], pick[2]))

    if action == "rollout_undo":
        if target not in ROLES:
            return (False, target, "目标必须是 %s 之一，收到 %r" % (list(ROLES), target))
        r = _kubectl(["kubectl", "-n", NS, "get", "deploy", target, "-o", "json"])
        if r["rc"] != 0:
            return (False, target, "目标不存在: %s" % r["err"][:200])
        rev = None
        try:
            ann = json.loads(r["out"]).get("metadata", {}).get("annotations", {})
            rev = ann.get("deployment.kubernetes.io/revision")
        except Exception:
            pass
        # 只有一个版本时"回退"无从谈起 —— 这种情况要拦住，别让计划看起来可执行
        if rev is not None:
            try:
                if int(rev) <= 1:
                    return (False, target,
                            "deployment/%s 只有 1 个 revision，没有可回退的版本" % target)
            except ValueError:
                pass
        return (True, target, "deployment/%s 存在，当前 revision=%s" % (target, rev))

    return (False, target, "未实现的前置检查")


def apply(action, target, params=None):
    """
    ⭐ 唯一写集群的函数。执行时**再校验一次**白名单（纵深防御：
       即使计划文件被人手改过，这里也拦得住）。
    """
    if action not in EXECUTABLE:
        raise BoundaryViolation("执行期校验失败：动作 %r 不在白名单" % action)
    if NS != _P.ns():                      # 边界 1：空间
        raise BoundaryViolation("命名空间 %r 不在允许列表" % NS)

    impl = EXECUTABLE[action]["impl"]
    t0 = time.time()

    if impl == "admin_reset":
        if target not in ROLES:
            raise BoundaryViolation("目标 %r 不在 %s" % (target, list(ROLES)))
        results = {}
        for ip in pod_ips(target):
            st, txt = _http("http://%s:8000/admin/reset" % ip, {})
            results[ip] = {"status": st, "body": txt[:120]}
        ok = all(v["status"] == 200 for v in results.values()) and bool(results)
        return {"action": action, "target": target, "ok": ok,
                "per_pod": results, "elapsed_s": round(time.time() - t0, 2)}

    if impl == "patch_selector":
        names = [x.strip() for x in str(target).split(",") if x.strip()]
        old_map, new_map, cmds, errs = {}, {}, [], []
        for name in names:
            cur = _kubectl(["kubectl", "-n", NS, "get", "svc", name, "-o", "json"])
            old_sel = {}
            if cur["rc"] == 0:
                old_sel = json.loads(cur["out"])["spec"].get("selector") or {}
            ok, _tgt, detail = precheck("patch_selector", name)
            if not ok:
                raise BoundaryViolation("执行期复核失败：%s" % detail)
            d = _kubectl(["kubectl", "-n", NS, "get", "pod", "-o", "json"])
            svcs = [json.loads(_kubectl(["kubectl", "-n", NS, "get", "svc", name,
                                         "-o", "json"])["out"])]
            cand = {}
            for k in old_sel:
                vals = {}
                for it in json.loads(d["out"]).get("items") or []:
                    v = (it["metadata"].get("labels") or {}).get(k)
                    if v:
                        cs = it["status"].get("containerStatuses") or [{}]
                        vals[v] = vals.get(v, 0) + (2 if cs[0].get("ready") else 1)
                if vals:
                    cand[k] = max(vals.items(), key=lambda kv: kv[1])[0]
            r = _kubectl(["kubectl", "-n", NS, "patch", "svc", name, "--type=merge",
                          "-p", json.dumps({"spec": {"selector": cand}})])
            old_map[name] = old_sel
            new_map[name] = cand
            cmds.append("%s: %s → %s" % (name, json.dumps(old_sel, ensure_ascii=False),
                                         json.dumps(cand, ensure_ascii=False)))
            if r["rc"] != 0:
                errs.append("%s: %s" % (name, r["err"][:120]))
        return {"action": action, "target": target, "ok": not errs,
                "old_selector": list(old_map.values())[0] if old_map else {},
                "old_selectors": old_map,          # ⭐ 撤销要用它（可能多个服务）
                "new_selector": list(new_map.values())[0] if new_map else {},
                "new_selectors": new_map,
                "cmd": "；".join(cmds),
                "out": "", "err": "；".join(errs)[:300],
                "elapsed_s": round(time.time() - t0, 2)}

    if impl == "restore_selector":
        by_svc = (params or {}).get("selectors_by_service") or {}
        sel = (params or {}).get("selector")
        if by_svc:
            targets = list(by_svc.keys())
        elif isinstance(sel, dict) and sel:
            targets = [x.strip() for x in str(target).split(",") if x.strip()]
            by_svc = {t: sel for t in targets}
        else:
            raise BoundaryViolation("restore_selector 必须显式给 selector 或 "
                                    "selectors_by_service（撤销就是把原值写回）")
        errs, cmds = [], []
        for t in targets:
            r = _kubectl(["kubectl", "-n", NS, "patch", "svc", t, "--type=merge",
                          "-p", json.dumps({"spec": {"selector": by_svc[t]}})])
            cmds.append("%s → %s" % (t, json.dumps(by_svc[t], ensure_ascii=False)))
            if r["rc"] != 0:
                errs.append("%s: %s" % (t, r["err"][:120]))
        return {"action": action, "target": target, "ok": not errs,
                "restored": by_svc, "cmd": "；".join(cmds),
                "out": "", "err": "；".join(errs)[:300],
                "elapsed_s": round(time.time() - t0, 2)}

        r = _kubectl(["kubectl", "-n", NS, "patch", "svc", target, "--type=merge",
                      "-p", json.dumps({"spec": {"selector": sel}})])
        return {"action": action, "target": target, "ok": r["rc"] == 0,
                "new_selector": sel,
                "cmd": "kubectl -n %s patch svc %s （selector → %s）"
                       % (NS, target, json.dumps(sel, ensure_ascii=False)),
                "out": r["out"][:200], "err": r["err"][:200],
                "elapsed_s": round(time.time() - t0, 2)}

    if impl == "delete_pod":
        ok, _tgt, detail = precheck("delete_pod", target)
        if not ok:
            raise BoundaryViolation("执行期复核失败：%s" % detail)
        r = _kubectl(["kubectl", "-n", NS, "delete", "pod", target,
                      "--wait=false"], timeout=60)
        return {"action": action, "target": target, "ok": r["rc"] == 0,
                "cmd": "kubectl -n %s delete pod %s" % (NS, target),
                "note": "由 ReplicaSet 重建；新 Pod 名字会变",
                "out": r["out"][:200], "err": r["err"][:200],
                "elapsed_s": round(time.time() - t0, 2)}

    if impl == "kubectl_rollout_undo":
        # 先看上一版是什么，留痕（审计里能说清"退到了哪个 revision / 哪个镜像"）
        hist = _kubectl(["kubectl", "-n", NS, "rollout", "history",
                         "deployment", target], timeout=30)
        r = _kubectl(["kubectl", "-n", NS, "rollout", "undo",
                      "deployment", target], timeout=60)
        return {"action": action, "target": target, "ok": r["rc"] == 0,
                "cmd": "kubectl -n %s rollout undo deployment/%s" % (NS, target),
                "history_before": hist["out"][-300:],
                "out": r["out"][:200], "err": r["err"][:200],
                "elapsed_s": round(time.time() - t0, 2)}

    if impl == "kubectl_rollout":
        r = _kubectl(["kubectl", "-n", NS, "rollout", "restart",
                      "deployment", target], timeout=60)
        return {"action": action, "target": target, "ok": r["rc"] == 0,
                "cmd": "kubectl -n %s rollout restart deployment/%s" % (NS, target),
                "out": r["out"][:200], "err": r["err"][:200],
                "elapsed_s": round(time.time() - t0, 2)}

    raise BoundaryViolation("未实现的动作实现: %r" % impl)


def verify_availability(target):
    """
    可用性类修复后的验证：**不看延迟，看"起来没有"**。

    延迟类的验证靠探针（p50/p99），但可用性类故障的特征是
    "指标一直正常、只是有个副本没起来"，探针根本反映不出来。
    所以这里查三件事：
      1) 目标 deployment 的 Pod 是否全部 Running + Ready
      2) 就绪副本数是否达到期望副本数
      3) 选择该 Pod 的 Service 端点是否 > 0
    """
    def _k(*args):
        return _kubectl(["kubectl", "-n", NS] + list(args), timeout=30)

    dep = _k("get", "deployment", target, "-o", "json")
    want, ready_want = None, None
    if dep["rc"] == 0:
        try:
            d = json.loads(dep["out"])
            want = d["spec"].get("replicas")
            ready_want = (d.get("status") or {}).get("readyReplicas")
        except Exception:
            pass

    pods = _k("get", "pod", "-l", "app=%s" % target, "-o", "json")
    total = ready = 0
    not_ready = []
    if pods["rc"] == 0:
        try:
            for it in json.loads(pods["out"]).get("items", []):
                total += 1
                cs = it["status"].get("containerStatuses") or [{}]
                w = ((cs[0].get("state") or {}).get("waiting") or {}).get("reason")
                if cs[0].get("ready") and not w:
                    ready += 1
                else:
                    not_ready.append({"pod": it["metadata"]["name"],
                                      "waiting": w,
                                      "ready": cs[0].get("ready")})
        except Exception:
            pass

    eps = _k("get", "endpoints", "-o", "json")
    ep_ok, ep_total = True, 0
    if eps["rc"] == 0:
        try:
            for ep in json.loads(eps["out"]).get("items", []):
                svc = ep["metadata"]["name"]
                n = sum(len(s.get("addresses") or [])
                        for s in ep.get("subsets") or [])
                if svc.startswith(target):
                    ep_total += n
                    if n == 0:
                        ep_ok = False
        except Exception:
            pass

    checks = {
        "所有 Pod 就绪": total > 0 and ready == total,
        "就绪数达到期望": want is None or (ready_want or 0) >= (want or 0),
        "端点非空": ep_total > 0,
    }
    passed = sum(1 for v in checks.values() if v)
    verdict = ("recovered" if passed == len(checks)
               else "partial" if passed else "failed")
    return {
        "verdict": verdict,
        "checks": checks,
        "detail": {"pods_total": total, "pods_ready": ready,
                   "not_ready": not_ready, "endpoints_for_target": ep_total,
                   "want_replicas": want, "ready_replicas": ready_want},
    }


# ============================ 4. 观测与验证 ============================

def probe(n=5):
    """
    验证需要**新样本**。不打探针，看到的是故障期的旧样本，会误判成"没治好"。
    探针请求量很小，且会在审计里留痕。

    ⭐ 这里记录**每个探针的耗时**：修复之后请求不再慢，就不会再产生慢日志，
       所以"日志里没有注入痕迹"和"根本没有流量"是分不开的。
       直接量探针自己的耗时，才是不吃观测滞后的证据。
    """
    codes, durs = {}, []
    for i in range(n):
        t0 = time.time()
        st, _ = _http("http://192.168.2.128:30089/infer",
                      {"prompt": "selfheal-probe-%d-%d" % (time.time_ns(), i)},
                      timeout=30)
        durs.append(round((time.time() - t0) * 1000.0, 1))
        codes[str(st)] = codes.get(str(st), 0) + 1
    ordered = sorted(durs)
    mid = ordered[len(ordered) // 2] if ordered else None
    return {"codes": codes, "durations_ms": durs,
            "p50_ms": mid,
            "max_ms": max(durs) if durs else None,
            "min_ms": min(durs) if durs else None,
            "n": n}


def inject_cleared(app):
    """目标角色的注入变量是否已全部归零（读 /admin/inject，无采样滞后）"""
    try:
        return not bool(injection_active(inject_state(app)))
    except BoundaryViolation:
        return False


def observe():
    """采一次三证据快照，用于执行前后对比"""
    import aiops2_tools as T
    snap = {"ts": time.time()}

    tr = T.call_tool("get_traffic") or {}
    lat = T.call_tool("get_latency") or {}
    snap["metrics"] = {
        "qps": tr.get("qps"),
        "error_rate_5xx": tr.get("error_rate_5xx"),
        "p50_ms": lat.get("p50_ms"),
        "p99_ms": lat.get("p99_ms"),
    }

    logs = T.call_tool("get_logs", {"minutes": 3, "limit": 20}) or {}
    entries = logs.get("entries") or []
    inj = [e.get("inject_ms") for e in entries if e.get("inject_ms")]
    tot = [e.get("total_ms") for e in entries if e.get("total_ms")]
    snap["logs"] = {
        "event_counts": logs.get("event_counts") or {},
        "error_reasons": logs.get("error_reasons") or {},
        "max_inject_ms": max(inj) if inj else 0,
        "max_total_ms": max(tot) if tot else 0,
        "n_entries": len(entries),
    }

    slow = T.call_tool("get_slow_traces", {"minutes": 5, "min_duration_ms": 100,
                                           "limit": 3}) or {}
    snap["traces"] = {
        "matched": slow.get("matched"),
        "top_durations": sorted([t.get("duration_ms") for t in
                                 (slow.get("traces") or []) if t.get("duration_ms")],
                                reverse=True)[:3],
    }
    return snap


def attribute_slow(minutes=5, limit=10):
    """
    动作之后还是慢，慢在哪一段？

    这是验证层的"再归因"：从最近的结构化日志里，看 total_ms 主要由谁贡献
    （注入 / 后端调用 / 排队）。用来区分两种完全不同的情况：

        · 注入还在                  → 没修好
        · 注入已是 0，慢在后端/建连  → 修好了，但环境在抖（DNS、依赖抖动）

    实测依据：有一次探针中位 1345ms、最慢 3372ms，看着像"没修好"，
    但日志显示 total=3105ms 里 backend=3105ms、inject=0.0ms ——
    慢在调后端那一段，跟我们清的注入无关。
    """
    import aiops2_tools as T
    try:
        r = T.call_tool("get_logs", {"minutes": minutes, "limit": limit}) or {}
    except Exception as e:
        return {"error": "%s: %s" % (type(e).__name__, e)}
    ents = r.get("entries") or []
    if not ents:
        return {"n": 0, "dominant": "unknown"}

    def mx(key):
        vals = [float(e.get(key) or 0) for e in ents]
        return max(vals) if vals else 0.0

    inj, be, qw, tot = mx("inject_ms"), mx("backend_ms"), mx("queue_wait_ms"), mx("total_ms")
    dominant = max((("inject", inj), ("backend", be), ("queue", qw)),
                   key=lambda kv: kv[1])
    return {
        "n": len(ents),
        "max_total_ms": round(tot, 1),
        "max_inject_ms": round(inj, 1),
        "max_backend_ms": round(be, 1),
        "max_queue_wait_ms": round(qw, 1),
        "dominant": dominant[0] if dominant[1] else "unknown",
    }


def judge_recovery(before, after, phase="fast", probe_info=None, cleared=None,
                   attribution=None):
    """
    可审计的判定规则（写进论文就是这张表）：

      fast（执行后十几秒，不等观测窗口）
        A 无错误响应   探针全部返回 2xx
        B 探针延迟回落 探针中位耗时 <= max(200ms, 前值 P99 * 0.7)
        C 注入变量归零 目标 deployment 的 /admin/inject 全部为 0

      steady（执行后 145 秒，指标窗口滚过去）
        A 错误率       after.err  <= max(0.01, before.err * 0.2)
        B 探针延迟回落 再打一批探针，中位耗时 <= 同一个门槛
        C 注入变量归零 同上

    ⚠️ 为什么延迟判据都用探针，不用指标分位：
       实测发现低流量下（qps≈0.1~0.2）两分钟窗口只有十几个样本，
       **P99 实际上等于最大值**——一个 5 秒的瞬时抖动就把 P99 顶到 2.4 秒，
       而同期真实请求只有 10 毫秒。用这种分位判"治好了没"，判的是运气。
       所以延迟用我们自己发的探针（样本量已知、无窗口滞后），
       指标分位只作为诊断信息留档。

    ⚠️ 为什么 C 不看日志：修复之后请求不再慢，就不会再产生 request_end 慢日志，
       "日志里没有注入痕迹"和"没有流量"分不开。所以 C 读 /admin/inject 这个
       无采样滞后的直接状态。

    全真 → recovered；部分 → partial；全假 → failed
    """
    m0, m1 = before.get("metrics") or {}, after.get("metrics") or {}
    l0 = before.get("logs") or {}

    def num(x, d=0.0):
        return d if x is None else float(x)

    err0, err1 = num(m0.get("error_rate_5xx")), num(m1.get("error_rate_5xx"))
    p99_0, p99_1 = num(m0.get("p99_ms")), num(m1.get("p99_ms"))
    limit = max(200.0, p99_0 * 0.7)

    p = probe_info or {}
    codes = [str(c) for c in (p.get("codes") or {})]
    p50 = p.get("p50_ms")
    latency_ok = (p50 is not None and float(p50) <= limit)

    if phase == "fast":
        checks = {
            "A_无错误响应": bool(codes) and all(c.startswith("2") for c in codes),
            "B_探针延迟回落": latency_ok,
            "C_注入变量归零": bool(cleared),
        }
    else:
        checks = {
            "A_错误率": err1 <= max(0.01, err0 * 0.2),
            "B_探针延迟回落": latency_ok,
            "C_注入变量归零": bool(cleared),
        }

    passed = sum(1 for v in checks.values() if v)
    verdict = ("recovered" if passed == len(checks)
               else "partial" if passed else "failed")

    # 动作之后还是慢，但慢的不是我们清掉的那个东西 -> 环境抖动，不是没修好
    note = None
    if (phase == "steady" and verdict == "partial" and attribution
            and (attribution.get("max_inject_ms") or 0) == 0
            and attribution.get("dominant") in ("backend", "queue")):
        verdict = "recovered_with_noise"
        note = ("注入已清除，但端到端仍偏慢；日志显示慢在 %s（%.1fms，inject=0）。"
                "判定为恢复了、但环境有抖动 —— 建议查 DNS / 依赖服务。"
                % (attribution.get("dominant"),
                   attribution.get("max_backend_ms")
                   if attribution.get("dominant") == "backend"
                   else attribution.get("max_queue_wait_ms") or 0))

    return {
        "phase": phase,
        "verdict": verdict,
        "checks": checks,
        "note": note,
        "attribution": attribution,
        "limit_ms": round(limit, 1),
        # 这里保留原始值（可能是 None），不要用 0.0 顶替 —— 显示成 0 会误导人
        "before": {"p99_ms": m0.get("p99_ms"), "error_rate": m0.get("error_rate_5xx"),
                   "max_inject_ms": l0.get("max_inject_ms")},
        "after": {"p99_ms": m1.get("p99_ms"), "error_rate": m1.get("error_rate_5xx"),
                  "probe_p50_ms": (probe_info or {}).get("p50_ms"),
                  "probe_max_ms": (probe_info or {}).get("max_ms"),
                  "probe_codes": (probe_info or {}).get("codes"),
                  "inject_cleared": bool(cleared)},
    }


if __name__ == "__main__":
    import sys
    cmd = sys.argv[1] if len(sys.argv) > 1 else "info"
    if cmd == "info":
        print("可执行动作（白名单）：")
        for k, v in EXECUTABLE.items():
            print("  %-16s 风险=%s  可逆=%s" % (k, v["risk"], v["reversible"]))
            print("      %s" % v["desc"])
        print("\n明确不做自动化：")
        for k, v in NOT_EXECUTABLE.items():
            print("  %-16s %s" % (k, v))
    elif cmd == "state":
        for app in ROLES:
            act = injection_active(inject_state(app))
            print("%s: %s" % (app, json.dumps(act, ensure_ascii=False) or "无注入"))
    elif cmd == "observe":
        print(json.dumps(observe(), ensure_ascii=False, indent=2))
    elif cmd == "probe":
        n = int(sys.argv[2]) if len(sys.argv) > 2 else 5
        print(json.dumps(probe(n), ensure_ascii=False, indent=2))
    else:
        print("用法: python3 actions.py [info|state|observe|probe [n]]")
