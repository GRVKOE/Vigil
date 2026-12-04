# P9 · RBAC 权限墙

**要解决的问题**：自动化现在靠代码里的 `NS = "aiops-v2"` 约束自己"只动这个命名空间"。
那是**代码约束**——代码写错、或者有人改了常量，墙就没了。

这一层把它换成**基础设施约束**：自动化带着一个只能动 `aiops-v2` 的身份去调集群。

---

## 一、墙长什么样

```
ServiceAccount  aiops-v2/aiops-healer
Role            aiops-v2/aiops-healer
RoleBinding     aiops-v2/aiops-healer
kubeconfig      /root/aiops2/kubeconfig-healer   (chmod 600)
```

`Role` 只有这些权限（多一条都不给）：

| 资源 | 动作 | 为什么需要 |
|---|---|---|
| `apps/deployments` | get / list / watch / **patch** / update | 读 Deployment；`rollout restart` 本质是 patch |
| `pods` | get / list / watch | 自愈要拿 Pod IP 去调 `/admin/reset` |
| `pods/log` | get | 排障时读容器日志 |
| `events` | get / list | `get_events` 工具读 K8s 事件（启动失败/探针失败/挂载失败） |

**没有**：`delete`（删 Pod/Deployment 一律不行）、`create`、`secrets`、`configmaps`、
`nodes`、`namespaces`、`exec`，以及任何其它命名空间的权限。

## 二、正向 / 负向测试（`rbac_setup.sh` 自带，可当回归用）

正向（该能做）：

```
当前身份: system:serviceaccount:aiops-v2:aiops-healer
[OK]   读 aiops-v2 的 Pod
[OK]   读 aiops-v2 的 Deployment
[OK]   滚动重启权限（server 端 dry-run 验，不真改）
```

负向（必须被拒，实测 10 项全拒）：

```
[OK] 已拒绝  读另一个命名空间 aiops-lab
[OK] 已拒绝  读 monitoring（Prometheus/Grafana）
[OK] 已拒绝  读 kube-system
[OK] 已拒绝  读全集群节点
[OK] 已拒绝  读 aiops-v2 的 Secret（防偷凭据）
[OK] 已拒绝  删 Pod
[OK] 已拒绝  改 ConfigMap
[OK] 已拒绝  建 Deployment
[OK] 已拒绝  exec 进容器
[OK] 已拒绝  读节点上的日志目录
```

## 三、怎么接进代码

`actions._kubectl()` 是所有 kubectl 调用的唯一出口。设了 `AIOPS2_KUBECONFIG`
就一律带上它，并且：

- kubeconfig 文件不存在 → **直接抛错**（不静默降级成管理员）
- 集群返回 `Forbidden` → 抛 `BoundaryViolation("权限墙拒绝: …")`（失败要响，不能装没事）

```python
if KUBECONFIG:
    if not Path(KUBECONFIG).exists():
        raise BoundaryViolation("AIOPS2_KUBECONFIG 指向的文件不存在: %s" % KUBECONFIG)
    args[1:1] = ["--kubeconfig", KUBECONFIG]
...
if "Forbidden" in err:
    raise BoundaryViolation("权限墙拒绝: %s" % err[:200])
```

> 关键差别：**"能做什么"由集群的 RBAC 决定，不再由代码里的常量决定。**
> 代码写错了，权限墙照样拦得住。

## 四、谁带这个身份

| 谁 | 身份 | 理由 |
|---|---|---|
| `aiops-watch`（轮询） | **受限** | 常驻、无人看守，必须最小权限 |
| `aiops-sentinel`（哨兵） | **受限** | 同上 |
| `aiops2` 控制台（人敲） | **默认受限** | 应用侧的动作一并受管；要看集群用 `AIOPS2_ADMIN=1` |
| 人工排障脚本（`fault.sh`、`envcheck.sh`…） | 管理员 | 这些是人在操作，不属于自动化 |

单位文件里加一行即可：

```ini
Environment=AIOPS2_KUBECONFIG=/root/aiops2/kubeconfig-healer
```

## 五、实测：墙真的拦得住

用受限身份跑一次自愈需要的读操作：

```
取 ai-infer 的 Pod IP: ['10.42.0.20', '10.42.0.19']     ← 正常
取 ai-backend 的 Pod IP: ['10.42.1.8']                  ← 正常
越权读 aiops-lab:
  BoundaryViolation: 权限墙拒绝: Error from server (Forbidden):
  pods is forbidden: User "system:serviceaccount:aiops-v2:aiops-healer"
  cannot list resource "pods" in the namespace "aiops-lab"
```

## 六、⭐ 权限怎么"逐步开放"（这是后续开发的规矩）

自动化要做的动作只会越来越多。手动改 Role 必出两类事故：

- **加了动作忘了开权限** → 运行时 Forbidden，看着像"墙拦错了"
- **只加不收** → 权限悄悄放大，墙越来越虚

所以规矩是：**动作自己声明需要什么，Role 由声明推导出来。**

每个动作在 `actions.EXECUTABLE` 里带两个字段：

```python
"rollout_restart": {
    "tier": 2,                                   # 风险等级
    "rbac": [("apps", "deployments", ["get", "list", "patch"]),
             ("", "pods", ["get", "list"])],     # 声明需要哪些权限
    ...
}
```

然后：

```bash
python3 rbac_audit.py            # 审计：声明 vs 集群实际，缺的/多给的都报出来
python3 rbac_audit.py --role     # 打印"按声明应该长什么样"的 Role
```

退出码：`0` 一致 / `1` 有缺口 / `2` 有过宽。

### 风险分级

| 级别 | 含义 | 审批要求 |
|---|---|---|
| **T0** 只读 | 不写集群 | 无需审批 |
| **T1** 低风险可逆 | 例：`reset_inject` | 人批准后自动执行 |
| **T2** 中风险 | 例：`rollout_restart` | 人批准 **+ 打字确认**（输入计划后 4 位，防手滑） |
| **T3** 高危 | 删数据、改配额、动其它命名空间 | **不做自动化**，只出建议 |

⭐ 新增动作的标准流程（三步，缺一不可）：

1. 在 `EXECUTABLE` 里加动作，写清 `tier` 与 `rbac` 声明
2. `python3 rbac_audit.py` → 会报"缺权限"
3. `python3 rbac_audit.py --role > /tmp/role.yaml && kubectl apply -f /tmp/role.yaml`
   → 再审计变绿，然后才能上线

**权限永远跟着声明走，不跟着"顺手多开一条"走。**

## 七、环境约定（这台机器上的）

`/etc/profile.d/aiops2.sh` 给登录 shell 设了几个变量，其中：

```bash
export AIOPS2_KUBECONFIG=/root/aiops2/kubeconfig-healer   # 默认带受限身份
```

意思是：**在 shell 里跑应用侧代码，默认就是受限身份。**
要看别的命名空间、或跑管理类工具（建 SA、审计 Role），显式放开：

```bash
AIOPS2_ADMIN=1 aiops2 ...          # 或用管理员 kubeconfig
env -u AIOPS2_KUBECONFIG python3 rbac_audit.py
```

> ⚠️ 管理类脚本（`rbac_setup.sh`、`rbac_audit.py`、`consolidate.sh`）内部都用
> `env -u AIOPS2_KUBECONFIG` 显式走管理员身份 —— 因为它们本来就是在**改墙**，
> 让墙内的身份去改墙必然失败（这也是墙有效的证明）。

## 八、运维注意

- **token 有效期 1 年**（`--duration=8760h`）。到期前重新生成并覆盖 kubeconfig：
  ```bash
  kubectl -n aiops-v2 create token aiops-healer --duration=8760h
  ```
- kubeconfig 是 `600`，只有 root 可读。
- 想临时放开（调试）：`AIOPS2_ADMIN=1 aiops2 ...`，或用管理员 kubeconfig 直接 `kubectl`。
- 这套 2 节点实验环境里，**K8s 面用 RBAC 管**；将来往"服务器本体"（SSH）走时，
  同一套思路要换成受限的 SSH 账号 + sudo 白名单，那是另一套模型。

## 九、脚本

| 文件 | 作用 |
|---|---|
| `rbac_setup.sh` | 建 SA/Role/RoleBinding + 生成 kubeconfig + 跑正负向测试（幂等，可当回归） |
| `wire_services.sh` | 给 systemd 服务挂上受限身份并验证 |
| `rbac_audit.py` | 漂移审计：动作声明 vs 集群实际 Role |
| `consolidate.sh` | 收口：统一 kubeconfig 路径、按声明重建 Role、复验 |
| `check_tools_rbac.py` | 验证 `get_pods` 工具在受限身份下可用 |
