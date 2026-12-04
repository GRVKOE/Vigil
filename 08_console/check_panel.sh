#!/bin/bash
# 查面板：服务端返回的 HTML 是新的吗、谁在监听
set -u
T="${PANEL_TOKEN:?请先 export PANEL_TOKEN=<你的面板令牌>}"

echo "--- 服务端 HTML 里有没有 btnStop ---"
curl -s -m 5 "http://127.0.0.1:8787/?t=$T" | grep -c btnStop

echo "--- 监听 8787 的进程 ---"
ss -lntp 2>/dev/null | grep 8787

echo "--- serve.py 进程与工作目录 ---"
for p in $(pgrep -f serve.py); do
  echo "  pid $p cwd=$(readlink /proc/$p/cwd) cmd=$(tr '\0' ' ' < /proc/$p/cmdline)"
done

echo "--- 文件时间与 md5 ---"
ls -l --time-style='+%H:%M:%S' /root/aiops2/console/panel.html
md5sum /root/aiops2/console/panel.html

echo "--- 服务状态 ---"
systemctl is-active aiops-panel
systemctl show aiops-panel -p ExecStart --value | head -2
