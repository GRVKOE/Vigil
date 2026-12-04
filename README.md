<p align="center">
  <img src="image/logo.png" alt="Vigil" width="560" />
</p>

<p align="center">
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-Apache--2.0-6ea8fe?style=flat-square" alt="许可证" /></a>
  <img src="https://img.shields.io/badge/kubernetes-k3s-6ea8fe?style=flat-square" alt="Kubernetes" />
  <img src="https://img.shields.io/badge/python-3.9%2B-6ea8fe?style=flat-square" alt="Python" />
  <img src="https://img.shields.io/badge/deps-none-6ea8fe?style=flat-square" alt="零第三方依赖" />
</p>

<p align="center">
  <a href="#快速开始">快速开始</a> ·
  <a href="#它是怎么工作的">怎么工作</a> ·
  <a href="#一次真实的诊断">一次真实诊断</a> ·
  <a href="docs/">文档</a> ·
  <a href="https://github.com/GRVKOE/AIOps-rac/issues">反馈</a>
</p>

---

跑在 K8s 上的值班助手。每 30 秒巡检一次，发现异常就跨指标、日志、链路、事件取证，判出结论，生成处置计划。

计划要人批准才执行——它不会自己动手。

- **日常小故障能闭环** —— 镜像写错、探针配错、选择器写错、Pod 卡住，判出来、给出动作、你点一下就行。
- **大故障时退成参谋** —— 异常一多只做聚合与定位，报告震中和影响面，不再动手。风暴里错一步的代价比慢一步大。
- **证据不够就说不知道** —— 21 个结论里有「证据不足」这个出口。没把握时拒答，不编根因。
- **换集群只改一个文件** —— 命名空间、工作负载、阈值、数据源都在 `profile.yaml`，代码不动。

![真实面板：巡检状态、待批计划、最近事件](image/panel.png)

<p align="center"><sub>真实运行截屏 · 实验集群</sub></p>

## 它是怎么工作的

![Vigil 架构](image/architecture.png)

四步，每一步都可停下：

| 步 | 在做什么 | 停下会怎样 |
|---|---|---|
| 巡检 | 30 秒一轮看流量 / 延迟 / 队列，0 次模型调用 | 只是没人盯着 |
| 诊断 | 疑似满 150 秒才唤醒模型，跨四类证据取证 | 计划不出来，人自己去查 |
| 计划 | 结论落成 `pending → approved → executed → verified` | 到点过期，不动手 |
| 执行 | T1 一条命令；T2 必须打确认词 | 随时可撤销 |

## 一次真实的诊断

![计划详情：直接原因、根本原因、每条证据来自哪个工具、还缺什么证据](image/detail.png)

<p align="center"><sub>同一个计划点开的样子 · 真实数据</sub></p>

这张图是它和"看起来很像"的工具的区别所在：

- **直接原因和根本原因是分开写的** —— 「Pod 在 Pending，镜像拉取失败」是现象；「Deployment 引用的 tag 在仓库里不存在」才是根本原因。
- **每条证据标明来自哪个工具** —— `get_events` 给了什么，`get_pods` 给了什么，能自己核对。
- **还列出了缺失的证据** —— 「镜像仓库侧确认」「目标版本号」「2 分钟后的复测」。不知道的部分它写"不知道"，而不是猜。

## 判据与动作

21 个结论，按"能不能自动修"分三档：

| 档 | 结论 | 处置 |
|---|---|---|
| 能自动修 | 启动失败-镜像 / 崩溃、就绪失败、发布卡住、服务发现失效、服务报错、队列积压、依赖劣化、少数慢请求、整体变慢 | T1 或 T2 动作，人批后执行 |
| 只出建议 | 启动失败-配置、调度失败、服务不可用-无副本、网络-延迟 / 丢包 / 分区、DNS-解析失败、资源竞争 | 写清为什么该人做，不动手 |
| 不出计划 | 未见异常、未见异常-无流量、证据不足 | 直接结束 |

动作只有 5 个：`reset_inject`、`rollout_restart`、`rollout_undo`、`patch_selector`、`delete_pod`。
`scale_up` 故意没做——副本数不该由系统猜。

## 快速开始

前置：K8s（k3s 上开发）、Prometheus（含 node-exporter、cadvisor）、Tempo 或任意 OTLP 后端、Elasticsearch（可选）。

```bash
git clone https://github.com/GRVKOE/AIOps-rac /root/aiops2
cd /root/aiops2

cp 02_profile/profile.yaml /root/aiops2/profile.yaml   # 画像
cp .env.example /root/aiops2/notify.env                # 通知通道，可选

kubectl apply -f deploy/k8s/aiops-v2.yaml              # 示例服务
kubectl apply -f 09_rbac/                              # 只读诊断身份

systemctl enable --now aiops-watch aiops-panel

python3 tools/check_contract.py                        # 结论/工具/动作是否对齐
aiops2 status
```

<details>
<summary><b>更多命令</b>（诊断、批准、验证、撤销）</summary>

```bash
aiops2 status              # 巡检状态、待批计划
aiops2 diagnose --plan     # 立刻诊断并出计划
aiops2 show 5494           # 看证据
aiops2 approve 5494 --yes  # 批准（T2 要打确认词）
aiops2 verify 5494         # 验证是否真的修好
aiops2 undo 5494           # 不满意就撤回
```

网页面板在 `http://<node>:8787/`：巡检状态、待批计划、日志检索、审计流水、演练注入、运维参数。
所有写操作要令牌，T2 动作要打确认词；读操作开放。

</details>

<details>
<summary><b>profile.yaml</b>（唯一需要按环境改的文件）</summary>

```yaml
namespace: aiops-v2
workloads:
  frontend: {app: ai-infer,  role: infer,   service: ai-infer-nodeport}
  backend:  {app: ai-backend, role: backend, service: ai-backend}
thresholds: {p99_ms: 400, p50_ms: 100, queue_depth: 20}
backends:  {prometheus: "http://127.0.0.1:30090", es: "http://127.0.0.1:9200"}
```

工具、动作、判据提示词都从这里读。换命名空间只改这个文件。

接入新环境有三条前提（只读 RBAC、指标契约、先有流量），工具会把缺的那条如实报出来。

</details>

## 实测

在这套实验环境、用 deepseek-chat 跑出来的：

| 测试 | 结果 |
|---|---|
| 32 轮 soak（3 类故障轮换） | 检出 **83%**，误报 **0** |
| 暗题（未参与调参的 3 题） | 修正后 **3/3** |
| evals2（7 题 × 3 次） | **95.0 / 100** |
| 故障库批跑（27 场 / 108 阶段） | **78%** |

换模型或换环境不可直接比较。

## 已知限制

- 21 个结论里实际验证过约 **12 个**；资源竞争在本实验环境（2 核节点、I/O 型应用）复现不了，只算"已实现、未验证"。
- 不看数据层：Redis / MySQL / MQ 只有浅层指标，判不了"依赖的数据库慢了"。
- 一份实例盯一个命名空间。
- 诊断把日志和指标发给云端模型，敏感环境要先接本地模型或脱敏。
- 没有 HA，巡检是单进程。实验原型，别直接上生产。

## 文档

| 文档 | 内容 |
|---|---|
| [判据体系与动作库](docs/01_判据体系与动作库.md) | 21 个结论怎么来的 |
| [证据可见性矩阵](docs/00_证据可见性矩阵_真实故障.md) | 每类故障能看到什么、看不到什么 |
| [控制力](docs/09_控制力_可见可中断可撤销.md) | 可见 / 可中断 / 可撤销 |
| [大故障时的降级](docs/15_大故障_降级与震中定位.md) | 风暴时为什么不动手 |
| [混沌评测](docs/04_混沌评测报告_32轮.md) · [暗题评测](docs/05_暗题评测报告.md) | 数字是怎么来的 |
| [上手体验卡](docs/10_上手体验卡.md) | 5 分钟走一遍 |

## 安全

实验室原型，默认只读。**不要把面板暴露到公网**，先读 [SECURITY.md](SECURITY.md)。

## 许可

[Apache License 2.0](LICENSE)，版权与归属见 [NOTICE](NOTICE)。
