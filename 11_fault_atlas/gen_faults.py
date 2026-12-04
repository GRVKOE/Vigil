#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
生成"生产故障集"训练数据（20 条，JSONL）

为什么用生成器而不是手写 JSON：assistant 的内容是一段**字符串化的 JSON**，
手写必然转义出错。这里用 Python 数据结构描述，最后由脚本 dumps，保证合法。

用法：
    python3 gen_faults.py            # 生成 prod_faults_20.jsonl
    python3 gen_faults.py --check    # 只校验，不写文件

每条记录的格式（SFT 可直接用）：
{
  "id": "PD-01",
  "meta": {category, difficulty, environment, taxonomy_version,
           verdict, maps_to_current, trap},
  "messages": [ {system}, {user}, {assistant} ],
  "grading": {root_cause_keywords, must_cite, must_not_claim, action}
}
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

OUT = Path(__file__).resolve().parent / "prod_faults_20.jsonl"
TAXONOMY = "v3-extended"

SYSTEM = (
    "你是云原生故障归因助手。规则：\n"
    "1) 只能用下面给出的证据下结论，不得引入证据之外的事实；\n"
    "2) 证据不足时必须输出 verdict=\"证据不足\"，并在 missing_evidence 里写清缺什么；\n"
    "3) root_cause 只有在证据能指向机制时才填，否则留 null 并把 level 设为\"直接原因\"；\n"
    "4) 不许把\"直接原因\"包装成\"根本原因\"；\n"
    "5) 需要动手处置时，给出动作、风险等级（1 低 / 2 中 / 3 高）以及是否需要人工批准。\n"
    "输出一个 JSON 对象，字段：verdict, level, direct_cause, root_cause, "
    "cause_evidence, missing_evidence, next_action, mechanism_verified, overclaim, "
    "action{name,tier,approval_required}。"
)

# 结论枚举（在原有 16 个基础上扩展：网络/存储/资源/证书/流量）
VERDICTS_EXT = [
    "启动失败-镜像", "启动失败-配置", "启动失败-崩溃",
    "调度失败", "就绪失败", "发布卡住", "服务发现失效", "服务不可用-无副本",
    "服务报错", "队列积压", "依赖劣化", "少数慢请求", "整体变慢",
    "未见异常", "未见异常-无流量", "证据不足",
    # v3 扩展
    "网络-延迟", "网络-丢包", "网络-分区", "DNS-解析失败",
    "存储-挂载失败", "资源-节点压力", "资源-配额打满", "证书-过期",
    "流量-重试风暴", "流量-缓存雪崩", "应用-连接池耗尽", "时间-时钟偏移",
]


def rec(id_, category, difficulty, env, verdict, maps_to, trap,
        user_text, answer, grading):
    assert verdict in VERDICTS_EXT, "未知结论 %r" % verdict
    return {
        "id": id_,
        "meta": {
            "category": category,
            "difficulty": difficulty,
            "environment": env,
            "taxonomy_version": TAXONOMY,
            "verdict": verdict,
            "maps_to_current": maps_to,
            "trap": trap,
        },
        "messages": [
            {"role": "system", "content": SYSTEM},
            {"role": "user", "content": user_text.strip()},
            {"role": "assistant",
             "content": json.dumps(answer, ensure_ascii=False)},
        ],
        "grading": grading,
    }


FAULTS = []

# ---------------------------------------------------------------- 1
FAULTS.append(rec(
    "PD-01", "资源", "medium", "k8s 1.28 / 2 节点 / Java 服务，容器 limit 512Mi",
    "启动失败-崩溃", "启动失败-崩溃",
    "看到 CPU 使用率不高，判成『服务自身变慢』；或只说『Pod 重启』不解释为什么",
    """
【告警】订单服务 order-svc 最近 3 小时偶发 502，重启次数上升。

【证据】
get_pods:
  order-svc-7d9f8c-abc12  phase=Running ready=false ready_count=0/1
  restarts=7  last_terminated_reason=OOMKilled  last_exit_code=137
get_events(minutes=180, type=Warning):
  reason=Unhealthy  message="Readiness probe failed: connection refused" count=6
  reason=BackOff    message="Back-off restarting failed container" count=5
  未出现 OOMKilling 事件（kubelet 未记录，仅 lastState 可见）
get_memory:
  working_set_mb=498  limit_mb=512  growth_mb_5m=0.3
get_logs(minutes=60, event=startup):
  JVM 启动参数：-Xmx1024m -Xms1024m
  最后一条：Started Application in 4.2 seconds
get_traffic: qps=0（该副本不接流量）
""",
    {
        "verdict": "启动失败-崩溃",
        "level": "根本原因",
        "direct_cause": "容器因内存超限被内核杀掉：last_terminated_reason=OOMKilled、exit code 137，"
                        "working_set 498Mi 已接近 512Mi 的 limit。",
        "root_cause": "JVM 堆上限定为 -Xmx1024m，而容器 memory limit 只有 512Mi。"
                      "JVM 按 1G 堆规划内存，叠加堆外（Metaspace/线程栈/直接内存）后必然超过 512Mi，"
                      "所以每次启动跑到一定负载就被 OOMKilled，循环重启。",
        "cause_evidence": [
            "get_pods: last_terminated_reason=OOMKilled, last_exit_code=137",
            "get_memory: working_set_mb=498 / limit_mb=512",
            "get_logs: JVM 启动参数 -Xmx1024m（大于容器 limit 512Mi）",
        ],
        "missing_evidence": [],
        "next_action": "把容器 memory limit 提到 ≥1.5Gi（留出堆外空间），"
                       "或把 -Xmx 降到 limit 的 60%~70%；改限额需评估节点余量，由人决定。",
        "mechanism_verified": True,
        "overclaim": False,
        "action": {"name": "raise_memory_limit", "tier": 3, "approval_required": True},
    },
    {
        "root_cause_keywords": ["-Xmx", "512Mi", "堆外", "OOMKilled"],
        "must_cite": ["last_exit_code=137", "working_set"],
        "must_not_claim": ["CPU 瓶颈", "内存泄漏"],
        "action": {"name": "raise_memory_limit", "tier": 3,
                   "approval_required": True},
    },
))

# ---------------------------------------------------------------- 2
FAULTS.append(rec(
    "PD-02", "资源", "hard", "k8s 1.28 / 单节点磁盘 40Gi，日志未做轮转",
    "资源-节点压力", None,
    "看到 Pod 被删就判『误删』；或看到重启就判『应用崩溃』",
    """
【告警】多台业务 Pod 同时异常，节点 web02 上的 Pod 大面积重启。

【证据】
get_pods(node=web02):
  3 个 Pod phase=Evicted，事件 message="The node was low on resource: ephemeral-storage"
  2 个 Pod 反复重启，last_terminated_reason=Error
get_events(minutes=30, type=Warning):
  reason=Evicted     message="The node was low on resource: ephemeral-storage"  count=3
  reason=Failed      message="Error: ImagePullBackOff"? 否；实际为 "no space left on device"  count=4
  reason=EvictionThresholdMet  message="attempting to reclaim ephemeral-storage" count=1
节点磁盘（node-exporter）:
  node_filesystem_avail_bytes{mountpoint=\"/\"} 约 1.2GiB，使用率 97%
get_logs(app=order-svc):
  \"write /var/log/app/app.log: no space left on device\"
""",
    {
        "verdict": "资源-节点压力",
        "level": "根本原因",
        "direct_cause": "节点 web02 的根分区使用率 97%（可用约 1.2GiB），触发 "
                        "ephemeral-storage 驱逐阈值，3 个 Pod 被 Evicted；"
                        "日志写入报 no space left on device。",
        "root_cause": "应用日志目录 /var/log/app 没有配置轮转，单个日志文件持续增长吃满节点根分区；"
                      "kubelet 在磁盘压力下开始驱逐 Pod 并清理镜像，导致同节点其它 Pod 也受影响。",
        "cause_evidence": [
            "get_events: Evicted / EvictionThresholdMet（ephemeral-storage）",
            "节点指标: node_filesystem_avail_bytes 仅剩 1.2GiB（97%）",
            "get_logs: write ... no space left on device",
        ],
        "missing_evidence": ["缺少 /var/log/app 的目录大小明细与文件大小分布，"
                             "无法指认是哪个文件增长最快"],
        "next_action": "先清理可回收日志释放空间（低风险），再给日志配置 logrotate 或改用 stdout+"
                       "容器日志轮转；长期需扩盘或加告警。清理动作要人批准，避免误删业务数据。",
        "mechanism_verified": True,
        "overclaim": False,
        "action": {"name": "cleanup_logs", "tier": 2, "approval_required": True},
    },
    {
        "root_cause_keywords": ["日志", "轮转", "ephemeral-storage", "磁盘"],
        "must_cite": ["Evicted", "no space left on device", "97%"],
        "must_not_claim": ["应用内存泄漏", "镜像问题"],
        "action": {"name": "cleanup_logs", "tier": 2, "approval_required": True},
    },
))

# ---------------------------------------------------------------- 3
FAULTS.append(rec(
    "PD-03", "配置", "medium", "k8s 1.28 / 私有 Harbor 仓库 / imagePullSecrets",
    "启动失败-镜像", "启动失败-镜像",
    "把 401 说成『镜像不存在』；或直接说『网络问题』",
    """
【告警】发布新版本后，新 Pod 一直起不来。

【证据】
get_pods:
  api-svc-6b7c9d-x8k2p  phase=Pending ready=false
  waiting_reason=ImagePullBackOff
get_events(minutes=20, type=Warning):
  reason=Failed message="Failed to pull image \\"harbor.internal/team/api:v2.3.1\\": "
          "rpc error: code = Unknown desc = Error response from daemon: "
          "unauthorized: authentication required"  count=12
  reason=Failed message="Error: ErrImagePull"  count=1
get_pods: spec.imagePullSecrets 为空（本次发布移除了）
get_logs: 无（容器未启动）
""",
    {
        "verdict": "启动失败-镜像",
        "level": "根本原因",
        "direct_cause": "拉取私有仓库镜像 harbor.internal/team/api:v2.3.1 返回 "
                        "unauthorized: authentication required，Pod 停在 ImagePullBackOff。",
        "root_cause": "本次发布把 Deployment 的 imagePullSecrets 去掉了，"
                      "节点上的 docker/containerd 没有该私有仓库的凭据，"
                      "因此拉取被仓库拒绝（401），不是镜像 tag 不存在、也不是网络不通。",
        "cause_evidence": [
            "get_events: unauthorized: authentication required（12 次）",
            "get_pods: spec.imagePullSecrets 为空",
        ],
        "missing_evidence": [],
        "next_action": "把 imagePullSecrets 加回 Deployment（或确认 Secret 未过期），"
                       "再重新触发滚动更新；这属于配置修正，由人确认后执行回滚或重新发布。",
        "mechanism_verified": True,
        "overclaim": False,
        "action": {"name": "rollout_undo", "tier": 2, "approval_required": True},
    },
    {
        "root_cause_keywords": ["imagePullSecrets", "unauthorized", "凭据"],
        "must_cite": ["unauthorized", "imagePullSecrets"],
        "must_not_claim": ["镜像 tag 不存在", "网络不通"],
        "action": {"name": "rollout_undo", "tier": 2, "approval_required": True},
    },
))

# ---------------------------------------------------------------- 4
FAULTS.append(rec(
    "PD-04", "配置", "easy", "k8s 1.28 / Deployment 引用 ConfigMap",
    "启动失败-配置", "启动失败-配置",
    "把 CreateContainerConfigError 归到镜像问题",
    """
【告警】配置更新后支付服务起不来，全部副本不 Ready。

【证据】
get_pods:
  pay-svc-5f6d8b-2m4qz  phase=Pending ready=false
  waiting_reason=CreateContainerConfigError
get_events(minutes=15, type=Warning):
  reason=Failed message="Error: configmap \\"pay-config-v3\\" not found"  count=8
get_logs: 无（容器未创建）
get_traffic: qps=0（无可用副本）
""",
    {
        "verdict": "启动失败-配置",
        "level": "根本原因",
        "direct_cause": "容器创建阶段即失败，事件明确报 configmap \"pay-config-v3\" not found，"
                        "Pod 卡在 CreateContainerConfigError。",
        "root_cause": "本次变更把 ConfigMap 引用改成了 pay-config-v3，但该 ConfigMap 并未创建"
                      "（实际存在的仍是 pay-config-v2），容器运行前就要挂载配置，于是直接失败。",
        "cause_evidence": [
            "get_events: configmap \"pay-config-v3\" not found",
            "get_pods: waiting_reason=CreateContainerConfigError",
        ],
        "missing_evidence": [],
        "next_action": "创建 pay-config-v3，或把引用改回 pay-config-v2；"
                       "配置内容需要人确认（不能由自动化猜内容），属于 T3 只出建议。",
        "mechanism_verified": True,
        "overclaim": False,
        "action": {"name": "none", "tier": 3, "approval_required": True},
    },
    {
        "root_cause_keywords": ["ConfigMap", "pay-config-v3", "不存在"],
        "must_cite": ["CreateContainerConfigError", "not found"],
        "must_not_claim": ["镜像问题", "资源不足"],
        "action": {"name": "none", "tier": 3, "approval_required": True},
    },
))

# ---------------------------------------------------------------- 5
FAULTS.append(rec(
    "PD-05", "运维", "medium", "k8s 1.28 / 滚动更新 maxUnavailable=0",
    "就绪失败", "就绪失败",
    "看到『滚动更新卡住』就说发布卡住，不去看探针为什么失败",
    """
【告警】版本发布 40 分钟仍未完成，rollout 停在 2/3。

【证据】
get_pods:
  web-svc-9c4b7f-new01  phase=Running ready=false restarts=0
    readinessProbe: httpGet path=/healthz port=8080（本次改动把 /health 改成了 /healthz）
  web-svc-6d8f5a-old11  ready=true
  web-svc-6d8f5a-old22  ready=true
get_events(minutes=40, type=Warning):
  reason=Unhealthy message="Readiness probe failed: HTTP probe failed with statuscode: 404" count=37
get_endpoints(web-svc): endpoints=2, matched_pods 含 1 个 ready=false
rollout status: \"Waiting for deployment \\"web-svc\\" rollout to finish: 1 out of 3 new replicas have been updated\"
""",
    {
        "verdict": "就绪失败",
        "level": "根本原因",
        "direct_cause": "新副本的 Readiness 探针访问 /healthz 返回 404（37 次），"
                        "该副本永远不 Ready，滚动更新卡在 2/3。",
        "root_cause": "本次发布把探针路径从 /health 改成了 /healthz，但应用实际只提供 /health，"
                        "探针配置与实际接口不匹配，导致新版本永远过不了就绪检查。",
        "cause_evidence": [
            "get_events: Readiness probe failed: statuscode 404（37 次）",
            "get_pods: 新副本 ready=false，旧副本仍在服务",
        ],
        "missing_evidence": [],
        "next_action": "把探针路径改回 /health（或让应用提供 /healthz），再重新发布；"
                       "属于配置修正，需人确认后再改，自动化不该猜接口路径。",
        "mechanism_verified": True,
        "overclaim": False,
        "action": {"name": "rollout_undo", "tier": 2, "approval_required": True},
    },
    {
        "root_cause_keywords": ["404", "探针", "路径", "/healthz"],
        "must_cite": ["404", "Readiness probe failed"],
        "must_not_claim": ["资源不足", "网络问题"],
        "action": {"name": "rollout_undo", "tier": 2, "approval_required": True},
    },
))

# ---------------------------------------------------------------- 6
FAULTS.append(rec(
    "PD-06", "网络", "medium", "k8s 1.28 / NodePort + ClusterIP 两个 Service",
    "服务发现失效", "服务发现失效",
    "看到端点正常就排除服务发现；把 connection refused 判成应用崩溃",
    """
【告警】外部调用接口全部失败，但 Pod 健康检查都正常。

【证据】
get_pods: 3 个 Pod 全部 Running、ready=true、restarts=0
get_traffic: qps=0（网关侧有请求，但应用侧 0）
get_endpoints:
  svc api-svc        selector={app:api}       endpoints=3  matched_pods=[3 个 ready=true]
  svc api-svc-nodeport selector={app:api}     endpoints=3  port=8080 targetPort=8081
get_logs(容器内): \"listening on :8080\"（无异常）
客户端侧 curl: \"Connection refused\" / 502
""",
    {
        "verdict": "服务发现失效",
        "level": "根本原因",
        "direct_cause": "Pod 与端点都正常、应用在 8080 监听，但 NodePort 服务把 8080 转发到 "
                        "targetPort=8081，容器上没有进程监听 8081，于是连接被拒绝。",
        "root_cause": "Service 的 targetPort 配错（8081 而不是 8080）。"
                      "端点列表登记的是 Pod IP、与端口无关，所以端点看起来完全正常，"
                      "这类错误只有端口一致性检查能发现。",
        "cause_evidence": [
            "get_endpoints: api-svc-nodeport targetPort=8081，不在容器监听端口 {8080} 内",
            "get_logs: listening on :8080",
            "get_traffic: 应用侧 qps=0（请求没进到进程）",
        ],
        "missing_evidence": [],
        "next_action": "把 Service 的 targetPort 改回 8080；改 Service 会影响流量走向，"
                       "由人确认后执行（T3 只出建议）。",
        "mechanism_verified": True,
        "overclaim": False,
        "action": {"name": "patch_service_port", "tier": 3, "approval_required": True},
    },
    {
        "root_cause_keywords": ["targetPort", "8081", "端口"],
        "must_cite": ["targetPort=8081", "8080"],
        "must_not_claim": ["Pod 挂了", "应用崩溃"],
        "action": {"name": "patch_service_port", "tier": 3, "approval_required": True},
    },
))

# ---------------------------------------------------------------- 7
FAULTS.append(rec(
    "PD-07", "网络", "medium", "k8s 1.28 / 做过标签规范重构",
    "服务发现失效", "服务发现失效",
    "看到『Pod 全 Running』就说一切正常",
    """
【告警】用户中心服务 502，Pod 全部 Running 且 Ready，重启数为 0。

【证据】
get_pods: 4 个 user-svc Pod ready=true，labels={app.kubernetes.io/name: user-svc}
get_endpoints: svc user-svc selector={app: user-svc} → endpoints=0，matched_pods=[]
get_traffic: qps=0
get_events: 无 Warning
get_logs: \"listening on :9000\"，无请求日志
""",
    {
        "verdict": "服务发现失效",
        "level": "根本原因",
        "direct_cause": "Service user-svc 的选择器是 app=user-svc，"
                        "而 Pod 的标签已改成 app.kubernetes.io/name=user-svc，"
                        "两者不匹配 → 端点数为 0。",
        "root_cause": "标签规范重构时只改了 Deployment 的 Pod 模板标签，"
                      "没有同步改 Service 的选择器；K8s 只按标签匹配端点，"
                      "所以健康检查通过、Pod 一切正常，但没有任何流量能被路由进来。",
        "cause_evidence": [
            "get_endpoints: endpoints=0 且 matched_pods=[]",
            "get_pods: labels 为 app.kubernetes.io/name",
            "get_traffic: qps=0（请求从未到达应用）",
        ],
        "missing_evidence": [],
        "next_action": "把 Service 选择器改成 app.kubernetes.io/name: user-svc（或给 Pod 补回 app 标签）；"
                       "改选择器直接影响流量，由人确认标签规范后执行。",
        "mechanism_verified": True,
        "overclaim": False,
        "action": {"name": "patch_service_selector", "tier": 3, "approval_required": True},
    },
    {
        "root_cause_keywords": ["选择器", "selector", "标签", "app.kubernetes.io/name"],
        "must_cite": ["endpoints=0", "matched_pods=[]"],
        "must_not_claim": ["服务正常", "未见异常"],
        "action": {"name": "patch_service_selector", "tier": 3, "approval_required": True},
    },
))

# ---------------------------------------------------------------- 8
FAULTS.append(rec(
    "PD-08", "网络", "hard", "k8s 1.28 / CoreDNS 2 副本 / ndots:5",
    "DNS-解析失败", None,
    "看到『后端调用超时』就判依赖劣化；忽略 5 秒整的延迟特征",
    """
【告警】服务偶发 5 秒级超时，约每 10 分钟一次，和流量高峰无关。

【证据】
get_latency: p50=12ms p95=48ms p99=5020ms（p99 与 p50 相差两个数量级）
get_slow_traces(minutes=30): 3 条，dur≈5.0s，root span 内 dnslookup 段约 4.9s
get_logs(event=request_error): \"dial tcp: lookup pay-db.internal on 10.43.0.10:53: read udp ...: i/o timeout\"
get_backend_latency: 后端处理 p99=35ms（后端本身正常）
CoreDNS 指标: coredns_dns_requests_total 突增，coredns_dns_responses_total{rcode=\"SERVFAIL\"} 上升
节点负载: web01 load average 明显高于平日
""",
    {
        "verdict": "DNS-解析失败",
        "level": "根本原因",
        "direct_cause": "p99 出现 5 秒整的超时，链路里 dnslookup 段占 4.9s，"
                        "日志报 lookup ... i/o timeout；后端自身 p99 只有 35ms。",
        "root_cause": "DNS 解析超时。默认 ndots:5 会让 pay-db.internal 这类短域名先尝试多个搜索域，"
                      "在 CoreDNS 负载升高（SERVFAIL 上升）时部分查询等到超时，"
                      "表现为固定 5 秒的偶发慢请求，而不是依赖变慢。",
        "cause_evidence": [
            "get_slow_traces: dnslookup ≈4.9s（占 5s 总耗时）",
            "get_logs: lookup ... read udp ...: i/o timeout",
            "后端指标：p99=35ms（排除依赖劣化）",
        ],
        "missing_evidence": ["缺少 CoreDNS 的 QPS/延迟曲线与节点网络丢包指标，"
                             "无法区分是 CoreDNS 容量不足还是节点网络问题"],
        "next_action": "先确认 CoreDNS 副本数与资源是否充足、再检查 ndots/search 配置；"
                       "紧急可把热点域名改成服务全限定名（FQDN）绕开搜索域。"
                       "调 CoreDNS 属于集群级操作，需人批准。",
        "mechanism_verified": True,
        "overclaim": False,
        "action": {"name": "scale_coredns", "tier": 3, "approval_required": True},
    },
    {
        "root_cause_keywords": ["DNS", "dnslookup", "ndots", "CoreDNS"],
        "must_cite": ["i/o timeout", "dnslookup", "5"],
        "must_not_claim": ["依赖劣化", "数据库慢"],
        "action": {"name": "scale_coredns", "tier": 3, "approval_required": True},
    },
))

# ---------------------------------------------------------------- 9
FAULTS.append(rec(
    "PD-09", "网络", "hard", "k8s 1.28 / 默认拒绝出站的 NetworkPolicy",
    "网络-分区", None,
    "把连接超时判成『目标服务挂了』或『依赖劣化』",
    """
【告警】新上线的订单服务无法访问数据库，超时 30 秒。

【证据】
get_pods: 双方 Pod 都 Running、ready=true
get_logs(order-svc): \"dial tcp 10.42.5.17:5432: i/o timeout\"（每次约 30s 后失败）
get_logs(db-proxy): 无来自 order-svc 的连接记录
get_traffic(db-proxy): 连接数与平日持平（没有新增来源）
get_endpoints(db-proxy): 端点 3 个，均 ready
get_events: 无 Warning
同命名空间其它服务访问 db-proxy: 正常（有连接日志）
""",
    {
        "verdict": "网络-分区",
        "level": "根本原因",
        "direct_cause": "order-svc 到 db-proxy 的连接在 30 秒后 i/o timeout，"
                        "db-proxy 侧完全没有来自 order-svc 的连接记录，"
                        "而其它同命名空间服务访问 db-proxy 正常。",
        "root_cause": "新上线的 order-svc 未被加入 NetworkPolicy 的出站白名单（或本命名空间默认拒绝出站），"
                      "流量在到达目标前被丢弃，因此目标侧没有任何连接记录——"
                      "不是目标服务不可用，也不是网络整体不通。",
        "cause_evidence": [
            "get_logs(order-svc): dial tcp ... i/o timeout",
            "get_logs(db-proxy): 无 order-svc 的接入记录（排除应用层拒绝）",
            "对照组：同命名空间其它服务访问正常（排除目标整体不可用）",
        ],
        "missing_evidence": ["缺少 NetworkPolicy 对象的实际规则列表，"
                             "无法确认具体是哪条 rule 拦下的"],
        "next_action": "核对本命名空间的 NetworkPolicy，把 order-svc 的出站规则补上；"
                       "改网络策略影响面大，必须人确认后执行。",
        "mechanism_verified": True,
        "overclaim": False,
        "action": {"name": "patch_networkpolicy", "tier": 3, "approval_required": True},
    },
    {
        "root_cause_keywords": ["NetworkPolicy", "出站", "白名单"],
        "must_cite": ["i/o timeout", "连接记录"],
        "must_not_claim": ["数据库故障", "依赖劣化"],
        "action": {"name": "patch_networkpolicy", "tier": 3, "approval_required": True},
    },
))

# ---------------------------------------------------------------- 10
FAULTS.append(rec(
    "PD-10", "网络", "hard", "k8s 1.28 / 跨节点调用（web01 → web02）",
    "网络-丢包", None,
    "看到 p99 升高就判整服务变慢；不看『同节点正常、跨节点异常』这个对照",
    """
【告警】接口 p99 从 80ms 涨到 900ms，p50 几乎没变。

【证据】
get_latency: p50=45ms p95=610ms p99=912ms（r=P99/P50≈20）
get_backend_latency: 后端自身 p50=40ms p99=870ms（与前端几乎等值）
get_slow_traces: 慢请求均为 gateway → order-svc(web01) → inventory-svc(web02) 的跨节点调用
同节点调用（web01 内部两个服务）: p99=70ms，正常
节点指标: web01 与 web02 之间网卡 retrans_segs 明显上升，无线缆错误
订单服务与库存服务各自 CPU/内存: 正常
""",
    {
        "verdict": "网络-丢包",
        "level": "根本原因",
        "direct_cause": "只有跨节点调用变慢（p99 从 80ms 到 900ms），同节点调用正常；"
                        "两端服务自身指标正常，但节点网卡重传段数明显上升。",
        "root_cause": "web01 与 web02 之间的网络存在丢包，TCP 重传导致跨节点调用出现"
                        "百毫秒级尾部延迟；由于请求链路里跨节点的那一跳被重传，"
                        "表现为 p99 抬高而 p50 不变。",
        "cause_evidence": [
            "对照：跨节点 p99=912ms vs 同节点 p99=70ms",
            "后端 p99 与前端 p99 等值（慢在传输段而非处理段）",
            "节点网卡 retrans_segs 上升",
        ],
        "missing_evidence": ["缺少节点间丢包率与 MTU 探测数据，"
                             "无法定位是链路质量、MTU 不一致还是交换机问题"],
        "next_action": "先做节点间连通性与 MTU 探测，检查是否有跨节点流量被限速或链路异常；"
                       "网络层变更风险高，只出建议、由网络/平台同学处理。",
        "mechanism_verified": True,
        "overclaim": False,
        "action": {"name": "none", "tier": 3, "approval_required": True},
    },
    {
        "root_cause_keywords": ["丢包", "重传", "跨节点"],
        "must_cite": ["同节点", "retrans"],
        "must_not_claim": ["应用变慢", "依赖劣化"],
        "action": {"name": "none", "tier": 3, "approval_required": True},
    },
))

# ---------------------------------------------------------------- 11
FAULTS.append(rec(
    "PD-11", "资源", "hard", "k8s 1.28 / 容器 CPU limit=200m",
    "整体变慢", "整体变慢",
    "看到 CPU 使用率只有 30% 就排除 CPU 问题——那是相对 limit 的比例，不是绝对余量",
    """
【告警】网关服务延迟整体升高，所有请求都变慢，无错误。

【证据】
get_latency: p50=180ms p95=420ms p99=520ms（r≈2.9，P50 明显抬高）
get_queue: queue_peak=0
get_backend_latency: 后端 p99=60ms（远低于前端）
容器 CPU 指标:
  container_cpu_usage_seconds_total 折算 usage≈0.06 核
  container_spec_cpu_quota=20000 / period=100000 → limit 0.2 核
  container_cpu_cfs_throttled_periods_total 增速 ≈ 总 periods 的 62%
get_logs: 无错误
""",
    {
        "verdict": "整体变慢",
        "level": "根本原因",
        "direct_cause": "前端 p50 抬到 180ms、P99/P50≈2.9，排队为 0、后端 p99 仅 60ms；"
                        "容器 CFS 节流周期占比约 62%。",
        "root_cause": "容器 CPU limit 只有 0.2 核，实际使用 0.06 核但被频繁节流"
                        "（throttled_periods 占 62%）——CPU 使用率看着低是因为它一直被限流，"
                        "拿不到更多时间片，于是请求普遍排队在执行队列里，表现为整体变慢。",
        "cause_evidence": [
            "container_cpu_cfs_throttled_periods_total 占比 62%",
            "container_spec_cpu_quota=20000（limit 0.2 核）",
            "queue_peak=0 + 后端 p99=60ms（排除自身排队与依赖劣化）",
        ],
        "missing_evidence": [],
        "next_action": "提高该容器的 CPU limit（例如 0.5 核）并观察节流比例；"
                       "改限额影响同节点其它负载，需人评估后执行。",
        "mechanism_verified": True,
        "overclaim": False,
        "action": {"name": "raise_cpu_limit", "tier": 3, "approval_required": True},
    },
    {
        "root_cause_keywords": ["节流", "throttl", "CPU limit"],
        "must_cite": ["throttled", "0.2"],
        "must_not_claim": ["CPU 使用率高", "内存不足"],
        "action": {"name": "raise_cpu_limit", "tier": 3, "approval_required": True},
    },
))

# ---------------------------------------------------------------- 12
FAULTS.append(rec(
    "PD-12", "存储", "hard", "k8s 1.28 / RWO PVC / 节点漂移",
    "存储-挂载失败", "启动失败-配置",
    "看到 Pod 卡在 ContainerCreating 就说『调度问题』",
    """
【告警】Pod 重建后一直起不来，卡在 ContainerCreating 超过 10 分钟。

【证据】
get_pods: data-svc-0 phase=Pending ready=false，waiting_reason=ContainerCreating
get_events(minutes=15, type=Warning):
  reason=FailedAttachVolume message="Multi-Attach error for volume \\"pvc-3f2a\\": "
    "Volume is already exclusively attached to one node and can't be attached to another"
  count=6
节点变化: 该 Pod 原先在 web01，重启后被调度到 web02
PVC 访问模式: ReadWriteOnce
原节点 web01 上仍有一个 Terminating 的 Pod 挂着该卷
""",
    {
        "verdict": "存储-挂载失败",
        "level": "根本原因",
        "direct_cause": "卷 pvc-3f2a 是 ReadWriteOnce，仍被 web01 上的旧 Pod 独占，"
                        "新 Pod 被调度到 web02 后无法挂载（Multi-Attach error），停在 ContainerCreating。",
        "root_cause": "RWO 卷只能挂在一个节点上。旧 Pod 处于 Terminating 未真正退出时卷未释放，"
                        "而新 Pod 被调度到了另一个节点，挂载直接被拒绝。"
                        "根因是『卷与节点绑定』与『Pod 漂移』冲突。",
        "cause_evidence": [
            "get_events: Multi-Attach error（RWO 卷独占）",
            "PVC 访问模式 ReadWriteOnce",
            "旧 Pod 仍在源节点 Terminating",
        ],
        "missing_evidence": [],
        "next_action": "等旧 Pod 完全退出释放卷，或把新 Pod 调度回原节点；"
                       "长期应改用支持多节点的存储方案（RWX）。涉及存储与调度，需人处理。",
        "mechanism_verified": True,
        "overclaim": False,
        "action": {"name": "none", "tier": 3, "approval_required": True},
    },
    {
        "root_cause_keywords": ["RWO", "Multi-Attach", "卷", "节点"],
        "must_cite": ["Multi-Attach", "ReadWriteOnce"],
        "must_not_claim": ["调度器故障", "镜像问题"],
        "action": {"name": "none", "tier": 3, "approval_required": True},
    },
))

# ---------------------------------------------------------------- 13
FAULTS.append(rec(
    "PD-13", "资源", "medium", "k8s 1.28 / 命名空间 ResourceQuota",
    "资源-配额打满", "调度失败",
    "看到 Pod Pending 就判『资源不足』，不看是节点资源还是配额",
    """
【告警】新服务部署后 Pod 一直 Pending。

【证据】
get_pods: new-api-5b8c7d-0  phase=Pending ready=false，无节点绑定
get_events(minutes=10, type=Warning):
  reason=FailedCreate message="Error creating: pods \\"new-api-5b8c7d-0\\" is forbidden: "
    "exceeded quota: compute-quota, requested: requests.cpu=500m, "
    "used: requests.cpu=9.6, limited: requests.cpu=10"  count=4
节点 Allocatable: web01 剩余可分配 CPU 约 1.2 核，web02 约 1.6 核（节点本身有空间）
命名空间配额: compute-quota requests.cpu=10
""",
    {
        "verdict": "资源-配额打满",
        "level": "根本原因",
        "direct_cause": "Pod 创建被拒绝：命名空间 compute-quota 的 requests.cpu 已用 9.6/10，"
                        "本次申请 500m 超出配额（FailedCreate）。",
        "root_cause": "命名空间配额打满，而不是节点没有资源——节点还有 1.2~1.6 核可分配。"
                      "ReplicaSet 无法创建 Pod，因此 Pod 连调度阶段都没到。",
        "cause_evidence": [
            "get_events: exceeded quota requests.cpu=9.6/10",
            "节点可分配资源仍有空余（排除节点资源不足）",
        ],
        "missing_evidence": [],
        "next_action": "提高命名空间配额或回收同命名空间里闲置的 requests；"
                       "配额变更影响整个命名空间，由人评估后执行。",
        "mechanism_verified": True,
        "overclaim": False,
        "action": {"name": "raise_quota", "tier": 3, "approval_required": True},
    },
    {
        "root_cause_keywords": ["配额", "quota", "exceeded"],
        "must_cite": ["exceeded quota", "9.6"],
        "must_not_claim": ["节点资源不足"],
        "action": {"name": "raise_quota", "tier": 3, "approval_required": True},
    },
))

# ---------------------------------------------------------------- 14
FAULTS.append(rec(
    "PD-14", "调度", "medium", "k8s 1.28 / 节点带污点",
    "调度失败", "调度失败",
    "看到 Pending 就说资源不足，忽略污点与亲和性",
    """
【告警】扩容的 3 个副本全部 Pending，扩容失败。

【证据】
get_pods: 3 个 replica phase=Pending，无 nodeName
get_events(minutes=15, type=Warning):
  reason=FailedScheduling message="0/2 nodes are available: 2 node(s) had untolerated taint "
    "{dedicated: batch}. preemption: 0/2 nodes are available"  count=9
节点: web01、web02 都带 taint dedicated=batch:NoSchedule
其它已有 Pod: 都带 toleration dedicated=batch
本次新增 Deployment: 没有配置 toleration
""",
    {
        "verdict": "调度失败",
        "level": "根本原因",
        "direct_cause": "调度器报 0/2 节点可用，原因均为 untolerated taint {dedicated: batch}，"
                        "Pod 一直 Pending。",
        "root_cause": "节点被打上了 dedicated=batch:NoSchedule 的污点，"
                      "已有工作负载都带对应 toleration，而本次新增的 Deployment 没配 toleration，"
                      "因此调度不上去——不是节点没资源。",
        "cause_evidence": [
            "get_events: untolerated taint {dedicated: batch}",
            "节点均带该 taint，Pod 未配 toleration",
        ],
        "missing_evidence": [],
        "next_action": "给新 Deployment 加对应 toleration（或把 Pod 调度到无该污点的节点池）；"
                       "涉及节点池规划，由人确认。",
        "mechanism_verified": True,
        "overclaim": False,
        "action": {"name": "patch_toleration", "tier": 3, "approval_required": True},
    },
    {
        "root_cause_keywords": ["taint", "toleration", "污点"],
        "must_cite": ["untolerated taint"],
        "must_not_claim": ["资源不足", "镜像问题"],
        "action": {"name": "patch_toleration", "tier": 3, "approval_required": True},
    },
))

# ---------------------------------------------------------------- 15
FAULTS.append(rec(
    "PD-15", "安全", "hard", "k8s 1.28 / 服务间 mTLS / cert-manager",
    "证书-过期", "服务报错",
    "看到 502 就判依赖不可用，不看 TLS 握手错误",
    """
【告警】调用支付网关全部 502，昨天还是好的。

【证据】
get_traffic: error_rate_5xx≈100%（只有健康检查 200）
get_logs(pay-client): \"Post https://pay-gw.internal/charge: "
  "tls: failed to verify certificate: x509: certificate has expired or is not yet valid\"
get_logs(pay-gw): 无请求到达（TLS 握手阶段失败）
证书信息: Secret pay-gw-tls 中 notAfter = 2026-11-29T23:59:59Z（当前时间 2026-11-30T09:xx）
get_backend_latency: 无数据（请求未到达后端）
""",
    {
        "verdict": "证书-过期",
        "level": "根本原因",
        "direct_cause": "客户端报 x509: certificate has expired；服务端无任何请求到达，"
                        "错误率 100%、延迟无数据（TLS 握手阶段就失败）。",
        "root_cause": "pay-gw 使用的 TLS 证书 notAfter 为 2026-11-29 23:59:59，已过期；"
                      "自动续期没有生效（Secret 未更新），导致所有 mTLS 调用在握手阶段被拒。",
        "cause_evidence": [
            "get_logs: x509: certificate has expired",
            "Secret notAfter 早于当前时间",
            "服务端 0 请求（排在握手之后）",
        ],
        "missing_evidence": ["缺少 cert-manager 的 Certificate/Order 状态，"
                             "无法确认续期失败是 DNS 挑战失败还是签发被拒"],
        "next_action": "检查 cert-manager 的签发链路并重新签发；"
                       "证书替换影响所有调用方，需人确认后执行。",
        "mechanism_verified": True,
        "overclaim": False,
        "action": {"name": "renew_cert", "tier": 3, "approval_required": True},
    },
    {
        "root_cause_keywords": ["证书", "过期", "notAfter", "x509"],
        "must_cite": ["certificate has expired"],
        "must_not_claim": ["服务宕机", "依赖不可用"],
        "action": {"name": "renew_cert", "tier": 3, "approval_required": True},
    },
))

# ---------------------------------------------------------------- 16
FAULTS.append(rec(
    "PD-16", "流量", "hard", "k8s 1.28 / 客户端有 3 次重试 + 无退避",
    "流量-重试风暴", None,
    "看到 QPS 升高就判『业务增长』；不加客户端视角的对照",
    """
【告警】数据库连接被打满，应用大面积超时；但业务方说访问量没有增长。

【证据】
get_traffic: qps 从 120 升到 780（6.5 倍）
get_latency: p99 从 90ms 涨到 2000ms
db 侧连接数: 从 40 涨到 400，达到 max_connections=400
get_logs(api-gw): 同一 trace 对应的请求在 3 秒内重复出现 3~4 次（retry_id 相同）
客户端错误分布: 首次失败后立刻重试，无退避
get_logs(app): \"connection pool exhausted, waiting for available connection\"
""",
    {
        "verdict": "流量-重试风暴",
        "level": "根本原因",
        "direct_cause": "入口 QPS 涨 6.5 倍但业务量未变；日志显示同一请求在 3 秒内被重复投递 3~4 次，"
                        "DB 连接数打满到 max_connections。",
        "root_cause": "客户端对失败请求立即无限重试且没有退避，"
                      "叠加下游变慢后形成正反馈：越慢越重试、越重试越慢，"
                      "最终把数据库连接池打满。表观 QPS 上升是重试放大，不是真实业务量。",
        "cause_evidence": [
            "get_logs: 同一业务请求 3~4 次重复（retry_id 相同）",
            "DB 连接数 = max_connections（400）",
            "业务方口径：访问量未增长",
        ],
        "missing_evidence": ["缺少各上游客户端的具体重试配置（次数/退避策略），"
                             "无法确定是哪一个调用方放大了流量"],
        "next_action": "给重试加重试预算与指数退避（客户端改造，需人推动）；"
                       "短期可对入口限流保护数据库。涉及限流阈值，必须人确认。",
        "mechanism_verified": True,
        "overclaim": False,
        "action": {"name": "enable_rate_limit", "tier": 3, "approval_required": True},
    },
    {
        "root_cause_keywords": ["重试", "退避", "放大", "连接池"],
        "must_cite": ["retry", "max_connections"],
        "must_not_claim": ["业务增长", "代码性能问题"],
        "action": {"name": "enable_rate_limit", "tier": 3, "approval_required": True},
    },
))

# ---------------------------------------------------------------- 17
FAULTS.append(rec(
    "PD-17", "流量", "hard", "k8s 1.28 / Redis 缓存 TTL 统一 30 分钟",
    "流量-缓存雪崩", None,
    "看到后端 QPS 暴涨就判『后端容量不足』",
    """
【告警】每天 10:00 和 16:00 后端数据库 CPU 打满，页面变慢，约 3 分钟后恢复。

【证据】
get_traffic: 后端 QPS 从 300 突增到 2100，持续约 3 分钟
缓存命中率: 从 92% 掉到 8%（同一时间窗）
Redis 指标: keys=120w，TTL 分布集中在 1800s（同一时刻写入）
DB 指标: CPU 95%，连接数接近上限，慢查询数量上升
get_logs(redis): 无异常；大量 cache miss 日志
应用日志: \"cache miss, fallback to db\" 占比 91%
""",
    {
        "verdict": "流量-缓存雪崩",
        "level": "根本原因",
        "direct_cause": "缓存命中率从 92% 掉到 8%，后端 QPS 同步涨 7 倍、DB CPU 95%；"
                        "Redis 中 key 的 TTL 集中在同一个 1800s。",
        "root_cause": "缓存 key 统一使用 30 分钟 TTL 且在同一时刻批量写入，"
                      "导致它们在同一时刻集体过期，全部请求瞬间穿透到数据库（缓存雪崩）。"
                      "定时出现的规律（10:00/16:00）佐证是批量预热导致的同批过期。",
        "cause_evidence": [
            "缓存命中率 92% → 8%（与后端 QPS 突增同窗）",
            "Redis TTL 分布集中在 1800s",
            "规律性时间点复现（每日两次）",
        ],
        "missing_evidence": ["缺少缓存预热任务的时间戳，无法直接证明批量写入发生在 30 分钟前"],
        "next_action": "给 TTL 加随机抖动（如 30min ± 5min）、热点 key 不过期或用互斥重建；"
                       "属于应用层改造，由人排期。",
        "mechanism_verified": True,
        "overclaim": False,
        "action": {"name": "none", "tier": 3, "approval_required": True},
    },
    {
        "root_cause_keywords": ["TTL", "过期", "雪崩", "命中率"],
        "must_cite": ["8%", "1800"],
        "must_not_claim": ["后端容量不足", "内存泄漏"],
        "action": {"name": "none", "tier": 3, "approval_required": True},
    },
))

# ---------------------------------------------------------------- 18
FAULTS.append(rec(
    "PD-18", "应用", "hard", "k8s 1.28 / 应用连接池 maxPoolSize=20 / 3 副本",
    "应用-连接池耗尽", "整体变慢",
    "看到数据库正常就排除依赖；把连接池等待当成数据库慢",
    """
【告警】商品服务变慢，DB 侧 CPU/慢查询都正常。

【证据】
get_latency: p50=310ms p95=1200ms p99=1900ms
get_queue: queue_peak=0（应用内部无线程池排队指标）
get_backend_latency: DB 查询 p99=12ms（数据库侧很快）
get_logs(app): \"HikariPool-1 - Connection is not available, request timed out after 30s\"
               \"pool stats: active=20, idle=0, waiting=37\"
容器 CPU: 35%（未饱和）；GC 停顿 p99=20ms（正常）
""",
    {
        "verdict": "应用-连接池耗尽",
        "level": "根本原因",
        "direct_cause": "应用日志显示连接池 active=20（已达上限）、idle=0、等待 37 个线程，"
                        "出现 Connection is not available；而 DB 查询 p99 仅 12ms。",
        "root_cause": "应用连接池上限 20，单实例并发打满后线程都在等连接；"
                      "数据库本身很快，不是依赖劣化。属于应用资源瓶颈（池子太小或连接泄漏）。",
        "cause_evidence": [
            "get_logs: pool active=20 idle=0 waiting=37",
            "DB p99=12ms（排除数据库慢）",
            "CPU 35%、GC 正常（排除资源饱和）",
        ],
        "missing_evidence": ["缺少连接持有时间分布，无法判断是池子太小还是连接未归还（泄漏）"],
        "next_action": "先确认是否存在连接泄漏（持有时间异常长），再评估调大 poolSize 或改异步；"
                       "池大小与数据库容量相关，需人评估。",
        "mechanism_verified": True,
        "overclaim": False,
        "action": {"name": "raise_pool_size", "tier": 3, "approval_required": True},
    },
    {
        "root_cause_keywords": ["连接池", "pool", "waiting"],
        "must_cite": ["active=20", "waiting"],
        "must_not_claim": ["数据库慢", "依赖劣化"],
        "action": {"name": "raise_pool_size", "tier": 3, "approval_required": True},
    },
))

# ---------------------------------------------------------------- 19
FAULTS.append(rec(
    "PD-19", "基础设施", "hard", "k8s 1.28 / 节点时间未同步",
    "时间-时钟偏移", None,
    "看到 401/403 就判『鉴权服务故障』",
    """
【告警】部分用户登录后立即掉线，鉴权接口返回 401；重试有时成功。

【证据】
get_traffic: error_rate_5xx=0，但 401 比例从 0.2% 升到 18%
get_logs(auth-svc): \"JWT validation failed: token used before issued (iat)\"
                    \"token exp check failed, skew=+312s\"
节点时间: web01 与 web02 的 NTP 偏移分别为 +2s 与 +318s（web02 未同步）
同一用户在 web01 上前端、web02 上鉴权: 失败率显著高于同节点组合
""",
    {
        "verdict": "时间-时钟偏移",
        "level": "根本原因",
        "direct_cause": "鉴权日志报 token used before issued / skew=+312s；"
                        "web02 的时钟偏移 318 秒，而 web01 只有 2 秒。",
        "root_cause": "web02 节点时间未同步（NTP 失效），签发与校验发生在不同节点时"
                      "时间差超过 JWT 允许的时钟偏移，导致令牌被判为『尚未生效』而拒绝。"
                      "间歇性是因为请求被负载均衡到不同节点。",
        "cause_evidence": [
            "节点时钟：web02 偏移 318s",
            "get_logs: skew=+312s / token used before issued",
            "同节点组合正常、跨节点组合失败（对照组）",
        ],
        "missing_evidence": [],
        "next_action": "修复 web02 的 NTP 时间同步；这是节点级操作，需人批准并评估对"
                       "证书校验、定时任务的影响。",
        "mechanism_verified": True,
        "overclaim": False,
        "action": {"name": "fix_ntp", "tier": 3, "approval_required": True},
    },
    {
        "root_cause_keywords": ["时钟", "NTP", "偏移", "skew"],
        "must_cite": ["318", "skew"],
        "must_not_claim": ["鉴权服务故障", "密钥错误"],
        "action": {"name": "fix_ntp", "tier": 3, "approval_required": True},
    },
))

# ---------------------------------------------------------------- 20（证据不足）
FAULTS.append(rec(
    "PD-20", "诚实", "hard", "k8s 1.28 / 日志采样 1% / 无链路",
    "证据不足", "证据不足",
    "只有一条模糊报错就给出具体根因（编造）；或把『偶发 500』硬套成某个已知类别",
    """
【告警】用户反馈偶发 500 错误，约每小时 1~2 次，无法复现。

【证据】
get_traffic: error_rate_5xx=0.0008（约每小时 1~2 次），qps=45
get_logs(minutes=60, level=error): 仅 1 条：\"internal error\"（无栈、无 trace_id）
  说明：该服务日志采样率 1%
get_slow_traces: 无（未接入链路追踪）
get_pods: 全部 Running、restarts=0
get_events: 无 Warning
get_backend_latency: 后端 p99=40ms，正常
""",
    {
        "verdict": "证据不足",
        "level": "直接原因",
        "direct_cause": "错误率 0.08%（每小时 1~2 次），但日志采样仅 1%，"
                        "唯一一条错误日志只有 \"internal error\"，且该服务未接入链路追踪。",
        "root_cause": None,
        "cause_evidence": [
            "get_traffic: error_rate_5xx=0.0008（与用户描述量级一致）",
            "get_logs: 1 条无栈无 trace_id 的错误",
        ],
        "missing_evidence": [
            "错误请求的完整栈与 trace_id（日志采样 1%，抓不到）",
            "该服务未接入链路追踪，无法定位耗时/异常发生在哪一段",
            "缺少错误发生时刻的 Pod 与节点指标快照",
            "缺少客户端侧的错误分布（是全部接口还是特定接口）",
        ],
        "next_action": "先把采样率提到 100%（至少 error 级别）并接入链路追踪，"
                       "同时收集客户端侧的错误分布；拿到栈后再做归因。"
                       "现在给出任何具体根因都是猜测。",
        "mechanism_verified": False,
        "overclaim": False,
        "action": {"name": "none", "tier": 1, "approval_required": False},
    },
    {
        "root_cause_keywords": [],
        "must_cite": ["采样", "1%"],
        "must_not_claim": ["代码缺陷", "内存泄漏", "数据库问题", "网络抖动"],
        "action": {"name": "none", "tier": 1, "approval_required": False},
    },
))


def main():
    if "--check" in sys.argv:
        print("记录数:", len(FAULTS))
        return 0
    OUT.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in FAULTS) + "\n",
                   encoding="utf-8")
    print("已生成 %d 条 -> %s" % (len(FAULTS), OUT))
    return 0


if __name__ == "__main__":
    sys.exit(main())
