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

---

## 四、换环境的三个前提（实测得出）

换一份 profile 指向另一个命名空间时，代码不用改，但要先满足：

| # | 前提 | 怎么验 |
|---|---|---|
| 1 | **只读 RBAC** | 用诊断身份 `kubectl auth can-i list pods -n <ns>` |
| 2 | **指标契约** | 该环境要暴露 `<prefix>requests_total` / `latency_seconds_bucket` / `queue_depth`，且前后端可区分（`role` 标签，或 `metrics.selector: pod`） |
| 3 | **先有流量** | 请求驱动的指标没流量就不会被创建，`metric_available=false` |

工具会把这三件事如实报出来（`metric_available` / `freshness.exists`），
判据据此降级为「证据不足」，而不是把「看不见」当成「正常」。