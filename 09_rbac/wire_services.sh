#!/bin/bash
# 给常驻服务挂上受限身份（只改 systemd unit，不动代码）
set -u
KCFG=/root/aiops2/kubeconfig-healer

for u in aiops-watch aiops-sentinel; do
  f=/etc/systemd/system/$u.service
  [ -f "$f" ] || { echo "  $u: 没有 unit，跳过"; continue; }
  if grep -q AIOPS2_KUBECONFIG "$f"; then
    echo "  $u: 已有受限身份"
  else
    sed -i "/^Environment=PYTHONUNBUFFERED=1/a Environment=AIOPS2_KUBECONFIG=$KCFG" "$f"
    echo "  $u: 已加受限身份"
  fi
done

systemctl daemon-reload
systemctl restart aiops-watch aiops-sentinel
sleep 20

echo
echo "--- 服务是否还活着 ---"
systemctl is-active aiops-watch aiops-sentinel

echo
echo "--- watch 最近 3 行 ---"
journalctl -u aiops-watch -n 3 --no-pager | tail -3

echo
echo "--- sentinel 最近 3 行 ---"
journalctl -u aiops-sentinel -n 3 --no-pager | tail -3

echo
echo "--- 用受限身份实际跑一次自愈所需的读操作 ---"
export KUBECONFIG=$KCFG AIOPS2_AGENT_DIR=/root/aiops2/agent
cd /root/aiops2/selfheal
python3 - <<'PY'
import actions as A
print("  取 ai-infer 的 Pod IP:", A.pod_ips("ai-infer"))
print("  取 ai-backend 的 Pod IP:", A.pod_ips("ai-backend"))
r = A._kubectl(["kubectl", "-n", "aiops-lab", "get", "pods"])
print("  越权读 aiops-lab:", "被拒" if r["rc"] != 0 else "！！！竟然读到了")
print("    错误摘录:", (r["err"] or "")[:80])
PY
unset KUBECONFIG
