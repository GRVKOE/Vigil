# P6 · 统一控制台（一个入口，交互式审批）

**要解决的问题**（都是真正上手才发现的）：

| 之前 | 现在 |
|---|---|
| 触发器在 `07_trigger`、自愈在 `06_selfheal`、工具在 `04_agent_v2`，干点什么都得先 `cd` 过去 | 任何目录敲 `aiops2 ...` |
| 审批要背 `--yes --who 名字` 两个参数 | 逐个问：`是否批准执行？[yes/no]` → `批准人姓名:` |
| `verify` 要等 145 秒，屏幕静着不动 | 进度条倒计时 + 分步进度 |
| 计划 ID 66 位长，不好敲 | 只输后 8 位（唯一即可） |
| 不知道现在有没有待批的东西 | `aiops2 status` 一眼看全 |

---

## 安装（一次性）

```bash
# 部署目录
scp -r 08_console root@192.168.2.128:/root/aiops2/console

# 装成命令
ln -sf /root/aiops2/console/aiops2.py /usr/local/bin/aiops2
chmod +x /root/aiops2/console/aiops2.py
```

在机器上再也不用 `cd`。

---

## 交互模式（最省事）

```bash
$ aiops2
AIOps 控制台（交互模式）。输入 help 看命令，exit 退出。
aiops2> status
aiops2> approve 5ece
aiops2> run 5ece
aiops2> verify 5ece
```

`watch` 会占用前台，Ctrl-C 就回到控制台。

---

## 审批长什么样

```
$ aiops2 approve 5ece

== ⛔ 待批计划 ==
  计划 ID   : 20261117_182607_5ece
  状态      : pending
  结论      : 整体变慢 / 根本原因
  动作      : reset_inject → deployment/ai-infer（风险 低，可逆：重新下发同样参数即可复现）
  动作依据  : 按观测结果选定目标 ai-infer（有注入）
  证据源    : metrics, logs, traces（机制已验证）
  根本原因  : 慢由人为注入延迟造成：单次请求 372ms 中有 353.8ms 落在 inject.delay span
  有效期    : 2026-11-17T19:26:07

  是否批准执行？ [yes/no]: yes
  批准人姓名: 张三
  ▶ 写入批准记录 …
  ✓ 已批准

  下一步：aiops2 run 5ece
```

**为什么这仍然是硬闸门**：`yes` 和姓名必须由人在终端当场输入。
模型没有 stdin，敲不进去；脚本化调用必须显式传 `--yes --who`。

回答 `no` → 不改任何状态（只是取消，不算拒绝）；要正式留痕拒绝用 `aiops2 reject <ID>`。

---

## ⭐ 批准之后不用再动手

`approve` 回答完 `yes` + 姓名之后，**剩下全自动**：执行 → 等指标窗口（带倒计时）→ 稳态验证 → 出结果卡。
人只需要看过程。

```
$ aiops2 approve 999d
  是否批准执行？ [yes/no]: yes
  批准人姓名: lee
  ✓ 已批准

已批准，接下来全自动，你只需要看过程。
== 执行 ==
  …
  快速验证(fast): recovered
== 稳态验证 ==
  等待中 ███████████████████░░░░░░  20 秒
  ✓ 整体结论：已恢复（recovered）

== 结果 ==
  计划      20261117_190223_999d
  动作      reset_inject → deployment/ai-infer
  修复前    p99=498.5ms  err=0.0
  修复后    p99=9.95ms   探针中位=13.7ms
  快速验证  recovered
  稳态验证  recovered
  总用时    148 秒
  审计      aiops2 show 223_999d
  ✓ 闭环完成：注入已清除、指标回落、机制验证通过
```

只批准、先不执行（想自己看一眼再动手）：

```bash
aiops2 approve 999d --no-follow     # 只批准
aiops2 run 999d                     # 之后单独执行（执行完仍会自动验证）
aiops2 run 999d --no-follow         # 只执行，不自动验证
```

---

## 执行与验证的进度

```
$ aiops2 run 5ece
  ▶ 开始执行，预计 15 秒 …
  …
  ✓ 执行流程结束（用时 13.2 秒）
  下一步（等指标窗口过去后做稳态验证）：aiops2 verify 5ece

$ aiops2 verify 5ece
  指标窗口是 2 分钟，需要等它滚过去。
  等待中 ████████████░░░░░░░░░░░░░░░░░░  67 秒
  ✓ 窗口已滚过
  ▶ 重打探针 + 采指标 …
  ✓ 整体结论：已恢复（recovered）
```

---

## 命令一览

| 命令 | 作用 |
|---|---|
| `aiops2` | 进交互模式 |
| `aiops2 status` | 触发器状态 / 注入 / 待批计划 / 最近事件 |
| `aiops2 watch [--once]` | 常驻轮询 |
| `aiops2 plans [--tail N]` | 计划列表（短 ID） |
| `aiops2 show <ID>` | 详情 + 审计轨迹 + 验证结果 |
| `aiops2 approve <ID>` | ⛔ 交互审批 |
| `aiops2 reject <ID>` | 交互拒绝（记原因和姓名） |
| `aiops2 run <ID>` | 执行 + 快速验证 |
| `aiops2 verify <ID>` | 稳态验证（倒计时） |
| `aiops2 probe [n]` | 当前耗时 |
| `aiops2 incidents [n]` | 最近事件 |
| `aiops2 fault on\|off\|load N` | 故障开关 |
| `aiops2 dirs` | 各目录/文件位置（审计用） |

ID 简写规则：给完整 ID、后 8 位、或中间任意一段，**能唯一匹配**就行；
匹配不到或匹配到多个会明确报错并列出候选，不猜。

---

## 目录约定（`aiops2 dirs` 可查）

| 内容 | 位置 |
|---|---|
| 计划 | `/root/aiops2/selfheal/state/plans/<plan_id>.json` |
| 审计 | `/root/aiops2/selfheal/state/audit.jsonl` |
| 触发器状态 | `/root/aiops2/07_trigger/state/trigger_state.json` |
| 事件记录 | `/root/aiops2/07_trigger/state/incidents.jsonl` |
| 诊断结果 | `/root/aiops2/07_trigger/state/rca/` |

⭐ **所有状态都在 `/root/aiops2/` 下面**，不散落在各处；`aiops2 dirs` 随时能列出来。

---

## 离线自检

```bash
python3 selftest.py
```

验：ID 简写与歧义报错、交互审批四条分支（yes+署名 / no / 空署名 / 已批准重复批 / 过期 / blocked）、
未批准执行被拒、以及各渲染函数在数据不完整时不崩。
