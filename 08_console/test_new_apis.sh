#!/bin/bash
# Verify the 6 new endpoints (ASCII only to avoid shell quoting issues)
set -u
T="${PANEL_TOKEN:?请先 export PANEL_TOKEN=<你的面板令牌>}"
B="http://127.0.0.1:8787"
say() { echo; echo "=== $1 ==="; }

say "meta"
curl -s -m 8 "$B/api/meta?t=$T" | head -c 260

say "logs 60min limit2"
curl -s -m 12 "$B/api/logs?minutes=60&limit=2&t=$T" | head -c 320

say "audit limit2"
curl -s -m 8 "$B/api/audit?limit=2&t=$T" | head -c 300

say "audit who=lee"
curl -s -m 8 "$B/api/audit?who=lee&limit=1&t=$T" | head -c 200

say "audit csv head3"
curl -s -m 8 "$B/api/audit.csv?limit=5&t=$T" | head -3

say "syslog aiops-watch"
curl -s -m 12 "$B/api/syslog?service=aiops-watch&lines=2&t=$T" | head -c 300

say "syslog bad service (should reject)"
curl -s -m 8 "$B/api/syslog?service=../../etc&t=$T" | head -c 160

say "trace bad id (should reject)"
curl -s -m 8 "$B/api/trace/bad%20id%20with%20space?t=$T" | head -c 160
