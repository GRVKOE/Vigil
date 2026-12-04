# 环境画像与告警入口

> 这两件是"能不能装到别人集群上"的前提：
> **① 换环境只改一个文件**；**② 故障能被"通知"进来，而不是只会自己轮询**。

---

## 一、profile.yaml：换环境只改这一个文件

位置：`/root/aiops2/profile.yaml`（或环境变量 `AIOPS2_PROFILE` 指到别处）

```yaml
namespace: aiops-v2

workloads:
  frontend:                 # 被观测的主服务
    app: ai-infer           # Deployment / Pod 名（label app=）
    role: infer             # 指标里的 role label
    service: ai-infer-nodeport   # 对外入口（查端点用）
  backend:                  # 它的下游依赖
    app: ai-backend
    role: backend
    service: ai-backend

thresholds:
  p99_ms: 400               # 原来写死在代码里
  p50_ms: 100
  queue_depth: 20

backends:
  prometheus: http://192.168.2.128:30090
  es: http://192.168.2.136:9200
  es_index: k8s-logs-*
```

### 谁在读它

| 模块 | 原来 | 现在 |
|---|---|---|
| `aiops2_tools.py` | `NS = "aiops-v2"`、`role="infer"` 写死 9 处 | `_P.ns()` / `_ROLE_FRONT_SEL` / `APP_FRONT` |
| `actions.py` | `NS = "aiops-v2"`、`ROLES = ("ai-infer","ai-backend")` | `_P.ns()` / `_P.apps()`；边界检查改成对比 `_P.ns()` |
| `agent2.py` | 提示词里写死 aiops-v2 / ai-infer / ai-backend | `build_prompt()` 末尾统一替换成 profile 的值 |
| 看板 / 服务 | — | 可加 `GET /api/profile`（待接） |

### 兼容性

- 文件不存在 → 退回内置默认（就是现在这套），**不会崩**；
- `AIOPS_NS` / `ES_URL` / `ES_INDEX` / `PROM_URL` 环境变量仍然生效（老脚本不用改）；
- 只读缓存，改完文件要重启服务（或调 `profile.reload()`）。

### 实测

```
$ python3 profile.py
{"namespace":"aiops-v2","workloads":{"frontend":{"app":"ai-infer",...}}}

$ AIOPS2_PROFILE=/tmp/alt-profile.yaml python3 test_alt_profile.py
  ns     : aiops-lab
  apps   : ('lab-infer', 'lab-backend')
  A.NS   : aiops-lab | A.ROLES: ('lab-infer', 'lab-backend')
  T.NS   : aiops-lab | T.APP_FRONT: lab-infer
```

⭐ 换一份文件，工具 / 动作 / 判据**全部跟着换**，不用改代码。

---

## 二、告警入口 `POST /api/alert`

### 两种格式

**① Alertmanager webhook（推荐）**

```json
{
  "version": "4", "status": "firing",
  "alerts": [{
    "status": "firing",
    "labels": {"alertname": "HighLatency", "severity": "critical"},
    "annotations": {"summary": "infer p99 > 400ms"},
    "startsAt": "2026-12-02T22:40:00+08:00"
  }]
}
```

**② 手工 / 自研告警源**

```json
{"reason": "用户投诉 infer 很慢", "severity": "critical"}
```

### 行为

| 情况 | 系统反应 |
|---|---|
| `firing` 告警 | **立刻诊断**（跳过 150 秒确认期）→ 出计划 → 待办 |
| 全是 `resolved` | 只写台账，不诊断（不浪费 token） |
| 已有诊断在跑 | 不重复启动，返回"已有一次诊断在跑" |

### 为什么要"跳过确认期"

巡检看到的只是"疑似"（可能是瞬时抖动），所以要等 150 秒确认。
**告警不一样**：它意味着已经越过阈值了，再等就是延误。

### 认证

和所有写接口一样，必须带 `X-AIops-Token`。
Alertmanager 侧配置：

```yaml
receivers:
  - name: aiops
    webhook_configs:
      - url: http://192.168.2.128:8787/api/alert
        http_config:
          authorization:
            credentials: <panel token>
```

### 台账

`/root/aiops2/state/alerts.jsonl`，每条记 `{ts, alert:{reason,severity,labels,count}, raw_keys}`。
和诊断计划、审计流水是三份独立的账，互相可追溯。

### 实测

```
① 简单格式      → accepted=true，诊断启动
② Alertmanager resolved → accepted=false（只记录）
③ 不带令牌      → 401
④ 诊断完成      → verdict=未见异常-无流量，note="结论：未见异常-无流量（按设计不出计划）"
```

---

## 三、还没做的

| 项 | 说明 |
|---|---|
| `GET /api/profile` | 页面展示当前画像（现在只能 ssh 看文件） |
| 告警 → 页面的展示 | 台账有了，页面还没单独列（可放审计页旁） |
| 多 namespace 同时盯 | 现在一份 profile 一个 namespace；要多个就得多实例 |

---

## 四、泛化实测：把系统指向 `aiops-lab`（2026-12-02）

目标：**不改一行代码**，只换一份 `profile-lab.yaml`，让它盯另一个命名空间。

### 结论：代码层成立，但有三个前提

| # | 前提 | 实测现象 | 处理 |
|---|---|---|---|
| 1 | **RBAC** | 诊断身份是 `system:serviceaccount:aiops-v2:aiops-healer`，读 aiops-lab 直接 `Forbidden: cannot list pods` | 加只读 `Role/RoleBinding`（见 `lab-rbac.yaml`） |
| 2 | **指标前缀与标签风格** | v1 应用指标是 `aiinfer_`（不是 `aiops2_`），且**没有 `role` 标签**，只有 `pod` | profile 支持 `metrics.prefix` + `metrics.selector: pod` |
| 3 | **埋点覆盖** | v1 应用**没有** `requests_total` / `latency_seconds_bucket` / `queue_depth` / `inflight` | 前端 QPS、延迟分位、队列三项**无法测量** |

### 换 profile 后各工具的真实返回

```
① 默认 profile（aiops-v2 / v2 应用）
  get_traffic          qps=0.0   err5xx=0.0
  get_latency          p50=None  p99=None
  get_pods             3 个 Pod
  get_cache            available=True

② profile-lab.yaml（aiops-lab / v1 应用）
  get_traffic          qps=None  err5xx=None     ← 指标不存在
  get_latency          p50=None  p99=None        ← 指标不存在
  get_queue            peak=None                 ← 指标不存在
  get_pods             3 个 Pod                  ← 开 RBAC 后正常
  get_cache            available=True            ← 正常
```

### 系统在这种环境里的表现（这才是重点）

判据没有把"没埋指标"读成"没流量"，而是：

```
结论      : 证据不足
直接原因  : get_traffic/get_latency/get_queue/get_backend_latency 全部
            metric_available=false（qps=null、p99_ms=null…）
缺失证据  :
  · 前端请求量/错误率埋点（aiinfer_requests_total）缺失，无法确认是否真有 5xx
  · 前端延迟直方图（aiinfer_latency_seconds_bucket）缺失，无法区分整体变慢与少数慢请求
  · 队列深度指标（aiinfer_queue_depth）缺失，无法判断是否排队积压
  · 后端 ai-backend 延迟与失败率缺失，无法做前后端 P99 跨层对齐
```

为此给 `get_traffic` / `get_latency` / `get_queue` 都加了 `metric_available` 与说明文字。

### 权限墙在新命名空间依旧生效

```
precheck(rollout_restart, ai-infer) → True（只读，能过）
apply(rollout_restart, ai-infer)    → ⛔ 权限墙拒绝
  "cannot patch resource deployments in namespace aiops-lab"
  （被拒说明：当前身份没有该权限…不要原样重试——改用只读诊断…）
```

⭐ 也就是说：**profile 换了环境，权限边界不会跟着松**。要允许动手，必须显式给那个命名空间加写权限。

### 要在 lab 上真正跑通闭环，还差什么

| 缺口 | 说明 |
|---|---|
| 给 v1 应用补前端埋点 | 至少 `requests_total`、`latency_seconds_bucket`（带 status 标签） |
| 或把 lab 升级成 v2 应用 | 直接复用现有指标契约 |
| 写权限 | `deployments patch` / `pods delete` / `services patch`，按需单独授 |

---

## 五、专用实验命名空间 `aiops-exp`（推荐做法）

> **`aiops-lab` 是 V1（毕设），不可动。** 实验一律用 `aiops-exp`。

| | 用途 | 能不能动 |
|---|---|---|
| `aiops-v2` | 演示 / 日常值班 | 可以，但别留脏状态 |
| `aiops-lab` | **V1 毕设**，以后可能要交源码 | ❌ **不要动**（曾误加过的 RBAC 已撤回） |
| `aiops-exp` | 泛化实验 / 新动作 / 破坏性测试 | ✅ 随便折腾 |

### 建法（已落地）

```bash
# 1) 命名空间 + 应用（与 aiops-v2 同构，只换 namespace 与 NodePort）
kubectl apply -f 02_app_v4/k8s/aiops-exp.yaml     # namespace=aiops-exp, NodePort=30092

# 2) 权限（读 + 动作所需写；越界到 aiops-lab 仍是 no）
kubectl apply -f 02_profile/exp-rbac.yaml

# 3) 用它跑
AIOPS2_PROFILE=/root/aiops2/profile-exp.yaml aiops2 diagnose
```

### 全链路实测（2026-12-02 23:07）

```
① 工具（换 profile 后）
   NS: aiops-exp | prefix: aiops2_ | 选择器: role="infer"
   traffic qps=0.0 available=True | latency available=True | queue available=True
   pods 3 个

② 在 exp 注入 wrong-image
   exp: ai-infer-786f84f57d-5fvt6  0/1 ErrImagePull
   v2 : 3 个 Pod 全部 Running，镜像仍是 v8        ← 隔离成立
   exp 镜像 = nonexistent-v0 | v2 镜像 = v8

③ 诊断（针对 exp）
   verdict=启动失败-镜像 / level=根本原因 / 机制验证=是
   证据源：metrics, events, topology

④ 还原
   exp 回到 2 个 Running
```

### ⚠️ 第 4 个接入前提：请求驱动的指标需要有流量

同一个镜像、同一份配置，新命名空间刚起来时只有 **17 个指标**（cache / inject / memory / backend），
`requests_total`、`latency_seconds_bucket`、`queue_depth`、`inflight` 这 8 个是
**请求驱动**的：没有请求就不会被创建。

实测：给 `:30092` 打 20 个请求后，指标数 17 → 25，`available` 才变 true。

**所以接入新环境的检查清单是四条**：

| # | 前提 | 怎么验 |
|---|---|---|
| 1 | 只读 RBAC | `kubectl auth can-i list pods -n <ns>`（用诊断身份） |
| 2 | 指标前缀 / 标签风格 | `profile.yaml` 里 `metrics.prefix` 与 `metrics.selector` |
| 3 | 埋点覆盖 | `get_traffic/get_latency/get_queue` 的 `metric_available` |
| 4 | **先有流量** | 打几个请求再诊断，否则性能类指标不存在 |