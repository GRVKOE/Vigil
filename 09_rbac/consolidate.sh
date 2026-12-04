#!/bin/bash
# 收口：统一 kubeconfig 路径、对齐 Role、清理上一轮残留
set -u
CANON=/root/aiops2/kubeconfig-healer
STALE=/root/aiops2/healer.kubeconfig

echo "===== 1. 统一 kubeconfig 路径 ====="
if [ -f "$STALE" ]; then
  rm -f "$STALE" && echo "  已删除重复的 $STALE"
fi
if [ ! -f "$CANON" ]; then echo "  [X] $CANON 不存在，先跑 rbac_setup.sh"; exit 1; fi
chmod 600 "$CANON"
echo "  保留唯一一份: $CANON"

echo
echo "===== 2. 修正 /etc/profile.d/aiops2.sh ====="
cat > /etc/profile.d/aiops2.sh <<'EOF'
# AIOps 环境变量
# 说明：应用侧（触发/自愈/控制台）默认带**受限身份**，只能动 aiops-v2。
#       要看别的命名空间、要跑管理类工具时：
#           AIOPS2_ADMIN=1 <命令>        或        env -u AIOPS2_KUBECONFIG <命令>
export AIOPS2_AGENT_DIR=/root/aiops2/agent
export AIOPS2_SELFHEAL_DIR=/root/aiops2/selfheal
export AIOPS2_TRIGGER_DIR=/root/aiops2/07_trigger
export AIOPS2_KUBECONFIG=/root/aiops2/kubeconfig-healer
EOF
echo "  已写入"

echo
echo "===== 3. 按动作声明重新生成 Role 并应用（收回多余权限）====="
cd /root/aiops2/09_rbac || exit 1
env -u AIOPS2_KUBECONFIG -u KUBECONFIG python3 rbac_audit.py --role > /tmp/role.yaml
cat /tmp/role.yaml | sed 's/^/  /'
env -u AIOPS2_KUBECONFIG -u KUBECONFIG kubectl apply -f /tmp/role.yaml 2>&1 | sed 's/^/  /'

echo
echo "===== 4. 复审计（应完全一致）====="
env -u AIOPS2_KUBECONFIG -u KUBECONFIG python3 rbac_audit.py 2>&1 | sed 's/^/  /'
echo "  退出码=$?"

echo
echo "===== 5. 受限身份是否仍可用（自愈要的读操作）====="
KUBECONFIG=$CANON kubectl -n aiops-v2 get pods --no-headers 2>&1 | sed 's/^/  /'
echo -n "  越权读 aiops-lab: "
KUBECONFIG=$CANON kubectl -n aiops-lab get pods >/dev/null 2>&1 && echo "！！！没拦住" || echo "已拒绝 ✓"
echo -n "  滚动重启权限(server dry-run): "
KUBECONFIG=$CANON kubectl -n aiops-v2 patch deploy ai-infer --dry-run=server \
  -p '{"spec":{"template":{"metadata":{"annotations":{"rbac-probe":"2"}}}}}' >/dev/null 2>&1 \
  && echo "允许 ✓" || echo "被拒 ✗"
echo -n "  删 Pod: "
KUBECONFIG=$CANON kubectl -n aiops-v2 delete pod -l app=ai-infer --dry-run=server >/dev/null 2>&1 \
  && echo "！！！没拦住" || echo "已拒绝 ✓"

echo
echo "===== 6. 两个常驻服务是否仍正常 ====="
systemctl is-active aiops-watch aiops-sentinel | sed 's/^/  /'
journalctl -u aiops-watch -n 2 --no-pager | tail -2 | sed 's/^/  /'
