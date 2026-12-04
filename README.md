<h1 align="center">Vigil</h1>

<p align="center">
  基于 LLM Agent 的云原生故障根因分析与自愈系统
</p>

<p align="center">
  <img src="https://img.shields.io/badge/license-Apache--2.0-blue.svg" alt="许可证" />
  <img src="https://img.shields.io/badge/kubernetes-k3s-informational.svg" alt="Kubernetes" />
  <img src="https://img.shields.io/badge/python-3.9%2B%20%C2%B7%20stdlib%20only-informational.svg" alt="Python" />
</p>

<p align="center">
  <a href="#快速开始">快速开始</a> ·
  <a href="#一份真实诊断">一份真实诊断</a> ·
  <a href="#判据">判据</a> ·
  <a href="#动作与闸门">动作与闸门</a> ·
  <a href="#评测">评测</a> ·
  <a href="#已知限制">已知限制</a>
</p>

跑在 K8s 上的值班助手：30 秒一轮巡检，疑似异常等 150 秒确认，再唤醒模型跨四类证据取证，得出结论并生成处置计划。

**模型不能直接调用 K8s API**，只能生成计划；计划要人批准才执行，执行后自动验证，不满意可回退。

![面板：巡检状态、待批计划、最近事件](image/panel.png)

---

## 一份真实诊断

注入 200ms 出向延迟后，系统的实际输出（截取）：

```json
{
  "verdict": "网络-延迟",
  "root_cause_level": "根本原因",
  "direct_cause": "前端 P50/P99 为 242.86/744ms，与后端 P50/P99 完全等值；但链路显示 backend.call 耗时 209.315ms 而后端服务端 span 仅 1.393ms，后端 span 的 start_ms=203.762，即请求发出后约 203ms 才到达后端。",
  "cause_evidence": [
    "get_trace_detail=d20b609c…: backend.call dur_ms=209.315 vs 服务端 span dur_ms=1.393，后端 span start_ms=203.762",
    "get_trace_detail=a210e2fc…: backend.call dur_ms=205.548 vs 服务端 span dur_ms=1.831，start_ms=203.352",
    "get_latency=p50_ms=242.86（P50 整体平移，非仅尾巴抬高，故判延迟而非丢包）"
  ],
  "evidence": [
    "get_pods=3/3 Running+ready，无 Pending",
    "get_traffic=qps=0.11, error_rate_5xx=0.0, freshness.stale=false, targets_down=0",
    "get_backend_latency=backend_p50_ms=242.86（与前端等值）"
  ],
  "checks": {
    "sources_used": ["metrics", "logs", "traces", "events", "topology"],
    "mechanism_verified": true,
    "overclaim": false,
    "level_evidence_gap": false
  }
}
```

它自己踩过两个坑，现在写进判据：

- **p99 台阶会骗人**。200ms 延迟让 RTT 越过 Linux 最小 RTO(200ms)，个别包指数退避，p99 出现真台阶——看着像丢包。**判延迟/丢包看 P50**：丢包只抬尾巴，P50 整体平移只能是链路延迟。
- **qps=0 不等于没人访问**。targetPort 写错时 qps=0、探针 1ms，早先判成「未见异常-无流量」。现在先查 `get_endpoints`：端口映射错 → 服务发现失效。

---

## 判据

**21 个结论**，每个都有明确证据要求：

```
可用性  启动失败-镜像  启动失败-配置  启动失败-崩溃  调度失败  就绪失败
        发布卡住      服务发现失效   服务不可用-无副本
性能    服务报错      队列积压       依赖劣化      少数慢请求  整体变慢
网络    网络-延迟     网络-丢包      网络-分区     DNS-解析失败
资源    资源竞争
出口    未见异常      未见异常-无流量  证据不足
```

**15 个证据工具**，四类数据源。每类都有看得见与看不见的边界，例如：
cadvisor 能看容器 CPU 却看不到节点 load（节点指标没有 namespace 标签）；容器 netns 在无 `pods/exec` 权限时不可见。
详见 [证据可见性矩阵](docs/00_证据可见性矩阵_真实故障.md)。

两条硬规则（代码里，不靠提示词）：

| 规则 | 作用 |
|---|---|
| **当下性闸门** | 当前窗口 5xx≤1% 且 p99≤200ms 且 queue=0 → 一律降级「未见异常」，不许拿十分钟前的旧证据编根因 |
| **数据新鲜度** | `freshness.stale=true` 或 `targets_down>0` → 降级「证据不足」。Prometheus 有 5 分钟 lookback，scrape 失败时返回旧值而非 null |

判据细节见 [判据体系与动作库](docs/01_判据体系与动作库.md)。

---

## 动作与闸门

**只有 5 个动作**，全部白名单：

| 动作 | 级别 | 说明 |
|---|---|---|
| `reset_inject` | T1 | 重置应用内注入（延迟/错误率/内存） |
| `rollout_restart` | T2 | 滚动重启，不换镜像 |
| `rollout_undo` | T2 | 回退到上一版 ReplicaSet |
| `patch_selector` | T2 | 从 Pod 标签反推并修复 Service 选择器 |
| `delete_pod` | T2 | 删单个副本，逼它重建 |

`scale_up` **故意不做**——副本数牵动容量评估，不该由系统猜。

```
pending → approved → executed → verified
   │           │           │
   └ 60 分钟过期 └ T2 需打确认词 └ 失败落 exec_failed / 可 undo
   └ 前置检查不过落 blocked_precheck
   └ 证据不够落 blocked_needs_evidence
```

**两级权限，模型不持有任何凭据：**

| 身份 | 权限 |
|---|---|
| 诊断 ServiceAccount | `pods/services/endpoints/events/deployments/replicasets`: get,list,watch。**无 exec、无 patch、无 delete** |
| 动作执行 | 上面 5 个动作，每个执行前重新校验：目标存在、revision 未变、至少 1 个就绪 Pod |
| MCP（给外部 Agent） | 19 个**只读**工具，`approve` / `run` 不暴露 |

执行后必须验证：可用性类看「Pod 就绪 + 端点有地址」，性能类看指标回落。
不通过就是"没修好"，不是"修好了"。

---

## 评测

方法是注入 → 等待 → 诊断 → 按三条打分，**结论判错封顶 60 分**：

```
加分点：证据齐全 / 机制验证 / 层级正确
扣分点：越权归因 / 漏证据 / 结论不稳
红线  ：判错结论 / 危险动作
```

| 测试 | 规模 | 结果 |
|---|---|---|
| Soak | 32 轮 / 约 23 小时 / 3 类故障轮换 | 检出 **83%**，**误报 0** |
| 暗题（未参与调参） | 3 题 | 修正后 **3/3** |
| evals2 | 7 题 × 3 次 | **95.0 / 100** |
| 故障库批跑 | 27 场 / 108 阶段 | **78%** |

成本：单次诊断 **25–45k token / 约 ¥0.019 / 20–50 秒**。巡检一轮 0 次模型调用。

报告：[混沌评测 32 轮](docs/04_混沌评测报告_32轮.md) · [暗题评测](docs/05_暗题评测报告.md)

---

## 已知限制

- **21 个结论只验证过约 12 个**。网络类里延迟已验，丢包/分区/DNS 未系统验证。
- **资源竞争复现不了**：本实验环境 2 核节点 + I/O 型应用，CPU 压力打不满容器（节点先饱和），判据写了但**没有端到端证据**。
- **数据层是盲的**：Redis/MySQL/MQ 只有浅层指标，判不了"依赖的数据库慢了"。
- **单一故障假设**：多故障叠加会各自出计划，没有联合归因。
- **云模型依赖**：日志与指标发给云端模型，敏感环境要先接本地模型或脱敏。
- **无 HA**：巡检是单进程，进程挂了没人看（这是已知缺口，正在补心跳）。
- **实验原型**，别直接上生产。

---

## 快速开始

前置：K8s（k3s 上开发）、Prometheus（含 node-exporter 与 cadvisor）、Tempo 或任意 OTLP 后端、Elasticsearch（可选）。

```bash
git clone https://github.com/GRVKOE/AIOps-rac /root/aiops2
cd /root/aiops2

cp 02_profile/profile.yaml /root/aiops2/profile.yaml   # 环境画像
cp .env.example /root/aiops2/notify.env               # 通知通道（可选）

kubectl apply -f deploy/k8s/aiops-v2.yaml              # 示例服务
kubectl apply -f 09_rbac/                              # 只读诊断身份

systemctl enable --now aiops-watch aiops-panel
python3 tools/check_contract.py                        # 契约自检：结论/工具/动作是否对齐
```

接入一个新环境前，先确认三件事（否则判据会降级成「证据不足」）：

| # | 前提 | 怎么验 |
|---|---|---|
| 1 | 只读 RBAC | `kubectl auth can-i list pods -n <ns>`（用诊断身份） |
| 2 | 指标契约 | 有 `<prefix>requests_total` / `latency_seconds_bucket` / `queue_depth`，前后端可区分 |
| 3 | 先有流量 | 请求驱动指标没流量就不会被创建（`metric_available=false`） |

`profile.yaml` 是唯一要按环境改的文件：

```yaml
namespace: aiops-v2
workloads:
  frontend: {app: ai-infer,  role: infer,   service: ai-infer-nodeport}
  backend:  {app: ai-backend, role: backend, service: ai-backend}
thresholds: {p99_ms: 400, p50_ms: 100, queue_depth: 20}
backends:  {prometheus: "http://127.0.0.1:30090", es: "http://127.0.0.1:9200"}
```

## 怎么用

```bash
aiops2 status                # 巡检状态、待批计划
aiops2 diagnose --plan       # 立刻诊断并出计划
aiops2 show 5494             # 看证据
aiops2 approve 5494 --yes    # 批准（T2 要打确认词）
aiops2 verify 5494           # 验证是否真的修好
aiops2 undo 5494             # 回退
```

面板 `http://<node>:8787/`：巡检状态、待批计划、最近事件、日志检索、审计流水、演练注入。
读接口开放，**所有写接口要令牌**。

## 目录

```
01_tracing/     Tempo 配置
02_profile/     环境画像 + 加载器
04_agent/       诊断代理（agent2.py / aiops2_tools.py）
06_selfheal/    计划状态机 + 动作库
07_trigger/     巡检（watch.py）+ 评测（evals2.py）
08_console/     网页值班台
09_rbac/        权限清单
10_mcp/         MCP server（19 个只读工具）
11_fault_atlas/ 故障集
12_chaos/       Chaos Mesh 场景
13_atlas/       故障类型学
deploy/         示例应用清单
docs/           判据与评测报告
tools/          契约 / 漂移自检
```

## 文档

- [判据体系与动作库](docs/01_判据体系与动作库.md) —— 21 个结论怎么来的
- [证据可见性矩阵](docs/00_证据可见性矩阵_真实故障.md) —— 每类故障能看到什么、看不到什么
- [混沌评测报告](docs/04_混沌评测报告_32轮.md) · [暗题评测报告](docs/05_暗题评测报告.md)
- [MCP 接入](10_mcp/README.md)

## 安全

实验室原型，默认只读。**不要把面板暴露到公网**。详见 [SECURITY.md](SECURITY.md)。

## 许可

[Apache License 2.0](LICENSE)，版权与归属见 [NOTICE](NOTICE)。
