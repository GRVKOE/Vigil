#!/bin/bash
# 重启面板并验两个之前报错的接口
set -u
T="${PANEL_TOKEN:?请先 export PANEL_TOKEN=<你的面板令牌>}"
cd /root/aiops2/console
rm -rf __pycache__
systemctl restart aiops-panel
sleep 3
echo "panel: $(systemctl is-active aiops-panel)"
echo
echo "--- notify ---"
curl -s -m 15 -H "X-AIops-Token: $T" http://127.0.0.1:8787/api/notify | head -c 260
echo
echo "--- dirs ---"
curl -s -m 10 -H "X-AIops-Token: $T" http://127.0.0.1:8787/api/dirs | head -c 300
