# AIOps v2 · MCP Server

> 把"发现 + 归因"能力暴露给任意 MCP 客户端（Codex / Marcel / DSH / 自研 agent）。
> 代码：`mcp_server.py`（约 400 行，无第三方依赖）　测试：`mcp_client_test.py`

---

## 一、MCP 到底是什么（三句话）

1. **它是 JSON-RPC 2.0**：一行一条 JSON，请求带 `id`，响应带同一个 `id`
2. **两个传输**：`stdio`（客户端把 server 当子进程拉起来）、`HTTP`（server 常驻）
3. **三个阶段**：握手（initialize）→ 发现（tools/list）→ 调用（tools/call）

```
客户端                                    我们的 server
  │── initialize ─────────────────────────►│
  │◄── serverInfo + capabilities ──────────│
  │── notifications/initialized ──────────►│  （通知，不用回）
  │── tools/list ──────────────────────────►│
  │◄── [{name, description, inputSchema}] ─│
  │── tools/call {name, arguments} ────────►│
  │◄── {content: [{type:"text", text}]} ───│
```

⭐ 与 REST 的关键差别：**客户端不需要提前知道我们有哪些工具**。
`tools/list` 返回 JSON Schema，客户端就能把工具塞给模型、自动生成调用参数。

---

## 二、真实的报文（来自 self test）

### 1. 握手

```jsonc
// 客户端 →
{"jsonrpc":"2.0","id":1,"method":"initialize",
 "params":{"protocolVersion":"2024-11-05","capabilities":{},
           "clientInfo":{"name":"test-client","version":"0"}}}

// 服务端 ←
{"jsonrpc":"2.0","id":1,"result":{
  "protocolVersion":"2024-11-05",
  "capabilities":{"tools":{"listChanged":false}},
  "serverInfo":{"name":"aiops2-rca","version":"2.0.0"}}}
```

### 2. 发现工具

```jsonc
{"jsonrpc":"2.0","id":2,"method":"tools/list"}

// ← 15 个工具，每个带 inputSchema：
{"jsonrpc":"2.0","id":2,"result":{"tools":[
  {"name":"get_pods","description":"Pod 状态：是否就绪、重启数、卡在什么状态…",
   "inputSchema":{"type":"object","properties":{}}},
  {"name":"get_events","description":"K8s 事件（启动失败/探针失败/挂载失败）",
   "inputSchema":{"type":"object","properties":{
      "minutes":{"type":"integer","description":"回看分钟数，默认 15"},
      "type":{"type":"string","description":"Normal 或 Warning"}}}},
  ...
]}}
```

### 3. 调用

```jsonc
// 客户端 →
{"jsonrpc":"2.0","id":3,"method":"tools/call",
 "params":{"name":"get_events","arguments":{"minutes":30,"limit":3}}}

// 服务端 ←
{"jsonrpc":"2.0","id":3,"result":{"content":[{"type":"text",
  "text":"{\n \"returned\": 1,\n \"warning_count\": 2,\n \"reason_counts\": {\"Unhealthy\": 1}…"}]}}
```

### 4. 越界调用会被拒

```jsonc
{"jsonrpc":"2.0","id":5,"method":"tools/call",
 "params":{"name":"approve","arguments":{"plan_id":"x"}}}

// ←
{"jsonrpc":"2.0","id":5,"error":{"code":-32601,"message":"未知工具: approve"}}
```

---

## 三、暴露了什么（15 个工具）

| 类别 | 工具 | 说明 |
|---|---|---|
| **证据（11 个，只读）** | `get_traffic` `get_latency` `get_backend_latency` `get_queue` `get_memory` `get_pods` `get_events` `get_endpoints` `get_logs` `get_slow_traces` `get_trace_detail` | 与内置 agent 用的是同一套工具，一行没改 |
| **诊断** | `diagnose` | 完整三证据归因，10~90 秒，返回结论 + 机制 + 缺失证据 |
| **出计划** | `propose_plan` | 只生成计划，返回 `plan_id` 与建议的批准命令 |
| **查计划** | `list_plans` `get_plan` | 看状态、审计轨迹、验证结果 |

### ⛔ 刻意不暴露的

| 不暴露 | 为什么 |
|---|---|
| `approve` | **如果批准是工具，那道闸门就形同虚设**——任何能连上来的 agent 都能说"我批准了" |
| `run` / `verify` | 执行与验证属于"人批之后"的环节 |
| 任何写操作 | 动作白名单只在控制台可达 |

> 一句话：**MCP 能让外部 agent"知道发生了什么、能做什么"，但不能替人按下按钮。**

---

## 四、怎么接（三个客户端）

### Codex CLI

`~/.codex/config.toml`：

```toml
[mcp_servers.aiops2]
command = "ssh"
args = ["root@192.168.2.128", "cd /root/aiops2/mcp && python3 mcp_server.py"]
env = { AIOPS2_KUBECONFIG = "/root/aiops2/kubeconfig-healer" }
```

> 说明：`ssh` 当 command 是可行的——MCP 只看"能不能往 stdin 写、从 stdout 读"。
> 更省事的是把 server 装到本机（只要有 kubeconfig）。

### Marcel SSH

`设置 → 工具能力 → 接入外部 MCP`，填 stdio 形式的启动命令：

```
python3 /root/aiops2/mcp/mcp_server.py
```

（Marcel 会把保存的 SSH 连接与我们的 MCP 工具并列给 Agent 用。）

### 任意支持 MCP 的客户端（通用 JSON）

```json
{
  "mcpServers": {
    "aiops2": {
      "command": "python3",
      "args": ["/root/aiops2/mcp/mcp_server.py"],
      "env": {
        "AIOPS2_KUBECONFIG": "/root/aiops2/kubeconfig-healer",
        "AIOPS2_AGENT_DIR": "/root/aiops2/agent",
        "AIOPS2_SELFHEAL_DIR": "/root/aiops2/selfheal"
      }
    }
  }
}
```

### 验证

```bash
cd /root/aiops2/mcp
python3 mcp_server.py --selftest        # 服务端自检（不连客户端）
python3 mcp_client_test.py              # 真起一个子进程走 stdio
```

---

## 五、设计决策（每条都有原因）

### ① 先做 stdio，不做 HTTP

| | stdio | HTTP |
|---|---|---|
| 安全前提 | 客户端能拉起进程 = 它已有本机执行权 | 任何能连端口的进程 |
| 部署 | 零配置 | 要管端口、token、限流 |
| 适合 | 本地/SSH 隧道 | 多客户端常驻 |

**stdio 的安全前提天然成立**，所以先做它。要上 HTTP 时必须：
默认绑 `127.0.0.1`、**强制** token（不是可选）、限流。

### ② stdout 只走协议

```python
def log(msg):
    print("[aiops2-mcp] %s" % msg, file=sys.stderr, flush=True)
```

任何 `print()` 混进 stdout，客户端解析就崩。这是 MCP 最常见的坑。

### ③ 长操作要留"退路"

`diagnose` 要 10~90 秒，多数客户端默认超时会掐断。当前实现是**同步**的
（实测 16.8 秒能返回），但更大的模型/更多步数会超时。后续要加：

```
diagnose_async() → {task_id}
diagnose_status(task_id) → {state, progress}
diagnose_result(task_id) → 结论
```

### ④ 可信度开关一起暴露

`diagnose` 的返回里带两个字段：

```json
{ "mechanism_verified": true, "overclaim": false }
```

**让客户端自己决定信不信**，而不是我们替它下结论。这是"外部 agent 用我们的能力，
但不替它背书"的分界线。

---

## 六、与内置 agent 的关系

```
        内置 agent（watch/diagnose）       外部 agent（Codex/Marcel）
                  │                              │
                  └──────────┬───────────────────┘
                             ▼
                    同一套 11 个证据工具
                    同一套判据（16 个 verdict）
                    同一个硬闸门（人批才执行）
```

**MCP 不是另做一个系统**，是把已有能力换个入口暴露出去。

---

## 七、当前状态与下一步

| 项 | 状态 |
|---|---|
| 工具数 | 15（11 证据 + diagnose + propose_plan + list_plans + get_plan） |
| 握手 / 列表 / 调用 | ✅ 实测通过 |
| stdio 传输 | ✅ 实测通过（`mcp_client_test.py`） |
| 越界拒绝（approve） | ✅ 返回 `未知工具: approve` |
| HTTP 模式 | ❌ 未做（需要 token + 限流 + 绑定策略） |
| 长任务 task_id | ❌ 未做（先看客户端实际超时情况） |

下一步：真的接一个客户端（Codex 或 Marcel）跑一个完整场景——
"让 agent 自己发现集群有问题、调我们的工具查清楚、给出结论"。

---

## 八、接入验证记录（真实客户端）

### 2026-11-29 · Codex 桌面端

配置写进 `~/.codex/config.toml` 的 `[mcp_servers.aiops2]`（见 `codex_config.toml`），
重启 Codex 后**自动发现并调用了工具**。

客户端的行为记录：

```
Get pods → Get latency → Get traffic → Get events
        → Get backend latency → Get queue → Diagnose
（7 次调用，全部只读）
```

它自己给出的总结：

> 当前 2 分钟没有请求，所以延迟分位数为空、不能判断服务快慢；Pod 都是 Running 且 Ready，
> 但 `ai-backend` 累计重启 6 次、最近退出码 255。我继续调完整诊断…
>
> 诊断结论是当前无流量，无法判断延迟或错误率… **有一项需要留意**：`ai-backend` 累计重启 6 次。
> 它目前已就绪，近 15 分钟没有相关 K8s 事件；**现有数据无法确认这些重启是否与某次告警有关**。

⭐ 三件设计意图在外部 agent 身上成立：

| 设计 | 外部 agent 的表现 |
|---|---|
| 证据纪律（不许编） | "现有数据无法确认…是否与告警有关" |
| 诚实停住 | "当前无流量，无法判断延迟或错误率" |
| 只读安全 | 7 次调用全为读；没有生成、也没有执行计划 |

### 待验证

- **出计划**：`propose_plan` 在真实故障下的表现（需要先注入故障 + 打流量）
- **跨客户端一致性**：Marcel 接入后是否给出同样的结论