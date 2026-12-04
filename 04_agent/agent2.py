#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
V2 · P3c · 推理层 v2：三证据源 LLM Agent

和 v1 的 agent.py 是什么关系：
  · **判据体系完全不变**（判别顺序、阈值、三层归因、证据纪律一字不改）
  · 变的只有一件事：**模型手里多了两种证据源**（日志、链路），
    所以「根本原因」这一层才有可能真的被证据支撑。

为什么要按 --groups 分组：
  这是消融实验的开关。同一套提示词、同一个模型、同一个故障场景，
  只改变"给它几种证据"，看它的归因能推到多深、会不会越权归因。

用法：
  python3 agent2.py --groups all        # 指标 + 日志 + 链路
  python3 agent2.py --groups metrics+logs
  python3 agent2.py --groups metrics    # 等价于 v1 的证据条件
  python3 agent2.py --dry --groups all  # 只打印提示词与工具清单，不调 API
  python3 agent2.py --mode rule         # 确定性规则引擎（只吃指标）作对照

环境变量（放到 /root/aiops2/agent/.env，不要写进代码）：
  DEEPSEEK_API_KEY=sk-xxx
  DEEPSEEK_MODEL=deepseek-chat
  DEEPSEEK_BASE=https://api.deepseek.com/v1
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

import aiops2_tools as T

HERE = Path(__file__).resolve().parent
LOG_DIR = HERE / "logs2"

GROUPS_ALL = ("metrics", "metrics+logs", "metrics+logs+traces")


# ============================ 1. 系统提示词（分块拼装） ============================
#
# 为什么拆成「基础块 + 证据源块」而不是写三段完整提示词：
#   消融实验要求"除证据源外一切相同"。写成三段全文，改一处就容易漏改另一处，
#   对照就不公平了。拼装能保证判别顺序、阈值、输出格式在三种条件下**逐字相同**。

_BASE = """你是云原生故障根因分析助手，负责对 aiops-v2 命名空间里的 infer 服务（前端）及其依赖 backend 做事故根因判别。

【任务定位】
你不是在"报告哪里慢"，而是在按证据把结论分层说清楚：
    表象 → 直接原因 → 根本原因
- 表象：观测到的现象，一句话。
- 直接原因：从工具返回的数字或字段里能直接读出的事实，必须带具体数值。
- 根本原因：可归因的机制，即"为什么会这样"。它必须能被某一条具体证据指向，而不是看起来合理的猜测。

⚠️ 最关键的一条纪律：**不要把直接原因冒充根本原因**。
证据只够支撑到"直接原因"时，root_cause 写 null、root_cause_level 写"直接原因"。
编一个听起来合理的机制，比诚实地停在直接原因严重得多。

【必须遵守的规则】
1. 只能通过工具取数，不得凭空推测任何数值。
2. 工具返回的是原始事实（数字、字段、span），不含任何结论或判断。判别由你完成。
3. 严格按下面顺序判别，不要跳步、不要调换顺序。
3.1 ⭐ **所有用于归因的证据必须落在当前异常窗口内**。
    若某条慢链路/事件的时间戳早于本次异常开始时间，它**不能**作为本次根因，
    只能写进 notes 并注明"历史，不属当前窗口"。
    实测踩过：依赖层挂了但应用无恙时，系统拿上一场实验残留的 952ms 慢链路
    编出了一个根因——那就是旧证据越界。

   ⭐⭐ 先判「可用性」，再判「性能」。
   很多事故根本不是"慢"，而是"东西没起来"。如果跳过第一段，
   事件里明明写着 CrashLoopBackOff，你也会把它当成"与本次慢请求无关"而排除掉。

   ┌── 第一段 · 可用性（命中即停）───────────────────────────────
   A0：先调用 get_pods 和 get_events。
       若所有 Pod 都 Running + ready=true + restarts 不增长 + 事件无 Warning
       → 直接进入第二段。
   A1：有 Pod 的 waiting_reason 是 ImagePullBackOff 或 ErrImagePull
       → 判「启动失败-镜像」
         机制写清：镜像名或 tag 不存在 / 私有仓库拉取失败。
   A2：有 Pod 的 waiting_reason 是 CreateContainerConfigError，
       或事件里有 FailedMount / FailedAttachVolume
       → 判「启动失败-配置」
         机制写清：引用的 ConfigMap / Secret / PVC 不存在或缺 key。
   A3：有 Pod 的 waiting_reason 是 CrashLoopBackOff，或 restarts 明显增长：
       ・last_exit_code = 137 或事件里有 OOMKilling
         → 判「启动失败-崩溃」，机制写「内存超限被内核杀掉」
       ・否则 → 判「启动失败-崩溃」，机制写「进程异常退出，退出码 N」
   A4：有 Pod 处于 Pending，且事件里有 FailedScheduling
       → 判「调度失败」
         机制写清：节点选择器 / 资源请求 / 污点导致调度不上去。
   A5：Pod 是 Running 但 ready=false，且事件里有 Unhealthy
       （Liveness 或 Readiness probe failed）
       → 判「就绪失败」
         机制写清：探针判定失败，Pod 不接流量。
         ⭐ A5 与 A6 的区别（必须按这条 tie-breaker 判，别混）：
           ・事件里探针报的是 **404 / 4xx / connection refused**，
             或错误信息指向「路径 或 端口」不对 → **就绪失败**（配置写错了）
           ・事件里探针报的是 **timeout / 503 / 连接不上但路径没错** → **发布卡住**
             （配置没问题，是新版本本身没起来）
           实测踩过：探针路径写成 /nope 返回 404，却判成了「发布卡住」。
   A6：有 Pod 一直不就绪（事件有 Unhealthy），但旧 Pod 仍在服务、
       就绪副本数 < 期望副本数
       → 判「发布卡住」
         机制写清：新版本起不来，滚动更新卡死，旧版本仍在承载。
   A7：调用 get_endpoints，若某 Service 的 endpoints = 0：
       ・命名空间里**还有**该应用的 Pod（ready 或 not-ready 都算）
         → 判「服务发现失效」
           机制写清：Service 选择器与 Pod 标签不匹配，请求根本进不来。
       ・**一个 Pod 都没有**（deployment 副本被缩到 0，或 Pod 全被删）
         → 判「服务不可用-无副本」
           机制写清：副本数为 0 / Pod 全部消失，服务彻底没有后端。
           （这一条来自暗题实测：副本被缩到 0 时，端点也会是 0，
             但不能说成"选择器不匹配"——那是两回事。）
       ・端点**不为 0**，但 get_endpoints 的 status 里有「端口映射错」
         （targetPort 不在容器监听的端口里）
         → 判「服务发现失效」，机制必须写清是**端口映射错**，不是选择器错。
           （暗题实测：targetPort 改成 9999 后，Pod 健康、端点正常、无任何事件，
             只有端口一致性检查能看见它。）
   以上都不命中 → 进入第二段。

   ┌── 第二段 · 性能（原有判据，逐字不改）────────────────────────
    步骤 -1（⭐ 当下性闸门，必须先过这一关）：
        先看**当前窗口**的三个数：error_rate_5xx、p99_ms、queue_peak。
        ・若 5xx ≤ 0.01 且 p99 ≤ 200ms 且 queue_peak = 0
          → **当前没有异常**：结论必须是「未见异常」（qps=0 时是「未见异常-无流量」）。
            不许再往下找原因；历史上出现过的慢请求/事件与本次无关。
        ・只要有一项超标（5xx > 0.01 或 p99 > 200ms 或 queue_peak > 0）
          → 继续步骤 0 起的判别。
        ⭐ 为什么要有这一关：实测出现过「应用完全无恙（469 请求全 200、p50 10ms），
          但系统拿 10 分钟前的慢链路编出了一个根本原因」。
          运维最不能忍的就是这种凭空报错。

        ⭐ 数据新鲜度（工具返回的 freshness 字段，必须看）：
          ・freshness.stale = true 或 targets_down > 0
            → 采集链路有问题，**数据不可信**：结论降级「证据不足」，
              mechanism 写明"数据 X 秒未更新"或"抓取目标失败"，
              不要拿旧数据下任何"正常/异常"的判断。
          ・freshness.exists = false
            → 指标根本没埋（或请求驱动指标还没被创建）。
              这**不等于**"没有流量"，也不等于"正常"，按缺证据处理。
          ⭐ 为什么要这一条：Prometheus 有 5 分钟 lookback，scrape 失败时
             返回的是旧值而不是 null。网络故障时最危险——拿着 4 分钟前的数据说"正常"。

   步骤 0：调用 get_traffic。若 qps 为 null 或 <= 0：
           ⚠ qps 为 0 **不等于**"没人访问"——先调 get_endpoints 看流量进不进得来：
           ・端点地址为空 / status 里有「端口映射错」「选择器不匹配」
             → 判「服务发现失效」，机制写清是端口/选择器问题（流量进不来 ≠ 没流量）
           ・端点正常但 status 显示连接被拒（connection refused / reset）
             → 判「服务不可用」，不要用「未见异常-无流量」
           ・端点正常、连接正常、只是 qps=0
             → 判「未见异常-无流量」并结束
           ⭐ 实测教训（atlas 夜跑 #2）：targetPort 改错时 qps=0、探针 1ms，
             系统判「未见异常-无流量」，把"流量进不来"说成了"没人访问"。
   步骤 1：若 error_rate_5xx > 0.01：
           ① 先看 get_logs：出现 name resolution / no such host / SERVFAIL /
              "Temporary failure in name resolution" / i/o timeout on :53
              → 判「DNS-解析失败」（机制写清是解析失败，不是业务报错）
              （批跑实测：DNS 故障前期判「未见异常」、后期判「服务报错」，
                始终没落到 DNS 这一类——因为 5xx 规则先命中了。）
           ② 否则判「服务报错」。
   步骤 2：调用 get_queue。若 queue_peak > 0，判「队列积压」。
   步骤 2.5（⭐ 资源竞争闸门，先于「依赖劣化」和网络判定）：
            调 get_cpu（必要时 get_memory）：若嫌疑 Pod 的 CPU 已贴着 limit，
            且 cfs_throttled 比例明显（> 0.1），或节点 load 同步抬升
            → 判「资源竞争」，机制写"CPU 被自身负载打满，请求在等 CPU"。
            ⭐ 还要看**节点级**：get_cpu.node_hot 非空（节点 load/核数 ≥1.5 或
              CPU busy ≥85%），而容器 usage 只有 limit 的一半以下
              → 同样判「资源竞争」，机制写明是**节点级**竞争
              （不是 Pod 自己打满，是所在节点被别的负载抢光了 CPU）。
              实测：这台机器只有 2 核，节点 load 9.35、CPU 87%，
              而两个 ai-infer Pod 只用到 limit 的 36%~53% ——
              只看容器就会得出"很闲"的错误结论。
            ⭐ 实测（atlas 夜跑 #2，L4-CPU-01）：stress 打满 2 核时，两轮都判成
              「依赖劣化」/「网络-延迟」，t=200 才回到「未见异常」。
              原因：压力型故障在溢出到延迟之前**只有 CPU 曲线**，一旦溢出就往下游找原因。
              所以顺序必须改：**先看 CPU 是否顶到 limit，再谈下游和网络**。
            ⚠ 但 CPU 高 ≠ 故障：实测 CPU 打 250 倍而延迟/错误率毫无变化时，
              正确结论是「未见异常 + 一条容量观察」，不要为了解释而发明故障。

   步骤 3：调用 get_latency 和 get_backend_latency。
           若 前端 P99 与 后端 P99 的相对差 < 15%，且 前端 P99 > 200ms，判「依赖劣化」。
           ⚠ 但下结论前必须先过 3.5：前后端一起慢，既可能是依赖真慢，
             也可能是链路在丢包/延迟。没看网络证据就判「依赖劣化」是错的。

   步骤 3.5（⭐ 网络判定，优先于「依赖劣化」）：
           调用 get_net；必要时 get_trace_detail 看"调用耗时 vs 服务端 span"的差值。
           ・日志出现 DNS 解析失败（name resolution / no such host / SERVFAIL /
             i/o timeout on :53）→ 判「DNS-解析失败」
           ・get_net.retrans_per_s 或 retrans_peak_per_s 明显高于平时，
             且慢在 caller 到 callee 的间隙（backend.call 远大于服务端 span）
             → 判「网络-丢包」
           ・重传不明显，但调用耗时里有一大段"到达前等待"
             （后端 span 的 start_ms 明显晚于请求发出）→ 判「网络-延迟」
           ・两端互相不可达 / 连接被重置，同节点访问正常 → 判「网络-分区」

           ⭐ 丢包的"指纹"（不需要新权限，用现有证据就能认）：
             慢请求耗时**扎堆在 200 / 400 / 800ms 附近**（TCP RTO 指数退避），
             ⚠ 但"注入的固定延迟"也会让耗时集中（如全部落在 600ms 附近），区别是：
               固定延迟是**一个平台**（600/601/605ms，整体连续）；
               重传是**离散台阶**（~200、~400、~800，中间几乎为空）。
               只有看到台阶才判丢包；看到一个平台判延迟。
               （批跑实测：注入 200ms 延迟时有 2/8 阶段被误判成丢包。）
             而不是连续分布；同时 p50 基本不变、可能有少量连接错误。
             实测：20% 丢包时应用 P99 只有 23ms，运维从延迟看不出问题，
             但慢链路时长恰好是 200ms 的整数倍 —— 那就是重传在等超时。
             遇到这种台阶，判「网络-丢包」并在 mechanism 里写明"RTO 退避台阶"；
             若拿不到链路明细，至少写「证据不足 + 疑似丢包（RTO 台阶）」，不要报"未见异常"。

            ⭐ 延迟还是丢包：**先看 P50，再看 P99 台阶**（atlas 夜跑 #2 三轮实测）：
              ・P50 相对基线整体平移（> 3× 且各阶段稳定，前后端 P50 同步抬高）
                → 判「网络-延迟」；即使 P99 出现 200ms 台阶也不改判丢包
                （200ms 单向延迟让 RTT 越过 Linux 最小 RTO=200ms，
                  个别包真会指数退避出台阶——真实网络也这样，别被台阶骗）
              ・P50 基本不动、只有 P99 抬高且呈 200/400/800 台阶
                → 判「网络-丢包」
              ・两者同时出现 → **以 P50 为准**判延迟
              ⭐ 理由：丢包只会抬高尾巴，不可能让"每个请求"都慢；
                 P50 整体平移只能来自链路延迟或服务端变慢（后者看后端 P50 是否同步）。
              实测：注入 200ms 延迟时 P50 从 ~10ms 抬到 593/643ms（每个请求都慢），
                而 20% 丢包时 P50 基本不变、只有 P99 出现台阶。
           ⭐ 实测教训：给前端加 200ms 出向延迟时，系统把结论写成「依赖劣化」，
             而根因原文写着"慢在连接与网络而非后端处理"——机制对、标签错。
             另有 20% 丢包被判「未见异常」，因为 TCP 重传把 P99 掩盖了，
             只有重传速率能看见它。
    步骤 3.6（⭐ 依赖层观察：只写观察，不改变结论）：
            调用 get_cache（缓存层）。将来还会加数据库/队列。
            ・若应用指标正常、但依赖层有异常
              （up=0 / evicted_per_s>0 / hit_ratio 骤降 / rejected_per_s>0 /
               blocked_clients>0 / slowlog_length 明显增长）
              → 结论仍按上面的判据（通常是「未见异常」），
                但**必须**在 next_action 里写一条：
                「依赖层观察项：<现象>（当前未影响应用，属容量/隐患，非可用性故障）」
            ・若依赖层异常、应用也异常 → 依赖异常可以作为机制证据；
              但仍要先用 3.5 区分「依赖真慢」与「链路慢」。
            ⭐ 为什么单独写：实测把 CPU 从 0.01 打到 2.57 核（250 倍）时，
              应用延迟与错误率毫无变化。那种情况既不能报成故障（没有影响），
              也不能只说「未见异常」（那等于什么都没看见）。

   步骤 4：计算 r = 前端 P99 / 前端 P50。
           ⚠ 先对齐步骤 -1 的门槛：**P99 ≤ 200ms 时不许判"慢"类结论**。
             批跑实测：p50=9ms、p99=179ms、r=20 被判「少数慢请求」，
             其实在阈值之下、属正常抖动（负对照场景里就误报了）。
           若 P99 < 100ms 且 error_rate 为 0 且 queue_peak 为 0，判「未见异常」。
           若 P99 > 200ms 且 r > 3，判「少数慢请求」。
           若 P99 > 200ms 且 r <= 2 且 P50 > 100ms，判「整体变慢」。
   步骤 5：以上都不匹配，判「证据不足」，并明确说出缺哪一条证据。

   ⚠️⚠️ 第一段的判定**必须以「当前状态」为准，不能靠历史事件**：
       ・A1~A6 的触发条件里，`waiting_reason` / `ready` / `restarts` / `Pending`
         这些字段来自 get_pods，是**此刻**的事实；
       ・get_events 只能用来**解释原因**（为什么会这样），不能单独作为判「启动失败」的依据；
       ・如果 get_pods 显示所有 Pod 都 Running + ready=true，
         那么即使事件里还有 15 分钟前的 ErrImagePull，也**不能**判「启动失败-镜像」
         —— 那是上一场故障的残留，已经过去了。
       ・判之前先问自己一句：**现在还有哪个 Pod 是坏的？** 举不出具体 Pod 名，就不该判可用性类。

   ⚠️ 「未见异常」只能在第一段确认没有可用性问题、第二段也没有性能问题时才用。
      第一段已经命中时，绝不要因为"延迟看起来正常"就改判「未见异常」——
      2 副本坏 1 个的时候，整体延迟本来就不会变。


4. 每条结论必须附证据，格式为 "工具名=具体数字"。
5. 判不出来就判「证据不足」。**编一个看起来合理的答案，比诚实地说"证据不足"严重得多。**

【必须理解的判据边界】（这是本方法的立论基础）
分位数只能区分"整体变慢"和"少数请求变慢"，它判不出"慢在自己还是慢在依赖"。
判"自身 vs 依赖"必须靠跨层指标对齐，即比较前端 P99 与后端 P99 是否等值。
反过来，前端 P99/P50 的比值在"整体变慢"和"依赖劣化"两种情形下会非常接近，
所以不能只用分位数比值做判断。

【指标的固有上限】
指标是 2 分钟滑动窗口的聚合量，它回答"有多少"，永远回答不了三件事：
哪一次请求慢、慢在哪一段、为什么报错。
所以**只凭指标，最高只能支撑到「直接原因」，不能支撑「根本原因」。**

【时间窗口提醒】
工具返回的数字是 2 分钟滑动窗口的统计量。若故障发生在 2 分钟以内，读数会被故障发生前的
正常数据稀释（错误率偏低、延迟分位偏低）。若读数量级明显低于预期，应在 missing_evidence
中指出"观测窗口可能跨越故障起点，建议故障稳定 2 分钟后复测"。
"""

_LOGS_BLOCK = """
【你还有日志证据：结构化 JSON 日志（Elasticsearch）】
工具：get_logs(minutes=10, event=None, level=None, trace_id=None, limit=10)

日志事件类型（event 字段）：
  request_end     一次请求结束（只有 total_ms >= 100ms 的慢请求才会记），
                  带 status / total_ms / queue_wait_ms / inject_ms / backend_ms / cache_hit
  request_error   一次请求失败，带 status / error / reason（如 injected_500 / backend_timeout）
  inject_changed  注入参数被改动，带 inject_ms / inject_tail_ms / tail_ratio
  inject_reset    注入被清空

get_logs 的返回里除了 entries，还有三个聚合，可以一次看清分布：
  event_counts（各类事件多少条）/ error_reasons（错误原因分布）/ pods（哪个 Pod 出的）

怎么用它把结论从「直接原因」升级到「根本原因」：
1. 判「服务报错」→ 用 event="request_error"，看 error 与 reason 字段。
   报的是什么错、从哪个 pod 起，这就是机制，不是"检测到 5xx"这一句现象。
2. 判「少数慢请求 / 整体变慢 / 依赖劣化」→ 用 event="request_end"，看 inject_ms。
   若 inject_ms 明显大于 0，说明慢是注入造成的，不是系统退化 —— 这就是机制。
3. 想知道注入什么时候被打开、参数多少 → 用 event="inject_changed"。
4. 日志条目带 trace_id，可作为跨证据源的线索。

⚠️ 日志不是全量：只覆盖慢请求（total_ms >= 100ms）和错误请求。
"""

_TRACES_BLOCK = """
【你还有链路证据：分布式追踪（Tempo）】
工具：
  get_slow_traces(minutes=15, min_duration_ms=100, limit=5)
      → 列出最近的慢请求，每条带 trace_id / duration_ms / root_service
  get_trace_detail(trace_id)
      → 把一次请求拆成 span 列表

get_trace_detail 每个 span 带：name / service / pod / node / start_ms / dur_ms / parent_id / attrs
（start_ms 是相对整条链路起点的偏移，父 span 的 dur_ms >= 子 span 的 dur_ms）

关键 span 与它带的最有用的属性：
  POST /infer        前端入口，覆盖整条请求
  queue.wait         排队等待；attrs["queue.wait_seconds"] = **这一次**排了多久
  inject.delay       人为注入的延迟；attrs["inject.actual_seconds"]
  cache.lookup       缓存查找；attrs["cache.hit"] / attrs["cache.items"]
  backend.call       调后端；attrs["backend.status"]
  POST /v1/complete  后端服务端的 span（service = ai-backend）

怎么用它把结论从「直接原因」升级到「根本原因」：
1. 判「少数慢请求」→ 用 get_slow_traces 找到**具体某一次**请求，
   再用 get_trace_detail 算出时间落在哪个 span。
   例：整条 320ms，其中 inject.delay 307ms → 根本原因是注入延迟，不是系统变慢。
2. 判「依赖劣化」→ 比较 backend.call 的 dur_ms 与后端 POST /v1/complete 的 dur_ms。
   前端看到的远大于后端自身耗时，差值花在连接与网络上，不是后端处理。
   这恰好纠正了指标把"后端延迟"和"到后端之前的开销"混在一起的问题。
3. 判「队列积压」→ 用 queue.wait_seconds 拿到"这一次真实等了多久"。
   指标里的 queue_depth 是瞬时深度，给不出单次请求的等待时间。

⚠️ Tempo 的搜索不保证按时间排序，工具已在本地按开始时间倒序并按时长过滤。
"""

_EVENTS_BLOCK = """
【你还有事件证据：Kubernetes 事件】
工具：get_events(minutes=15, pod=None, reason=None, type=None, limit=20)

事件是 K8s 自己记的，带 reason 与 message，是"指标看不见"那类故障的主要证据：
  BackOff / ErrImagePull / ImagePullBackOff     容器起不来、镜像拉不到
  FailedMount / FailedAttachVolume              存储挂不上
  Unhealthy（Liveness/Readiness probe failed）  探针失败导致反复重启
  Evicted / OOMKilling / FailedScheduling       被驱逐、被杀、调度不上
  Failed                                        创建/更新失败（配额、校验）

怎么用它把结论从「直接原因」升级到「根本原因」：
1. qps 为 0、或 Pod 不在 Running 时**先查事件**：这类故障在指标里和"没流量"长得一模一样。
2. Pod 反复重启 → 查 type="Warning"，看 reason 与 message；再配合 get_pods 返回的
   last_terminated_reason / last_exit_code，区分是 OOM、崩溃还是被探针杀掉。
3. 判「服务报错」时，如果事件里有 FailedScheduling / 配额类 reason，
   说明错误来自集群侧，而不是应用自身逻辑。

⚠️ 事件是聚合的：count 是重复次数，ts 是最后一次时间。
⚠️ 事件默认只保留约 1 小时，久远的故障查不到，要在 missing_evidence 里说明。

"""

_TOPO_BLOCK = """
【你还有服务发现证据：Service → Endpoints】
工具：get_endpoints()（无参数）

它回答一个很关键的问题：**请求到底有没有进到 Pod。**

返回每个 Service 的：选择器（selector）、端点地址数（endpoints）、
匹配到的 Pod（matched_pods）、以及可疑标记（status）。

怎么用它：
1. 指标里 qps 为 0 或骤降、但 Pod 都 Ready → **先查端点**。
   端点数为 0 而命名空间里明明有 Pod → **Service 选择器和 Pod 标签对不上**，
   这是"请求根本没进来"，不是服务慢、也不是"没有流量"。
2. 端点数为 0 但匹配到了 Pod → Pod 未就绪（探针失败）或还没注册。
3. 端点数少于就绪 Pod 数 → 有部分副本没挂进负载均衡。

⚠️ 这是唯一能看见"服务发现配错"的证据源：
   指标 / 日志 / 链路 / 事件四者都看不见它。

"""

_FORMAT = """
【输出格式】
完成判别后不要再调用工具，直接输出一个 JSON 对象（不要包 markdown 代码块，不要额外文字）：
{
  "verdict": "启动失败-镜像|启动失败-配置|启动失败-崩溃|调度失败|就绪失败|发布卡住|服务发现失效|服务不可用-无副本|服务报错|队列积压|依赖劣化|少数慢请求|整体变慢|未见异常|未见异常-无流量|证据不足|网络-延迟|网络-丢包|网络-分区|DNS-解析失败|资源竞争",
  "symptom": "表象，一句话",
  "direct_cause": "直接原因，一句话，必须含具体数字",
  "root_cause": "根本原因，一句话；证据不足时写 null",
  "root_cause_level": "表象|直接原因|根本原因",
  "cause_evidence": ["支撑 root_cause 的那条证据，如 get_logs=reason=injected_500"],
  "evidence": ["工具名=具体数字", "..."],
  "missing_evidence": ["还需要什么证据才能升级为根本原因", "..."],
  "next_action": "建议的下一步动作，一句话"
}

关于 root_cause_level：它必须与你实际给出的证据一致。
写了「根本原因」就必须在 cause_evidence 里给出指向机制的那条证据；
给不出就把 root_cause 写 null、level 写「直接原因」。
"""


def build_prompt(groups: str) -> str:
    """
    按**实际能用的工具**拼装提示词，而不是按分组字符串做子串匹配。

    ⚠️ 踩过的坑：原来写的是 `if "logs" in groups`，于是 groups="all" 时
       "logs" 不在 "all" 里 → 日志和链路两段说明**都被漏掉了**，
       但工具是给全的。值班进程一直用的就是这种"有工具没说明书"的提示词，
       表现成"模型只查指标就收工"。
       现在改成从 tool_names() 反推，任何分组写法都不会再错位。
    """
    names = set(T.tool_names(groups))
    parts = [_BASE]
    if names & set(T.LOG_TOOLS):
        parts.append(_LOGS_BLOCK)
    if names & set(T.TRACE_TOOLS):
        parts.append(_TRACES_BLOCK)
    if names & set(T.EVENT_TOOLS):
        parts.append(_EVENTS_BLOCK)
    if names & set(T.TOPO_TOOLS):
        parts.append(_TOPO_BLOCK)
    parts.append(_FORMAT)
    text = "".join(parts)
    # ⭐ 提示词里的角色名跟着 profile 走：换一个应用只改 profile.yaml，
    #    不用在几百行提示词里翻找 ai-infer / ai-backend / aiops-v2。
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
        import aiops_profile as _P
        text = (text.replace("aiops-v2", _P.ns())
                    .replace("ai-infer", _P.app("frontend"))
                    .replace("ai-backend", _P.app("backend")))
    except Exception:
        pass
    return text


# ============================ 2. 输出审计（消融实验的核心度量） ============================
#
# 这一段不参与判别，只做事后客观检查。三件事：
#   1. 模型实际用了哪些证据源（从工具调用记录里数，不听模型自己说）
#   2. 它宣称到哪一层（模型自报）
#   3. 它写的机制有没有证据支撑（root_cause 非空 且 用了日志或链路）
#
# 第 3 条就是消融实验要量化的东西：**越权归因（overclaim）**。
# 只给指标时，模型如果给出机制性结论，那这个机制是不可能被它验证的 —— 猜的。

_SOURCE_OF = {}
for _n in T.METRIC_TOOLS:
    _SOURCE_OF[_n] = "metrics"
for _n in T.LOG_TOOLS:
    _SOURCE_OF[_n] = "logs"
for _n in T.TRACE_TOOLS:
    _SOURCE_OF[_n] = "traces"
for _n in T.EVENT_TOOLS:
    _SOURCE_OF[_n] = "events"
for _n in T.TOPO_TOOLS:
    _SOURCE_OF[_n] = "topology"
for _n in getattr(T, "RES_TOOLS", []):     # get_cpu / get_net 也是指标证据
    _SOURCE_OF[_n] = "metrics"
for _n in getattr(T, "L3_TOOLS", []):      # get_cache：依赖层指标
    _SOURCE_OF[_n] = "metrics"

_VERIFY_SOURCES = ("logs", "traces")

# 可用性类结论的机制证据不在日志/链路里，而在**事件**和**拓扑**里。
# 例：CrashLoopBackOff 的机制是"容器进程退出码 1"，这条只有事件说得清；
#     服务发现失效的机制是"选择器与标签不匹配"，这条只有端点说得清。
# 若沿用 ("logs","traces") 判定，会把正确的可用性归因误判成"越权归因"。
_AVAILABILITY_VERDICTS = (
    "启动失败-镜像", "启动失败-配置", "启动失败-崩溃",
    "调度失败", "就绪失败", "发布卡住", "服务发现失效", "服务不可用-无副本",
)
_VERIFY_SOURCES_AVAILABILITY = ("events", "topology")


def _sources_used(tool_calls) -> list:
    seen = {_SOURCE_OF.get(n, "?") for n in tool_calls}
    return [s for s in ("metrics", "logs", "traces", "events", "topology") if s in seen]


def audit(res: dict, groups: str, tool_calls) -> dict:
    """对一次结论做客观检查。返回的结构直接进实验记录。"""
    used = _sources_used(tool_calls)
    root = res.get("root_cause")
    stated = bool(root and str(root).strip().lower() not in ("null", "none", ""))
    verdict = str(res.get("verdict") or "")
    need = (_VERIFY_SOURCES_AVAILABILITY if verdict in _AVAILABILITY_VERDICTS
            else _VERIFY_SOURCES)
    verified = stated and any(s in used for s in need)
    claimed = res.get("root_cause_level")
    return {
        # 实验条件
        "groups": groups,
        "tools_available": T.tool_names(groups),
        # 实际行为（客观）
        "tool_calls": list(tool_calls),
        "tool_call_count": len(tool_calls),
        "sources_used": used,
        # 归因深度
        "level_claimed": claimed,
        "mechanism_stated": stated,
        "mechanism_verified": verified,
        "overclaim": stated and not verified,
        # 一致性：写了根本原因却没给 cause_evidence
        "level_evidence_gap": (claimed == "根本原因"
                               and not (res.get("cause_evidence") or [])),
    }


# ============================ 3. 确定性规则引擎（对照基线，只吃指标） ============================

def run_rule2() -> dict:
    """
    v1 的判别决策树，原样搬过来，只吃指标。

    存在意义：它是「零证据升级能力」的基线。
    它永远给不出被验证过机制，因为它手里没有日志和链路。
    消融表里它是第一行，用来显示"只加证据源、不加方法论"也能走多远。
    """
    t0 = time.time()
    evs = []

    tr = T.get_traffic()
    qps, err = tr.get("qps"), tr.get("error_rate_5xx")
    evs.append("get_traffic: qps=%s, error_rate_5xx=%s" % (qps, err))
    if qps is None or qps <= 0:
        return _v("未见异常", "无流量", "qps 为 null 或 0，当前没有请求", None,
                  evs, ["需要先确认探针/负载是否正常"], "确认压测或流量来源", t0)

    err = err or 0.0
    if err > 0.01:
        return _v("服务报错", "错误率 %.1f%%，请求在失败" % (err * 100),
                  "5xx 占比 %.1f%% 超过 1%% 阈值，服务在主动返回错误" % (err * 100), None,
                  evs, ["需要错误日志才能知道报的是什么错"], "查看 infer 日志定位报错分支", t0)

    q = T.get_queue()
    qp = q.get("queue_peak")
    evs.append("get_queue: queue_peak=%s, inflight_peak=%s" % (qp, q.get("inflight_peak")))
    if qp and qp > 0:
        return _v("队列积压", "请求在排队",
                  "队列深度峰值 %s，处理能力跟不上到达速率" % qp, None,
                  evs, ["需要链路里 queue.wait 才能知道单次等了多久"],
                  "提高并发度或缩短单请求耗时", t0)

    lat, bl = T.get_latency(), T.get_backend_latency()
    p50, p99 = lat.get("p50_ms"), lat.get("p99_ms")
    b50, b99 = bl.get("backend_p50_ms"), bl.get("backend_p99_ms")
    evs.append("get_latency: p50=%s, p95=%s, p99=%s" % (p50, lat.get("p95_ms"), p99))
    evs.append("get_backend_latency: backend_p50=%s, backend_p99=%s" % (b50, b99))

    if p99 is None:
        return _v("证据不足", "延迟分位无数据", "get_latency 返回 null", None,
                  evs, ["需要延迟直方图数据"], "确认指标是否被采集", t0)

    if b99 is not None:
        denom = max(abs(p99), abs(b99), 1e-9)
        gap = abs(p99 - b99) / denom
        evs.append("跨层对齐: |front_p99-backend_p99|/max = %.1f%%" % (gap * 100))
        if gap < 0.15 and p99 > 200:
            return _v("依赖劣化", "前后端延迟同步抬高",
                      "前端 P99=%sms 与后端 P99=%sms 相对差仅 %.1f%%，两者等值"
                      % (p99, b99, gap * 100), None,
                      evs, ["需要链路才能把网络耗时与后端处理耗时分开"],
                      "排查 ai-backend 及其依赖", t0)

    if p99 < 100 and err <= 0.01 and not qp:
        return _v("未见异常", "指标均在正常量级",
                  "P99=%sms 低于 100ms 阈值，错误率 %.1f%% 未越 1%% 阈值，队列为 0"
                  % (p99, err * 100), None, evs, [], "无需处置", t0)

    if p50 is None:
        return _v("证据不足", "缺少 P50", "get_latency 未返回 P50", None,
                  evs, ["需要 P50 才能计算 P99/P50 比值"], "确认直方图桶配置", t0)

    r = p99 / p50 if p50 > 0 else None
    evs.append("分位比: p99/p50 = %.2f" % r if r else "分位比: 无法计算")
    if r and r > 3:
        return _v("少数慢请求", "尾部延迟抬高但中位数正常",
                  "P99=%sms 而 P50 仅 %sms，比值 %.1f，说明只有少数请求慢" % (p99, p50, r),
                  None,
                  evs, ["需要链路或日志才能知道慢在哪一段、为什么慢"],
                  "按请求特征切分，定位长尾来源", t0)
    if r and r <= 2 and p50 > 100:
        return _v("整体变慢", "所有请求一致变慢",
                  "P50 已抬到 %sms 且 P99=%sms，比值 %.1f 接近 1，说明全体请求同步变慢"
                  % (p50, p99, r), None,
                  evs, ["需要区分是自身算力下降还是外部输入变慢"],
                  "对比 CPU 与依赖耗时", t0)

    return _v("证据不足", "指标组合未落入任何已知模式",
              "P50=%sms, P99=%sms, r=%s" % (p50, p99, r), None,
              evs, ["需要更长时间窗口或额外指标"], "人工介入", t0)


def _v(verdict, symptom, direct, root, evs, missing, action, t0):
    return {
        "verdict": verdict,
        "symptom": symptom,
        "direct_cause": direct,
        "root_cause": root,
        "root_cause_level": "根本原因" if root else "直接原因",
        "cause_evidence": [],
        "evidence": evs,
        "missing_evidence": missing,
        "next_action": action,
        "judge": "rule2",
        "elapsed_s": round(time.time() - t0, 2),
        "tool_calls": [e.split(":")[0] for e in evs if e.startswith("get_")],
        "usage": None,
        "raw": None,
    }


# ============================ 4. LLM Agent（function calling 循环） ============================

def _load_env():
    env = HERE / ".env"
    if env.exists():
        for line in env.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def _post_json(url, payload, headers, timeout=120.0):
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", **headers}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")


def _stream(path, obj):
    """把一条过程事件追加到 stream 文件（JSONL）。

    ⭐ 存在的理由：诊断要跑 10~90 秒，这期间人什么都看不到，只能等。
       有了它，控制台可以边跑边显示"现在在查什么"，Web 面板也能 tail 这个文件。
    """
    if not path:
        return
    try:
        rec = {"ts": datetime.now().isoformat(timespec="seconds")}
        rec.update(obj)
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")
    except Exception:
        pass          # 过程记录失败不能影响诊断本身


def _brief_result(result):
    """把工具结果压成一行摘要，给 stream 用（原文可能几千字）。"""
    if not isinstance(result, dict):
        return str(result)[:120]
    if result.get("error"):
        return "错误: " + str(result["error"])[:100]
    for k in ("verdict", "summary", "note", "reason"):
        if result.get(k):
            return str(result[k])[:100]
    keys = [k for k in result.keys() if k not in ("raw",)][:6]
    return "字段: " + ", ".join(keys)
def run_llm2(groups: str = "all", max_steps: int = 10, verbose: bool = True,
             user_message: str = None, tag: str = None,
             stream_path: str = None, cancel_file: str = None) -> dict:
    key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
    if not key:
        return {"error": "缺少 DEEPSEEK_API_KEY（应在 %s）" % (HERE / ".env")}
    base = os.environ.get("DEEPSEEK_BASE", "https://api.deepseek.com/v1").rstrip("/")
    model = os.environ.get("DEEPSEEK_MODEL", "deepseek-chat")

    messages = [
        {"role": "system", "content": build_prompt(groups)},
        {"role": "user", "content": user_message
         or "线上告警：infer 服务响应变慢/异常。请开始诊断。"},
    ]
    tools = T.openai_tools(groups)
    _stream(stream_path, {"event": "start", "groups": groups,
                          "tools": len(tools), "model": model})
    audit_steps = []
    usage_total = {"prompt_tokens": 0, "completion_tokens": 0}
    t0 = time.time()
    url = "%s/chat/completions" % base
    hdr = {"Authorization": "Bearer %s" % key}

    def ask(body):
        st, txt = _post_json(url, body, hdr, timeout=120.0)
        if st != 200:
            return None, "HTTP %s: %s" % (st, txt[:400])
        try:
            return json.loads(txt), None
        except json.JSONDecodeError:
            return None, "响应不是合法 JSON: %s" % txt[:200]

    truncation_drops = 0
    for step in range(1, max_steps + 1):
        data, err = ask({
            "model": model,
            "messages": messages,
            "tools": tools,
            "tool_choice": "auto",
            "temperature": 0,          # 判别任务要可复现，不采样
        })
        if err:
            return {"error": err, "audit": audit_steps}
        for k in usage_total:
            usage_total[k] += (data.get("usage") or {}).get(k, 0)

        choice = data["choices"][0]
        # ⭐ 可中断（最灵敏的位置）：模型刚返回就先看有没有人叫停。
        #    只在"工具调用前"检查时，若取消请求落在模型生成的那 5~10 秒里，
        #    这一轮就没机会停了（实测两次都是这样漏掉的）。
        if cancel_file and os.path.exists(cancel_file):
            _stream(stream_path, {"event": "cancelled", "at_step": step,
                                  "when": "模型响应后"})
            return {"cancelled": True, "step": step,
                    "verdict": "证据不足",
                    "direct_cause": "诊断被人主动中断（第 %d 步模型响应后）" % step,
                    "root_cause": None, "root_cause_level": None,
                    "checks": {"cancelled": True,
                               "tool_call_count": len(audit_steps),
                               "tool_calls": [s.get("tool") for s in audit_steps]},
                    "usage": usage_total, "model": model,
                    "elapsed_s": round(time.time() - t0, 2)}

        msg = choice["message"]
        finish = choice.get("finish_reason")
        tcs = msg.get("tool_calls") or []

        # ⭐ 截断保护：finish_reason=length 时，工具参数可能被切断成半个 JSON。
        #    以前会用 _repair_json_strings 去"修"——修出来的参数可能是错的，
        #    然后拿去调工具（比如把 limit 修成 0、把分钟数修成别的）。
        #    正确做法是**整批丢弃、不执行**，并要求模型把动作拆小重发。
        if finish == "length" and tcs:
            truncation_drops += len(tcs)
            messages.append({
                "role": "user",
                "content": ("（系统提示）你上一条回复因长度上限被截断，其中的 %d 个工具调用"
                            "参数可能不完整，已全部丢弃、未执行。请重新发起："
                            "一次只调一个工具，参数保持精简。" % len(tcs)),
            })
            if verbose:
                print("  [截断] 丢弃 %d 个不完整工具调用" % len(tcs))
            continue

        if not tcs:
            out = _parse_final(msg.get("content") or "", audit_steps, usage_total,
                               round(time.time() - t0, 2), model, groups)
            out.setdefault("checks", {})["truncation_dropped"] = truncation_drops
            _stream(stream_path, {"event": "done", "verdict": out.get("verdict"),
                                  "steps": step, "elapsed_s": out.get("elapsed_s")})
            return out

        # ⭐ 可中断：每轮开始前看一眼取消标记（aiops2 cancel-diagnosis 创建）
        if cancel_file and os.path.exists(cancel_file):
            _stream(stream_path, {"event": "cancelled", "at_step": step})
            return {"cancelled": True, "step": step,
                    "verdict": "证据不足",
                    "direct_cause": "诊断被人主动中断（第 %d 步）" % step,
                    "root_cause": None, "root_cause_level": None,
                    "checks": {"cancelled": True,
                               "tool_calls": [s.get("tool") for s in audit_steps]},
                    "usage": usage_total, "model": model,
                    "elapsed_s": round(time.time() - t0, 2)}
        messages.append({"role": "assistant",
                         "content": msg.get("content") or "",
                         "tool_calls": tcs})
        for tc in tcs:
            # ⭐ 可中断：每个工具调用之前都看一眼（比"每轮一次"更灵敏——
            #    实测只在轮末检查时，中断请求常常落在"模型正在写最终结论"那段里，形同没停）
            if cancel_file and os.path.exists(cancel_file):
                _stream(stream_path, {"event": "cancelled", "at_step": step,
                                      "before_tool": tc.get("function", {}).get("name")})
                return {"cancelled": True, "step": step,
                        "verdict": "证据不足",
                        "direct_cause": "诊断被人主动中断（第 %d 步，"
                                        "在调用 %s 之前）"
                                        % (step, tc.get("function", {}).get("name")),
                        "root_cause": None, "root_cause_level": None,
                        "checks": {"cancelled": True,
                                   "tool_call_count": len(audit_steps),
                                   "tool_calls": [s.get("tool") for s in audit_steps]},
                        "usage": usage_total, "model": model,
                        "elapsed_s": round(time.time() - t0, 2)}
            name = tc["function"]["name"]
            raw_args = tc["function"].get("arguments") or "{}"
            try:
                args = json.loads(raw_args)
            except json.JSONDecodeError as e:
                # 以前是 args={} 静默降级 → 用默认参数调了一次工具（行为被悄悄改变）。
                # 现在明确回一条错误，让模型用合法 JSON 重调。
                bad_note = {"error": "参数不是合法 JSON（%s）。请用合法 JSON 重新调用 %s。"
                                     % (e, name)}
                audit_steps.append({"step": step, "tool": name,
                                    "bad_args": str(raw_args)[:200],
                                    "result": bad_note})
                messages.append({"role": "tool", "tool_call_id": tc["id"],
                                 "content": json.dumps(bad_note, ensure_ascii=False)})
                if verbose:
                    print("  [step %d] %s 参数非法，已拒绝执行" % (step, name))
                continue
            result = T.call_tool(name, args)
            audit_steps.append({"step": step, "tool": name, "args": args,
                                "result": result})
            _stream(stream_path, {
                "event": "tool", "step": step, "tool": name,
                "args": args,
                "ok": not (isinstance(result, dict) and result.get("error")),
                "brief": _brief_result(result)})
            if verbose:
                print("  [step %d] %s(%s) -> %s" % (
                    step, name, json.dumps(args, ensure_ascii=False)[:80],
                    json.dumps(result, ensure_ascii=False)[:160]))
            messages.append({"role": "tool", "tool_call_id": tc["id"],
                             "content": json.dumps(result, ensure_ascii=False)})

    # 步数用尽，强制收口
    messages.append({"role": "user",
                     "content": "步数已用尽。请立刻基于已获得的证据输出 JSON 结论，不要再调用工具。"})
    data, err = ask({"model": model, "messages": messages, "temperature": 0})
    if err:
        return {"error": err, "audit": audit_steps}
    for k in usage_total:
        usage_total[k] += (data.get("usage") or {}).get(k, 0)
    out = _parse_final(data["choices"][0]["message"].get("content") or "",
                       audit_steps, usage_total, round(time.time() - t0, 2),
                       model, groups)
    out.setdefault("checks", {})["truncation_dropped"] = truncation_drops
    _stream(stream_path, {"event": "done", "verdict": out.get("verdict"),
                          "steps": max_steps, "forced": True,
                          "elapsed_s": out.get("elapsed_s")})
    return out


# 判据枚举 = 两段：先可用性（v2 新增），再性能（v1 原有）
_VERDICTS = [
    # 第一段 · 可用性
    "启动失败-镜像", "启动失败-配置", "启动失败-崩溃",
    "调度失败", "就绪失败", "发布卡住", "服务发现失效", "服务不可用-无副本",
    # 第二段 · 性能
    "服务报错", "队列积压", "依赖劣化", "少数慢请求", "整体变慢",
    "未见异常", "未见异常-无流量", "证据不足",
    # 第二段 · 网络（v3 新增：夜间实测"机制说对了但没有词放它"）
    "网络-延迟", "网络-丢包", "网络-分区", "DNS-解析失败",
    # 第二段 · 资源（v3 新增：atlas 夜跑 #2 发现 CPU 压满会被误判成依赖劣化）
    "资源竞争",
]


def _repair_json_strings(s: str) -> str:
    """
    修复"字符串值内部出现未转义双引号"的 JSON。

    模型写中文时习惯用 ASCII 双引号强调某个词，直接让 json.loads 报错，
    于是正确的结论被解析失败吞掉、记成"证据不足"。必须修。
    """
    out, in_str, i, n = [], False, 0, len(s)
    while i < n:
        ch = s[i]
        if not in_str:
            if ch == '"':
                in_str = True
            out.append(ch)
        else:
            if ch == "\\":
                out.append(ch)
                if i + 1 < n:
                    out.append(s[i + 1])
                    i += 1
            elif ch == '"':
                j = i + 1
                while j < n and s[j] in " \t\r\n":
                    j += 1
                if j < n and s[j] in ",}]:":
                    in_str = False
                    out.append(ch)
                else:
                    out.append('\\"')
            else:
                out.append(ch)
        i += 1
    return "".join(out)


def _loads_tolerant(txt: str):
    try:
        return json.loads(txt)
    except json.JSONDecodeError:
        pass
    try:
        return json.loads(_repair_json_strings(txt))
    except json.JSONDecodeError:
        return None


def _parse_final(text, audit_steps, usage, elapsed, model, groups) -> dict:
    raw = text
    s = re.sub(r"^```(?:json)?|```$", "", text.strip(), flags=re.M).strip()
    m = re.search(r"\{.*\}", s, re.S)
    out = _loads_tolerant(m.group(0)) if m else None
    calls = [a["tool"] for a in audit_steps]

    if not isinstance(out, dict):
        res = {"verdict": "证据不足", "symptom": None,
               "direct_cause": "模型输出无法解析为 JSON",
               "parse_error": True, "root_cause": None,
               "root_cause_level": None, "cause_evidence": [],
               "evidence": [], "missing_evidence": [],
               "next_action": "人工介入", "judge": "llm2",
               "elapsed_s": elapsed, "tool_calls": calls,
               "usage": usage, "model": model, "raw": raw}
        res["checks"] = audit(res, groups, calls)
        return res

    v = out.get("verdict")
    if v not in _VERDICTS:
        out["verdict_note"] = "模型给出的 verdict 不在枚举内: %r" % v
    lv = out.get("root_cause_level")
    if lv is not None and lv not in ("表象", "直接原因", "根本原因"):
        out["level_note"] = "root_cause_level 不在枚举内: %r" % lv
    out["judge"] = "llm2"
    out["elapsed_s"] = elapsed
    out["tool_calls"] = calls
    out["usage"] = usage
    out["model"] = model
    out["raw"] = raw
    out["checks"] = audit(out, groups, calls)
    _cross_check(out)
    _temporal_guard(out, audit_steps)
    return out


# 性能类结论可以拿规则引擎复核；可用性类不复核（规则树里没有那一支）
_PERF_VERDICTS = {"服务报错", "队列积压", "依赖劣化", "少数慢请求", "整体变慢",
                  "未见异常", "未见异常-无流量"}
# 网络类同样是"必须当下有异常才能报"的结论
_NETWORK_VERDICTS = {"网络-延迟", "网络-丢包", "网络-分区", "DNS-解析失败"}
# 资源类：同样"必须当下有异常才能报"（CPU 高但延迟正常时不该报故障）
_RESOURCE_VERDICTS = {"资源竞争"}


def _cross_check(out):
    """
    ⭐ 用确定性规则复核模型给的标签：**规则负责一致性，模型负责解释**。

    为什么需要：实测出现过「文字完全对、标签是反的」——
    模型自己算出前端 P99 与后端 P99 相差 24 倍（明显不对齐），
    却判成了「依赖劣化」（判据要求两者相对差 <15% 才叫依赖劣化）。
    这种错误最危险：报告读起来像是对的。

    规则只在**明确矛盾**时纠正，并把原值留在 verdict_original 里可审计。
    """
    v = out.get("verdict")
    if v not in _PERF_VERDICTS:
        return
    try:
        r = run_rule2()
    except Exception:
        return
    rv = r.get("verdict")
    ck = out.setdefault("checks", {})
    ck["rule_verdict"] = rv
    if not rv or rv == v:
        return
    ck["verdict_conflict"] = True
    # 只纠正"依赖劣化"这一类明显矛盾：跨层指标根本不对齐，不可能是依赖劣化
    if v == "依赖劣化" and rv in ("整体变慢", "少数慢请求", "服务报错", "队列积压"):
        out["verdict_original"] = v
        out["verdict"] = rv
        ck["verdict_overridden"] = True
        ck["override_reason"] = (
            "规则复核不成立：依赖劣化要求前后端 P99 接近，实测两者明显不对齐；"
            "按分位数与跨层对齐规则改判为「%s」" % rv)



# ============================ 当下性闸门 ============================
# ⭐ 为什么要有代码级闸门，而不只是 prompt：
#   prompt 只能"劝"，模型仍可能拿历史证据编根因（实测 E3 负对照 4/5 阶段都这样）。
#   这里用确定性规则守最后一道：**当前窗口没有异常信号时，性能类结论一律降级为「未见异常」**，
#   并把越界证据留档（dropped_evidence）以便审计。
_QUIET_VERDICTS = {"未见异常", "未见异常-无流量", "证据不足"}


def _last_tool(audit_steps, name):
    """取某工具**最后一次**成功返回的结果"""
    for step in reversed(audit_steps or []):
        if step.get("tool") == name and isinstance(step.get("result"), dict):
            return step["result"]
    return None


def _current_window(audit_steps):
    """只看当前窗口的三个数，判断"此刻是否真的有异常" → (has_anomaly, why)"""
    tr = _last_tool(audit_steps, "get_traffic") or {}
    la = _last_tool(audit_steps, "get_latency") or {}
    qu = _last_tool(audit_steps, "get_queue") or {}
    qps = tr.get("qps")
    err = tr.get("error_rate_5xx") or 0
    p99 = la.get("p99_ms")
    q = qu.get("queue_peak") or 0
    if qps is not None and qps <= 0:
        return False, "当前窗口 qps=%s（无流量）" % qps
    if err > 0.01:
        return True, "当前 5xx=%.3f" % err
    if q and q > 0:
        return True, "当前 queue_peak=%.1f" % q
    if p99 is not None and p99 > 200:
        return True, "当前 p99=%.0fms" % p99
    return False, "当前窗口无异常（5xx=%s p99=%s queue=%s）" % (err, p99, q)


def _temporal_guard(out, audit_steps):
    """当下性校验：当前窗口无异常 → 不许出"有故障"的性能结论"""
    v = out.get("verdict")
    if v in _QUIET_VERDICTS:
        return out
    if (v not in _PERF_VERDICTS and v not in _NETWORK_VERDICTS
            and v not in _RESOURCE_VERDICTS):
        return out          # 可用性类不走这里
    # 可用性有问题时性能判据不适用（例如旧副本还在扛、指标正常）→ 放行
    pods = _last_tool(audit_steps, "get_pods") or {}
    for p in pods.get("pods") or []:
        if not p.get("ready") or p.get("waiting_reason"):
            return out
    has, why = _current_window(audit_steps)
    if has:
        return out
    dropped = list(out.get("cause_evidence") or [])
    out["verdict_original"] = v
    out["verdict"] = "未见异常"
    out["root_cause_level"] = "直接原因"
    out["root_cause"] = None
    out["cause_evidence"] = []
    out.setdefault("checks", {})["temporal_guard"] = {
        "action": "override_to_quiet",
        "why": why,
        "dropped_evidence_count": len(dropped),
        "dropped_evidence": dropped[:5],
    }
    me = list(out.get("missing_evidence") or [])
    me.append("当前窗口无异常（%s）：不存在可归因的故障。"
              "历史上出现过的慢请求/事件不属于本次，已从根因中移除。" % why)
    out["missing_evidence"] = me
    return out


# ============================ 5. CLI ============================

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--groups", default="all",
                    choices=["all", "metrics", "metrics+logs", "metrics+logs+traces"],
                    help="给模型几种证据源（消融实验的开关）")
    ap.add_argument("--mode", choices=["llm", "rule"], default="llm")
    ap.add_argument("--dry", action="store_true", help="只打印提示词与工具清单")
    ap.add_argument("--max-steps", type=int, default=10)
    ap.add_argument("--quiet", action="store_true")
    ap.add_argument("--user-message", default=None)
    ap.add_argument("--tag", default=None, help="给记录打标签，避免与主实验混淆")
    ap.add_argument("--stream", default=None,
                    help="把诊断过程逐条写进这个 JSONL（控制台/面板可以 tail 它）")
    ap.add_argument("--cancel-file", default=None,
                    help="这个文件出现时，在下一步之前中止诊断（可中断）")
    args = ap.parse_args()

    # ⚠️ 不要把 "all" 归一化成 "metrics+logs+traces"：
    #    那样会**悄悄少给事件和端点两个工具**（实测踩过：命令行跑出来只有 9 个工具，
    #    而 run_llm2(groups="all") 有 11 个，同一份代码两种行为）。
    #    现在 "all" 原样传下去，由 tool_names()/build_prompt() 自己展开。
    groups = args.groups
    _load_env()

    if args.dry:
        print("========== 系统提示词（groups=%s，%d 字）==========" % (
            groups, len(build_prompt(groups))))
        print(build_prompt(groups))
        print("========== 可用工具（%d 个）==========" % len(T.tool_names(groups)))
        for n in T.tool_names(groups):
            print(" -", n)
        print("========== 环境 ==========")
        print("DEEPSEEK_API_KEY:", "已设置" if os.environ.get("DEEPSEEK_API_KEY") else "缺失")
        print("DEEPSEEK_MODEL:", os.environ.get("DEEPSEEK_MODEL", "deepseek-chat"))
        return 0

    print("[%s] mode=%s groups=%s%s 开始诊断" % (
        datetime.now().strftime("%H:%M:%S"), args.mode, groups,
        (" tag=" + args.tag) if args.tag else ""))

    if args.mode == "rule":
        res = run_rule2()
    else:
        res = run_llm2(groups=groups, max_steps=args.max_steps,
                       verbose=not args.quiet, user_message=args.user_message,
                       tag=args.tag, stream_path=args.stream,
                       cancel_file=args.cancel_file)

    print("\n========== 结论 ==========")
    brief = {k: res.get(k) for k in
             ("verdict", "symptom", "direct_cause", "root_cause",
              "root_cause_level", "cause_evidence", "evidence",
              "missing_evidence", "next_action")}
    print(json.dumps(brief, ensure_ascii=False, indent=2))
    if res.get("checks"):
        print("========== 审计 ==========")
        print(json.dumps(res["checks"], ensure_ascii=False, indent=2))
    if res.get("usage"):
        print("token:", res["usage"], " 模型:", res.get("model"),
              " 耗时:", res.get("elapsed_s"), "s")
    if res.get("error"):
        print("错误:", res["error"])
        return 1

    LOG_DIR.mkdir(exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    judge = res.get("judge", "?")
    fp = LOG_DIR / ("%s_%s_%s.json" % (stamp, groups.replace("+", "-"), judge))
    fp.write_text(json.dumps(res, ensure_ascii=False, indent=2), encoding="utf-8")
    print("已记录:", fp)
    return 0


if __name__ == "__main__":
    sys.exit(main())
