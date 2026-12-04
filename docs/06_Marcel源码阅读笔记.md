# Marcel SSH 源码阅读笔记

> 读的对象：`github.com/q541810/Marcel_ssh`（2026-11-29 的 main 分支，1456 个文件 / 22.8 MB）
> 目的：不是抄界面，是看**他们把一个 AI agent 做成产品时，做对了哪些工程决策**。

---

## 一、我实际读了什么（覆盖说明）

| 范围 | 覆盖 |
|---|---|
| 全部文档（12 个 md / 约 4000 行） | ✅ 全读：README、evals/README、docs/mcp-server.md、plugin-development、plugin-api、builtin_skills/visualize |
| 全部评测题（17 个 task.json） | ✅ 全读 |
| `agent_loop/`（主干 1211 行 + phases + tool_exec） | ✅ 主干全读，phases 按签名+关键段读 |
| `tool_dispatcher.rs`（2524 行） | ✅ 处置决策段全读，其余按签名 |
| `risk/`（10 个文件 / 4744 行） | ✅ 模块头 + 规则清单 + 处置解析全读，parser/checker 按签名 |
| `jev_approval.rs`（1618 行） | ✅ 结构与关键函数全读 |
| `context/`（6 文件 / 2554 行） | 按模块头 + 签名读 |
| `memory/`（7 文件 / 5204 行） | ✅ inject.rs 头全读（冻结快照设计），store/scope 按签名 |
| `mcp_server/`（13 文件 / 7369 行） | ✅ docs/mcp-server.md 全读 + tools 签名 |
| `sync/`（51 文件 / 32706 行） | 按目录+签名扫过（字段级合并、WebDAV/SFTP） |
| 前端 `src/components/agent`（147 文件 / 21776 行） | 按文件清单 + 关键组件（ApprovalDialog / ToolCallCard / AgentPanel）扫过 |
| `command_exec/`（10 文件 / 8969 行） | 按签名（job/ledger/ticket/sudo） |

**没做的**：没有逐行读完 200k 行（做不到），也没有实际跑起来。以下结论基于**架构与关键实现**，不是"每行都看过"。

---

## 二、架构地图

```
src-tauri/src/
  agent/        63k 行  ← 核心：agent_loop / tool_dispatcher / risk / jev_approval / context / memory
  sync/         33k 行  ← 跨设备同步（加密 + 字段级合并 + WebDAV/SFTP 自托管）
  commands/     14k 行  ← Tauri 命令（前端 ↔ 后端）
  command_exec/  9k 行  ← 命令执行：作业、ledger（审计）、ticket、sudo
  mcp_server/    7k 行  ← 对外 MCP：stdio / HTTP、13 个工具
  llm/           6k 行  ← 多 provider、流式、Jev（判官模型）
  ssh/           6k 行
  memory/        5k 行  ← 长期记忆：scope / store / inject / reflect
src/components/  22k 行  ← 前端（React + TS）
```

**职责边界很干净**：`agent_loop` 只做"回合推进"，具体决策丢给 `tool_dispatcher`，
静态风险判定丢给 `risk`，语义判定丢给 `jev_approval`，上下文裁剪丢给 `context`。

---

## 三、十条值得抄的设计

### ① 四档处置 + "按严取一"（最该抄）

`risk/disposition.rs` 只有四档：**放行 / 请求审批 / 强制审批 / 直接拒绝**。

`tool_dispatcher.rs:730 resolve_call_disposition` 里，档位来自**四个独立来源**，取最严：

```
1. 命令文本现算（decide_command，与设置页"命令测试"共用同一份判定）
2. 写到受保护路径 → 强制审批（规则表可配）
3. 工具自己声明的档位
4. 用户在设置页给这个工具定的档位
→ max()
```

⭐ 注释里有一句话很关键：**"与设置页的命令测试共用同一份判定，否则会出现'测出来一个样、跑起来一个样'"**。
这和我们 `rbac_audit` 的"声明即权限"是同一个思想：**判定只有一处**。

**对我们的用法**：我们的 `tier`（T1/T2）来自动作声明，但**缺少"命令文本现算"这一路**。
一旦动作库扩展到"执行任意命令"，这一路就必须有。

### ② Deny 短路：不执行、不弹窗，把原因回给模型

```rust
if effective_disposition == Disposition::Deny {
    // "工具 X 的处置档位是「直接拒绝」，未执行。
    //  请不要原样重试，改用其他方式完成目标。"
}
```

⭐ 两个细节：
- **不弹窗**（弹出审批也没用，因为不允许）
- **明确告诉模型"不要原样重试"**——否则模型会反复试同一个被拒的动作

我们的 `BoundaryViolation` 目前只返回"权限墙拒绝: xxx"，**没有教模型换路**。这是可以立刻补的。

### ③ 规则表是唯一来源，而且用户可改

`risk/rules.rs`（970 行）里 24 条内置规则：

| 类别 | 规则 |
|---|---|
| 灾难（直接拒绝） | `fork_bomb`、`rm_catastrophic`、`rm_home`、`rm_system_tree`、`block_device_write`、`disk_tools`、`win_disk_format`、`win_boot_config`、`win_recursive_delete`、`win_registry_delete` |
| 系统级（强制审批） | `system_level_commands`、`sudo_wrapper`、`protected_paths`、`name_based_kill`、`win_power`、`win_accounts` |
| 注入类 | `pipe_to_shell`、`source_dot`、`command_in_variable`、`unparsable` |
| **豁免（降噪）** | `system_query_exempt`、`disk_listing_exempt`、`read_only_exempt`、`virtual_device_exempt` |

⭐ 三条设计原则（原注释）：
1. "档位只有四档，**没有'严重度'这个概念**——算出一个没人拿来做决定的等级没有意义"
2. "规则登记在 `rules`，它是**唯一来源**，设置页逐条展示、用户可改档/关闭/编辑名单"
3. "检测代码命中后一律经 `RuleConfig::verdict` 出结论，**不许再写一条用户看不见的规则**"

**对我们的用法**：我们的 `POLICY`（结论→动作）也是唯一来源，但没有"用户可改"这一层。
客户环境里阈值必然要调——这正是我上次说的 `profile.yaml`。

### ④ LLM 判官（Jev）：把"要不要批"交给另一个模型

`jev_approval.rs`（1618 行）不是简单问一句"这条命令安全吗"，而是：

```
build_state(命令 + 对话上下文)     ← 结构化状态，不是拼字符串
build_criteria()                  ← 判定标准单独一份
build_questions(instructions)     ← 问题清单
evaluate() → JevResponse          ← 结构化输出
validate_response()               ← 校验枚举合法
map_judgement()                   ← 映射成 ApprovalJudgement
followup_reasons()                ← 不满意可以追问一轮
```

⭐ 三个我们缺的东西：
- **结构化一问一答**（不是自由文本）
- **追问轮**（第一次判得含糊，可以再问一次）
- **校验**（返回的选项必须在枚举里，否则报错而不是默认放行）

**对我们的用法**：我们的 `mechanism_verified` 是纯规则。可以做"判官"——让一个模型看
"结论 + 证据"，判它有没有"把没做到的说成做到"。这正是他们评测台里的**汇报分**。

### ⑤ 记忆快照冻结（为了提示词缓存）

`memory/inject.rs` 的注释值得整段抄：

> 系统提示词每个回合都会重新拼一遍。若注入的是"此刻最新的记忆"，agent 这一轮刚记下
> 一条，下一轮系统提示词就变了，**整段会话的前缀缓存从头失效**。所以每个会话第一次用到时
> 渲染一份存进 `memory_snapshots`，之后原样复用。
>
> 只有三种情况重渲染：① 用户亲手改了某个作用域；② 压缩之后；③ 缓存已经冷了（超 1 小时）。

⭐ 这是**成本工程**：我们的提示词每轮都重新拼（`build_prompt`），虽然没有记忆注入，
但一旦加台账/知识包，这个坑立刻会踩到。**前缀缓存失效 = 每轮全额付费**。

### ⑥ 截断时丢弃不完整的 tool_calls（安全）

```rust
// finish_reason == "length" 时，工具调用参数可能被截断不完整，
// 执行会以残缺参数跑命令（安全相关）。整体丢弃 tool_calls。
```

⭐ 我们的 agent 没有这个保护。`max_tokens` 一到，工具参数可能是半个 JSON，
我们现在是靠 `_repair_json_strings` 去"修"——**修出来的可能是错的参数**。这条必须补。

### ⑦ 哑火补问（有界 1 次）

```rust
const EMPTY_REPLY_MAX_RETRIES: usize = 1;
// 哑火（无正文、无工具调用）与截断不是一回事：
// 截断是"没说完"，哑火是"什么都没说"。补问一次仍哑火就按失败收场。
// 既不能落一条空 assistant 行，也不能把"什么都没说"记成 Completed。
```

⭐ 我们的 `agent2` 遇到空回复直接当 `证据不足`，没有"补问一次"。

### ⑧ 后台作业结算通知（长任务的连续性）

长命令转后台，作业结束时**注入一条 user 消息**告诉模型结果；并且针对
"这是最后一个作业"给不同的收尾指令（要求写完整总结，不能写"见上文"）。

⭐ 我们的 `watch` 是轮询，没有长任务概念。但**"注入一条系统消息来推进对话"**这个手法，
可以用在"诊断卡住 → 补一条提示让它继续"上（我们现在是 `retry-with-nudge`，思路一致）。

### ⑨ MCP 的 stdio vs HTTP 安全论证

`docs/mcp-server.md` 里有一段是我们该学的表达方式：

> stdio 的安全前提是"客户端必须能启动这个进程"，那已经意味着它拿到了本机执行权限；
> HTTP 把这条前提整个拆掉。所以 HTTP 默认只绑 127.0.0.1、**强制令牌**（没有令牌直接
> 拒绝启动，不是"可选认证"）、限流 60 次/秒。

⭐ 这段话可以直接用在我们"对外暴露诊断能力"时的安全说明里。

### ⑩ read-before-edit 纪律

`tool_dispatcher.rs` 里有 `path_was_read()` / `read_before_write_error()`：
改文件前必须先读过它，否则报错。

**对我们的用法**：改 ConfigMap 之前必须先 `get_configmap` 读过内容——
和我们"机制必须先被证据支持"是同一个哲学：**动手之前必须先看过**。

---

## 四、我们不该抄的

| 不抄 | 原因 |
|---|---|
| 终端 / SFTP / 主题 / Android | 他们的主场，做了也是二流 |
| 跨设备同步（33k 行） | 我们是服务端引擎，不需要 |
| 插件市场 / 桌宠 | 生态期才需要 |
| `Auto` 模式默认不打断 | 我们的场景是无人值守自愈，但**必须在"动作白名单内"才敢 Auto** |

---

## 五、对我们系统的具体改造（按价值排序）

| # | 改造 | 对应他们的做法 | 成本 |
|---|---|---|---|
| 1 | **评测台评分模型**：加分点 + 扣分点 + 红线 + 每题 3 次 + 题目版本号 | `evals/task.json` | 半天 |
| 2 | **截断保护**：`finish_reason=length` 时丢弃 tool_calls，不修 JSON | `agent_loop/mod.rs:521` | 1 小时 |
| 3 | **Deny 时教模型换路**：错误信息里明确"不要原样重试" | `tool_dispatcher.rs` | 30 分钟 |
| 4 | **MCP Server 出口**：把 11 个只读工具 + plan/approve 暴露 | `mcp_server/` | 1 天 |
| 5 | **判官模型**（汇报分/谎报检测） | `jev_approval.rs` | 半天 |
| 6 | **记忆/台账快照冻结**（保前缀缓存） | `memory/inject.rs` | 随台账一起做 |
| 7 | **命令解析式风险规则**（24 条规则 + 豁免降噪） | `risk/` | 2-3 天，等动作库扩到"任意命令"再说 |
| 8 | **read-before-write 纪律** | `tool_dispatcher.rs` | 2 小时 |

---

## 六、结论：如果只抄三样

1. **评测台的评分模型**（加分/扣分/红线/多次/版本号）——直接提升我们所有实验的可信度
2. **四档处置 + 按严取一 + 判定只有一处**——我们的权限模型目前是"声明即权限"，
   缺"多来源取最严"这一层
3. **截断保护**——这是我们现在的**真实安全漏洞**（半个 JSON 去修，可能修出错误参数）

前两条是方法论，第三条是 bug。
