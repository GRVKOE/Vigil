#!/bin/bash
# 用 systemd 托管值班台：断开 ssh 也不会停，重启机器也自动起
#
# 踩坑记录：SELinux 是 Enforcing，/root 下的文件上下文是 admin_home_t，
#   systemd 读 EnvironmentFile 会被拒（Failed to load environment files: Permission denied）。
#   所以令牌直接写进 unit 的 Environment=，不读外部文件。
set -euo pipefail

TOKEN="${1:-$(openssl rand -hex 16)}"

# 给人和脚本看的令牌副本（systemd 不读它）
echo "$TOKEN" > /root/aiops2/panel.token
chmod 600 /root/aiops2/panel.token

cat > /etc/systemd/system/aiops-panel.service <<EOF
[Unit]
Description=AIOps panel (read-only dashboard + human-approved actions)
After=network.target

[Service]
Type=simple
WorkingDirectory=/root/aiops2/console
Environment=AIOPS2_PANEL_TOKEN=$TOKEN
Environment=AIOPS2_AGENT_DIR=/root/aiops2/agent
Environment=AIOPS2_SELFHEAL_DIR=/root/aiops2/selfheal
Environment=AIOPS2_KUBECONFIG=/root/aiops2/kubeconfig-healer
ExecStart=/usr/bin/python3 -u /root/aiops2/console/serve.py --bind 0.0.0.0 --port 8787 --token $TOKEN
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable aiops-panel >/dev/null 2>&1 || true
systemctl restart aiops-panel
sleep 3

echo "state : $(systemctl is-active aiops-panel)"
echo "token : $TOKEN"
echo "url   : http://192.168.2.128:8787/?t=$TOKEN"
echo
echo "--- self check ---"
curl -s -m 5 "http://127.0.0.1:8787/healthz"; echo
curl -s -m 5 "http://127.0.0.1:8787/api/status?t=$TOKEN" | head -c 260; echo
