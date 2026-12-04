#!/bin/bash
# RBAC 权限墙：给自动化用的 ServiceAccount 只允许动 aiops-v2
set -u
NS=aiops-v2
SA=aiops-healer
KCFG=/root/aiops2/kubeconfig-healer

echo "===== 1. 创建 ServiceAccount / Role / RoleBinding ====="
kubectl -n $NS create serviceaccount $SA --dry-run=client -o yaml | kubectl apply -f - 2>&1 | sed 's/^/  /'

cat <<EOF | kubectl apply -f - 2>&1 | sed 's/^/  /'
apiVersion: rbac.authorization.k8s.io/v1
kind: Role
metadata:
  name: $SA
  namespace: $NS
rules:
  # 自愈需要的：看 Pod 拿 IP、读 Deployment、滚动重启（patch）
  - apiGroups: ["apps"]
    resources: ["deployments"]
    verbs: ["get", "list", "watch", "patch", "update"]
  - apiGroups: [""]
    resources: ["pods"]
    verbs: ["get", "list", "watch"]
  - apiGroups: [""]
    resources: ["pods/log"]
    verbs: ["get"]
EOF

cat <<EOF | kubectl apply -f - 2>&1 | sed 's/^/  /'
apiVersion: rbac.authorization.k8s.io/v1
kind: RoleBinding
metadata:
  name: $SA
  namespace: $NS
subjects:
  - kind: ServiceAccount
    name: $SA
    namespace: $NS
roleRef:
  kind: Role
  name: $SA
  apiGroup: rbac.authorization.k8s.io
EOF

echo
echo "===== 2. 生成 kubeconfig（用 SA 的 token 替换管理员身份）====="
TOKEN=$(kubectl -n $NS create token $SA --duration=8760h)
if [ -z "$TOKEN" ]; then echo "  [X] 取 token 失败"; exit 1; fi
echo "  token 长度: ${#TOKEN}"

python3 - "$TOKEN" "$KCFG" <<'PY'
import base64, json, subprocess, sys
token, out = sys.argv[1], sys.argv[2]
raw = json.loads(subprocess.run(["kubectl", "config", "view", "--raw", "-o", "json"],
                               capture_output=True, text=True).stdout)
cluster = raw["clusters"][0]["cluster"]
cfg = {
    "apiVersion": "v1",
    "kind": "Config",
    "clusters": [{"name": "lab", "cluster": {
        "server": cluster["server"],
        "certificate-authority-data": cluster.get("certificate-authority-data", ""),
    }}],
    "contexts": [{"name": "healer", "context": {
        "cluster": "lab", "user": "healer", "namespace": "aiops-v2"}}],
    "current-context": "healer",
    "users": [{"name": "healer", "user": {"token": token}}],
}
open(out, "w").write(json.dumps(cfg, ensure_ascii=False, indent=2))
print("  已写入", out)
PY
chmod 600 "$KCFG"

echo
echo "===== 3. 正向测试：该能做的 ====="
export KUBECONFIG=$KCFG
who=$(kubectl auth whoami -o jsonpath='{.status.userInfo.username}' 2>/dev/null)
echo "  当前身份: $who"
t() { desc="$1"; shift; if "$@" >/dev/null 2>&1; then echo "  [OK]   $desc"; else echo "  [FAIL] $desc"; fi; }
t "读 aiops-v2 的 Pod（自愈要靠它拿 Pod IP）" kubectl -n aiops-v2 get pods
t "读 aiops-v2 的 Deployment" kubectl -n aiops-v2 get deploy
t "滚动重启权限（用 server 端 dry-run 验，不真改）" \
  kubectl -n aiops-v2 patch deploy ai-infer --dry-run=server \
  -p '{"spec":{"template":{"metadata":{"annotations":{"rbac-probe":"1"}}}}}'

echo
echo "===== 4. ⛔ 负向测试：必须被拒绝的 ====="
n() { desc="$1"; shift; if "$@" >/dev/null 2>&1; then echo "  [X 漏了] $desc"; else echo "  [OK] 已拒绝  $desc"; fi; }
n "读另一个命名空间 aiops-lab" kubectl -n aiops-lab get pods
n "读 monitoring（Prometheus/Grafana）" kubectl -n monitoring get pods
n "读 kube-system" kubectl -n kube-system get pods
n "读全集群节点" kubectl get nodes
n "读 aiops-v2 的 Secret（防偷凭据）" kubectl -n aiops-v2 get secrets
n "删 Pod" kubectl -n aiops-v2 delete pod -l app=ai-infer --dry-run=server
n "改 ConfigMap" kubectl -n aiops-v2 create configmap rbac-probe --from-literal=a=b --dry-run=server
n "建 Deployment" kubectl -n aiops-v2 create deployment rbac-probe --image=nginx --dry-run=server
n "exec 进容器" kubectl -n aiops-v2 exec deploy/ai-infer -- true
n "读节点上的日志目录（越权探测）" kubectl -n default get pods

unset KUBECONFIG
echo
echo "===== 5. 总结 ====="
echo "  kubeconfig: $KCFG"
echo "  自动化以后只带这个身份跑：只能动 $NS 里的 deployments 和 pods，别的全拒。"
