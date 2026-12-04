"""
AIOps Agent v2 · 工具层

和 v1 的区别
------------
v1 只有 6 个**指标**工具。它能判"是什么故障"，但到不了"为什么"——
因为"为什么"藏在日志和链路里，而 v1 没有任何查这两者的手段。

v2 在指标之外增加了两个新证据源：
    · get_logs          查 ES 里的结构化日志（带 trace_id）
    · get_slow_traces   列出最近的慢请求链路
    · get_trace_detail  看一条链路的完整阶段拆解

设计原则（与 v1 一致，必须守住）
--------------------------------
1. **工具只返回原始数据，不给结论。**
   不返回 "backend_is_slow": true 这种判断。判断是模型的事。
   否则"有/无决策树"的消融就没意义了。

2. **不让模型写查询语句。**
   PromQL / ES DSL / Tempo 参数全部预置。模型只决定"调哪个工具"。

3. **工具的划分对应"证据来源"，不是对应"结论"。**
   指标 / 日志 / 链路 —— 三种来源，三组工具。

4. **每个工具都返回 `window` 或 `range`，说明这个数覆盖多长时间。**
   模型必须知道"我看到的数属于哪个时间段"。

零依赖
------
只用标准库 urllib，不装 requests/elasticsearch 客户端。
web01 上没装这些，而且不想为了查个日志引一堆依赖。
"""
from __future__ import annotations

import sys
from pathlib import Path
import json
import math
import sys
from pathlib import Path
import os
import re
import subprocess
import time
from datetime import datetime
import urllib.parse
import urllib.request

# ---------- 后端地址（都从宿主机可达）----------
PROM_URL = os.getenv("PROM_URL", "http://127.0.0.1:30090")
TEMPO_URL = os.getenv("TEMPO_URL", "http://127.0.0.1:30091")
ES_URL = os.getenv("ES_URL", "http://192.168.2.136:9200")
ES_INDEX = os.getenv("ES_INDEX", "k8s-logs-*")

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import aiops_profile as _P  # noqa: E402

NS = os.getenv("AIOPS_NS") or _P.ns()
# ⭐ 角色/应用名从 profile 读，不再写死 ai-infer / ai-backend
ROLE_FRONT = _P.role("frontend")
ROLE_BACK = _P.role("backend")
APP_FRONT = _P.app("frontend")
APP_BACK = _P.app("backend")
# ⭐ v2 的指标前缀。v1 用的是 aiinfer_，两者必须分开（见 解释/24）
P = _P.metric_prefix()

# 统一的 namespace 过滤，防止任何情况下串到别的命名空间
NSF = '{namespace="%s"' % NS
_ROLE_FRONT_SEL = _P.metric_sel("frontend")


# ============================ 底层 HTTP ============================

def _get_json(url: str, params: dict = None, timeout: float = 15.0):
    if params:
        url = url + "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def _post_json(url: str, body: dict, timeout: float = 15.0):
    req = urllib.request.Request(
        url, data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def _prom(expr: str):
    """查 Prometheus，返回第一个标量或 None"""
    try:
        d = _get_json(PROM_URL + "/api/v1/query", {"query": expr})
        if d.get("status") != "success":
            return None
        res = (d.get("data") or {}).get("result") or []
        return float(res[0]["value"][1]) if res else None
    except Exception:
        return None


def _prom_vec(expr: str):
    """查 Prometheus，返回**整个向量**：[{metric:{...}, value:float}, ...]

    ⭐ 与 _prom 的区别：_prom 只取第一个标量（适合 sum/rate 这类单值查询），
       但"按 Pod 拆分"必须拿到每一条 series，否则只能看到第一行。
    """
    try:
        d = _get_json(PROM_URL + "/api/v1/query", {"query": expr})
        if d.get("status") != "success":
            return []
        out = []
        for m in (d.get("data") or {}).get("result") or []:
            try:
                out.append({"metric": m.get("metric") or {},
                            "value": float(m["value"][1])})
            except Exception:
                pass
        return out
    except Exception:
        return []


def _r(x, mult: float = 1.0, nd: int = 2):
    """数值规范化：NaN / Inf → None（否则 json.dumps 会输出非法 JSON）"""
    if x is None:
        return None
    v = x * mult
    if math.isnan(v) or math.isinf(v):
        return None
    return round(v, nd)


# ============================ 一、指标工具 ============================
# 语义与 v1 完全一致，只换指标前缀 + 加 namespace 过滤

# ⚠️ 这里踩过一个坑：最初写成
#       NSF = '{namespace="%s"' % NS
#       _QPS = '...{%s,role="infer"}...' % NSF
#   模板里有一个 {，NSF 又自带一个 {，拼出来是 {{namespace=...}} 双花括号，
#   Prometheus 直接返回 HTTP 400，而工具把异常吞掉 → 全部返回 null。
#   现在统一用 _sel() 生成完整的选择器，不再手工拼花括号。
def _sel(*extra: str) -> str:
    """生成 PromQL 的 label 选择器，如 {namespace="aiops-v2",role="infer"}"""
    parts = ['namespace="%s"' % NS] + list(extra)
    return "{" + ",".join(parts) + "}"


_SCRAPE_INTERVAL_S = 15      # Prometheus 抓取间隔（本集群 15s）


def _freshness(sample: str, exists: bool = True) -> dict:
    """数据新鲜度 + 抓取健康。

    ⭐ 为什么需要（2026-12-03 讨论 A5）：
       Prometheus 的 series 停更后 5 分钟内 rate() 仍返回旧值，**不会立刻变 null**。
       所以"没有 null" != "数据新鲜"。网络故障时最危险——我们会拿几分钟前的数据说"正常"。

    返回：
      age_s        最后样本距今多少秒（None = 超过 lookback，查不到）
      stale        是否过期（age > 2×抓取间隔 + 5s，或查不到）
      targets_down 本命名空间里抓取失败的目标数（up==0）
      targets_total 抓取目标总数
    """
    out = {"sample": sample, "exists": bool(exists), "age_s": None, "stale": None,
           "targets_down": None, "targets_total": None}
    if not exists:
        # ⭐ 指标不存在（未埋点，或请求驱动指标还没被创建）时不能说"陈旧"——
        #    那是"看不见"，不是"旧数据"。混在一起会让判据误降级。
        out["note"] = "指标不存在（未埋点或无流量），无法判断新鲜度"
    else:
        try:
            v = _r(_prom('time() - max(timestamp({__name__="%s", namespace="%s"}))'
                         % (sample, NS)), nd=1)
            out["age_s"] = v
            out["stale"] = (v is None) or (v > 2 * _SCRAPE_INTERVAL_S + 5)
        except Exception:
            pass
    try:
        down = _r(_prom('count(up{job="kubernetes-pods", namespace="%s"} == 0)' % NS))
        total = _r(_prom('count(up{job="kubernetes-pods", namespace="%s"})' % NS))
        out["targets_down"] = int(down or 0)
        out["targets_total"] = int(total or 0)
    except Exception:
        pass
    return out


def _metric_exists(sample: str) -> bool:
    """这个指标在本命名空间里到底有没有。

    ⭐ 为什么需要：某个环境（比如 v1 应用）根本没埋 requests_total，
       查询返回 null。若不区分"没埋指标"和"没流量"，判据会把前者读成后者，
       得出"未见异常-无流量"——那不是诚实，是误判。
    """
    expr = 'count({__name__="%s", namespace="%s"})' % (sample, NS)
    try:
        v = _r(_prom(expr))
        return v is not None and v > 0
    except Exception:
        return False


_W = "2m"   # 统计窗口。Prometheus 抓取间隔 15s，1m 只有 4 个采样点会取到 null

_QPS = 'sum(rate(%srequests_total%s[%s]))' % (
    P, _sel(_ROLE_FRONT_SEL), _W)
_ERR = '(sum(rate(%srequests_total%s[%s])) or vector(0)) / clamp_min(%s, 0.000001)' % (
    P, _sel(_ROLE_FRONT_SEL, 'status=~"5.."'), _W, _QPS)
_ERR502 = '(sum(rate(%srequests_total%s[%s])) or vector(0)) / clamp_min(%s, 0.000001)' % (
    P, _sel(_ROLE_FRONT_SEL, 'status="502"'), _W, _QPS)
_H_Q = 'sum by (le) (rate(%slatency_seconds_bucket%s[%s]))' % (
    P, _sel(_ROLE_FRONT_SEL), _W)
_H_B = 'sum by (le) (rate(%sbackend_latency_seconds_bucket%s[%s]))' % (
    P, _sel(), _W)
_QUEUE = 'sum(%squeue_depth%s)' % (P, _sel(_ROLE_FRONT_SEL))
_INFL = 'sum(%sinflight%s)' % (P, _sel(_ROLE_FRONT_SEL))
_MEM = ('sum(container_memory_working_set_bytes{namespace="%s",container="%s"})'
        ' / 1048576') % (NS, APP_FRONT)


def _peak(expr: str, window: str = "2m"):
    return _prom('max_over_time((%s)[%s:5s])' % (expr, window))

def get_cpu(minutes: int = 10) -> dict:
    """CPU 使用 / 限额 / 节流，以及窗口内峰值。

    ⭐ 用途是"容量观察"，不是判故障：
       实测 CPU 从 0.01 核打到 2.57 核（250 倍）时，延迟与错误率毫无变化——
       此时正确结论是「未见异常 + 一条容量观察项」，而不是当成事故。
       反过来，如果 usage 贴着 limit 且 throttled 比例高，那才是"整体变慢"的机制。
    """
    sel = _sel('container!=""', 'container!="POD"')
    usage = _r(_prom("sum(rate(container_cpu_usage_seconds_total%s[2m]))" % sel))
    peak = _r(_prom(
        "max_over_time(sum(rate(container_cpu_usage_seconds_total%s[1m]))[%dm:1m])"
        % (sel, max(1, int(minutes)))))
    # ⭐ 为什么不用 kube_pod_container_resource_limits：
    #   实测它在这个集群只覆盖 monitoring 命名空间（46 条 series 全在 monitoring），
    #   取不到业务命名空间的 limit。改用 cadvisor 的 cgroup 原始值：
    #   quota/period 必须**逐容器相除再求和**，先把两个 sum 相除会算成平均值。
    _c = _sel('container!=""', 'container!="POD"')
    limit = _r(_prom('sum(container_spec_cpu_quota%s / container_spec_cpu_period%s)'
                     % (_c, _c)))
    thr = _prom("sum(rate(container_cpu_cfs_throttled_periods_total%s[2m]))" % _sel())
    per = _prom("sum(rate(container_cpu_cfs_periods_total%s[2m]))" % _sel())
    ratio = round(thr / per, 3) if (thr is not None and per) else None

    # ⭐ 按 Pod 拆分（2026-12-04 加）：
    #   只给 namespace 汇总会把"单 Pod 打满"平均掉——实测 CPU 压力注入后汇总只有
    #   usage=1.05/limit=6.0（17%，看着很闲），实际是两个 ai-infer Pod 在吃饱。
    #   判「资源竞争」必须能看见**哪个 Pod** 顶着 limit + 在节流。
    by_pod = []
    try:
        rows = _prom_vec('sum by (pod) (rate(container_cpu_usage_seconds_total%s[2m]))' % sel)
        lim = _prom_vec('sum by (pod) (container_spec_cpu_quota%s / container_spec_cpu_period%s)'
                        % (_c, _c))
        t_rows = _prom_vec('sum by (pod) (rate(container_cpu_cfs_throttled_periods_total%s[2m]))'
                           % _sel())
        p_rows = _prom_vec('sum by (pod) (rate(container_cpu_cfs_periods_total%s[2m]))' % _sel())

        def _as_map(res):
            out = {}
            for m in (res or []):
                out[m["metric"].get("pod")] = m["value"]
            return out

        um, lm = _as_map(rows), _as_map(lim)
        tm, pm = _as_map(t_rows), _as_map(p_rows)
        for pod, u in sorted(um.items(), key=lambda kv: -kv[1])[:6]:
            l = lm.get(pod)
            tp = tm.get(pod)
            pp = pm.get(pod)
            by_pod.append({
                "pod": pod,
                "usage_cores": round(u, 3),
                "limit_cores": round(l, 3) if l else None,
                "usage_pct": round(u / l * 100, 1) if l else None,
                "throttled_ratio": round(tp / pp, 3) if (tp is not None and pp) else None,
            })
    except Exception as e:
        by_pod = [{"error": "%s: %s" % (type(e).__name__, e)}]

    # 有没有单个 Pod 贴着 limit 又在被节流 —— 这就是「资源竞争」的指纹
    saturated = [p for p in by_pod
                 if isinstance(p.get("usage_pct"), (int, float)) and p["usage_pct"] >= 85
                 and isinstance(p.get("throttled_ratio"), (int, float))
                 and p["throttled_ratio"] >= 0.1]

    # ⭐ 节点级证据（2026-12-04 加）：
    #   node_load1 / node_cpu_seconds_total **没有 namespace 标签**，
    #   被我们的 namespace 过滤全滤掉了。而实测这台机器只有 2 核、
    #   节点 CPU 已 87%、load 9.35 —— 瓶颈在节点，不在容器：
    #   容器 usage 只有 limit 的 36%，看起来"很闲"，实际请求在排队。
    #   判「资源竞争」必须同时能看见节点这一层。
    nodes = []
    try:
        load = {m["metric"].get("instance"): m["value"]
                for m in _prom_vec("max by (instance, node) (node_load1)")}
        load_node = {m["metric"].get("instance"): m["metric"].get("node")
                     for m in _prom_vec("max by (instance, node) (node_load1)")}
        busy = {m["metric"].get("instance"): m["value"] for m in _prom_vec(
            '1 - avg by (instance) (rate(node_cpu_seconds_total{mode="idle"}[2m]))')}
        cores = {m["metric"].get("instance"): m["value"] for m in _prom_vec(
            'count by (instance) (node_cpu_seconds_total{mode="idle"})')}
        for inst, l in sorted(load.items()):
            c = cores.get(inst) or None
            b = busy.get(inst)
            nodes.append({
                "node": load_node.get(inst) or inst,
                "load1": round(l, 2),
                "cores": int(c) if c else None,
                "cpu_busy": round(b, 3) if b is not None else None,
                "load_per_core": round(l / c, 2) if c else None,
            })
    except Exception as e:
        nodes = [{"error": "%s: %s" % (type(e).__name__, e)}]

    node_hot = [n["node"] for n in nodes
                if (n.get("cpu_busy") or 0) >= 0.85
                or (n.get("load_per_core") or 0) >= 1.5]

    return {
        "usage_cores": usage,
        "peak_cores": peak,
        "limit_cores": limit,
        "throttled_ratio": ratio,
        "by_pod": by_pod,
        "saturated_pods": [p["pod"] for p in saturated],
        "nodes": nodes,
        "node_hot": node_hot,
        "window": _W,
        "note": ("peak_cores 是近 %d 分钟的峰值；"
                 "saturated_pods 非空 = 有 Pod 顶到 limit 且在节流；"
                 "node_hot 非空 = 所在节点 CPU 已饱和（load/核数 ≥1.5 或 busy ≥85%%）。"
                 "两者都空但延迟高 → 别急着怪下游，先看是不是节点被抢光"
                 % int(minutes)),
    }


def get_net(minutes: int = 10) -> dict:
    """网络层直接证据：TCP 重传速率、TIME_WAIT、主动建连；DNS 指标若未采集则 fail-closed。

    ⭐ 为什么需要它：丢包 20% 时应用 P99 可能只有 23ms（TCP 重传把抖动掩盖了），
       只看延迟会判「未见异常」。**重传速率才是这类故障的直接证据**，
       而它跟应用延迟不是一回事。
    """
    retrans = _r(_prom("sum(rate(node_netstat_Tcp_RetransSegs[2m]))"))
    peak = _r(_prom(
        "max_over_time(sum(rate(node_netstat_Tcp_RetransSegs[1m]))[%dm:1m])"
        % max(1, int(minutes))))
    tw = _r(_prom("sum(node_sockstat_TCP_tw)"), nd=0)
    opens = _r(_prom("sum(rate(node_netstat_Tcp_ActiveOpens[2m]))"))
    nodes = _r(_prom("count(node_netstat_Tcp_RetransSegs)"), nd=0)
    dns_series = _r(_prom("count(coredns_dns_responses_total)"), nd=0)
    if (dns_series or 0) > 0:
        # ⭐ NXDOMAIN 不能直接当故障：K8s 的 ndots:5 会让每次短域名查询先试多个
        #   search domain，产生大量 NXDOMAIN。真故障信号是 SERVFAIL 与延迟。
        dns = {
            "available": True,
            "qps": _r(_prom("sum(rate(coredns_dns_requests_total[2m]))"), nd=3),
            "servfail_per_s": _r(_prom(
                'sum(rate(coredns_dns_responses_total{rcode="SERVFAIL"}[2m]))'), nd=3),
            "nxdomain_per_s": _r(_prom(
                'sum(rate(coredns_dns_responses_total{rcode="NXDOMAIN"}[2m]))'), nd=3),
            "p99_ms": _r(_prom(
                "histogram_quantile(0.99, sum(rate("
                "coredns_dns_request_duration_seconds_bucket[2m])) by (le))"), 1000),
            "note": "NXDOMAIN 常见于 search domain 探测（ndots），不算故障；"
                    "SERVFAIL 或 p99 抬高才是 DNS 故障信号",
        }
    else:
        dns = {"available": False,
               "reason": "CoreDNS 指标未被 Prometheus 采集（没有 coredns job），"
                         "DNS 故障无法从指标侧观测"}
    # 容器网卡级丢包（cadvisor）：能看出 veth 层有没有丢，但**不是 TCP 重传**
    pod_drop = _r(_prom("sum(rate(container_network_transmit_packets_dropped_total%s[2m]))"
                        % _sel('container!=""')))
    return {
        "retrans_per_s": retrans,
        "retrans_peak_per_s": peak,
        "timewait_sockets": tw,
        "active_opens_per_s": opens,
        "pod_tx_dropped_per_s": pod_drop,
        "covered_nodes": nodes,
        "dns": dns,
        "window": _W,
        "scope": {
            "host_tcp": "只统计宿主机 netns 的 TCP 栈",
            "pod_tcp": "⭐ 看不见：容器内进程的 TCP 重传发生在容器自己的 netns，"
                       "不计入宿主机 /proc/net/snmp",
            "pod_interface": "容器网卡级丢包来自 cadvisor（pod_tx_dropped_per_s）",
        },
        "note": "判『网络-丢包』时必须注意：宿主机重传正常**不能**排除 Pod 侧丢包；"
                "实战中 20% 丢包注入时宿主机重传仍是 0.01/s，这正是盲区所在。",
    }

def get_cache() -> dict:
    """缓存层（Redis）体检：可用性、连接、内存、命中率、淘汰、拒绝、慢日志长度。

    ⭐ 为什么只查指标、不 exec 进容器：
       1) 只读、不改 RBAC（exec 需要 pods/exec 权限，权限墙会挡住）；
       2) 指标是连续采集的，能看到"刚刚发生的抖动"，exec 只能看到当下。
       ⚠ 覆盖边界：只覆盖**接入 redis_exporter 的实例**；没接的实例这里看不见，
         返回 unavailable 而不是 0。

    判读要点（写在这里，避免模型自己发明）：
      ・up=0                     → 缓存不可用（连接被重置/实例挂了）
      ・evicted_per_s > 0        → 正在内存淘汰，通常伴随缓存雪崩/击穿
      ・hit_ratio 骤降           → 命中率掉了，后端压力会立刻上来
      ・rejected_per_s > 0       → 达到 maxclients，新连接被拒
      ・blocked_clients > 0      → 有客户端阻塞（大 key / 慢命令）
    """
    up = _r(_prom("redis_up"), nd=0)
    if up is None:
        return {"available": False,
                "reason": "没有 redis_up 指标：该实例未接入 redis_exporter"}
    mem = _prom("sum(redis_memory_used_bytes)")
    hits = _prom("sum(rate(redis_keyspace_hits_total[2m]))")
    miss = _prom("sum(rate(redis_keyspace_misses_total[2m]))")
    ratio = None
    if hits is not None and miss is not None and (hits + miss) > 0:
        ratio = round(hits / (hits + miss), 3)
    return {
        "available": True,
        "up": up,
        "connected_clients": _r(_prom("sum(redis_connected_clients)"), nd=0),
        "blocked_clients": _r(_prom("sum(redis_blocked_clients)"), nd=0),
        "memory_mb": _r(mem / 1048576) if mem is not None else None,
        "mem_fragmentation_ratio": _r(_prom("sum(redis_mem_fragmentation_ratio)")),
        "hit_ratio_2m": ratio,
        "evicted_per_s": _r(_prom("sum(rate(redis_evicted_keys_total[2m]))"), nd=3),
        "rejected_per_s": _r(_prom("sum(rate(redis_rejected_connections_total[2m]))"), nd=3),
        "ops_per_s": _r(_prom("sum(rate(redis_commands_processed_total[2m]))")),
        "slowlog_length": _r(_prom("sum(redis_slowlog_length)"), nd=0),
        "keys": _r(_prom("sum(redis_db_keys)"), nd=0),
        "window": _W,
        "note": "up=0 表示缓存不可用；evicted>0 或 hit_ratio 骤降是应用会立刻受影响的信号",
    }

def get_pod_net(seconds: int = 5) -> dict:
    """逐个 Pod 读它**自己 netns** 里的 TCP 统计（两次采样算增量）。

    ⭐ 为什么必须单做这个：node-exporter 读的是宿主机 /proc/net/snmp，
       容器内进程的 TCP 重传发生在**容器的 netns**，不计入宿主机计数。
       实测 20% 丢包注入时宿主机 retrans 仍是 0.01/s，而 Pod 内能看到。

    返回每个 Pod 的：重传数、发出段数、重传率（retrans/segs_out）。
    重传率 > 2% 通常意味着链路在丢包；正常应 < 0.5%。
    """
    import subprocess
    import time as _t

    sec = max(1, min(30, int(seconds)))
    # 权限自查：诊断身份按设计**没有** pods/exec（exec 等于能在容器里执行任意命令）。
    # 没有它就明确说"看不见"，而不是返回空结果让人以为"没有重传"。
    _kc = os.environ.get("AIOPS2_KUBECONFIG", "").strip()
    _p = subprocess.run(
        ["kubectl"] + (["--kubeconfig", _kc] if _kc else []) +
        ["auth", "can-i", "create", "pods/exec", "-n", NS],
        capture_output=True, text=True, timeout=20)
    if (_p.stdout or "").strip().lower() != "yes":
        return {
            "available": False,
            "reason": "当前诊断身份没有 pods/exec 权限，读不到容器 netns 的 TCP 计数",
            "how_to_fix": "要么给诊断身份加 pods/exec（等于允许进容器执行命令，"
                          "与只读诊断的原则冲突），要么部署只读 netns 采集器",
            "fallback": "用 get_net 的宿主机计数 + 日志里的重试/超时间接判断",
        }
    ok, pods_out = _kubectl_json(["get", "pods", "-o", "json"], timeout=40)
    if not ok:
        return {"error": "取 Pod 列表失败: %s" % pods_out}
    items = (pods_out or {}).get("items") or []
    names = [i["metadata"]["name"] for i in items
             if i.get("status", {}).get("phase") == "Running"]

    kc = os.environ.get("AIOPS2_KUBECONFIG", "").strip()

    def sample(pod):
        """读 /proc/net/snmp 的 Tcp: 行，返回 (RetransSegs, OutSegs)"""
        cmd = ["kubectl"] + (["--kubeconfig", kc] if kc else []) + [
            "-n", NS, "exec", pod, "--", "cat", "/proc/net/snmp"]
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        if p.returncode != 0:
            return None, (p.stderr or "")[:120]
        lines = (p.stdout or "").splitlines()
        for i, line in enumerate(lines):
            if line.startswith("Tcp:"):
                hdr = line.split()
                if i + 1 >= len(lines):
                    break
                val = lines[i + 1].split()
                try:
                    return (int(val[hdr.index("RetransSegs")]),
                            int(val[hdr.index("OutSegs")])), None
                except Exception as e:
                    return None, "解析失败: %s" % e
        return None, "没有 Tcp: 行"

    first, errs = {}, {}
    for pod in names:
        s, err = sample(pod)
        if s:
            first[pod] = s
        else:
            errs[pod] = err
    if not first:
        return {"error": "所有 Pod 都采不到 /proc/net/snmp", "details": errs}

    _t.sleep(sec)

    rows = []
    for pod, (r0, s0) in first.items():
        s, err = sample(pod)
        if not s:
            errs[pod] = err
            continue
        r1, s1 = s
        dr, ds = r1 - r0, s1 - s0
        rows.append({
            "pod": pod,
            "retrans_delta": dr,
            "segs_out_delta": ds,
            "retrans_ratio": round(dr / ds, 4) if ds > 0 else None,
        })
    worst = max([x["retrans_ratio"] or 0 for x in rows], default=None)
    out = {
        "window_s": sec,
        "pods": rows,
        "worst_retrans_ratio": worst,
        "threshold_note": "重传率 >2% 视为链路丢包；<0.5% 正常。"
                          "这是**容器 netns 内**的计数，与 get_net 的宿主机计数不可混用",
    }
    if errs:
        out["errors"] = errs
    return out


def get_traffic() -> dict:
    """① 流量与错误率：先确认有没有流量、是不是在报错"""
    has = _metric_exists(P + "requests_total")
    return {
        "metric_available": has,
        "freshness": _freshness(P + "requests_total", exists=has),
        "qps": _r(_prom(_QPS)),
        "error_rate_5xx": _r(_prom(_ERR), nd=3),
        "error_rate_502": _r(_prom(_ERR502), nd=3),
        "window": _W,
        "note": ("qps 为 null 表示窗口内没有请求，此时延迟/错误率都不可信"
                 if has else
                 "⚠ 这个环境根本没有 %srequests_total 指标（没埋点）："
                 "qps=null 不代表没流量，而是看不见。请用事件/Pod/端点判断，"
                 "并把性能类结论降级为「证据不足」" % P),
    }


def get_latency() -> dict:
    """② 前端延迟分位：判「整体慢」还是「少数慢」"""
    has = _metric_exists(P + "latency_seconds_bucket")
    return {
        "metric_available": has,
        "freshness": _freshness(P + "latency_seconds_bucket", exists=has),
        "p50_ms": _r(_prom("histogram_quantile(0.50, %s)" % _H_Q), 1000),
        "p95_ms": _r(_prom("histogram_quantile(0.95, %s)" % _H_Q), 1000),
        "p99_ms": _r(_prom("histogram_quantile(0.99, %s)" % _H_Q), 1000),
        "window": _W,
        "note": None if has else "⚠ 这个环境没有 %slatency_seconds_bucket 指标（没埋点），延迟无法测量" % P,
    }


def get_queue() -> dict:
    """③ 队列与并发：判「是不是自己处理不过来」"""
    has = _metric_exists(P + "queue_depth")
    return {
        "metric_available": has,
        "freshness": _freshness(P + "queue_depth", exists=has),
        "queue_peak": _r(_peak(_QUEUE), nd=1),
        "inflight_peak": _r(_peak(_INFL), nd=1),
        "window": _W,
        "note": ("queue_depth 是瞬时 Gauge，单次采样为 0 不能证明没排队"
                 if has else
                 "⚠ 这个环境没有 %squeue_depth 指标（没埋点），排队情况看不见" % P),
    }


def get_backend_latency() -> dict:
    """④ 依赖延迟：判「自己慢」还是「依赖慢」"""
    return {
        "backend_p50_ms": _r(_prom("histogram_quantile(0.50, %s)" % _H_B), 1000),
        "backend_p99_ms": _r(_prom("histogram_quantile(0.99, %s)" % _H_B), 1000),
        "backend_error_rate": _r(
            _prom('sum(rate(%sbackend_errors_total{%s}[%s])) / clamp_min(%s, 0.000001)'
                  % (P, NSF, _W, _QPS)), nd=3),
        "window": _W,
    }


def get_memory() -> dict:
    """⑤ 内存使用 vs 上限"""
    return {
        "working_set_mb": _r(_prom(_MEM)),
        "limit_mb": _r(_prom("max(%smemory_limit_bytes{%s})" % (P, NSF)), 1 / 1048576),
        "growth_mb_5m": _r(_prom(
            'max_over_time((%s)[5m:10s]) - min_over_time((%s)[5m:10s])' % (_MEM, _MEM))),
    }


def _kubectl_json(args, timeout=15):
    """
    统一走受限身份（配了 AIOPS2_KUBECONFIG 就带上）。
    返回 (ok, data) 或 (False, 错误字符串)。
    """
    kc = os.environ.get("AIOPS2_KUBECONFIG", "").strip()
    cmd = ["kubectl"] + (["--kubeconfig", kc] if kc else []) + list(args)
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except Exception as e:
        return False, "%s: %s" % (type(e).__name__, e)
    if p.returncode != 0:
        err = (p.stderr or p.stdout or "").strip()
        if "Forbidden" in err:
            return False, ("权限墙拒绝: %s\n"
                           "（被拒说明当前身份没有该权限。不要原样重试——"
                           "改用只读诊断，或把这一步交给人处理。）" % err[:200])
        return False, err[:300]
    try:
        return True, json.loads(p.stdout)
    except json.JSONDecodeError:
        return False, "kubectl 输出不是 JSON"


def _ts(text):
    """K8s 时间戳转 epoch 秒；解析不了就返回 0"""
    if not text:
        return 0.0
    s = str(text).replace("Z", "+00:00")
    try:
        return datetime.fromisoformat(s).timestamp()
    except ValueError:
        return 0.0


def get_pods() -> dict:
    """⑥ Pod 状态：有没有重启、是否 Ready"""
    ok, d = _kubectl_json(["-n", NS, "get", "pod", "-o", "json"])
    if not ok:
        return {"error": d}
    try:
        items = []
        for it in d.get("items", []):
            cs = it["status"].get("containerStatuses") or [{}]
            last = (cs[0].get("lastState") or {}).get("terminated") or {}
            items.append({
                "name": it["metadata"]["name"],
                "phase": it["status"].get("phase"),
                "ready": cs[0].get("ready"),
                "restarts": cs[0].get("restartCount"),
                "node": it["spec"].get("nodeName"),
                # 崩溃类故障的关键：上次为什么退出
                "last_terminated_reason": last.get("reason"),
                "last_exit_code": last.get("exitCode"),
                "waiting_reason": ((cs[0].get("state") or {}).get("waiting") or {}).get("reason"),
            })
        return {"pods": items}
    except Exception as e:
        return {"error": "%s: %s" % (type(e).__name__, e)}


# 注入器自身产生的事件：它们是"实验装置"的痕迹，不是工作负载的故障证据。
# 实测问题（F4）：Chaos Mesh 会在出事对象的命名空间记 NetworkChaos/PodChaos 之类的事件，
# 模型读到 "ChaosInjected" 就等于直接拿到了答案，推理链变成抄答案。
# 真实生产里没有这层装置，所以对诊断身份隐藏它，与"环境就该长得像生产"一致。
_CHAOS_KINDS = {
    "Chaos", "NetworkChaos", "PodChaos", "DNSChaos", "StressChaos", "IOChaos",
    "HTTPChaos", "TimeChaos", "JVMChaos", "KernelChaos", "BlockChaos",
    "PhysicalMachineChaos", "AWSChaos", "GCPChaos", "AzureChaos",
}


def get_events(minutes: int = 15, pod: str = None, reason: str = None,
               type: str = None, limit: int = 20) -> dict:
    """
    ⑦ K8s 事件：Pod 起不来、镜像拉不到、探针失败、挂载失败、被驱逐……

    ⭐ 为什么需要它：这类故障**指标完全看不见**。
       ImagePullBackOff 的时候 qps 也是 0，和"没流量"一模一样；
       CrashLoopBackOff 只能看到 restarts 涨，看不到"为什么退出"；
       探针配错导致反复重启，只有事件里有 Liveness probe failed。
       所以事件是"指标瞎了"时的主要证据源。

    参数（模型可以自己决定）：
        minutes  回看多少分钟，默认 15
        pod      只看某个 Pod（名字包含即可）
        reason   只看某个原因，如 BackOff / FailedMount / Unhealthy
        type     Normal / Warning
        limit    返回条数上限，默认 20
    """
    ok, d = _kubectl_json(["-n", NS, "get", "events", "-o", "json"])
    if not ok:
        return {"error": d}

    cutoff = time.time() - int(minutes) * 60
    entries, skipped_old, filtered_noise = [], 0, 0
    for ev in d.get("items") or []:
        obj = ev.get("involvedObject") or {}
        name = obj.get("name") or ""
        etype = ev.get("type") or ""
        ereason = ev.get("reason") or ""
        # 先剔除注入装置自身的痕迹（见 _CHAOS_KINDS 注释）。
        # 注意：Chaos Mesh 除了 NetworkChaos 还会生成 PodNetworkChaos 这类影子对象，
        # 只认枚举会漏（实测先漏了 2 条），所以统一按"以 Chaos 结尾"判断。
        _k = obj.get("kind") or ""
        if _k.endswith("Chaos") or "chaos" in _k.lower() \
                or "chaos" in (ev.get("message") or "").lower():
            filtered_noise += 1
            continue
        when = _ts(ev.get("lastTimestamp") or ev.get("eventTime")
                   or ev.get("firstTimestamp")
                   or (ev.get("metadata") or {}).get("creationTimestamp"))
        if when and when < cutoff:
            skipped_old += 1
            continue
        if pod and pod.lower() not in name.lower():
            continue
        if reason and reason.lower() not in ereason.lower():
            continue
        if type and type.lower() != etype.lower():
            continue
        entries.append({
            "ts": (ev.get("lastTimestamp") or ev.get("eventTime")
                   or ev.get("firstTimestamp")),
            "type": etype,
            "reason": ereason,
            "kind": obj.get("kind"),
            "object": name,
            "count": ev.get("count") or 1,
            "message": (ev.get("message") or "")[:300],
            "component": (ev.get("source") or {}).get("component"),
        })

    entries.sort(key=lambda x: x["ts"] or "", reverse=True)
    entries = entries[:max(1, min(int(limit), 50))]

    reason_counts, type_counts = {}, {}
    for e in entries:
        reason_counts[e["reason"]] = reason_counts.get(e["reason"], 0) + 1
        type_counts[e["type"]] = type_counts.get(e["type"], 0) + 1

    return {
        "window": "last %d min" % minutes,
        "filters": {k: v for k, v in (("pod", pod), ("reason", reason),
                                      ("type", type)) if v},
        "scanned": len(d.get("items") or []),
        "skipped_too_old": skipped_old,
        "filtered_non_workload": filtered_noise,
        "returned": len(entries),
        "warning_count": sum(e["count"] for e in entries if e["type"] == "Warning"),
        "reason_counts": reason_counts,
        "type_counts": type_counts,
        "entries": entries,
        "note": "事件是 K8s 自己记的，带 reason 与 message；指标看不见的启动/调度/探针问题在这里",
    }


def get_endpoints() -> dict:
    """
    ⑧ 服务发现体检：每个 Service 的选择器 / 端点地址数 / 实际匹配到的 Pod。

    ⭐ 为什么需要它：**"请求根本没进来"这一类故障，四种证据全都看不见。**
       实测：把 ai-infer 的 Service 选择器改成 app=ai-infer-typo 之后，
       Pod 全正常、指标正常（qps 还有）、日志正常、链路正常、事件也没有相关记录。
       唯一能说明问题的是：Service 的端点数为 0，而命名空间里有 2 个 Pod。
       这一格如果没有这个工具，就是**完全没有证据**。
    """
    ok_s, svcs = _kubectl_json(["-n", NS, "get", "svc", "-o", "json"])
    if not ok_s:
        return {"error": svcs}
    ok_e, eps = _kubectl_json(["-n", NS, "get", "endpoints", "-o", "json"])
    ok_p, pods = _kubectl_json(["-n", NS, "get", "pod", "-o", "json"])

    ep_count = {}
    if ok_e:
        for ep in eps.get("items") or []:
            n = 0
            for sub in ep.get("subsets") or []:
                n += len(sub.get("addresses") or [])
            ep_count[ep["metadata"]["name"]] = n

    pod_list = []
    container_ports = set()
    if ok_p:
        for it in pods.get("items") or []:
            cs = it["status"].get("containerStatuses") or [{}]
            for ctr in (it["spec"].get("containers") or []):
                for pt in (ctr.get("ports") or []):
                    if pt.get("containerPort"):
                        container_ports.add(int(pt["containerPort"]))
            pod_list.append({
                "name": it["metadata"]["name"],
                "labels": it["metadata"].get("labels") or {},
                "ip": it["status"].get("podIP"),
                "ready": bool(cs[0].get("ready")),
                "phase": it["status"].get("phase"),
            })

    out = []
    for svc in svcs.get("items") or []:
        name = svc["metadata"]["name"]
        sel = svc["spec"].get("selector") or {}
        matched = [p for p in pod_list
                   if sel and all(p["labels"].get(k) == v for k, v in sel.items())]
        ready = [p for p in matched if p["ready"]]
        addrs = ep_count.get(name, 0)

        # ⭐ 端口一致性检查：targetPort 指向的端口容器根本没监听 → 请求打不进去。
        #    实测暗题 D2：把 targetPort 改成 9999，Pod 全健康、端点非空、无任何事件，
        #    指标里 qps=0（看起来像"没流量"），整条链路 10 分钟没发现。
        port_bad = []
        for pt in (svc["spec"].get("ports") or []):
            tp = pt.get("targetPort")
            try:
                tp = int(tp) if tp is not None else None
            except (TypeError, ValueError):
                tp = None                      # 命名端口，跳过
            if tp and container_ports and tp not in container_ports:
                port_bad.append("%s→targetPort=%s 不在容器端口 %s"
                                % (pt.get("port"), tp, sorted(container_ports)))

        if port_bad:
            status = "⚠ 端口映射错：%s（请求到不了容器）" % "; ".join(port_bad)
        elif not sel:
            status = "无选择器（ExternalName 或手动管理端点）"
        elif addrs == 0 and not matched:
            status = "⚠ 选择器没匹配到任何 Pod（可能是选择器写错）"
        elif addrs == 0 and matched:
            status = "⚠ 匹配到了 Pod 但端点为空（Pod 未就绪或未注册）"
        elif addrs < len(ready):
            status = "⚠ 端点少于就绪 Pod（部分未注册）"
        else:
            status = "ok"

        out.append({
            "service": name,
            "type": svc["spec"].get("type"),
            "selector": sel,
            "endpoints": addrs,
            "matched_pods": ["%s(ready=%s)" % (p["name"], p["ready"])
                             for p in matched],
            "status": status,
        })

    bad = [s for s in out if s["status"].startswith("⚠")]
    return {
        "namespace": NS,
        "namespace_pod_count": len(pod_list),
        "services": out,
        "suspicious": [s["service"] for s in bad],
        "note": "端点为 0 但 Pod 存在 = 选择器可能写错；这一格指标/日志/链路/事件都看不见",
    }


# ============================ 二、日志工具（v2 新增）============================

def _es_search(body: dict) -> dict:
    return _post_json("%s/%s/_search" % (ES_URL, ES_INDEX), body, timeout=20)


def get_logs(minutes: int = 10, event: str = None, level: str = None,
             trace_id: str = None, limit: int = 10, q: str = None) -> dict:
    """
    查结构化日志（ES）。

    返回的是"原始事实"：每个事件带了哪些字段，一并给出去。
    不给"所以是什么故障"这种判断。

    参数说明（模型能自己决定的部分）：
        minutes   回看多少分钟
        event     只取某类事件：request_end / request_error / inject_changed / inject_reset
        level     只取某个级别：INFO / WARNING / ERROR
        trace_id  只看某个请求的日志（配合 get_trace_detail 用）
    """
    flt = [
        {"match_phrase": {"kubernetes.namespace_name": NS}},
        {"range": {"@timestamp": {"gte": "now-%dm" % minutes}}},
    ]
    if event:
        flt.append({"term": {"event.keyword": event}})
    if level:
        flt.append({"term": {"level.keyword": level}})
    if trace_id:
        flt.append({"term": {"trace_id.keyword": trace_id}})
    if q:
        # 自由关键字：在 msg / error 里找（页面的"关键字"框用这个；agent 不传，行为不变）
        flt.append({"bool": {"should": [
            {"match_phrase": {"msg": q}},
            {"match_phrase": {"error": q}},
        ], "minimum_should_match": 1}})

    body = {
        "size": max(1, min(int(limit), 50)),
        "sort": [{"@timestamp": "desc"}],
        "query": {"bool": {"filter": flt}},
        # 顺手给出"这段时间各类事件分别多少条"，省得模型反复查
        "aggs": {
            "by_event": {"terms": {"field": "event.keyword", "size": 8}},
            "by_reason": {"terms": {"field": "reason.keyword", "size": 8}},
            "by_pod": {"terms": {"field": "pod.keyword", "size": 8}},
        },
    }
    try:
        d = _es_search(body)
    except Exception as e:
        return {"error": "%s: %s" % (type(e).__name__, e)}

    hits = ((d.get("hits") or {}).get("hits")) or []
    ag = d.get("aggregations") or {}

    def buckets(name):
        return {b["key"]: b["doc_count"]
                for b in ((ag.get(name) or {}).get("buckets") or [])}

    entries = []
    for h in hits:
        s = h["_source"]
        # 只抛出对判断有用的字段，去掉 kubernetes/file/logtag 等噪声
        entries.append({
            "ts": s.get("@timestamp"),
            "event": s.get("event"),
            "level": s.get("level"),
            "pod": s.get("pod"),
            "node": s.get("node"),
            "trace_id": s.get("trace_id"),
            "status": s.get("status"),
            "reason": s.get("reason"),
            "error": s.get("error"),
            "cache_hit": s.get("cache_hit"),
            "queue_wait_ms": s.get("queue_wait_ms"),
            "inject_ms": s.get("inject_ms"),
            "backend_ms": s.get("backend_ms"),
            "total_ms": s.get("total_ms"),
            "msg": (s.get("msg") or "")[:200],
        })

    return {
        "range": "last %d min" % minutes,
        "filters": {k: v for k, v in
                    (("event", event), ("level", level), ("trace_id", trace_id),
                     ("q", q)) if v},
        "returned": len(entries),
        "event_counts": buckets("by_event"),
        "error_reasons": buckets("by_reason"),
        "pods": buckets("by_pod"),
        "entries": entries,
    }


# ============================ 三、链路工具（v2 新增）============================

def _tempo_search(limit: int = 200) -> list:
    d = _get_json(TEMPO_URL + "/api/search", {"limit": limit})
    return d.get("traces") or []


def _tempo_trace(trace_id: str) -> dict:
    return _get_json(TEMPO_URL + "/api/traces/" + urllib.parse.quote(trace_id))


def get_slow_traces(minutes: int = 15, min_duration_ms: float = 100.0,
                    limit: int = 5) -> dict:
    """
    列出最近的**慢**请求链路。

    ⚠️ Tempo 的 /api/search 不保证按时间排序，也不保证 limit 是"最新 N 条"，
       所以这里多取一些，自己在本地按开始时间倒序 + 按时长过滤。
    """
    try:
        all_traces = _tempo_search(limit=200)
    except Exception as e:
        return {"error": "%s: %s" % (type(e).__name__, e)}

    # ⚠️ 必须按 minutes 过滤时间，否则会把**上一场故障**的 trace 当成这一场的证据。
    #    实测踩过：S3（注入错误率）那一档读到 S2（尾部延迟）留下的 800ms 链路，
    #    于是判成「少数慢请求」。Tempo 保留 24 小时，不按时间筛就一定串。
    cutoff_ns = int(time.time() * 1e9) - int(minutes) * 60 * 10 ** 9
    rows = []
    skipped_old = 0
    for t in all_traces:
        dur = t.get("durationMs")
        if dur is None or dur < min_duration_ms:
            continue
        start_ns = int(t.get("startTimeUnixNano") or 0)
        if start_ns and start_ns < cutoff_ns:
            skipped_old += 1
            continue
        rows.append({
            "trace_id": t.get("traceID"),
            "root_service": t.get("rootServiceName"),
            "root_name": t.get("rootTraceName"),
            "duration_ms": dur,
            "start_ns": t.get("startTimeUnixNano"),
        })
    rows.sort(key=lambda x: int(x["start_ns"] or 0), reverse=True)
    rows = rows[:max(1, min(int(limit), 20))]

    return {
        "min_duration_ms": min_duration_ms,
        "window": "last %d min" % minutes,
        "scanned": len(all_traces),
        "skipped_too_old": skipped_old,
        "matched": len(rows),
        "note": "只列了根 span 的时长；要拆阶段用 get_trace_detail",
        "traces": rows,
    }


_SPAN_KEY_ATTRS = (
    "queue.wait_seconds", "queue.depth_at_entry", "queue.concurrency_limit",
    "inject.delay_ms", "inject.tail_delay_ms", "inject.actual_seconds",
    "cache.hit", "cache.items",
    "backend.status", "backend.ok", "peer.service",
    "http.status_code",
)


def get_trace_detail(trace_id: str) -> dict:
    """
    看一条链路的**阶段拆解**：每个 span 属于哪个服务、什么时候开始、持续多久。

    返回的 spans 是按开始时间排序的扁平列表（带 parent 关系），
    模型可以据此算出"时间花在哪一段"。
    """
    try:
        d = _tempo_trace(trace_id)
    except Exception as e:
        return {"error": "%s: %s" % (type(e).__name__, e)}

    # Tempo 返回 {"batches":[...]}，兼容标准 OTLP 的 {"resourceSpans":[...]}
    containers = d.get("resourceSpans") or d.get("batches") or []
    spans = []
    services = set()
    for rs in containers:
        ra = {}
        for a in rs.get("resource", {}).get("attributes", []):
            v = a.get("value", {})
            ra[a["key"]] = next(iter(v.values())) if v else ""
        svc = ra.get("service.name", "?")
        services.add(svc)
        pod = ra.get("k8s.pod.name")
        node = ra.get("k8s.node.name")
        for ss in (rs.get("scopeSpans") or rs.get("instrumentationLibrarySpans") or []):
            for sp in ss.get("spans", []):
                attrs = {}
                for a in sp.get("attributes", []):
                    k = a["key"]
                    if k not in _SPAN_KEY_ATTRS:
                        continue
                    v = a.get("value", {})
                    attrs[k] = next(iter(v.values())) if v else ""
                spans.append({
                    "name": sp.get("name"),
                    "service": svc,
                    "pod": pod,
                    "node": node,
                    "span_id": sp.get("spanId"),
                    "parent_id": sp.get("parentSpanId") or "",
                    "start_ns": int(sp.get("startTimeUnixNano", 0)),
                    "end_ns": int(sp.get("endTimeUnixNano", 0)),
                    "attrs": attrs,
                })

    if not spans:
        return {"trace_id": trace_id, "error": "no spans parsed"}

    t0 = min(s["start_ns"] for s in spans)
    total_ms = (max(s["end_ns"] for s in spans) - t0) / 1e6
    for s in spans:
        s["start_ms"] = round((s["start_ns"] - t0) / 1e6, 3)
        s["dur_ms"] = round((s["end_ns"] - s["start_ns"]) / 1e6, 3)
    spans.sort(key=lambda x: (x["start_ns"], -x["end_ns"]))

    # 返回时去掉纳秒原值，省 token
    for s in spans:
        s.pop("start_ns", None)
        s.pop("end_ns", None)

    return {
        "trace_id": trace_id,
        "total_ms": round(total_ms, 3),
        "span_count": len(spans),
        "services": sorted(services),
        "spans": spans,
    }


# ============================ 工具注册表 ============================

_REGISTRY = {
    "get_traffic": (
        get_traffic,
        "查询流量(QPS)与错误率。用于确认有没有流量、是不是在报错。",
        {}),
    "get_latency": (
        get_latency,
        "查询前端延迟分位 P50/P95/P99(毫秒)。用于判断整体变慢还是少数请求慢。",
        {}),
    "get_queue": (
        get_queue,
        "查询队列深度与并发峰值。用于判断是不是因为容量不足而在排队。",
        {}),
    "get_backend_latency": (
        get_backend_latency,
        "查询下游依赖(ai-backend)的延迟分位与失败率。用于区分慢在自己还是慢在依赖。",
        {}),
    "get_memory": (
        get_memory,
        "查询容器内存使用量、上限、以及5分钟内的增长量。",
        {}),
    "get_cpu": (
        get_cpu,
        "查询容器 CPU 使用量、限额、节流比例，以及近 N 分钟峰值。"
        "用于区分『CPU 打满』与『用户无感』，也可作为整体变慢的机制证据。",
        {"minutes": {"type": "integer", "description": "回看分钟数（看尖峰），默认 10"}}),
    "get_cache": (
        get_cache,
        "查询缓存层（Redis）体检：可用性、连接数、阻塞客户端、内存、命中率、"
        "淘汰速率、被拒连接、慢日志长度、key 数量。只读，来自 redis_exporter 指标。",
        {}),
    "get_pod_net": (
        get_pod_net,
        "逐个 Pod 读它自己 netns 的 TCP 统计（两次采样算增量），返回重传数与重传率。"
        "用于补 get_net 的盲区：宿主机看不到容器内的 TCP 重传。",
        {"seconds": {"type": "integer", "description": "两次采样的间隔秒数，默认 5"}}),
    "get_net": (
        get_net,
        "查询网络层直接证据：宿主机 TCP 重传速率与峰值、TIME_WAIT、主动建连、"
        "容器网卡级丢包、节点覆盖数，以及 DNS 解析指标（qps/SERVFAIL/NXDOMAIN/p99）。"
        "⚠ 覆盖范围有限：宿主机 TCP 重传**不含容器 netns**，"
        "返回里的 scope 字段写明了哪些看得见、哪些看不见。",
        {"minutes": {"type": "integer", "description": "回看分钟数（看尖峰），默认 10"}}),
    "get_pods": (
        get_pods,
        "查询 Pod 的状态、是否 Ready、重启次数、所在节点。",
        {}),
    "get_events": (
        get_events,
        "查询 K8s 事件（Pod 启动失败 / 镜像拉不到 / 探针失败 / 挂载失败 / 被驱逐）。"
        "指标看不见这类故障时用它。可选参数：minutes(默认15)、pod(名字包含即可)、"
        "reason(如 BackOff/FailedMount/Unhealthy)、type(Normal/Warning)、limit(默认20)。",
        {
            "minutes": {"type": "integer", "description": "回看多少分钟，默认 15"},
            "pod": {"type": "string", "description": "只看这个 Pod（名字包含即可）"},
            "reason": {"type": "string", "description": "原因过滤，如 BackOff / FailedMount / Unhealthy"},
            "type": {"type": "string", "description": "Normal 或 Warning"},
            "limit": {"type": "integer", "description": "返回条数上限，默认 20"},
        }),
    "get_endpoints": (
        get_endpoints,
        "服务发现体检：每个 Service 的选择器、端点地址数、匹配到的 Pod。"
        "用于判断'请求是不是根本没进来'——Pod 正常但端点为 0 就是选择器写错。"
        "无参数。",
        {}),
    "get_logs": (
        get_logs,
        "查询结构化日志。可选参数：minutes(回看分钟数,默认10)、"
        "event(事件类型: request_end/request_error/inject_changed/inject_reset)、"
        "level(INFO/WARNING/ERROR)、trace_id(指定某个请求)、limit(默认10)。"
        "日志里带 cache_hit/inject_ms/backend_ms/total_ms 等字段。",
        {
            "minutes": {"type": "integer", "description": "回看多少分钟，默认 10"},
            "event": {"type": "string", "description": "事件类型过滤"},
            "level": {"type": "string", "description": "日志级别过滤"},
            "trace_id": {"type": "string", "description": "只看这个请求的日志"},
            "limit": {"type": "integer", "description": "返回条数上限，默认 10"},
        }),
    "get_slow_traces": (
        get_slow_traces,
        "列出最近的慢请求链路(只有根 span 的时长)。用于发现哪一次具体请求慢、"
        "拿到 trace_id 后可再用 get_trace_detail 拆解。",
        {
            "minutes": {"type": "integer", "description": "回看多少分钟，默认 15"},
            "min_duration_ms": {"type": "number",
                                "description": "只看慢于该毫秒数的链路，默认 100"},
            "limit": {"type": "integer", "description": "返回条数上限，默认 5"},
        }),
    "get_trace_detail": (
        get_trace_detail,
        "查询一条链路的完整阶段拆解：每个 span 属于哪个服务、开始时间、持续多久、"
        "带了哪些属性(如 queue.wait_seconds / inject.actual_seconds / cache.hit / backend.status)。"
        "用于判断时间花在哪一段。",
        {
            "trace_id": {"type": "string", "description": "get_slow_traces 返回的 trace_id"},
        }),
}

# 三组工具，便于做消融实验：只给指标 / 指标+日志 / 全给
METRIC_TOOLS = ["get_traffic", "get_latency", "get_queue",
                "get_backend_latency", "get_memory", "get_pods"]
LOG_TOOLS = ["get_logs"]
TRACE_TOOLS = ["get_slow_traces", "get_trace_detail"]
EVENT_TOOLS = ["get_events"]
TOPO_TOOLS = ["get_endpoints"]      # 服务发现/拓扑，补"请求没进来"那一格
RES_TOOLS = ["get_cpu", "get_net", "get_pod_net"]   # 资源与网络直接证据（v3 新增）
L3_TOOLS = ["get_cache"]        # 依赖层（L3）证据（v3.2 新增）


def tool_names(groups: str = "all") -> list:
    """
    按证据源分组给工具。

    "metrics"               只给指标（等价于 v1 的证据条件）
    "metrics+logs"          加日志
    "metrics+logs+traces"   再加链路（P3d 消融用的三档，保持不变）
    "all" / 含 "events"     在上面基础上再加事件（K8s 事件，第四个证据源）
    """
    g = (groups or "all").lower()
    if g == "metrics":
        return list(METRIC_TOOLS)
    if g == "metrics+logs":
        return METRIC_TOOLS + LOG_TOOLS
    base = METRIC_TOOLS + LOG_TOOLS + TRACE_TOOLS
    if g == "all" or "events" in g or "k8s" in g:
        return base + EVENT_TOOLS + TOPO_TOOLS + RES_TOOLS + L3_TOOLS
    return base


def openai_tools(groups: str = "all") -> list:
    """OpenAI 兼容的 tools 定义"""
    out = []
    for name in tool_names(groups):
        fn, desc, props = _REGISTRY[name]
        out.append({
            "type": "function",
            "function": {
                "name": name,
                "description": desc,
                "parameters": {
                    "type": "object",
                    "properties": props,
                    "required": [k for k in props if k == "trace_id"],
                },
            },
        })
    return out


def call_tool(name: str, args: dict = None) -> dict:
    args = args or {}
    if name not in _REGISTRY:
        return {"error": "unknown tool: %s" % name}
    fn = _REGISTRY[name][0]
    try:
        # 只传工具声明过的参数，避免模型多传引发 TypeError
        allowed = set(_REGISTRY[name][2].keys())
        kwargs = {k: v for k, v in args.items() if k in allowed}
        return fn(**kwargs)
    except Exception as e:
        return {"error": "%s: %s" % (type(e).__name__, e)}


if __name__ == "__main__":
    import sys
    g = sys.argv[1] if len(sys.argv) > 1 else "all"
    print("=== 工具清单（groups=%s）===" % g)
    for t in openai_tools(g):
        print(" -", t["function"]["name"])
    print()
    print("=== 逐个调用（真实数据）===")
    for name in tool_names(g):
        print("\n[%s]" % name)
        args = {"minutes": 10, "limit": 3} if name in ("get_logs",) else (
            {"min_duration_ms": 50, "limit": 3} if name == "get_slow_traces" else {})
        print(" ", json.dumps(call_tool(name, args), ensure_ascii=False)[:900])
